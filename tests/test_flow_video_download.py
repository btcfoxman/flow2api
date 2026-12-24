import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, PropertyMock, patch

import pytest

from src.services import flow_video_download as download
from src.services.flow_angular import AngularProtocolError, signed_video_url, signed_video_download_url, video_operations
from src.services.watermark_processor import WatermarkProcessor
from src.services.s3_center import ResultStorageError

SOURCE = 'https://lh3.googleusercontent.com/asb/fixture'
CDN = 'https://flow-content.google/video/media-1?KeyName=test&Expires=2000000000&Signature=test'
POSTER = 'https://storage.googleapis.com/ai-sandbox-videofx/poster?GoogleAccessId=test&Expires=2000000000&Signature=test'

CAPTURES = json.loads((Path(__file__).parent/'fixtures'/'flow_video_downloads_20261217.json').read_text(encoding='utf-8'))


@pytest.mark.parametrize('case',CAPTURES,ids=[c['name'] for c in CAPTURES])
def test_manual_captures_resolve_the_video_not_the_poster(case):
    row=case['completed']
    result=video_operations(row,token_id=50,project_id=row[1],expected_ids=[row[0]])
    operation=result['operations'][0]
    assert operation['status']=='MEDIA_GENERATION_STATUS_SUCCESSFUL'
    assert operation['operation']['metadata']['video']['fifeUrl']==row[7][5][1][0]
    assert not download.requires_flow_video_download(row[7][5][1][1])


def media():
    return ['media-1', 'project-1', 'workflow-1', None, None,
            [None] * 8 + [[3]], None, [[None] * 8 + [SOURCE], None, None, None, None, [SOURCE]]]


def test_video_url_parser_supports_new_and_legacy_but_never_poster_fields():
    row = media()
    parsed = video_operations([row], token_id=50, project_id='project-1', expected_ids=['media-1'])
    assert parsed['operations'][0]['operation']['metadata']['video']['fifeUrl'] == SOURCE
    row[7][0][8] = None
    assert signed_video_url(row) == SOURCE
    row[7][5] = None
    row[6] = [[None] * 13 + [SOURCE]]
    assert signed_video_url(row) is None
    row[7][0][8] = 'https://flow-content.google/video/media-1?Expires=1&KeyName=test&Signature=test'
    assert signed_video_url(row) == row[7][0][8]
    row[7][0][8] = 'https://flow-content.google/video/other?Expires=1&KeyName=test&Signature=test'
    assert signed_video_url(row) is None


def original_media():
    row = media()
    playback = 'https://flow-content.google/video/media-1?Expires=1&KeyName=test&Signature=test'
    row[7][0][8] = playback
    row[7][5] = [None, [CDN, POSTER]]
    return row


def test_download_uses_video_field_not_gcs_poster():
    row = original_media()
    assert signed_video_download_url(row) == CDN
    result = video_operations([row], token_id=50, project_id='project-1', expected_ids=['media-1'])
    assert result['operations'][0]['operation']['metadata']['video']['fifeUrl'] == CDN
    row[7][5][1][0] = 'https://evil.example/video.mp4'
    assert signed_video_download_url(row) == row[7][0][8]


@pytest.mark.asyncio
async def test_native_download_queries_original_with_same_account_project_and_proxy(tmp_path):
    from src.services.flow_client import FlowClient
    service = SimpleNamespace(fetch_json=AsyncMock(return_value={'rpc_payload': original_media()}),
                              get_fingerprint=Mock(return_value={'proxy_url':'socks5://account:20019','user_agent':'owner-agent'}))
    async def download_file(resolve, cache_dir, **options):
        assert cache_dir == tmp_path
        assert options == {'fallback_proxy_url': None}
        binding = await resolve()
        assert binding == {'url':CDN,'proxy_url':'socks5://account:20019','user_agent':'owner-agent'}
        return {'filename':'original.mp4'}
    with patch('src.services.browser_captcha_native_cdp.BrowserCaptchaService.get_instance',AsyncMock(return_value=service)), \
         patch.object(download,'download_video_file',side_effect=download_file):
        result = await FlowClient(None).download_flow_video(50,'project-1',SOURCE,tmp_path,media_id='media-1')
    assert result == {'filename':'original.mp4'}
    call=service.fetch_json.await_args.kwargs
    assert call['token_id']==50 and call['project_id']=='project-1'
    assert call['json_data']=={'rpc_id':'as29s','payload':['media-1']}
    service.get_fingerprint.assert_called_once_with(50)


