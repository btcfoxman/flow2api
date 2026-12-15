"""Explicit opt-in for aggregate resolution routing. Authentication stays on the route."""
import json

from starlette.requests import Request
from starlette.responses import JSONResponse

MODEL_TIERS = {
    "omni-flash-1.2": {
        "720p": "omni-flash-1.2"
    }
}
PATHS = {
    "/v1/videos", "/api/videos/generate",
    "/v1/responses", "/v1/images/edits", "/v1/images/generations",
}


def resolve_iapi(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("model"), str):
        raise ValueError
    name = payload["model"]
    choices = MODEL_TIERS.get(name)
    if not choices or any(k in payload for k in ("upstream", "account_id", "channel", "parameters", "metadata", "tools")):
        raise ValueError
    tier = str(payload.get("resolution", next(iter(choices)))).lower()
    if name == "minimax-h3" and tier == "1440p":
        tier = "2k"
    if tier not in choices:
        raise ValueError
    if name == "mj-v8.2":
        payload.setdefault("n", 4)
        if type(payload["n"]) is not int or payload["n"] != 4:
            raise ValueError
    return {**payload, "model": choices[tier], "resolution": tier}


class IAPIResolution:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] != "POST"
                or scope["path"] not in PATHS
                or (b"x-iapi-mode", b"aggregate-v1") not in scope["headers"]):
            return await self.app(scope, receive, send)
        req = Request(scope, receive)
        try:
            if req.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                raise ValueError
            raw = bytearray()
            async for chunk in req.stream():
                if len(raw) + len(chunk) > 32 * 1024 * 1024:
                    raise ValueError
                raw.extend(chunk)
            data = resolve_iapi(json.loads(raw))
            body = json.dumps(data, allow_nan=False).encode()
        except (ValueError, RecursionError):
            return await JSONResponse({"error": {"code": "invalid_spec",
                                       "message": "Unsupported model or resolution"}}, 422)(scope, receive, send)
        headers = [(k, v) for k, v in scope["headers"] if k not in (b"content-length", b"transfer-encoding")]
        headers.append((b"content-length", str(len(body)).encode()))
        pending = True

        async def replay():
            nonlocal pending
            if not pending:
                return await receive()
            pending = False
            return {"type": "http.request", "body": body, "more_body": False}

        await self.app({**scope, "headers": headers}, replay, send)
