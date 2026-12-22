import asyncio
import json
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.core.config import config
from src.core.database import Database
from src.core.result_urls import normalize_rewrite_map, rewrite_result_url
from src.services import s3_center, result_storage
from src.services.s3_center import ResultStorageError, S3CenterClient
from src.services.result_storage import ResultStorage
from src.services.watermark_processor import WatermarkProcessor


def future():
    return datetime.fromtimestamp(time.time() + 600, timezone.utc).isoformat()


class Center:
    def __init__(self):
        self.calls, self.puts, self.keys = [], [], []
        self.size, self.bucket, self.key = None, None, None
        self.presigns, self.abort = 0, 0
        self.fail_presign = False
        self.fail_complete = False
        self.fail_put = False
        self.fail_create_once = False
        self.put_failed_once = False
        self.committed = False
        self.signed_get_headers = {}
        self.complete_parts = None

    async def handle(self, request):
        body = await request.aread()
        self.calls.append((request.method, request.url.host, request.url.path))
        if request.url.host == 'objects.example':
            assert 'authorization' not in request.headers
            assert request.headers['x-amz-meta-check'] == 'first, second'
            assert int(request.headers['content-length']) == len(body)
            if self.fail_put:
                return httpx.Response(403, text='private signed URL and credential details')
            if not self.put_failed_once:
                self.put_failed_once = True
                raise httpx.ReadTimeout('signed URL must never leak')
            self.puts.append(body)
            return httpx.Response(200, headers={'ETag': '"part-exact-etag"'})
        assert request.headers['authorization'] == 'Bearer test-token'
        value = json.loads(body) if body else {}
        path = request.url.path
        if request.method == 'DELETE':
            self.abort += 1
            return httpx.Response(204)
        if path in {'/v1/uploads', '/v1/multipart'}:
            self.keys.append(request.headers['idempotency-key'])
            if self.fail_create_once:
                self.fail_create_once = False
                raise httpx.ReadTimeout('control token must never leak')
            self.size, self.bucket, self.key = value['size'], value['bucket'], value['key']
            return httpx.Response(201, json={'id': 'session', 'status': 'url_issued',
                'declared_bytes': self.size, 'logical_key': f'{self.bucket}/{self.key}', 'expires_at': future(),
                'upload': self.signed('PUT')})
        if path.endswith('/parts/presign'):
            return httpx.Response(200, json={'request': self.signed('PUT')})
        if path.endswith('/complete'):
            self.committed = True
            self.complete_parts = value.get('parts')
            if self.fail_complete:
                raise httpx.ReadTimeout('complete lost response')
            return httpx.Response(200, json=self.commit())
        if path.endswith('/session') and request.method == 'GET':
            return httpx.Response(200, json=self.commit())
        if path == '/v1/objects/presign':
            self.presigns += 1
            if self.fail_presign:
                return httpx.Response(403, text='private details')
            signed = self.signed('GET')
            signed['headers'] = self.signed_get_headers
            signed['url'] += f'&version={self.presigns}'
            return httpx.Response(200, json={'bucket': self.bucket, 'key': self.key,
                'size_bytes': self.size, 'request': signed})
        raise AssertionError(path)

    def signed(self, method):
        return {'method': method, 'url': 'https://objects.example/result?signature=private',
                'headers': {'x-amz-meta-check': ['first', 'second']} if method == 'PUT' else {}, 'expires_at': future()}

    def commit(self):
        return {'id': 'session', 'status': 'committed', 'logical_key': f'{self.bucket}/{self.key}',
                'declared_bytes': self.size, 'expires_at': future()}


@pytest.fixture
def setup_storage(tmp_path, monkeypatch):
    center = Center()
    monkeypatch.setitem(config._config, 'watermark', {
        'result_transfer_enabled': True, 's3_backend': 's3_center', 's3_center_api_base': 'https://control.example',
        's3_center_token': 'test-token', 's3_center_bucket': 'assets', 's3_center_prefix': 'flow/results/'})
    monkeypatch.setattr(s3_center.asyncio, 'sleep', AsyncMock())
    original = S3CenterClient
    monkeypatch.setattr(result_storage, 'S3CenterClient',
        lambda base, token: original(base, token, transport=httpx.MockTransport(center.handle)))
    cache = SimpleNamespace(cache_dir=tmp_path, download_and_cache=AsyncMock())
    storage = ResultStorage(Database(str(tmp_path / 'test.db')), cache)
    return storage, center, tmp_path