@pytest.mark.asyncio
@pytest.mark.parametrize('fault',['wrong_project','wrong_media','no_proxy_binding'])
async def test_original_download_fails_closed_on_binding_mismatch(tmp_path,fault):
    from src.services.flow_client import FlowClient
    row=original_media()
    if fault=='wrong_project': row[1]='other-project'
    if fault=='wrong_media': row[0]='other-media'
    service=SimpleNamespace(fetch_json=AsyncMock(return_value={'rpc_payload':row}),
                            get_fingerprint=Mock(return_value=None if fault=='no_proxy_binding' else {'proxy_url':None}))
    async def download_file(resolve,*args,**kwargs): return await resolve()
    with patch('src.services.browser_captcha_native_cdp.BrowserCaptchaService.get_instance',AsyncMock(return_value=service)), \
         patch.object(download,'download_video_file',side_effect=download_file):
        with pytest.raises(AngularProtocolError):
            await FlowClient(None).download_flow_video(50,'project-1',SOURCE,tmp_path,media_id='media-1')


@pytest.mark.asyncio
@pytest.mark.parametrize('detail_status',[2,3,4])
async def test_transient_query_not_found_rechecks_original_media_without_generation(detail_status):
    from src.services.flow_client import FlowClient
    missing=media();missing[5][8]=[4,[5,'Resource not found']]
    detail=original_media();detail[5][8]=[detail_status,[5,'Resource not found']] if detail_status==4 else [detail_status]
    if detail_status!=3: detail[7]=[]
    service=SimpleNamespace(fetch_json=AsyncMock(side_effect=[{'rpc_payload':[missing]},{'rpc_payload':detail}]))
    operations=[{'transport':'angular','tokenId':50,'projectId':'project-1','mediaName':'media-1'}]
    with patch('src.services.browser_captcha_native_cdp.BrowserCaptchaService.get_instance',AsyncMock(return_value=service)):
        result=await FlowClient(None).check_video_status(None,operations)
    operation=result['operations'][0]
    assert operation['status']==('MEDIA_GENERATION_STATUS_SUCCESSFUL' if detail_status==3 else 'MEDIA_GENERATION_STATUS_ACTIVE')
    assert 'error' not in operation['operation']
    assert [call.kwargs['json_data']['rpc_id'] for call in service.fetch_json.await_args_list]==['jwpduf','as29s']
    assert service.fetch_json.await_args.kwargs['json_data']['payload']==['media-1']


@pytest.mark.asyncio
@pytest.mark.parametrize('state',[4,5])
async def test_explicit_policy_failure_or_cancellation_is_not_hidden_by_not_found(state):
    from src.services.flow_client import FlowClient
    row=media();row[5][8]=[state,[5,'PUBLIC_ERROR_UNSAFE_GENERATION']]
    service=SimpleNamespace(fetch_json=AsyncMock(return_value={'rpc_payload':[row]}))
    operations=[{'transport':'angular','tokenId':50,'projectId':'project-1','mediaName':'media-1'}]
    with patch('src.services.browser_captcha_native_cdp.BrowserCaptchaService.get_instance',AsyncMock(return_value=service)):
        result=await FlowClient(None).check_video_status(None,operations)
    assert result['operations'][0]['status']==('MEDIA_GENERATION_STATUS_FAILED' if state==4 else 'MEDIA_GENERATION_STATUS_CANCELLED')
    service.fetch_json.assert_awaited_once()


@pytest.mark.parametrize('bad', [
    POSTER,
    'http://lh3.googleusercontent.com/asb/video',
    'https://lh3.googleusercontent.com.evil.example/asb/video',
    'https://lh3.googleusercontent.com/other/video',
    'https://flow.google.com/asb/video',
    'https://lh3.googleusercontent.com/asb/video#fragment',
])
def test_authenticated_video_rejects_unverified_source(bad):
    assert not download.requires_flow_video_download(bad)


