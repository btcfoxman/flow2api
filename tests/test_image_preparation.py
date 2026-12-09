import asyncio
import copy
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.core.config import config
from src.core.database import Database
from src.core.models import Token
from src.services.image_preparation import ImageUploadCoordinator, ImageDownloadCoordinator, upload_ordered
from src.services.token_manager import TokenManager
from src.services.flow_angular import AngularSubmissionUncertain
from src.services.flow_client import FlowClient


class PreparationSettings(unittest.TestCase):
    def setUp(self):
        saved = copy.deepcopy(config._config)
        self.addCleanup(lambda: setattr(config, '_config', saved))
        for name, value in {'image_download_concurrency':4, 'image_download_global_concurrency':2,
                            'flow_project_cache_ttl_seconds':60, 'image_upload_concurrency':2,
                            'image_upload_global_concurrency':3, 'image_upload_cache_ttl_seconds':300}.items():
            config.set_image_preparation(name, value)


class ProjectReuseTests(PreparationSettings, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.token = Token(id=1, st='flow:1', email='test@example.com', auth_mode='flow', is_active=True)
        self.projects = []
        async def update(_, **values):
            for key, value in values.items():
                setattr(self.token, key, value)
        self.db = SimpleNamespace(get_token=AsyncMock(side_effect=lambda _: self.token),
            update_token=AsyncMock(side_effect=update), get_projects_by_token=AsyncMock(return_value=self.projects),
            add_project=AsyncMock(side_effect=lambda project: self.projects.append(project)))
        self.client = SimpleNamespace(create_flow_project=AsyncMock())
        self.manager = TokenManager(self.db, self.client)
        self.service = SimpleNamespace(flow_account_snapshot=AsyncMock(return_value={
            'credits':100, 'userPaygateTier':'PAYGATE_TIER_ONE',
            'projects':[{'project_id':'project-1','project_name':'Project'}]}))
        config.set_captcha_method('native_cdp')
        p = patch('src.services.browser_captcha_native_cdp.BrowserCaptchaService.get_instance',
                  AsyncMock(return_value=self.service))
        p.start(); self.addCleanup(p.stop)

    async def test_ten_jobs_share_one_verified_snapshot_and_one_project_write(self):
        results = await asyncio.gather(*(self.manager.ensure_project_exists(1) for _ in range(10)))
        self.assertEqual(results, ['project-1'] * 10)
        self.service.flow_account_snapshot.assert_awaited_once()
        self.db.add_project.assert_awaited_once()
        self.assertEqual(self.db.update_token.await_count, 2)  # credits + selected project

    async def test_credit_probe_supplies_projects_without_reusing_old_balance(self):
        await self.manager._read_flow_account(self.token)
        await self.manager.ensure_project_exists(1)
        self.service.flow_account_snapshot.assert_awaited_once()
        await self.manager._read_flow_account(self.token)
        self.assertEqual(self.service.flow_account_snapshot.await_count, 2)

    async def test_expiry_disabled_cache_and_new_credentials_force_fresh_read(self):
        await self.manager.ensure_project_exists(1)
        revision, _, projects = self.manager._flow_project_snapshots[1]
        self.manager._flow_project_snapshots[1] = (revision, time.monotonic()-61, projects)
        await self.manager.ensure_project_exists(1)
        self.token.captcha_proxy_url = 'socks5://127.0.0.1:20001'
        await self.manager.ensure_project_exists(1)
        self.token.email = 'changed@example.com'
        await self.manager.ensure_project_exists(1)
        config.set_image_preparation('flow_project_cache_ttl_seconds', 0)
        await self.manager.ensure_project_exists(1)
        self.assertEqual(self.service.flow_account_snapshot.await_count, 5)

    async def test_uncertain_project_creation_requires_list_before_next_create(self):
        self.service.flow_account_snapshot.return_value['projects'] = []
        self.client.create_flow_project.side_effect = AngularSubmissionUncertain('receipt interrupted')
        with self.assertRaises(AngularSubmissionUncertain):
            await self.manager.ensure_project_exists(1)
        self.assertNotIn(1, self.manager._flow_project_snapshots)
        self.service.flow_account_snapshot.return_value['projects'] = [{'project_id':'created','project_name':'Created'}]
        self.assertEqual(await self.manager.ensure_project_exists(1), 'created')
        self.client.create_flow_project.assert_awaited_once()

    async def test_failed_manual_probe_invalidates_old_snapshot(self):
        await self.manager.ensure_project_exists(1)
        self.service.flow_account_snapshot.side_effect = RuntimeError('session failed')
        with self.assertRaises(RuntimeError):
            await self.manager._read_flow_account(self.token)
        self.assertNotIn(1, self.manager._flow_project_snapshots)


class UploadPreparationTests(PreparationSettings, unittest.IsolatedAsyncioTestCase):
    async def test_reference_downloads_coalesce_but_never_keep_bytes_afterwards(self):
        from src.api import routes
        coordinator = ImageDownloadCoordinator()
        release, started = asyncio.Event(), asyncio.Event()
        async def read(*args):
            started.set(); await release.wait(); return b'image'
        download = AsyncMock(side_effect=read)
        handler = SimpleNamespace(file_cache=SimpleNamespace(reference_downloads=coordinator))
        with patch.object(routes, 'generation_handler', handler), patch.object(routes, '_download_remote_media_data', download):
            first = asyncio.create_task(routes.retrieve_image_data('https://media.example/image'))
            await started.wait()
            second = asyncio.create_task(routes.retrieve_image_data('https://media.example/image'))
            await asyncio.sleep(0)
            first.cancel()
            with self.assertRaises(asyncio.CancelledError): await first
            release.set()
            self.assertEqual(await second, b'image')
            download.assert_awaited_once()
            self.assertEqual(coordinator.cache, {})
            self.assertEqual(coordinator.inflight, {})
            self.assertEqual(await routes.retrieve_image_data('https://media.example/image'), b'image')
            self.assertEqual(download.await_count, 2)

    async def test_reference_download_global_limit_and_input_order(self):
        from src.api import routes
        coordinator = ImageDownloadCoordinator()
        active = maximum = 0
        async def read(uri):
            nonlocal active, maximum
            active += 1; maximum = max(maximum, active)
            try:
                await asyncio.sleep((4-int(uri))*.003)
                return uri.encode()
            finally: active -= 1
        async def load(uri):
            return await coordinator.get((0, uri), lambda: read(uri))
        with patch.object(routes, '_load_image_bytes_from_uri', AsyncMock(side_effect=load)):
            result = await routes._load_reference_images(['0', b'inline', '1', '2', '3'])
        self.assertEqual(result, [b'0', b'inline', b'1', b'2', b'3'])
        self.assertEqual(maximum, 2)
        self.assertEqual((active,coordinator.active,coordinator.cache,coordinator.inflight), (0,0,{},{}))

    async def test_upload_failure_never_reaches_paid_generation(self):
        from src.services.generation_handler import GenerationHandler
        handler = GenerationHandler.__new__(GenerationHandler)
        handler._update_request_log_progress = AsyncMock()
        handler.flow_client = SimpleNamespace(upload_image=AsyncMock(side_effect=RuntimeError('asset failed')),
                                             generate_image=AsyncMock())
        token = Token(id=1, st='flow:1', email='test@example.com', auth_mode='flow', user_paygate_tier='PAYGATE_TIER_ONE')
        with self.assertRaisesRegex(RuntimeError, 'asset failed'):
            async for _ in handler._handle_image_generation(token, 'project',
                    {'aspect_ratio':'IMAGE_ASPECT_RATIO_LANDSCAPE'}, 'test', [b'a', b'b'], False):
                pass
        handler.flow_client.generate_image.assert_not_awaited()

    async def test_serial_legacy_upload_keeps_context_in_calling_task(self):
        import contextvars
        fingerprint = contextvars.ContextVar('test-fingerprint', default=None)
        async def upload(value):
            fingerprint.set(value)
            return value
        self.assertEqual(await upload_ordered([1, 2], upload, 1), [1, 2])
        self.assertEqual(fingerprint.get(), 2)

    async def test_parallel_order_is_stable(self):
        active = maximum = 0
        async def upload(number):
            nonlocal active, maximum
            active += 1; maximum = max(maximum, active)
            try:
                await asyncio.sleep((5-number)*.005)
                return f'media-{number}'
            finally:
                active -= 1
        self.assertEqual(await upload_ordered(list(range(5)), upload, 2), [f'media-{i}' for i in range(5)])
        self.assertEqual(maximum, 2)
        self.assertEqual(active, 0)

    async def test_failed_upload_cancels_and_settles_other_workers(self):
        started, cleaned = asyncio.Event(), asyncio.Event()
        async def upload(number):
            if number == 0:
                await started.wait()
                raise RuntimeError('upload failed')
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                cleaned.set()
        with self.assertRaisesRegex(RuntimeError, 'upload failed'):
            await upload_ordered([0, 1, 2], upload, 2)
        self.assertTrue(cleaned.is_set())

    async def test_identical_uploads_share_work_and_cancel_independently(self):
        coordinator = ImageUploadCoordinator()
        release, started = asyncio.Event(), asyncio.Event()
        async def upload():
            started.set(); await release.wait(); return 'media'
        call = AsyncMock(side_effect=upload)
        key = (1, 'revision', 'project', 'content')
        first = asyncio.create_task(coordinator.get(key, call))
        await started.wait()
        second = asyncio.create_task(coordinator.get(key, call))
        await asyncio.sleep(0)
        first.cancel()
        with self.assertRaises(asyncio.CancelledError): await first
        release.set()
        self.assertEqual(await second, 'media')
        self.assertEqual(await coordinator.get(key, call), 'media')
        call.assert_awaited_once()
        self.assertEqual((coordinator.active, coordinator.accounts, coordinator.inflight, coordinator.waiters), (0, {}, {}, {}))

    async def test_failure_and_cancellation_never_poison_cache_or_leak_slots(self):
        coordinator = ImageUploadCoordinator()
        failed = AsyncMock(side_effect=AngularSubmissionUncertain('upload receipt unknown'))
        for _ in range(2):
            with self.assertRaises(AngularSubmissionUncertain):
                await coordinator.get((1, 'bad'), failed)
        self.assertEqual(failed.await_count, 2)
        started = asyncio.Event()
        async def upload():
            started.set(); await asyncio.Event().wait()
        task = asyncio.create_task(coordinator.get((1, 'cancel'), upload))
        await started.wait(); task.cancel()
        with self.assertRaises(asyncio.CancelledError): await task
        self.assertEqual((coordinator.cache, coordinator.inflight, coordinator.waiters, coordinator.active), ({}, {}, {}, 0))

    async def test_account_and_global_budgets_are_shared_across_jobs(self):
        coordinator = ImageUploadCoordinator()
        release = asyncio.Event(); active = {}; peak = {}; total = []
        async def upload(account):
            active[account] = active.get(account, 0)+1
            peak[account] = max(peak.get(account, 0), active[account])
            total.append(sum(active.values()))
            await release.wait()
            active[account] -= 1
            return 'media'
        tasks = [asyncio.create_task(coordinator.get((a, i), lambda a=a: upload(a))) for a in (1, 2) for i in range(5)]
        for _ in range(100):
            if coordinator.active == 3: break
            await asyncio.sleep(0)
        self.assertEqual(coordinator.active, 3)
        release.set(); await asyncio.gather(*tasks)
        self.assertLessEqual(max(peak.values()), 2)
        self.assertLessEqual(max(total), 3)
        self.assertEqual(coordinator.active, 0)

    async def test_cache_ttl_zero_expiry_and_bound(self):
        coordinator = ImageUploadCoordinator(); coordinator.MAX_CACHE_ENTRIES = 2
        upload = AsyncMock(return_value='media')
        for i in range(3): await coordinator.get((1, i), upload)
        self.assertEqual(len(coordinator.cache), 2)
        coordinator.cache[(1, 2)] = (time.monotonic()-301, 'old')
        await coordinator.get((1, 2), upload)
        config.set_image_preparation('image_upload_cache_ttl_seconds', 0)
        await coordinator.get((1, 2), upload)
        await coordinator.get((1, 2), upload)
        self.assertEqual(upload.await_count, 6)
        self.assertEqual(coordinator.cache, {})

    async def test_real_client_scopes_reuse_to_account_project_revision_and_bytes(self):
        token = Token(id=1, st='flow:1', auth_mode='flow', email='test@example.com')
        client = FlowClient(None, SimpleNamespace(get_token=AsyncMock(return_value=token)))
        client._upload_flow_image = AsyncMock(return_value='media')
        for _ in range(2): await client.upload_image(None, b'content', token_id=1, project_id='one')
        client._upload_flow_image.assert_awaited_once()
        await client.upload_image(None, b'other', token_id=1, project_id='one')
        await client.upload_image(None, b'content', token_id=1, project_id='two')
        await client.upload_image(None, b'content', token_id=2, project_id='one')
        token.google_cookies = 'new-session'
        await client.upload_image(None, b'content', token_id=1, project_id='one')
        self.assertEqual(client._upload_flow_image.await_count, 5)


class PreparationConfigTests(PreparationSettings, unittest.IsolatedAsyncioTestCase):
    def test_management_page_load_save_and_bounds(self):
        import shutil
        import subprocess
        from pathlib import Path
        node = shutil.which('node')
        if not node:
            self.skipTest('Node is required for management UI checks')
        subprocess.run([node, '--test', str(Path(__file__).with_name('test_image_preparation_ui.cjs'))],
                       check=True, capture_output=True, text=True, encoding='utf-8', timeout=20)

    async def test_defaults_migration_partial_update_and_hot_reload(self):
        from src.api import admin
        with tempfile.TemporaryDirectory() as folder:
            db = Database(db_path=folder+'/test.sqlite')
            await db.init_db(); await db.init_config_from_toml({}, is_first_startup=True)
            current = await db.get_generation_config()
            self.assertEqual((current.image_download_concurrency, current.image_download_global_concurrency), (4,12))
            self.assertEqual((current.flow_project_cache_ttl_seconds, current.image_upload_concurrency,
                              current.image_upload_global_concurrency, current.image_upload_cache_ttl_seconds), (60,2,12,300))
            with patch.object(admin, 'db', db):
                await admin.update_generation_timeout(admin.GenerationConfigRequest(
                    image_download_concurrency=3, image_download_global_concurrency=10,
                    flow_project_cache_ttl_seconds=0, image_upload_concurrency=3,
                    image_upload_global_concurrency=16, image_upload_cache_ttl_seconds=0), 'test')
                await admin.update_generation_config(admin.GenerationConfigRequest(image_timeout=350), 'test')
                result = (await admin.get_generation_config('test'))['config']
            self.assertEqual(result['image_upload_concurrency'], 3)
            self.assertEqual((result['image_download_concurrency'], result['image_download_global_concurrency']), (3,10))
            self.assertEqual((config.image_download_concurrency, config.image_download_global_concurrency), (3,10))
            self.assertEqual(result['image_upload_global_concurrency'], 16)
            self.assertEqual(result['flow_project_cache_ttl_seconds'], 0)
            self.assertEqual(config.image_upload_concurrency, 3)
            self.assertEqual(config.image_timeout, 350)
            async with db._connect(write=True) as conn:
                for name in ('image_download_concurrency','image_download_global_concurrency','flow_project_cache_ttl_seconds','image_upload_concurrency',
                             'image_upload_global_concurrency','image_upload_cache_ttl_seconds'):
                    await conn.execute('ALTER TABLE generation_config DROP COLUMN '+name)
                await conn.commit()
            await db.check_and_migrate_db()
            result = await db.get_generation_config()
            self.assertEqual(result.image_timeout, 350)
            self.assertEqual(result.image_upload_concurrency, 2)
            self.assertEqual(result.image_download_concurrency, 4)

    def test_admin_rejects_unsafe_budgets(self):
        from pydantic import ValidationError
        from src.api.admin import GenerationConfigRequest
        for value in ({'image_upload_concurrency':0}, {'image_upload_concurrency':9},
                      {'image_download_concurrency':0}, {'image_download_global_concurrency':65},
                      {'image_upload_global_concurrency':65}, {'flow_project_cache_ttl_seconds':61},
                      {'image_upload_cache_ttl_seconds':-1}):
            with self.assertRaises(ValidationError): GenerationConfigRequest(**value)
