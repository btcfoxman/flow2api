import asyncio
import copy
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException
from src.api import routes
from src.core.models import ChatCompletionRequest
from src.core.flow_image_models import resolve_image_thinking_level
from src.services.generation_handler import MODEL_CONFIG, GenerationHandler
from src.services.flow_angular import build_image_rpc

@pytest.mark.parametrize("level,wire", [("low",2),("medium",3),("high",4)])
def test_explicit_level_reaches_native_wire(level,wire):
    assert resolve_image_thinking_level({"thinking_level":level},"nano-banana-3") == level
    _, payload = build_image_rpc({"clientContext":{"projectId":"p","recaptchaContext":{"token":"fixture"}},
        "mediaGenerationContext":{"batchId":"b"},"requests":[{
        "imageModelName":"BELUGA_THINKING_MED","thinkingLevel":level,
        "imageResolution":"2k","imageAspectRatio":"IMAGE_ASPECT_RATIO_SQUARE","seed":1,
        "structuredPrompt":{"parts":[{"text":"test"}]},"imageInputs":[]}]})
    assert payload[1][0][14] == wire

@pytest.mark.parametrize("body,model", [
    ({"thinking_level":"high"},"nano-banana-2-lite"),
    ({"thinking_level":"invalid"},"nano-banana-3"),
    ({"thinking_level":"low","thinkingLevel":"high"},"nano-banana-3"),
])
def test_invalid_options_do_not_silently_fallback(body,model):
    with pytest.raises(ValueError):
        resolve_image_thinking_level(body,model)

@pytest.mark.asyncio
async def test_openai_contents_and_responses_preserve_level():
    req = ChatCompletionRequest(model="nano-banana-3",contents=[{"parts":[{"text":"test"}]}],thinking_level="low")
    assert (await routes._normalize_openai_request(req)).image_thinking_level == "low"
    got = await routes._normalize_responses_image_request({"model":"nano-banana-3","input":"test",
        "thinking_level":"high","generationConfig":{"imageConfig":{"imageSize":"2k","aspectRatio":"1:1"}}})
    restored = routes._deserialize_normalized_generation_request(routes._serialize_normalized_generation_request(got))
    assert restored.image_thinking_level == "high"
    assert restored.model == "nano-banana-3-square-2k"

@pytest.mark.asyncio
async def test_thirty_concurrent_requests_keep_independent_levels():
    original = copy.deepcopy(MODEL_CONFIG)
    async def one(i):
        level = ("low","medium","high")[i%3]
        tier = ("1k","2k")[i%2]
        await asyncio.sleep(0)
        got = await routes._normalize_responses_image_request({"model":"nano-banana-3","input":"test",
            "thinking_level":level,"generationConfig":{"imageConfig":{"imageSize":tier,"aspectRatio":"1:1"}}})
        assert got.image_thinking_level == level
        assert got.model.endswith("-2k") == (tier == "2k")
    await asyncio.gather(*(one(i) for i in range(30)))
    assert MODEL_CONFIG == original

@pytest.mark.asyncio
async def test_handler_passes_level_and_native_tier_together():
    handler = GenerationHandler.__new__(GenerationHandler)
    handler.flow_client = SimpleNamespace(
        generate_image=AsyncMock(return_value=({"media":[{"name":"test","image":{"generatedImage":{"fifeUrl":"https://example.test/result"}}}]}, "batch", {})),
        upsample_image=AsyncMock())
    handler.db = SimpleNamespace()
    model_config = dict(MODEL_CONFIG["nano-banana-3-square-2k"],thinking_level="high")
    with patch("src.services.generation_handler.config",SimpleNamespace(cache_enabled=False)):
        chunks = [v async for v in handler._handle_image_generation(
            SimpleNamespace(id=7,at="fixture",user_paygate_tier="PAYGATE_TIER_ONE",image_concurrency=1),
            "project",model_config,"test",[],False,generation_result={},response_state={})]
    assert chunks
    assert handler.flow_client.generate_image.await_args.kwargs["thinking_level"] == "high"
    assert handler.flow_client.generate_image.await_args.kwargs["image_resolution"] == "2k"