@pytest.mark.asyncio
async def test_single_upload_retry_and_expired_url_survive_restart(setup_storage):
    storage, center, directory = setup_storage
    center.fail_create_once = True
    path = directory / 'result.png'
    path.write_bytes(b'image bytes')
    url = await storage.upload_file(path)
    assert len(set(center.keys)) == 1 and len(center.keys) == 2
    assert center.puts == [b'image bytes']
    assert center.abort == 0
    identity = await storage._lookup_url(url)
    record = await storage._record(identity)
    assert record['status'] == 'committed' and record['bucket'] == 'assets'
    assert 'test-token' not in json.dumps(record)
    record['expires_at'] = 0
    await storage._save(record)
    # Original URL retained in a task row is enough after process restart.
    reloaded = ResultStorage(storage.db, storage.file_cache)
    refreshed = await asyncio.gather(*[reloaded.refresh_url(url) for _ in range(10)])
    assert len(set(refreshed)) == 1 and refreshed[0] != url
    assert center.presigns == 2 and len(center.puts) == 1
    config._config['watermark']['s3_backend'] = 's3'
    config._config['watermark']['result_transfer_enabled'] = False
    assert await reloaded.refresh_url(url) == refreshed[0]


@pytest.mark.asyncio
async def test_multipart_parts_and_etags_are_ordered(setup_storage, monkeypatch):
    storage, center, directory = setup_storage
    monkeypatch.setattr(s3_center, 'SINGLE_LIMIT', 8)
    monkeypatch.setattr(s3_center, 'PART_SIZE', 5)
    path = directory / 'video.mp4'
    path.write_bytes(b'abcdefghijkl')
    await storage.upload_file(path)
    assert center.puts == [b'abcde', b'fghij', b'kl']
    assert center.complete_parts == [{'part_number': n, 'etag': '"part-exact-etag"'} for n in (1, 2, 3)]


@pytest.mark.asyncio
async def test_presign_failure_does_not_abort_or_reupload_committed_object(setup_storage):
    storage, center, directory = setup_storage
    path = directory / 'video.mp4'
    path.write_bytes(b'processed video')
    center.fail_presign = True
    with pytest.raises(ResultStorageError) as error:
        await storage.upload_file(path)
    assert 'private' not in str(error.value)
    assert center.abort == 0 and center.committed
    center.fail_presign = False
    await storage.upload_file(path)
    assert len(center.puts) == 1 and len(center.keys) == 1


@pytest.mark.asyncio
async def test_complete_timeout_recovers_commit_without_abort(setup_storage):
    storage, center, directory = setup_storage
    path = directory / 'result.mp4'
    path.write_bytes(b'video')
    center.fail_complete = True
    with pytest.raises(ResultStorageError):
        await storage.upload_file(path)
    assert center.abort == 0
    await storage.upload_file(path)
    assert len(center.puts) == 1 and len(center.keys) == 1


@pytest.mark.asyncio
async def test_failed_put_aborts_and_does_not_return_origin(setup_storage):
    storage, center, directory = setup_storage
    center.fail_put = True
    (directory / 'result.png').write_bytes(b'image')
    with pytest.raises(ResultStorageError):
        await storage.deliver('https://api.example/tmp/result.png', 'image', 'https://api.example')
    assert center.abort == 1 and center.presigns == 0


@pytest.mark.asyncio
async def test_signed_get_with_headers_not_exposed_as_bare_link(setup_storage):
    storage, center, directory = setup_storage
    (directory / 'result.png').write_bytes(b'image')
    center.signed_get_headers = {'Authorization': ['private']}
    with pytest.raises(ResultStorageError):
        await storage.upload_file(directory / 'result.png')
    assert center.abort == 0


@pytest.mark.asyncio
async def test_result_mapping_no_download_and_stored_links_untouched(setup_storage):
    storage, center, directory = setup_storage
    path = directory / 'result.mp4'
    path.write_bytes(b'processed')
    stored = await storage.upload_file(path)
    config._config['watermark'].update(result_transfer_enabled=False, result_url_rewrite_map=json.dumps({
        'https://origin.example': 'https://proxy.example/p', 'https://objects.example': 'https://wrong.example'}))
    assert await storage.deliver('https://origin.example/a.png?sig=1', 'image', 'https://api.example') == 'https://proxy.example/p/a.png?sig=1'
    assert await storage.deliver(stored, 'video', 'https://api.example') == stored
    storage.file_cache.download_and_cache.assert_not_called()