@pytest.mark.parametrize('bad', [
    'https://storage.googleapis.com.evil.example/ai-sandbox-videofx/v.mp4?GoogleAccessId=x&Expires=1&Signature=x',
    'https://user@storage.googleapis.com/ai-sandbox-videofx/v.mp4?GoogleAccessId=x&Expires=1&Signature=x',
    'https://storage.googleapis.com:8443/ai-sandbox-videofx/v.mp4?GoogleAccessId=x&Expires=1&Signature=x',
    'http://storage.googleapis.com/ai-sandbox-videofx/v.mp4?GoogleAccessId=x&Expires=1&Signature=x',
    'https://storage.googleapis.com/ai-sandbox-videofx/v.mp4?GoogleAccessId=x&Expires=1',
    'https://storage.googleapis.com/other-bucket/v.mp4?GoogleAccessId=x&Expires=1&Signature=x',
    'https://rr1.googlevideo.com/videoplayback?expire=1&sig=x',
])
def test_original_download_allowlist(bad):
    assert download.verified_video_download_url(CDN)
    assert not download.verified_video_download_url(bad)


class Response:
    def __init__(self, *, status=200, mime='video/mp4', length=8, chunks=None, extra_headers=None):
        self.status_code=status
        self.headers={'content-type':mime, 'content-length':str(length)}
        self.headers.update(extra_headers or {})
        self.chunks=chunks if chunks is not None else [b'first',b'end']
    async def aiter_bytes(self):
        for item in self.chunks:
            if isinstance(item, BaseException):
                raise item
            yield item


def sessions(monkeypatch, responses):
    calls=[]
    class Session:
        def __init__(self,**kwargs):
            assert kwargs['trust_env'] is False and kwargs['http2'] is False
            self.proxy = kwargs['proxy']
        async def __aenter__(self): return self
        async def __aexit__(self,*args): pass
        @asynccontextmanager
        async def stream(self,method,url,**kwargs):
            calls.append((method,url,{**kwargs, 'proxy': self.proxy}))
            yield responses.pop(0)
    monkeypatch.setattr(download.httpx,'AsyncClient',Session)
    monkeypatch.setattr(download.asyncio,'sleep',AsyncMock())
    monkeypatch.setattr(download,'validate_video_file',AsyncMock(return_value={'width':720,'height':1280,'duration':4}))
    return calls


@pytest.mark.asyncio
async def test_expired_signed_url_refreshes_owner_binding_then_uses_direct_http1(monkeypatch,tmp_path):
    calls=sessions(monkeypatch,[Response(status=403),Response()])
    resolve=AsyncMock(side_effect=[{'url':CDN,'proxy_url':'socks5://account:20019'},
                                  {'url':CDN+'&attempt=2','proxy_url':'socks5://account:20019'}])
    result=await download.download_video_file(resolve,tmp_path)
    assert resolve.await_count == 2
    assert result['bytes'] == 8 and (tmp_path/result['filename']).read_bytes() == b'firstend'
    assert len(list(tmp_path.iterdir())) == 1
    assert calls[1][1].endswith('attempt=2')
    assert all(c[0]=='GET' and c[2]['proxy'] is None and not c[2]['follow_redirects'] for c in calls)
    download.validate_video_file.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('response', [Response(mime='image/jpeg'),Response(length=100),Response(length=download.MAX_VIDEO_BYTES+1)])
async def test_rejects_posters_truncated_and_oversize_without_private_url_leak(monkeypatch,tmp_path,response):
    sessions(monkeypatch,[response,response])
    resolve=AsyncMock(return_value={'url':CDN})
    with pytest.raises(AngularProtocolError) as error:
        await download.download_video_file(resolve,tmp_path)
    assert 'googlevideo' not in str(error.value) and 'sig=' not in str(error.value)
    assert resolve.await_count == 2 and not list(tmp_path.iterdir())
    download.validate_video_file.assert_not_awaited()


