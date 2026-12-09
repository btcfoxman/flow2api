import asyncio
import json
import tempfile
import unittest
import threading
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
import httpx
from src.api import admin
from src.core.database import Database
from src.services.maintenance import MaintenanceGate, MaintenanceMiddleware, cleanup, preview


class MaintenanceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.cache = self.root / 'tmp'
        self.cache.mkdir()
        self.db = Database(str(self.root / 'flow.db'))
        await self.db.init_db()
        await self.db.init_config_from_toml({})
        self.gate = MaintenanceGate()
        async with self.db._connect(write=True) as connection:
            await connection.execute("INSERT INTO tokens (id,st,email) VALUES (1,'fixture','fixture@example.test')")
            await connection.execute("INSERT INTO tasks (task_id,token_id,model,prompt,status) VALUES ('done',1,'model','test','completed')")
            await connection.execute("INSERT INTO request_logs (id,operation,status_code,duration) VALUES (1,'generate_image',200,1)")
            await connection.execute("INSERT INTO generation_outcomes (request_log_id,generation_type,outcome,completed_at) VALUES (1,'image','success',1)")
            await connection.commit()
        self.media = self.cache / ('a' * 32 + '.jpg')
        self.media.write_bytes(b'image')
        self.profile = self.cache / 'native_cdp_profiles'
        self.profile.mkdir()
        (self.profile / 'Cookies').write_bytes(b'session fixture')
        (self.cache / 'settings.json').write_text('{}')

    async def test_clear_all_preserves_configuration_sessions_and_stats(self):
        result = await cleanup(self.db, self.cache, 'all', gate=self.gate)
        self.assertEqual(result['deleted']['tasks'], 1)
        self.assertEqual(result['deleted']['request_logs'], 1)
        self.assertEqual(result['cache']['files'], 1)
        self.assertFalse(self.media.exists())
        self.assertEqual((self.profile / 'Cookies').read_bytes(), b'session fixture')
        self.assertTrue((self.cache / 'settings.json').exists())
        async with self.db._connect() as connection:
            self.assertEqual((await (await connection.execute('SELECT COUNT(*) FROM generation_outcomes')).fetchone())[0], 1)
            self.assertGreater((await (await connection.execute('SELECT COUNT(*) FROM admin_config')).fetchone())[0], 0)
            self.assertEqual((await (await connection.execute('SELECT st FROM tokens WHERE id=1')).fetchone())[0], 'fixture')
        self.assertFalse(self.gate.cleaning)

    async def test_history_only_keeps_result_files(self):
        result = await cleanup(self.db, self.cache, 'tasks', gate=self.gate)
        self.assertEqual(result['cache']['files'], 0)
        self.assertTrue(self.media.exists())
        self.assertEqual((await preview(self.db, self.cache))['records']['tasks'], 0)

    async def test_http_cleanup_requires_admin_and_confirmation(self):
        app = FastAPI()
        app.include_router(admin.router)
        handler = SimpleNamespace(file_cache=SimpleNamespace(cache_dir=self.cache))
        with patch.object(admin, 'db', self.db), patch('src.api.routes._ensure_generation_handler', return_value=handler):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                denied = await client.post('/api/admin/maintenance/clear', json={'scope': 'all', 'confirm': True})
                self.assertEqual(denied.status_code, 401)
                app.dependency_overrides[admin.verify_admin_token] = lambda: 'fixture-admin'
                missing = await client.post('/api/admin/maintenance/clear', json={'scope': 'tasks'})
                self.assertEqual(missing.status_code, 400)
                self.assertEqual((await preview(self.db, self.cache))['records']['tasks'], 1)
                success = await client.post('/api/admin/maintenance/clear', json={'scope': 'tasks', 'confirm': True})
                self.assertEqual(success.status_code, 200)
                self.assertTrue(self.media.exists())

    async def test_queue_or_active_generation_blocks_without_partial_deletion(self):
        await self.db.enqueue_image_response_task(response_id='queued', model='image',
            request_payload=json.dumps({'prompt': 'test'}), capacity=100)
        with self.assertRaises(HTTPException) as context:
            await cleanup(self.db, self.cache, 'all', gate=self.gate)
        self.assertEqual(context.exception.status_code, 409)
        self.assertTrue(self.media.exists())
        state = await preview(self.db, self.cache)
        self.assertEqual(state['records']['tasks'], 1)
        self.assertEqual(state['active_tasks'], 1)
        self.assertFalse(self.gate.cleaning)

    async def test_cleanup_never_follows_media_symlink(self):
        target = self.root / 'keep.jpg'
        target.write_bytes(b'keep')
        link = self.cache / ('b' * 32 + '.jpg')
        try:
            link.symlink_to(target)
        except OSError:
            self.skipTest('symlink privilege required')
        await cleanup(self.db, self.cache, 'cache', gate=self.gate)
        self.assertEqual(target.read_bytes(), b'keep')
        self.assertTrue(link.is_symlink())

    async def test_entire_stream_blocks_cleanup_and_new_requests_are_rejected_during_cleanup(self):
        started, release = asyncio.Event(), asyncio.Event()
        async def app(scope, receive, send):
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            started.set()
            await release.wait()
            await send({'type': 'http.response.body', 'body': b'ok'})
        middleware = MaintenanceMiddleware(app, self.gate)
        sent = []
        async def send(message): sent.append(message)
        async def receive(): return {'type': 'http.request', 'body': b''}
        request = asyncio.create_task(middleware({'type':'http','path':'/v1/responses'},receive,send))
        await started.wait()
        try:
            with self.assertRaises(HTTPException):
                await cleanup(self.db, self.cache, 'all', gate=self.gate)
            self.assertTrue(self.media.exists())
        finally:
            release.set()
            await request
        self.assertEqual(self.gate.active_requests,0)
        async with self.gate.exclusive():
            sent.clear()
            await middleware({'type':'http','path':'/api/v3/contents/generations/tasks'},receive,send)
            self.assertEqual(sent[0]['status'],503)

    async def test_cancelled_caller_keeps_gate_until_cache_cleanup_finishes(self):
        started, release = threading.Event(), threading.Event()
        def blocked_clear(_):
            started.set()
            release.wait(5)
            return {'files':0,'bytes':0,'failed_files':0}
        with patch('src.services.maintenance.clear_cache',side_effect=blocked_clear):
            task=asyncio.create_task(cleanup(self.db,self.cache,'cache',gate=self.gate))
            try:
                self.assertTrue(await asyncio.to_thread(started.wait,3))
                task.cancel()
                await asyncio.sleep(0.02)
                self.assertTrue(self.gate.cleaning)
                with self.assertRaises(HTTPException):
                    async with self.gate.exclusive():
                        pass
            finally:
                release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertFalse(self.gate.cleaning)

