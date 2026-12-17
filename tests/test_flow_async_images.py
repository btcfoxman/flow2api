import asyncio
import base64
import copy
import io
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from src.services.flow_angular import (
    AngularProtocolError, AngularSubmissionUncertain, AngularRpcRejected,
    GENERATION_RPC_IDS, MUTATING_RPC_IDS, RPC_IDS, verified_image_url,
)
from src.services.flow_async_image import (
    AngularImageTaskFailed, build_async_image_rpc, image_task_receipt, image_task_result,
    authenticated_image_url, image_download_expression, requires_authenticated_image_download,
)
from src.services.flow_client import FlowClient

CASES = json.loads((Path(__file__).parent / 'fixtures/flow_images_async_20261217.json').read_text())


def rest_for(case):
    entry = case['request'][0][0]
    aspects = {1: 'SQUARE', 2: 'PORTRAIT', 3: 'LANDSCAPE', 5: 'LANDSCAPE_FOUR_THREE'}
    req = {'imageModelName': entry[5], 'imageAspectRatio': 'IMAGE_ASPECT_RATIO_' + aspects[entry[4]],
           'seed': entry[3], 'structuredPrompt': {'parts': [{'text': 'fixture-text'}]},
           'imageInputs': [{'name': r[0], 'imageInputType': 'IMAGE_INPUT_TYPE_REFERENCE'} for r in entry[2] or []]}
    if len(entry) > 14:
        req['thinkingLevel'] = {2: 'low', 3: 'medium', 4: 'high'}[entry[14]]
    if len(entry) > 17:
        req['imageResolution'] = {1: '1k', 2: '2k'}[entry[17]]
    return {'requests': [req], 'clientContext': {'projectId': case['request'][2][5],
            'recaptchaContext': {'token': 'fixture-text'}},
            'mediaGenerationContext': {'batchId': case['request'][3][0]}}


def receipt_for(case):
    return image_task_receipt(case['launch'], project_id=case['request'][2][5],
                              token_id=50, batch_id=case['request'][3][0])


@pytest.mark.parametrize('case', CASES)
def test_matches_all_five_manual_requests_and_results(case):
    rest = rest_for(case)
    before = copy.deepcopy(rest)
    rpc, actual = build_async_image_rpc(rest)
    assert rpc == 'Z9cAtf'
    # Fresh client correlation IDs are not the server-assigned media/workflow IDs.
    actual[0][0][12:14] = case['request'][0][0][12:14]
    assert actual == case['request']
    assert rest == before
    receipt = receipt_for(case)
    assert receipt['media_id'] != case['request'][0][0][13]
    assert image_task_result(case['launch'], receipt) is None
    result = image_task_result(case['completed'], receipt)
    assert result['media'][0]['name'] == receipt['media_id']
    assert result['media'][0]['image']['generatedImage']['fifeUrl'] == case['completed'][0][0][6][0][13]


def test_rpc_risk_and_mutation_classification():
    assert 'Z9cAtf' in GENERATION_RPC_IDS & MUTATING_RPC_IDS & RPC_IDS
    assert 'iFxMud' in RPC_IDS and 'iFxMud' not in MUTATING_RPC_IDS


@pytest.mark.parametrize('change', ['project', 'workflow', 'batch', 'media', 'missing', 'duplicate'])
def test_submit_receipt_requires_complete_request_binding(change):
    case = copy.deepcopy(CASES[0])
    launch = case['launch']
    if change == 'project': launch[0][0][1] = 'foreign'
    elif change == 'workflow': launch[0][0][2] = 'foreign'
    elif change == 'batch': launch[1][0][3][5] = 'foreign'
    elif change == 'media': launch[1][0][3][4] = 'foreign'
    elif change == 'missing': launch[0] = []
    elif change == 'duplicate': launch[0].append(copy.deepcopy(launch[0][0]))
    with pytest.raises(AngularSubmissionUncertain):
        receipt_for(case)


@pytest.mark.parametrize('code', [1, 2, 6])
def test_pending_states_never_return_preview_as_result(code):
    case = copy.deepcopy(CASES[0])
    case['completed'][0][0][5][8] = [code]
    assert image_task_result(case['completed'], receipt_for(case)) is None


