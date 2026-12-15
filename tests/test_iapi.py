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
