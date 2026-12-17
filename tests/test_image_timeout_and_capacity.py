import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import pytest

from src.api import routes
from src.services.flow_client import FlowClient
from src.services.flow_angular import AngularSubmissionUncertain
from src.services.generation_handler import MODEL_CONFIG


@pytest.mark.parametrize('family',['nano-banana-2.1','nano-banana-3'])
def test_all_model_variants_default_to_medium(family):
    variants = [value for name,value in MODEL_CONFIG.items() if name==family or name.startswith(family+'-')]
    assert variants and all(value['thinking_level']=='medium' for value in variants)


@pytest.mark.asyncio
@pytest.mark.parametrize('model', ['BELUGA_THINKING_MED', 'GEM_PIX_2'])
async def test_native_request_uses_generation_budget_and_never_replays_unknown_post(model):
    client = FlowClient(None)
    client._flow_submission_account=AsyncMock(return_value=1)
    client._make_request=AsyncMock()
    client._request_fingerprint_ctx.set({'native_token_id':1})
    service=SimpleNamespace(fetch_json=AsyncMock(side_effect=AngularSubmissionUncertain('unknown')))
    cfg=SimpleNamespace(flow_image_request_timeout=40,image_timeout=300,
        flow_image_timeout_retry_count=3,flow_image_timeout_retry_delay=1,captcha_method='native_cdp')
    body={'requests':[{'imageModelName':model}],'clientContext':{'projectId':'project'}}
    with patch('src.services.flow_client.config',cfg), \
         patch('src.services.flow_client.build_image_rpc',return_value=('ogiZ0b',[])), \
         patch('src.services.flow_client.build_async_image_rpc',return_value=('Z9cAtf',[])), \
         patch('src.services.browser_captcha_native_cdp.BrowserCaptchaService.get_instance',AsyncMock(return_value=service)):
        with pytest.raises(AngularSubmissionUncertain):
            await client._make_image_generation_request('unused',body,'unused',token_id=1)
    assert service.fetch_json.await_count==1
    assert service.fetch_json.await_args.kwargs['timeout']==300
    client._make_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_ten_video_dispatchers_are_started_without_legacy_four_worker_cap(monkeypatch):
    monkeypatch.setenv('FLOW_VIDEO_LAUNCH_SOFT_LIMIT','10')
    assert routes._async_task_queue_dispatch_concurrency()==10
    started, release = asyncio.Event(), asyncio.Event()
    ids=[]
    async def worker(*,max_submitting,worker_id):
        assert max_submitting==10
        ids.append(worker_id)
        if len(ids)==10:started.set()
        await release.wait()
    with patch.object(routes,'_run_async_task_queue_worker',side_effect=worker), \
         patch.object(routes,'_run_async_task_queue_expirer',side_effect=release.wait):
        task=asyncio.create_task(routes._run_async_task_queue_workers(routes._async_task_queue_dispatch_concurrency()))
        try:
            await asyncio.wait_for(started.wait(),2)
            assert len(set(ids))==10
        finally:
            release.set()
            await task


@pytest.mark.asyncio
async def test_image_queue_reports_waiting_and_running_separately(tmp_path):
    from src.core.database import Database
    db=Database(str(tmp_path/'flow.db'))
    await db.init_db()
    for i in range(3):
        await db.enqueue_image_response_task(response_id=str(i),model='image',request_payload='{}',capacity=100)
    await db.claim_next_image_response_task()
    assert await db.get_image_response_queue_stats()=={'queued':2,'in_progress':1,'active':3}


@pytest.mark.asyncio
async def test_native_browser_pool_retains_thirty_across_database_and_runtime(tmp_path):
    from src.core.database import Database
    from src.core.config import Config
    from src.services.browser_captcha_native_cdp import BrowserCaptchaService
    db = Database(str(tmp_path/'flow.db'))
    await db.init_db()
    await db.update_captcha_config(captcha_method='native_cdp', browser_count=30)
    assert (await db.get_captcha_config()).browser_count == 30
    cfg = object.__new__(Config)
    cfg._config = {'captcha': {'captcha_method': 'native_cdp'}}
    cfg.set_browser_count(30)
    assert cfg.browser_count == 30
    with patch('src.services.browser_captcha_native_cdp.config',cfg):
        assert BrowserCaptchaService._browser_limit(None) == 30
    await db.update_captcha_config(browser_count=45)
    assert (await db.get_captcha_config()).browser_count == 30
    await db.update_captcha_config(captcha_method='personal', browser_count=30)
    assert (await db.get_captcha_config()).browser_count == 20
    cfg._config['captcha']['captcha_method'] = 'personal'
    cfg.set_browser_count(30)
    assert cfg.browser_count == 20