def test_missing_media_and_success_without_signed_url_remain_pending():
    case = copy.deepcopy(CASES[0]); receipt = receipt_for(case)
    assert image_task_result([[]], receipt) is None
    case['completed'][0][0][6][0][13] = None
    assert image_task_result(case['completed'], receipt) is None


@pytest.mark.parametrize('change', ['project', 'workflow', 'duplicate', 'unknown_state', 'foreign_url', 'unsigned_url'])
def test_query_rejects_misbound_or_unverified_results(change):
    case = copy.deepcopy(CASES[0]); receipt = receipt_for(case); row = case['completed'][0][0]
    if change == 'project': row[1] = 'foreign'
    elif change == 'workflow': row[2] = 'foreign'
    elif change == 'duplicate': case['completed'][0].append(copy.deepcopy(row))
    elif change == 'unknown_state': row[5][8] = [99]
    elif change == 'foreign_url': row[6][0][13] = 'https://example.invalid/image'
    elif change == 'unsigned_url': row[6][0][13] = 'https://flow-content.google/image/' + receipt['media_id']
    with pytest.raises(AngularProtocolError):
        image_task_result(case['completed'], receipt)


@pytest.mark.parametrize('url', [
    'http://lh3.googleusercontent.com/asb/image',
    'https://lh3.googleusercontent.com.evil.invalid/asb/image',
    'https://lh3.googleusercontent.com@evil.invalid/asb/image',
    'https://lh3.googleusercontent.com:444/asb/image',
    'https://lh3.googleusercontent.com/other/image',
    'https://lh3.googleusercontent.com/asb/',
    'https://example.invalid/asb/image',
])
def test_cdn_result_validation_remains_restricted(url):
    assert not verified_image_url(url, 'media')


def test_old_signed_result_url_remains_supported():
    assert verified_image_url('https://flow-content.google/image/media?Expires=1&KeyName=test&Signature=test', 'media')


@pytest.mark.parametrize('code', [4, 5, 7])
def test_terminal_failure_is_distinct_from_pending(code):
    case = copy.deepcopy(CASES[0]); receipt = receipt_for(case)
    case['completed'][0][0][5][8] = [code]
    with pytest.raises(AngularImageTaskFailed) as err:
        image_task_result(case['completed'], receipt)
    assert err.value.accepted
    assert err.value.diagnostics['wire_status'] == code
    assert err.value.diagnostics['image_task'] == receipt


@pytest.mark.asyncio
async def test_client_persists_receipt_and_polls_original_id_after_transient_errors():
    client = FlowClient(None)
    case = copy.deepcopy(CASES[0]); rest = rest_for(case)
    missing_url = copy.deepcopy(case['completed']); missing_url[0][0][6][0][13] = None
    service = SimpleNamespace(fetch_json=AsyncMock(side_effect=[
        {'rpc_payload': case['launch']}, TimeoutError(),
        AngularRpcRejected({'grpc_code': 5}), {'rpc_payload': [[]]},
        {'rpc_payload': missing_url}, {'rpc_payload': case['completed']},
    ]))
    accepted = AsyncMock(); trace = {}
    with patch('src.services.flow_client.config', SimpleNamespace(image_timeout=300, poll_interval=5)), \
         patch('src.services.flow_client.asyncio.sleep', AsyncMock()):
        result = await client._generate_async_flow_image(service, rest, 50, trace, accepted)
    receipt = receipt_for(case)
    accepted.assert_awaited_once_with(receipt)
    calls = service.fetch_json.await_args_list
    assert calls[0].kwargs['json_data']['rpc_id'] == 'Z9cAtf'
    assert all(c.kwargs['json_data'] == {'rpc_id': 'iFxMud', 'payload': [[receipt['media_id']], None, None, [1]]} for c in calls[1:])
    assert all(c.kwargs['token_id'] == 50 and c.kwargs['project_id'] == receipt['project_id'] for c in calls)
    assert trace['image_task'] == receipt and trace['poll_errors'] == 2
    assert result['image_task'] == receipt