@pytest.mark.asyncio
async def test_canceled_download_removes_partial_without_retry(monkeypatch,tmp_path):
    sessions(monkeypatch,[Response(chunks=[b'partial',asyncio.CancelledError()])])
    resolve=AsyncMock(return_value={'url':CDN})
    with pytest.raises(asyncio.CancelledError):
        await download.download_video_file(resolve,tmp_path)
    assert resolve.await_count == 1 and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_stalled_body_has_overall_deadline_and_removes_partial(monkeypatch,tmp_path):
    class Stalled(Response):
        async def aiter_bytes(self):
            yield b'part'
            await asyncio.Event().wait()
    sessions(monkeypatch,[Stalled(),Stalled()])
    resolve=AsyncMock(return_value={'url':CDN})
    with pytest.raises(AngularProtocolError) as error:
        await download.download_video_file(resolve,tmp_path,timeout=0.02)
    assert error.value.diagnostics['error_type']=='TimeoutError'
    assert error.value.diagnostics['stage']=='download_body'
    assert resolve.await_count==1 and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_octet_stream_still_requires_mp4_validation(monkeypatch,tmp_path):
    sessions(monkeypatch,[Response(mime='application/octet-stream'),Response(mime='application/octet-stream')])
    download.validate_video_file.side_effect=AngularProtocolError('Not an MP4 video')
    with pytest.raises(AngularProtocolError):
        await download.download_video_file(AsyncMock(return_value={'url':CDN}),tmp_path)
    assert download.validate_video_file.await_count==2 and not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_partial_download_resumes_on_account_route_with_same_strong_validator(monkeypatch,tmp_path):
    calls=sessions(monkeypatch,[
        Response(chunks=[b'first',TimeoutError()],extra_headers={'etag':'"same"'}),
        Response(status=206,length=3,chunks=[b'end'],extra_headers={
            'etag':'"same"','content-range':'bytes 5-7/8'}),
    ])
    resolve=AsyncMock(return_value={'url':CDN,'proxy_url':'socks5://account:20019'})
    result=await download.download_video_file(resolve,tmp_path)
    assert (tmp_path/result['filename']).read_bytes()==b'firstend'
    assert result['route']=='account_proxy' and result['resumed_bytes']==5
    assert result['attempts']==2 and resolve.await_count==1
    assert calls[0][2]['proxy'] is None
    assert calls[1][2]['proxy']=='socks5://account:20019'
    assert calls[1][2]['headers']['Range']=='bytes=5-'
    assert calls[1][2]['headers']['If-Range']=='"same"'
    assert len(list(tmp_path.iterdir()))==1


@pytest.mark.asyncio
@pytest.mark.parametrize('headers',[
    {'etag':'"changed"','content-range':'bytes 5-7/8'},
    {'etag':'"same"','content-range':'bytes 4-7/8'},
    {'etag':'"same"','content-range':'bytes 5-8/9'},
    {'etag':'"same"'},
])
async def test_invalid_resume_never_splices_different_file_or_range(monkeypatch,tmp_path,headers):
    calls=sessions(monkeypatch,[
        Response(chunks=[b'first',TimeoutError()],extra_headers={'etag':'"same"'}),
        Response(status=206,length=3,chunks=[b'BAD'],extra_headers=headers),
        Response(),
    ])
    resolve=AsyncMock(return_value={'url':CDN,'proxy_url':'http://account:20019'})
    result=await download.download_video_file(resolve,tmp_path)
    assert (tmp_path/result['filename']).read_bytes()==b'firstend'
    assert 'Range' not in calls[2][2]['headers'] and resolve.await_count==2


@pytest.mark.asyncio
async def test_server_ignoring_range_replaces_instead_of_appending(monkeypatch,tmp_path):
    sessions(monkeypatch,[Response(chunks=[b'first',TimeoutError()],extra_headers={'etag':'"same"'}),Response()])
    result=await download.download_video_file(AsyncMock(return_value={'url':CDN,'proxy_url':'http://account:20019'}),tmp_path)
    assert (tmp_path/result['filename']).read_bytes()==b'firstend'


@pytest.mark.asyncio
async def test_configured_media_proxy_is_last_fallback_and_no_proxy_environment_is_inherited(monkeypatch,tmp_path):
    calls=sessions(monkeypatch,[Response(chunks=[TimeoutError()]),Response(chunks=[TimeoutError()]),Response()])
    resolve=AsyncMock(return_value={'url':CDN,'proxy_url':'http://account:20019'})
    result=await download.download_video_file(resolve,tmp_path,fallback_proxy_url='http://default:10809')
    assert [c[2]['proxy']for c in calls]==[None,'http://account:20019','http://default:10809']
    assert result['route']=='media_proxy' and resolve.await_count==1


