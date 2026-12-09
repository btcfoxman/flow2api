import json
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from src.api import routes
from src.core.config import config
from src.core.flow_image_models import FLOW_IMAGE_FAMILIES
from src.core.model_resolver import resolve_model_name
from src.core.models import ChatCompletionRequest
from src.core.models import GeminiGenerateContentRequest
from src.services.flow_angular import (
    AngularProtocolError, AngularSubmissionUncertain, build_image_rpc, image_result,
)
from src.services.flow_client import FlowClient
from src.services.generation_handler import MODEL_CONFIG, GenerationHandler
from src.core.generation_errors import NativeSessionError


CASES = json.loads((Path(__file__).parent / "fixtures/flow_images_20261209.json").read_text())


def request_body(model, *, resolution=None, aspect="IMAGE_ASPECT_RATIO_LANDSCAPE", refs=0, thinking=None):
    request = {"imageModelName": model, "imageAspectRatio": aspect, "seed": 42,
               "structuredPrompt": {"parts": [{"text": "sample text"}, {"text": " and more"}]},
               "imageInputs": [{"name": f"ref-{i}", "imageInputType": "IMAGE_INPUT_TYPE_REFERENCE"} for i in range(refs)]}
    if resolution is not None:
        request["imageResolution"] = resolution
    if thinking is not None:
        request["thinkingLevel"] = thinking
    return {"clientContext": {"projectId": "project", "recaptchaContext": {"token": "fresh-captcha"}},
            "mediaGenerationContext": {"batchId": "batch"}, "requests": [request]}


@pytest.mark.parametrize("case", CASES)
def test_wire_matches_sanitized_manual_capture(case):
    rpc, payload = build_image_rpc(request_body(case["model"], resolution=case["resolution"],
        aspect=case["aspect"], refs=case["references"], thinking=case["thinking"]))
    entry = payload[1][0]
    assert rpc == "ogiZ0b"
    assert entry[5] == case["model"]
    assert entry[4] == case["aspect_enum"]
    assert entry[14:] == case["tail"]
    assert entry[8] == [[["sample text and more"]]]
    assert entry[2] == ([[f"ref-{i}", None, None, None, 1] for i in range(case["references"])] or None)
    assert entry[7] == payload[3]
    assert entry[7][-1] == ["fresh-captcha", 1]
    # Captured response layout, with synthetic IDs and URL instead of user data.
    url = "https://flow-content.google/image/result?Expires=1&KeyName=test&Signature=test"
    generated = [None] * 14
    generated[13] = url
    media = ["result", None, "workflow", None, None, None, [generated], None, case["dimensions"]]
    response = [[media], [["workflow", None, None, [], "project"]]]
    assert image_result(response, "project")["media"][0]["image"]["generatedImage"]["fifeUrl"] == url
    with pytest.raises(AngularSubmissionUncertain):
        image_result(response, "different-project")


def test_legacy_model_tail_is_not_changed_and_native_resolution_is_not_upscale():
    assert len(build_image_rpc(request_body("GEM_PIX_2"))[1][1][0]) == 14
    assert build_image_rpc(request_body("BELUGA"))[1][1][0][14:] == [3]
    assert build_image_rpc(request_body("BELUGA_THINKING_MED"))[1][1][0][14:] == [3, None, None, 1]
    for model, resolution in (("BELUGA", "2k"), ("GEM_PIX_2", "1k"), ("BELUGA_THINKING_MED", "4k")):
        with pytest.raises(AngularProtocolError):
            build_image_rpc(request_body(model, resolution=resolution))