def test_mapping_matches_origins_and_longest_path_preserves_signature():
    mapping = {'https://SOURCE.example:443': 'https://proxy.example',
               'https://source.example/video': 'https://special.example/media'}
    assert rewrite_result_url('https://source.example/video/a?X=signature%2F1#fragment', mapping) == 'https://special.example/media/a?X=signature%2F1#fragment'
    assert rewrite_result_url('https://source.example/videos/a', mapping) == 'https://proxy.example/videos/a'
    evil = 'https://source.example.evil/video/a'
    assert rewrite_result_url(evil, mapping) == evil
    assert rewrite_result_url('https://unrelated.example/a?next=https://source.example', mapping).startswith('https://unrelated.example')
    with pytest.raises(ValueError):
        normalize_rewrite_map({'https://user:secret@origin.example': 'https://proxy.example'})
    with pytest.raises(ValueError):
        normalize_rewrite_map({'https://origin.example': 'https://proxy.example?secret=1'})


@pytest.mark.asyncio
async def test_watermark_output_forced_upload_with_global_transfer_off(setup_storage):
    storage, center, directory = setup_storage
    config._config['watermark']['result_transfer_enabled'] = False
    source = directory / 'video.mp4'
    source.write_bytes(b'original')
    storage.file_cache.download_and_cache.return_value = source.name
    processor = WatermarkProcessor(storage)
    async def process(**kw):
        kw['output_path'].write_bytes(b'processed')
    processor._run_gwt_video = AsyncMock(side_effect=process)
    url = await processor.apply_policy(url='https://flow-content.google/video', watermark=False,
        file_cache=storage.file_cache, public_base_url='https://api.example')
    assert url.startswith('https://objects.example/')
    assert center.puts == [b'processed']
    processor._run_gwt_video.assert_awaited_once()


@pytest.mark.asyncio
async def test_processed_video_upload_failure_cannot_fallback_with_transfer_off(setup_storage, monkeypatch):
    monkeypatch.setattr('src.services.watermark_processor.validate_video_file', AsyncMock())
    storage, center, directory = setup_storage
    config._config['watermark']['result_transfer_enabled'] = False
    center.fail_put = True
    (directory / 'video.mp4').write_bytes(b'original')
    (directory / 'video.gwt-auto-v2.mp4').write_bytes(b'processed')
    storage.file_cache.download_and_cache.return_value = 'video.mp4'
    processor = WatermarkProcessor(storage)
    with pytest.raises(ResultStorageError):
        await processor.apply_policy(url='https://flow-content.google/video', watermark=False,
            file_cache=storage.file_cache, public_base_url='https://api.example')
    assert center.abort == 1


@pytest.mark.asyncio
async def test_classic_backend_keeps_existing_s3_configuration(setup_storage, monkeypatch):
    storage, center, directory = setup_storage
    config._config['watermark'].update(s3_backend='s3', s3_enabled=True, s3_endpoint='https://s3.example',
        s3_bucket='legacy', s3_access_key='access', s3_secret_key='secret')
    upload = AsyncMock(return_value='https://cdn.example/result.png')
    monkeypatch.setattr(result_storage.S3Uploader, 'upload_file', upload)
    path = directory / 'result.png'
    path.write_bytes(b'image')
    assert await storage.upload_file(path) == 'https://cdn.example/result.png'
    assert await storage.upload_file(path) == 'https://cdn.example/result.png'
    upload.assert_awaited_once()
    assert center.calls == []


@pytest.mark.asyncio
async def test_historical_unstored_task_results_transfer_once_on_concurrent_poll(setup_storage):
    storage, center, directory = setup_storage
    (directory / 'old.mp4').write_bytes(b'historical video')
    storage.file_cache.download_and_cache.return_value = 'old.mp4'
    original = {'id': 'old-task', 'status': 'completed', 'video_url': 'https://origin.example/old.mp4'}
    results = await asyncio.gather(*[storage.refresh_payload(original, 'video', 'https://api.example') for _ in range(10)])
    assert all(result['video_url'].startswith('https://objects.example/') for result in results)
    assert original['video_url'] == 'https://origin.example/old.mp4'
    storage.file_cache.download_and_cache.assert_awaited_once_with(original['video_url'], 'video')
    assert len(center.puts) == 1


