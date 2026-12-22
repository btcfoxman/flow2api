import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.services import watermark_processor as module
from src.services.s3_center import ResultStorageError


SKIP = b'[SKIP] video.mp4: no Gemini 3.5 diamond detected at 720x1280 (auto mode)\nFor pre-Gemini-3.5 "Veo" text watermarks, try --legacy.\n'


@pytest.mark.asyncio
async def test_no_mark_preserves_original_bytes_and_uploads_without_legacy_retry(tmp_path, monkeypatch):
    source = tmp_path / 'video.mp4'
    source.write_bytes(b'original')
    storage = SimpleNamespace(upload_file=AsyncMock(return_value='https://result.example/video.mp4'))
    processor = module.WatermarkProcessor(storage)
    calls = []
    async def execute(args):
        calls.append(args)
        destination = Path(args[args.index('-o') + 1])
        assert destination != source and destination.name.endswith('.partial.mp4')
        assert '--legacy' not in args and '--force' not in args
        assert '--cpu' in args and args[args.index('--mark')+1] == 'auto'
        destination.write_bytes(b'partial header')
        return 1, SKIP, b''
    processor._execute_gwt = execute
    validate = AsyncMock()
    monkeypatch.setattr(module, 'validate_video_file', validate)
    url = await processor._process_local_video(source)
    assert url == 'https://result.example/video.mp4'
    assert len(calls) == 1
    validate.assert_awaited_once()
    assert storage.upload_file.await_args.args[0].read_bytes() == b'original'
    assert source.read_bytes() == b'original'
    assert not list(tmp_path.glob('*.partial.mp4'))


@pytest.mark.asyncio
@pytest.mark.parametrize('code,message', [
    (1, b'[ERROR] failed to decode input'),
    (1, SKIP + b'\n[ERROR] encoder failed'),
    (1, b'no Gemini 3.5 diamond detected'),
    (2, SKIP),
    (-9, b'killed'),
])
async def test_real_processing_errors_do_not_trigger_profile_fallback(tmp_path, monkeypatch, code, message):
    processor = module.WatermarkProcessor()
    processor._execute_gwt = AsyncMock(return_value=(code, message, b''))
    validate = AsyncMock()
    monkeypatch.setattr(module, 'validate_video_file', validate)
    with pytest.raises(ResultStorageError) as caught:
        await processor._run_gwt_video(input_path=tmp_path/'source.mp4', output_path=tmp_path/'final.mp4')
    assert caught.value.reason == 'video_processing_failed'
    processor._execute_gwt.assert_awaited_once()
    validate.assert_not_awaited()
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_malformed_skip_cannot_publish_partial_output(tmp_path, monkeypatch):
    processor = module.WatermarkProcessor()
    attempts = 0
    async def execute(args):
        nonlocal attempts
        attempts += 1
        Path(args[args.index('-o')+1]).write_bytes(b'partial')
        return (1, SKIP + b'\n[FAIL] decode failed', b'')
    processor._execute_gwt = execute
    with pytest.raises(ResultStorageError):
        await processor._run_gwt_video(input_path=tmp_path/'source.mp4', output_path=tmp_path/'final.mp4')
    assert attempts == 1 and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_success_exit_requires_video_validation_before_publish(tmp_path, monkeypatch):
    processor = module.WatermarkProcessor()
    async def execute(args):
        Path(args[args.index('-o')+1]).write_bytes(b'broken MP4')
        return 0, b'', b''
    processor._execute_gwt = execute
    monkeypatch.setattr(module, 'validate_video_file', AsyncMock(side_effect=ValueError('invalid video')))
    with pytest.raises(ResultStorageError) as caught:
        await processor._run_gwt_video(input_path=tmp_path/'source.mp4', output_path=tmp_path/'final.mp4')
    assert caught.value.reason == 'video_processing_output_invalid'
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_invalid_cached_output_is_reprocessed_before_upload(tmp_path, monkeypatch):
    source, final = tmp_path/'source.mp4', tmp_path/'source.gwt-auto-v2.mp4'
    source.write_bytes(b'original'); final.write_bytes(b'header only')
    processor = module.WatermarkProcessor(SimpleNamespace(upload_file=AsyncMock(return_value='https://result.example/video.mp4')))
    monkeypatch.setattr(module, 'validate_video_file', AsyncMock(side_effect=ValueError('incomplete')))
    async def run(**kwargs):
        assert not kwargs['output_path'].exists()
        kwargs['output_path'].write_bytes(b'new validated result')
    processor._run_gwt_video = AsyncMock(side_effect=run)
    await processor._process_local_video(source)
    processor._run_gwt_video.assert_awaited_once()
    assert final.read_bytes() == b'new validated result'


@pytest.mark.asyncio
async def test_old_forced_cache_is_not_reused(tmp_path, monkeypatch):
    source = tmp_path / 'source.mp4'
    source.write_bytes(b'original')
    old = tmp_path / 'source.gwt.mp4'
    old.write_bytes(b'old output with negative Veo imprint')
    storage = SimpleNamespace(upload_file=AsyncMock(return_value='https://result.example/video.mp4'))
    processor = module.WatermarkProcessor(storage)
    processor._execute_gwt = AsyncMock(return_value=(1, SKIP, b''))
    monkeypatch.setattr(module, 'validate_video_file', AsyncMock())
    await processor._process_local_video(source)
    processor._execute_gwt.assert_awaited_once()
    assert storage.upload_file.await_args.args[0].read_bytes() == b'original'
    assert old.read_bytes() == b'old output with negative Veo imprint'


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_timeout_or_cancellation_reaps_processing_subprocess(monkeypatch, cancel):
    process = SimpleNamespace(returncode=None, pid=87654)
    async def communicate():
        if process.returncode is None:
            raise asyncio.CancelledError() if cancel else asyncio.TimeoutError()
        return b'', b''
    process.communicate = AsyncMock(side_effect=communicate)
    def kill(*args):
        process.returncode = -9
    process.kill = kill
    monkeypatch.setattr(module.asyncio, 'create_subprocess_exec', AsyncMock(return_value=process))
    if module.os.name != 'nt':
        monkeypatch.setattr(module.os, 'killpg', kill)
    expected = asyncio.CancelledError if cancel else ResultStorageError
    with pytest.raises(expected) as caught:
        await module.WatermarkProcessor()._execute_gwt(['gwt-video'])
    if not cancel:
        assert caught.value.reason == 'video_processing_timeout'
    assert process.returncode == -9 and process.communicate.await_count == 2