def test_public_aliases_resolve_native_size_and_keep_legacy_upscale():
    for family, spec in FLOW_IMAGE_FAMILIES.items():
        for size in spec["sizes"]:
            request = ChatCompletionRequest(model=family, generationConfig={
                "imageConfig": {"aspectRatio": "1:1", "imageSize": size}})
            resolved = resolve_model_name(family, request, MODEL_CONFIG)
            cfg = MODEL_CONFIG[resolved]
            assert cfg["model_name"] == spec["model_name"]
            assert cfg["aspect_ratio"] == "IMAGE_ASPECT_RATIO_SQUARE"
            if family == "nano-banana-3":
                assert cfg["image_resolution"] == size
                assert "upsample" not in cfg
            elif size != "1k":
                assert cfg["upsample"] == f"UPSAMPLE_IMAGE_RESOLUTION_{size.upper()}"
        assert MODEL_CONFIG[family]["native_image_only"]
    request = ChatCompletionRequest(model="nano-banana-3-2k", aspect_ratio="21:9")
    assert resolve_model_name(request.model, request, MODEL_CONFIG) == "nano-banana-3-ultrawide-2k"
    assert MODEL_CONFIG[resolve_model_name("gemini-3.1-flash-image", model_config=MODEL_CONFIG)]["model_name"] == "BELUGA"


@pytest.mark.parametrize("model,params", [
    ("nano-banana-3", {"imageSize": "4k"}),
    ("nano-banana-3-2k", {"imageSize": "1k"}),
    ("nano-banana-2-lite", {"aspectRatio": "21:9"}),
])
def test_invalid_new_parameters_do_not_silently_downgrade(model, params):
    request = ChatCompletionRequest(model=model, generationConfig={"imageConfig": params})
    with pytest.raises(HTTPException) as exc:
        routes._resolve_request_model(model, request)
    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_image_generation_passes_native_resolution_and_fresh_captcha():
    client = FlowClient(None)
    client._acquire_image_launch_gate = AsyncMock(return_value=(True, 0, 0))
    client._release_image_launch_gate = AsyncMock()
    client._get_recaptcha_token = AsyncMock(return_value=("fresh", "native:7"))
    client._notify_browser_captcha_request_finished = AsyncMock()
    client._make_image_generation_request = AsyncMock(return_value={"media": []})
    await client.generate_image("unused", "project", "sample", "BELUGA_THINKING_MED",
                                "IMAGE_ASPECT_RATIO_SQUARE", token_id=7, image_resolution="2k")
    call = client._make_image_generation_request.await_args.kwargs
    assert call["token_id"] == 7
    assert call["json_data"]["requests"][0]["imageResolution"] == "2k"
    client._get_recaptcha_token.assert_awaited_once_with("project", action="IMAGE_GENERATION", token_id=7)


@pytest.mark.asyncio
async def test_new_models_cannot_fall_through_to_legacy_http_transport():
    client = FlowClient(None)
    client._flow_submission_account = AsyncMock(return_value=None)
    client._make_request = AsyncMock()
    with pytest.raises(NativeSessionError):
        await client._make_image_generation_request("https://example.invalid", request_body("HARBOR_SEAL"), "unused", token_id=7)
    client._make_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_2k_handler_never_calls_legacy_upsample():
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.result_storage = SimpleNamespace(deliver=AsyncMock(side_effect=lambda url, *args: url))
    handler._get_base_url = lambda *args: "https://api.example"
    handler.flow_client = SimpleNamespace(generate_image=AsyncMock(return_value=({"media": [{"name": "media",
        "image": {"generatedImage": {"fifeUrl": "https://example.invalid/result.png"}}}]}, "session", {})),
        upsample_image=AsyncMock())
    handler._update_request_log_progress = AsyncMock()
    result = {}
    with patch("src.services.generation_handler.config", SimpleNamespace(cache_enabled=False)):
        chunks = [chunk async for chunk in handler._handle_image_generation(
            SimpleNamespace(id=7, at="unused", user_paygate_tier="PAYGATE_TIER_ONE", image_concurrency=1),
            "project", MODEL_CONFIG["nano-banana-3-square-2k"], "sample", [], False,
            generation_result=result, response_state={})]
    assert chunks
    assert handler.flow_client.generate_image.await_args.kwargs["image_resolution"] == "2k"
    handler.flow_client.upsample_image.assert_not_awaited()