@pytest.mark.asyncio
async def test_local_path_traversal_rejected(setup_storage):
    storage, _, _ = setup_storage
    with pytest.raises(ResultStorageError):
        await storage.deliver('https://api.example/tmp/%2e%2e%2fsecrets', 'image', 'https://api.example')


@pytest.mark.asyncio
async def test_gemini_enabled_returns_stored_url_without_base64(setup_storage, monkeypatch):
    from src.api import routes
    fetch = AsyncMock()
    monkeypatch.setattr(routes, 'retrieve_image_data', fetch)
    parts = await routes._build_image_parts_from_uri('https://objects.example/result.png?signature=private')
    assert parts == [{'fileData': {'mimeType': 'image/png', 'fileUri': 'https://objects.example/result.png?signature=private'}}]
    fetch.assert_not_called()


@pytest.mark.asyncio
async def test_config_migration_and_masked_partial_admin_update(tmp_path, monkeypatch):
    from src.api import admin
    db = Database(str(tmp_path / 'config.db'))
    await db.init_db()
    await db.init_config_from_toml({}, is_first_startup=True)
    # Simulate the previous release schema; migration must preserve classic credentials.
    new_fields = ('result_transfer_enabled', 'result_url_rewrite_map', 's3_backend', 's3_center_api_base',
                  's3_center_token', 's3_center_bucket', 's3_center_prefix',
                  'gwt_image_enabled', 'gwt_image_command', 'gwt_image_concurrency')
    await db.update_watermark_config(s3_access_key='old-access', s3_secret_key='old-secret', s3_bucket='legacy')
    async with db._connect(write=True) as connection:
        for name in new_fields:
            await connection.execute(f'ALTER TABLE watermark_config DROP COLUMN {name}')
        await connection.commit()
    await db.check_and_migrate_db({})
    current = await db.get_watermark_config()
    assert current.s3_secret_key == 'old-secret' and not current.result_transfer_enabled
    assert not current.gwt_image_enabled and current.gwt_image_concurrency == 2
    monkeypatch.setattr(admin, 'db', db)
    monkeypatch.setattr(db, 'reload_config_to_memory', AsyncMock())
    monkeypatch.setattr(admin, '_sync_runtime_watermark_config', lambda: None)
    await admin.update_watermark_config(admin.WatermarkConfigRequest(
        result_transfer_enabled=True, s3_backend='s3_center', s3_center_api_base='https://control.example',
        s3_center_token='new-secret', s3_center_bucket='assets', s3_center_prefix='flow/results/'), token='admin')
    view = await admin.get_watermark_config(token='admin')
    assert 'new-secret' not in json.dumps(view)
    assert view['config']['s3_center_token_configured']
    await admin.update_watermark_config(admin.WatermarkConfigRequest(s3_center_token='', result_transfer_enabled=False), token='admin')
    current = await db.get_watermark_config()
    assert current.s3_secret_key == 'old-secret' and current.s3_center_token == 'new-secret'
    assert current.s3_backend == 's3_center'
    await admin.update_watermark_config(admin.WatermarkConfigRequest(
        gwt_image_enabled=True, gwt_image_concurrency=3), token='admin')
    current = await db.get_watermark_config()
    assert current.gwt_image_enabled and current.gwt_image_concurrency == 3
    assert current.s3_center_token == 'new-secret' and current.s3_secret_key == 'old-secret'


@pytest.mark.asyncio
async def test_poll_image_and_both_video_apis_refresh_without_generation(setup_storage, monkeypatch):
    from fastapi import FastAPI
    from src.api import routes
    from src.core.auth import verify_api_key_flexible
    storage, center, directory = setup_storage
    (directory / 'result.mp4').write_bytes(b'video')
    old_url = await storage.upload_file(directory / 'result.mp4')
    record = await storage._record(await storage._lookup_url(old_url))
    record['expires_at'] = 0
    await storage._save(record)
    handler = SimpleNamespace(result_storage=storage, get_video_task_payload=AsyncMock(return_value={
        'id': 'video-1', 'status': 'completed', 'video_url': old_url}), db=SimpleNamespace(
            get_image_response_task=AsyncMock(return_value={'id': 'resp_1', 'created_at': 1,
                'request_payload': '{}', 'model': 'nano-banana-3', 'status': 'completed', 'result_url': old_url})))
    monkeypatch.setattr(routes, 'generation_handler', handler)
    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[verify_api_key_flexible] = lambda: 'test-key'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example') as client:
        for route in ('/v1/responses/resp_1', '/v1/videos/video-1', '/api/v3/contents/generations/tasks/video-1'):
            response = await client.get(route)
            assert response.status_code == 200
            assert 'version=2' in response.text and 'version=1' not in response.text
    assert len(center.puts) == 1 and center.presigns == 2


