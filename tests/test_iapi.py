import asyncio

import pytest

from src.iapi import IAPIResolution, MODEL_TIERS, resolve_iapi


def test_explicit_resolution_selection():
    for model, choices in MODEL_TIERS.items():
        assert resolve_iapi({"model": model})["model"] == next(iter(choices.values()))
        for resolution, target in choices.items():
            data = resolve_iapi({"model": model, "resolution": resolution.upper()})
            assert (data["model"], data["resolution"]) == (target, resolution)
        for extra in ({"resolution": "8k"}, {"upstream": "other"}, {"account_id": 1}):
            with pytest.raises(ValueError):
                resolve_iapi({"model": model, **extra})
    if "mj-v8.2" in MODEL_TIERS:
        with pytest.raises(ValueError):
            resolve_iapi({"model": "mj-v8.2", "n": 1})


def test_legacy_endpoint_is_untouched():
    scope = {"type": "http", "method": "POST", "path": "/v1/videos", "headers": []}

    async def original(request, receive, send):
        assert request is scope
        return "passed"

    assert asyncio.run(IAPIResolution(original)(scope, None, None)) == "passed"


@pytest.mark.parametrize(("language", "expected"), [
    ("", "Provide an accessible media URL."),
    ("zh-Hant", "請提供可存取的素材連結。"),
    ("zh;q=0,fr;q=0.8,en;q=0.5", "Fournissez une URL accessible."),
])
def test_opt_in_media_error(language, expected):
    import json

    scope = {"type": "http", "method": "POST", "path": "/v1/videos", "headers": [
        (b"x-iapi-mode", b"aggregate-v1"), (b"content-type", b"application/json"),
        (b"accept-language", language.encode())]}
    events = []

    async def receive():
        return {"type": "http.request", "body": json.dumps({"model": next(iter(MODEL_TIERS))}).encode()}

    async def original(request, receive, send):
        await send({"type": "http.response.start", "status": 400,
                    "headers": [(b"content-type", b"application/json"), (b"retry-after", b"20")]})
        await send({"type": "http.response.body", "body": b'{"detail":', "more_body": True})
        await send({"type": "http.response.body", "body": '"参考图片下载失败"}'.encode()})

    async def capture(message):
        events.append(message)

    asyncio.run(IAPIResolution(original)(scope, receive, capture))
    start, body = events
    assert start["status"] == 400 and dict(start["headers"])[b"retry-after"] == b"20"
    assert int(dict(start["headers"])[b"content-length"]) == len(body["body"])
    assert json.loads(body["body"]) == {"detail": expected}