@pytest.mark.asyncio
async def test_stalled_owner_resolution_is_also_bounded(monkeypatch,tmp_path):
    sessions(monkeypatch,[])
    async def resolve():await asyncio.Event().wait()
    with pytest.raises(AngularProtocolError) as error:
        await asyncio.wait_for(download.download_video_file(resolve,tmp_path,timeout=.02),.3)
    assert error.value.diagnostics['stage']=='resolve_original'
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize('watermark',[True,False])
async def test_local_video_preserves_watermark_policy_and_forced_storage(tmp_path,watermark):
    source=tmp_path/'download.mp4';source.write_bytes(b'video')
    storage=SimpleNamespace(ensure_available=Mock(),upload_file=AsyncMock(return_value='https://s3.example/final.mp4'))
    processor=WatermarkProcessor(storage)
    async def process(**kwargs):
        kwargs['output_path'].write_bytes(b'processed')
    processor._run_gwt_video=AsyncMock(side_effect=process)
    result=await processor.apply_policy(url=SOURCE,watermark=watermark,file_cache=SimpleNamespace(cache_dir=tmp_path),
                                       public_base_url='https://api.example',input_filename='download.mp4')
    if watermark:
        assert result=='https://api.example/tmp/download.mp4'
        storage.upload_file.assert_not_awaited()
        processor._run_gwt_video.assert_not_awaited()
    else:
        assert result=='https://s3.example/final.mp4'
        processor._run_gwt_video.assert_awaited_once()
        assert storage.upload_file.await_args.args[0].read_bytes()==b'processed'


@pytest.mark.asyncio
async def test_processing_failure_never_returns_private_poster(tmp_path):
    (tmp_path/'download.mp4').write_bytes(b'video')
    processor=WatermarkProcessor(SimpleNamespace(ensure_available=Mock(),enabled=False))
    processor._run_gwt_video=AsyncMock(side_effect=RuntimeError('private diagnostic'))
    with pytest.raises(ResultStorageError):
        await processor.apply_policy(url=SOURCE,watermark=False,file_cache=SimpleNamespace(cache_dir=tmp_path),
                                     public_base_url='https://api.example',input_filename='download.mp4')


@pytest.mark.asyncio
@pytest.mark.parametrize('fail',[False,True])
async def test_completed_video_download_before_delivery_even_when_cache_disabled(tmp_path,fail):
    from src.services.generation_handler import GenerationHandler
    handler=GenerationHandler.__new__(GenerationHandler)
    handler.db=SimpleNamespace(get_token=AsyncMock(return_value=None))
    handler.file_cache=SimpleNamespace(cache_dir=tmp_path)
    handler._get_base_url=lambda *args:'https://api.example'
    handler._update_request_log_progress=AsyncMock()
    handler._finalize_async_video_result_log=AsyncMock()
    handler._complete_video_task,handler._fail_video_task=AsyncMock(),AsyncMock()
    handler._deliver_result=AsyncMock(return_value='https://s3.example/final.mp4')
    handler.flow_client=SimpleNamespace(check_video_status=AsyncMock(return_value=video_operations(
        [media()],token_id=50,project_id='project-1',expected_ids=['media-1'])),
        download_flow_video=AsyncMock(return_value={'filename':'result.mp4','bytes':8,'width':720,'height':1280,'duration':4},
                                     side_effect=TimeoutError() if fail else None))
    handler.watermark_processor=SimpleNamespace(apply_policy=AsyncMock(return_value='https://api.example/tmp/result.mp4'))
    state={}
    from src.core.config import Config
    with patch.object(Config, 'cache_enabled', new_callable=PropertyMock, return_value=False):
        chunks=[chunk async for chunk in handler._poll_video_result(SimpleNamespace(id=50,at='unused'), 'project-1',
                [{'operation':{'name':'media-1'}}],False,generation_result=state)]
    handler.flow_client.check_video_status.assert_awaited_once()
    handler.flow_client.download_flow_video.assert_awaited_once_with(50,'project-1',SOURCE,tmp_path,media_id='media-1')
    if fail:
        assert state['account_error_exempt'] and not state['success']
        assert json.loads(chunks[-1])['error']['code']=='result_transfer_failed'
        handler._complete_video_task.assert_not_awaited()
        handler.watermark_processor.apply_policy.assert_not_awaited()
    else:
        assert state['success']
        assert handler.watermark_processor.apply_policy.await_args.kwargs['input_filename']=='result.mp4'
        handler._complete_video_task.assert_awaited_once()
        assert handler._complete_video_task.await_args.kwargs['result_urls']==['https://s3.example/final.mp4']