@pytest.mark.asyncio
async def test_poll_budget_exhaustion_never_resubmits():
    client = FlowClient(None)
    case = CASES[0]; service = SimpleNamespace(fetch_json=AsyncMock(return_value={'rpc_payload': case['launch']}))
    with patch('src.services.flow_client.config', SimpleNamespace(image_timeout=1, poll_interval=5)), \
         patch('src.services.flow_client.time', SimpleNamespace(monotonic=Mock(side_effect=[0, 2]))):
        with pytest.raises(AngularSubmissionUncertain) as err:
            await client._generate_async_flow_image(service, rest_for(case), 50)
    assert err.value.diagnostics['image_task']['accepted']
    assert service.fetch_json.await_count == 1


@pytest.mark.asyncio
async def test_known_failure_never_enters_captcha_retry():
    client = FlowClient(None)
    client._notify_browser_captcha_error = AsyncMock()
    assert not await client._handle_retryable_generation_error(
        AngularImageTaskFailed('HTTP Error 503'), 0, 3, 'native:50', 'project', '[IMAGE]')
    client._notify_browser_captcha_error.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancel_during_poll_does_not_relaunch():
    client = FlowClient(None)
    case = CASES[0]
    service = SimpleNamespace(fetch_json=AsyncMock(side_effect=[{'rpc_payload': case['launch']}, asyncio.CancelledError()]))
    accepted = AsyncMock()
    with patch('src.services.flow_client.config', SimpleNamespace(image_timeout=300, poll_interval=5)), \
         patch('src.services.flow_client.asyncio.sleep', AsyncMock()):
        with pytest.raises(asyncio.CancelledError):
            await client._generate_async_flow_image(service, rest_for(case), 50, on_accepted=accepted)
    accepted.assert_awaited_once()
    assert service.fetch_json.await_count == 2


@pytest.mark.asyncio
async def test_submit_transport_failure_never_replays_generation():
    client = FlowClient(None)
    service = SimpleNamespace(fetch_json=AsyncMock(side_effect=RuntimeError('HTTP Error 500')))
    with patch('src.services.flow_client.config', SimpleNamespace(image_timeout=300)):
        with pytest.raises(AngularSubmissionUncertain):
            await client._generate_async_flow_image(service, rest_for(CASES[0]), 50)
    assert service.fetch_json.await_count == 1


def test_authenticated_download_uses_observed_host_mapping_and_original_size():
    source = 'https://lh3.googleusercontent.com/asb/fixture=s512'
    assert requires_authenticated_image_download(source)
    target = authenticated_image_url(source)
    assert target == 'https://flow.google.com/asb/fixture=s0'
    assert 'credentials:\'include\'' in image_download_expression(target, 60)
    assert 'maxBytes' in image_download_expression(target, 60)
    assert not requires_authenticated_image_download('https://example.invalid/asb/image')
    with pytest.raises(AngularProtocolError):
        image_download_expression('https://example.invalid/asb/image', 60)


@pytest.mark.asyncio
async def test_authenticated_download_retries_reads_only():
    client = FlowClient(None)
    service = SimpleNamespace(fetch_json=AsyncMock(side_effect=[
        TimeoutError(), {'base64': base64.b64encode(b'image-bytes').decode()},
    ]))
    with patch('src.services.browser_captcha_native_cdp.BrowserCaptchaService.get_instance', AsyncMock(return_value=service)), \
         patch('src.services.flow_client.asyncio.sleep', AsyncMock()):
        assert await client.download_flow_image(50, 'project', 'https://lh3.googleusercontent.com/asb/image') == b'image-bytes'
    assert service.fetch_json.await_count == 2
    for call in service.fetch_json.await_args_list:
        assert call.kwargs['method'] == 'GET'
        assert call.kwargs['token_id'] == 50
        assert call.kwargs['url'] == 'https://flow.google.com/asb/image=s0'
        assert 'json_data' not in call.kwargs