@pytest.mark.asyncio
async def test_tmp_file_download_redirects_and_profile_paths_stay_hidden(setup_storage):
    from fastapi import FastAPI
    from src.core.media_static import MediaStaticFiles
    storage, center, directory = setup_storage
    (directory / 'result.png').write_bytes(b'image')
    app = FastAPI()
    app.mount('/tmp', MediaStaticFiles(directory=str(directory), result_storage=storage))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://api.example') as client:
        response = await client.get('/tmp/result.png')
        assert response.status_code == 307 and response.headers['location'].startswith('https://objects.example/')
        assert (await client.get('/tmp/result.png', headers={'Range': 'bytes=0-2'})).status_code == 307
        assert (await client.head('/tmp/result.png')).status_code == 200
        assert (await client.get('/tmp/profile/Cookies')).status_code == 404
        assert (await client.get('/tmp/test.db')).status_code == 404
    assert len(center.puts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('fail', [False, True])
async def test_video_delivery_completes_only_after_storage_and_never_regenerates(setup_storage, fail):
    from src.services.generation_handler import GenerationHandler
    storage, center, directory = setup_storage
    center.fail_put = fail
    (directory / 'result.mp4').write_bytes(b'video')
    storage.file_cache.download_and_cache.return_value = 'result.mp4'
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.result_storage, handler.file_cache = storage, storage.file_cache
    handler.db = SimpleNamespace(get_token=AsyncMock(return_value=None))
    handler.flow_client = SimpleNamespace(check_video_status=AsyncMock(return_value={'operations': [{
        'operation': {'name': 'task-original', 'metadata': {'video': {'fifeUrl': 'https://origin.example/result.mp4'}}},
        'status': 'MEDIA_GENERATION_STATUS_SUCCESSFUL'}]}))
    handler.watermark_processor = SimpleNamespace(apply_policy=AsyncMock(return_value='https://origin.example/result.mp4'))
    handler._get_base_url = lambda *args: 'https://api.example'
    handler._update_request_log_progress = AsyncMock()
    handler._finalize_async_video_result_log = AsyncMock()
    handler._complete_video_task, handler._fail_video_task = AsyncMock(), AsyncMock()
    state = {}
    chunks = [chunk async for chunk in handler._poll_video_result(SimpleNamespace(id=1, at='test'), 'project',
        [{'operation': {'name': 'task-original'}}], False, generation_result=state)]
    handler.flow_client.check_video_status.assert_awaited_once()
    if fail:
        assert state['account_error_exempt'] and not state['success']
        assert json.loads(chunks[-1])['error']['code'] == 'result_transfer_failed'
        assert not handler._should_record_token_error(state['error_message'], 502)
        handler._complete_video_task.assert_not_called()
    else:
        assert state['success']
        assert handler._complete_video_task.await_args.kwargs['result_urls'][0].startswith('https://objects.example/')


@pytest.mark.asyncio
async def test_image_generator_sync_and_stream_deliver_before_success(setup_storage):
    from src.services.generation_handler import GenerationHandler, MODEL_CONFIG
    storage, center, directory = setup_storage
    (directory / 'image.png').write_bytes(b'image')
    storage.file_cache.download_and_cache.return_value = 'image.png'
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.result_storage = storage
    handler.file_cache = storage.file_cache
    handler.flow_client = SimpleNamespace(generate_image=AsyncMock(return_value=({'media': [{'name': 'media',
        'image': {'generatedImage': {'fifeUrl': 'https://origin.example/image.png'}}}]}, 'session', {})))
    handler._update_request_log_progress = AsyncMock()
    handler._get_base_url = lambda *args: 'https://api.example'
    for stream in (False, True):
        state, result = {}, {}
        chunks = [chunk async for chunk in handler._handle_image_generation(
            SimpleNamespace(id=1, at='test', user_paygate_tier='PAYGATE_TIER_ONE', image_concurrency=1),
            'project', MODEL_CONFIG['nano-banana-3-square'], 'test', [], stream,
            generation_result=result, response_state=state)]
        assert state['url'].startswith('https://objects.example/')
        assert 'https://objects.example/' in ''.join(chunks)
        assert 'https://origin.example/' not in ''.join(chunks)
    assert len(center.puts) == 1
