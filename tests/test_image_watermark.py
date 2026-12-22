import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from src.services import image_watermark_processor as module
from src.services.generation_handler import GenerationHandler
from src.services.s3_center import ResultStorageError


@pytest.fixture
def processor(tmp_path, monkeypatch):
    monkeypatch.setattr(module.config, '_config', {'watermark': {
        'gwt_image_enabled': True, 'gwt_image_concurrency': 2,
    }})
    cache = SimpleNamespace(cache_dir=tmp_path, download_and_cache=AsyncMock())
    processor = module.ImageWatermarkProcessor(cache)
    processor.ensure_available = AsyncMock(return_value=('gwt', True))
    Image.new('RGB', (1344, 756), 'gray').save(tmp_path / 'source.png')
    return processor


def good_output(args):
    assert '--force' not in args and '--veo' not in args
    assert '--fallback-region' in args and '--snap' in args and '--cpu' in args
    with Image.open(args[args.index('-i') + 1]) as image:
        image.putpixel((1200, 620), (128, 127, 128))
        image.save(args[args.index('-o') + 1], format='PNG')


@pytest.mark.asyncio
async def test_marked_image_is_processed_before_storage_and_original_is_retained(processor):
    source = processor.file_cache.cache_dir / 'source.png'
    original = source.read_bytes()
    async def execute(args):
        good_output(args)
        return 0, '[OK] 78%'
    processor._execute = AsyncMock(side_effect=execute)
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.image_watermark_processor = processor
    handler.result_storage = SimpleNamespace(deliver=AsyncMock(return_value='https://stored.example/clean.png'))
    module.config._config['watermark']['result_transfer_enabled'] = True
    state = {'base_url': 'https://api.example/flow'}
    result = await handler._deliver_result('https://api.example/flow/tmp/source.png', 'image', state)
    local = handler.result_storage.deliver.await_args.args[0]
    assert result == 'https://stored.example/clean.png' and local.endswith('.gwt.png')
    assert state['image_watermark']['status'] == 'removed'
    assert source.read_bytes() == original
    assert not list(source.parent.glob('*.partial.png'))


@pytest.mark.asyncio
async def test_no_mark_preserves_exact_jpeg_and_url(processor):
    source = processor.file_cache.cache_dir / 'unmarked.jpg'
    Image.new('RGB', (1000, 1000), 'blue').save(source, quality=91)
    before = source.read_bytes()
    processor._execute = AsyncMock(return_value=(1, '[SKIP] Snap confidence too low (50% < 65%)'))
    state = {}
    url = 'https://api.example/tmp/unmarked.jpg'
    assert await processor.prepare(url, 'https://api.example', state) == url
    assert state['status'] == 'skipped' and source.read_bytes() == before
    assert not list(source.parent.glob('*.gwt.png'))


@pytest.mark.asyncio
@pytest.mark.parametrize('safe', [True, False])
async def test_edge_fallback_only_repairs_verified_region_and_checks_inverse_marks(processor, monkeypatch, safe):
    from src.services import image_watermark_detector as detector
    region = (1190, 600, 50, 50)
    monkeypatch.setattr(detector, 'detect_corner_mark', lambda *a: {'region': region, 'support': .91})
    monkeypatch.setattr(detector, 'restored_edges_are_safe', lambda *a: safe)
    calls = []
    async def execute(args):
        calls.append(args)
        if len(calls) == 1:
            assert '--force' not in args
            return 1, '[SKIP] Snap confidence too low'
        assert '--force' in args and '--snap' not in args
        assert args[args.index('--region')+1] == ','.join(map(str, region))
        assert '--no-legacy' in args and '--legacy' not in args
        with Image.open(args[args.index('-i')+1]) as image:
            image.putpixel((1200, 620), (128, 127, 128))
            image.save(args[args.index('-o')+1])
        return 0, '[OK]'
    processor._execute = AsyncMock(side_effect=execute)
    state = {}
    original = 'https://api.example/tmp/source.png'
    result = await processor.prepare(original, 'https://api.example', state)
    assert len(calls) == 2
    assert (result != original) == safe
    assert state['status'] == ('removed' if safe else 'skipped')
    if not safe:
        assert state['reason'] == 'postprocess_quality_rejected'
        assert not list(processor.file_cache.cache_dir.glob('*.gwt.png'))


@pytest.mark.asyncio
async def test_cache_disabled_still_downloads_and_processes_remote_result(processor):
    processor.file_cache.download_and_cache.return_value = 'source.png'
    async def execute(args):
        good_output(args)
        return 0, '[OK]'
    processor._execute = AsyncMock(side_effect=execute)
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.image_watermark_processor = processor
    state = {'base_url': 'https://api.example'}
    result = await handler._deliver_result('https://image.example/result', 'image', state)
    assert result.startswith('https://api.example/tmp/') and result.endswith('.gwt.png')
    processor.file_cache.download_and_cache.assert_awaited_once_with('https://image.example/result', 'image')


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['RGBA', 'P'])
async def test_alpha_or_palette_preserved_without_color_conversion(processor, mode):
    source = processor.file_cache.cache_dir / 'source.png'
    Image.new(mode, (100, 100)).save(source)
    original = source.read_bytes()
    processor._execute = AsyncMock()
    state = {}
    url = 'https://api.example/tmp/source.png'
    assert await processor.prepare(url, 'https://api.example', state) == url
    assert state['reason'] == 'unsupported_image_mode'
    assert source.read_bytes() == original
    processor._execute.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('case', ['exit', 'error_skip', 'invalid', 'size', 'outside', 'missing'])