@pytest.mark.asyncio
async def test_async_submit_records_proxy_risk_but_poll_does_not():
    from src.services.browser_captcha_native_cdp import BrowserCaptchaService, NativeCdpAccountBrowser
    from src.services.flow_angular import FLOW_RPC_URL
    service = BrowserCaptchaService(None)
    worker = NativeCdpAccountBrowser(50, None)
    worker.proxy_binding = SimpleNamespace(url='socks5://127.0.0.1:20019')
    service._workers[50] = worker
    service._ensure_capacity = AsyncMock()
    service._record_proxy_risk = AsyncMock()
    try:
        worker.fetch_json = AsyncMock(side_effect=AngularProtocolError('HTTP Error 429'))
        for rpc in ('Z9cAtf', 'iFxMud'):
            with pytest.raises(AngularProtocolError):
                await service.fetch_json(token_id=50, project_id='project', url=FLOW_RPC_URL,
                                         json_data={'rpc_id': rpc, 'payload': []})
        service._record_proxy_risk.assert_awaited_once()
        assert worker.busy_count == 0 and not worker._video_submit_reservations
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_native_authenticated_image_read_clears_previous_download_error():
    from src.services.browser_captcha_native_cdp import NativeCdpAccountBrowser
    worker = NativeCdpAccountBrowser(50, None)
    worker._prepare_profile = AsyncMock()
    worker._get_or_create_project_session = AsyncMock(return_value=('target', 'session'))
    worker._evaluate = AsyncMock(return_value={'base64': 'cG5n', 'mime': 'image/png'})
    worker.last_error = worker.last_upstream_error = 'previous read failed'
    result = await worker.fetch_json(project_id='project', method='GET',
                                    url='https://flow.google.com/asb/fixture=s0')
    assert result['mime'] == 'image/png'
    assert worker.last_error is None and worker.last_upstream_error is None
    assert worker.busy_count == 0
    worker._get_or_create_project_session.assert_awaited_once_with('project', 'angular')


@pytest.mark.asyncio
async def test_image_cache_validates_bytes_and_preserves_png_extension(tmp_path):
    from PIL import Image
    from src.services.file_cache import FileCache
    cache = FileCache.__new__(FileCache); cache.cache_dir = tmp_path
    source = io.BytesIO(); Image.new('RGB', (12, 8)).save(source, 'PNG')
    name = await cache.cache_image_bytes(source.getvalue())
    assert name.endswith('.png')
    assert (tmp_path / name).read_bytes() == source.getvalue()
    with pytest.raises(Exception):
        await cache.cache_image_bytes(b'<html>login required</html>')
    assert len(list(tmp_path.iterdir())) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('download_fails', [False, True])
async def test_authenticated_result_is_cached_even_when_cache_disabled(download_fails):
    from src.services.generation_handler import GenerationHandler, MODEL_CONFIG
    from src.services.s3_center import ResultStorageError
    handler = GenerationHandler.__new__(GenerationHandler)
    receipt = receipt_for(CASES[0]); result = image_task_result(CASES[0]['completed'], receipt)
    handler._get_base_url = lambda *a: 'https://api.example'
    handler._update_request_log_progress = AsyncMock()
    handler._deliver_result = AsyncMock(return_value='https://s3.example/final.png')
    handler.file_cache = SimpleNamespace(cache_image_bytes=AsyncMock(return_value='result.png'))
    handler.flow_client = SimpleNamespace(
        generate_image=AsyncMock(return_value=(result, 'session', {})),
        download_flow_image=AsyncMock(side_effect=TimeoutError() if download_fails else None, return_value=b'png'),
    )
    state = {}; generation = {}
    with patch('src.services.generation_handler.config', SimpleNamespace(cache_enabled=False)):
        iterator = handler._handle_image_generation(
            SimpleNamespace(id=50, at='unused', user_paygate_tier='PAYGATE_TIER_ONE', image_concurrency=1),
            receipt['project_id'], MODEL_CONFIG['nano-banana-3-2k'], 'sample', [], False,
            response_state=state, generation_result=generation,
        )
        if download_fails:
            with pytest.raises(ResultStorageError):
                _ = [chunk async for chunk in iterator]
            handler._deliver_result.assert_not_awaited()
        else:
            chunks = [chunk async for chunk in iterator]
            assert chunks and state['url'] == 'https://s3.example/final.png'
            assert handler._deliver_result.await_args.args[:2] == ('https://api.example/tmp/result.png', 'image')
            handler.file_cache.cache_image_bytes.assert_awaited_once_with(b'png')
    assert handler.flow_client.generate_image.await_count == 1