@pytest.mark.asyncio
async def test_responses_and_gemini_share_native_image_resolution_mapping():
    urls = [f"https://example.invalid/ref-{i}.png" for i in range(14)]
    payload = {"model": "nano-banana-3", "input": "sample", "images": urls,
               "generationConfig": {"imageConfig": {"imageSize": "2k", "aspectRatio": "21:9"}}}
    normalized = await routes._normalize_responses_image_request(payload)
    assert normalized.model == "nano-banana-3-ultrawide-2k"
    assert normalized.image_uris == urls
    payload["images"] = urls + ["https://example.invalid/too-many.png"]
    with pytest.raises(HTTPException) as exc:
        await routes._normalize_responses_image_request(payload)
    assert exc.value.status_code == 400
    gemini = GeminiGenerateContentRequest(contents=[{"parts": [{"text": "sample"}]}],
        generationConfig=payload["generationConfig"])
    normalized = await routes._normalize_gemini_request("nano-banana-3", gemini)
    assert normalized.model == "nano-banana-3-ultrawide-2k"


def test_legacy_openai_pixel_sizes_keep_original_aspect_mapping():
    request = ChatCompletionRequest(model="gemini-3.1-flash-image", size="1024x1280")
    assert resolve_model_name(request.model, request, MODEL_CONFIG) == "gemini-3.1-flash-image-three-four"
    request = ChatCompletionRequest(model="nano-banana-3", size="1024x1280")
    assert resolve_model_name(request.model, request, MODEL_CONFIG) == "nano-banana-3-four-five"


@pytest.mark.skipif(shutil.which("node") is None, reason="Node is required for test-page checks")
def test_test_page_selects_new_models_and_posts_image_parameters():
    html = (Path(__file__).parents[1] / "static/test.html").read_text(encoding="utf-8")
    source = "\n".join(re.findall(r"<script>(.*?)</script>", html, re.S)).split("// Auto-detect base URL")[0]
    harness = r'''
const vm = require('node:vm'), fs = require('node:fs'), assert = require('node:assert/strict');
const elements = new Map(), calls = [];
function el(id) {
  if (!elements.has(id)) elements.set(id, {value:'',style:{},children:[],textContent:'',
    classList:{toggle(){}},replaceChildren(...items){this.children=items;this.value=items[0]?.value||''},
    appendChild(item){this.children.push(item)}});
  return elements.get(id);
}
const context = vm.createContext({console,TextDecoder,Date,Option:function(label,value){this.value=value;this.text=label},
  document:{getElementById:el,querySelectorAll:()=>[],createElement:()=>el(Math.random())},
  alert:message=>{throw Error(message)},
  fetch:async(url,init)=>{calls.push({url,body:JSON.parse(init.body)});return {ok:true,body:{getReader:()=>({read:async()=>({done:true})})}}},
});
vm.runInContext(fs.readFileSync(0,'utf8'),context);
(async()=>{
  for (const model of ['nano-banana-3','nano-banana-2.1','nano-banana-2-lite']) {
    vm.runInContext(`selectModel(${JSON.stringify(model)})`,context);
    assert.equal(el('imageResolutionGroup').style.display,'block');
    assert.equal(el('imageUploadGroup').style.display,'block');
    const sizes=el('imageResolutionSelect').children.map(x=>x.value);
    assert(sizes.includes('1k')&&sizes.includes('2k'));
    if(model==='nano-banana-3')assert(!sizes.includes('4k'));
    el('baseUrl').value='http://test';el('apiKey').value='synthetic';el('promptInput').value='sample';
    el('aspectRatioSelect').value=model==='nano-banana-3'?'21:9':'1:1';el('imageResolutionSelect').value='2k';
    vm.runInContext("STATE.images=['data:image/png;base64,c3ludGhldGlj']",context);
    await vm.runInContext('generate()',context);
    const sent=calls.at(-1);
    assert.equal(sent.body.model,model);
    assert.equal(sent.body.generationConfig.imageConfig.imageSize,'2k');
    assert.equal(sent.body.generationConfig.imageConfig.aspectRatio,el('aspectRatioSelect').value);
    assert.equal(sent.body.messages[0].content[1].type,'image_url');
  }
  vm.runInContext("selectModel('veo_3_1_t2v_fast')",context);
  assert.equal(el('imageResolutionGroup').style.display,'none');
  assert.deepEqual(el('aspectRatioSelect').children.map(x=>x.value),['16:9','9:16']);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    subprocess.run([shutil.which("node"), "-e", harness], input=source, text=True,
                   encoding="utf-8", capture_output=True, check=True, timeout=10)