async def test_bad_outputs_never_upload_or_return_original(processor, case):
    async def execute(args):
        output = Path(args[args.index('-o') + 1])
        if case in {'exit', 'error_skip', 'invalid'}:
            output.write_bytes(b'partial')
        elif case == 'size':
            Image.new('RGB', (1, 1)).save(output)
        elif case == 'outside':
            with Image.open(processor.file_cache.cache_dir / 'source.png') as image:
                image.putpixel((0, 0), (0, 0, 0))
                image.save(output)
        return (1, '[SKIP]\n[ERROR] failed') if case == 'error_skip' else (2 if case == 'exit' else 0, '')
    processor._execute = AsyncMock(side_effect=execute)
    state = {}
    with pytest.raises(ResultStorageError):
        await processor.prepare('https://api.example/tmp/source.png', 'https://api.example', state)
    assert state['status'] == 'failed'
    assert not list(processor.file_cache.cache_dir.glob('*.partial.png'))
    assert not list(processor.file_cache.cache_dir.glob('*.gwt.png'))


@pytest.mark.asyncio
@pytest.mark.parametrize('filename', ['../source.png', '%2e%2e/source.png', 'folder/source.png', 'missing.png'])
async def test_local_path_cannot_escape_cache(processor, filename):
    processor._execute = AsyncMock()
    with pytest.raises(ResultStorageError):
        await processor.prepare('https://api.example/tmp/' + filename, 'https://api.example', {})
    processor._execute.assert_not_awaited()
    processor.file_cache.download_and_cache.assert_not_awaited()


@pytest.mark.asyncio
async def test_disabled_images_and_videos_do_not_use_image_tool(processor):
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.image_watermark_processor = SimpleNamespace(prepare=AsyncMock())
    state = {'base_url': 'https://api.example'}
    assert await handler._deliver_result('https://video.example/result', 'video', state) == 'https://video.example/result'
    module.config._config['watermark']['gwt_image_enabled'] = False
    assert await handler._deliver_result('https://image.example/result', 'image', state) == 'https://image.example/result'
    handler.image_watermark_processor.prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_concurrency_hot_change_preserves_active_holders_and_cancellation(processor):
    async with processor._slot():
        module.config._config['watermark']['gwt_image_concurrency'] = 1
        entered = asyncio.Event()
        async def wait():
            async with processor._slot():
                entered.set()
        waiter = asyncio.create_task(wait())
        await asyncio.sleep(0)
        assert not entered.is_set() and processor._active == 1
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
    assert processor._active == 0
    async with processor._slot():
        assert processor._active == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('cancel', [False, True])
async def test_timeout_or_cancellation_reaps_child_and_does_not_publish(monkeypatch, cancel):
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
    with pytest.raises(asyncio.CancelledError if cancel else ResultStorageError):
        await module.ImageWatermarkProcessor(None)._execute(['gwt'])
    assert process.returncode == -9 and process.communicate.await_count == 2


@pytest.mark.asyncio
async def test_tool_capabilities_checked_and_cached_for_mini_without_cpu(tmp_path, monkeypatch):
    executable = tmp_path / 'gwt'
    executable.write_bytes(b'executable')
    monkeypatch.setattr(module.shutil, 'which', lambda _: str(executable))
    processor = module.ImageWatermarkProcessor(None)
    processor._execute = AsyncMock(return_value=(0, '--fallback-region --snap-threshold --snap-max-size --denoise --strength'))
    assert await processor.ensure_available() == (str(executable), False)
    assert await processor.ensure_available() == (str(executable), False)
    processor._execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_missing_tool_preflight_never_submits_a_paid_image(processor):
    processor.ensure_available.side_effect = ResultStorageError('image_processing_tool_unavailable')
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.image_watermark_processor = processor
    handler.flow_client = SimpleNamespace(generate_image=AsyncMock())
    with pytest.raises(ResultStorageError):
        _ = [chunk async for chunk in handler._handle_image_generation(
            SimpleNamespace(), 'project', {}, 'sample', [], False, response_state={})]
    handler.flow_client.generate_image.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('stream', [False, True])
async def test_upscaled_processing_failure_never_falls_back_to_inline_original(processor, stream):
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.image_watermark_processor = processor
    handler._update_request_log_progress = AsyncMock()
    handler.file_cache = SimpleNamespace(cache_base64_image=AsyncMock(return_value='source.png'))
    handler.flow_client = SimpleNamespace(
        generate_image=AsyncMock(return_value=({'media': [{'name': 'media', 'image': {
            'generatedImage': {'fifeUrl': 'https://images.example/original.png'}}}]}, 'session', {})),
        upsample_image=AsyncMock(return_value='encoded-image'),
    )
    handler._deliver_result = AsyncMock(side_effect=ResultStorageError('image_processing_failed'))
    module.config._config['flow'] = {'max_retries': 3}
    chunks = []
    with pytest.raises(ResultStorageError):
        async for chunk in handler._handle_image_generation(
            SimpleNamespace(id=1, at='unused', image_concurrency=1, user_paygate_tier='PAYGATE_TIER_ONE'),
            'project', {'model_name': 'GEM_PIX_2', 'aspect_ratio': 'IMAGE_ASPECT_RATIO_SQUARE',
                        'upsample': 'UPSAMPLE_IMAGE_RESOLUTION_2K'},
            'sample', [], stream, response_state={'base_url': 'https://api.example'}, generation_result={},
        ):
            chunks.append(chunk)
    assert not any('data:image' in str(chunk) for chunk in chunks)
    handler.flow_client.generate_image.assert_awaited_once()
    handler.flow_client.upsample_image.assert_awaited_once()
