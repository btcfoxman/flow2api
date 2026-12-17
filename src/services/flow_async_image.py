"""Flow's Z9cAtf -> iFxMud image protocol, captured on 2026-12-17.

Only the three observed image models use this adapter. Public API formats and
legacy image upscaling are unchanged. Never infer success from HTTP 200 alone.
"""
import json
import re
from urllib.parse import urlsplit, urlunsplit

from .flow_angular import (
    AngularProtocolError, AngularSubmissionUncertain, build_image_rpc, verified_image_url,
)
from .flow_rpc_errors import decode_rpc_status

ASYNC_IMAGE_MODELS = frozenset({"BELUGA", "BELUGA_THINKING_MED", "HARBOR_SEAL"})


def requires_authenticated_image_download(url):
    if not verified_image_url(url, ""):
        return False
    return bool(re.fullmatch(r"lh[1-6]\.googleusercontent\.com", urlsplit(url).netloc))


def authenticated_image_url(url):
    if not requires_authenticated_image_download(url):
        raise AngularProtocolError("Unsupported Flow authenticated image URL")
    parsed = urlsplit(url)
    # The current frontend rewrites the CDN host to Flow and uses FIFE s0 for
    # original pixels. Direct unauthenticated CDN downloads return HTTP 403.
    path = parsed.path.rsplit("=", 1)[0] + "=s0"
    return urlunsplit(("https", "flow.google.com", path, parsed.query, ""))


def image_download_expression(url, timeout):
    parsed = urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "flow.google.com"
            or not parsed.path.startswith("/asb/") or parsed.fragment):
        raise AngularProtocolError("Unsupported Flow authenticated image download")
    args = json.dumps({"url": url, "timeout": int(timeout * 1000), "maxBytes": 64 * 1024 * 1024})
    return """(async () => {
      const args = ARGS;
      const source = new URL(args.url);
      if (location.origin !== 'https://flow.google.com' || source.origin !== location.origin ||
          !source.pathname.startsWith('/asb/')) return {error:'image_download_preflight'};
      const controller = new AbortController();
      const timer = setTimeout(() => controller.abort(), args.timeout);
      let length = 0, stage = 'headers';
      const started = performance.now();
      try {
        const response = await fetch(source.href, {credentials:'include', redirect:'error', signal:controller.signal});
        if (!response.ok) return {error:'image_download_rejected', status:response.status};
        const mime = (response.headers.get('content-type') || '').split(';')[0];
        if (!['image/png','image/jpeg','image/webp'].includes(mime)) return {error:'image_download_not_image'};
        if (Number(response.headers.get('content-length')) > args.maxBytes) return {error:'image_download_too_large'};
        const reader = response.body.getReader(), chunks = [];
        stage = 'body';
        while (true) {
          const {done, value} = await reader.read();
          if (done) break;
          length += value.length;
          if (length > args.maxBytes) { await reader.cancel(); return {error:'image_download_too_large'}; }
          chunks.push(value);
        }
        const blob = new Blob(chunks, {type:mime});
        stage = 'encoding';
        const base64 = await new Promise((resolve,reject) => {
          const r = new FileReader(); r.onerror = reject;
          r.onload = () => resolve(String(r.result).split(',')[1]); r.readAsDataURL(blob);
        });
        return {base64, mime, bytes:length};
      } catch (_) { return {error:'image_download_interrupted', stage, bytes:length,
          timedOut:controller.signal.aborted, elapsed_ms:Math.round(performance.now()-started)}; }
      finally { clearTimeout(timer); }
    })()""".replace("ARGS", args)


class AngularImageTaskFailed(AngularProtocolError):
    """A known, accepted image task reached a terminal failure; never relaunch."""
    accepted = True


def build_async_image_rpc(rest):
    _, legacy = build_image_rpc(rest)
    if legacy[1][0][5] not in ASYNC_IMAGE_MODELS:
        raise AngularProtocolError("Flow async image model is not verified")
    # Request entries are unchanged; the outer message no longer contains
    # ogiZ0b's useNewMedia field and its leading placeholder.
    return "Z9cAtf", [legacy[1], None, legacy[3], legacy[4]]


def _media_rows(payload):
    if not isinstance(payload, list) or not payload or not isinstance(payload[0], list):
        raise AngularProtocolError("Flow image task response is unrecognized")
    return payload[0]


def _state(row):
    try:
        state = row[5][8]
        code = state[0]
        if type(code) is not int or code not in range(1, 8):
            raise ValueError()
        return code, state
    except (IndexError, TypeError, ValueError):
        raise AngularProtocolError("Flow image task status is unrecognized") from None


def image_task_receipt(payload, *, project_id, token_id, batch_id):
    """Bind server-assigned IDs to the project and this submission's batch."""
    try:
        rows = _media_rows(payload)
        if len(rows) != 1 or not isinstance(payload[1], list):
            raise ValueError()
        row = rows[0]
        if (not isinstance(row, list) or len(row) < 7 or row[1] != project_id
                or not all(isinstance(row[i], str) and row[i] for i in (0, 2))
                or not isinstance(row[6], list) or not row[6]):
            raise ValueError()
        workflows = [w for w in payload[1] if isinstance(w, list) and len(w) > 4
                     and w[0] == row[2] and w[4] == project_id]
        if (len(workflows) != 1 or workflows[0][3][4] != row[0]
                or workflows[0][3][5] != batch_id):
            raise ValueError()
        _state(row)
    except (AngularProtocolError, IndexError, TypeError, ValueError):
        raise AngularSubmissionUncertain(
            "Flow image submission binding is unconfirmed; automatic resubmission is disabled",
            diagnostics={"stage": "image_submit", "rpc_id": "Z9cAtf"},
        ) from None
    return {"media_id": row[0], "workflow_id": row[2], "project_id": project_id,
            "token_id": token_id, "transport": "angular", "accepted": True}


def image_task_result(payload, receipt):
    """Return None while pending/URL not ready, or the existing image contract."""
    rows = _media_rows(payload)
    matching = [r for r in rows if isinstance(r, list) and r and r[0] == receipt["media_id"]]
    if not matching:
        # The batch lookup may briefly return an empty list after acceptance.
        return None
    if len(matching) != 1:
        raise AngularProtocolError("Flow image query contains duplicate media")
    row = matching[0]
    if (len(row) < 7 or row[1] != receipt["project_id"] or row[2] != receipt["workflow_id"]):
        raise AngularProtocolError("Flow image query binding does not match the accepted task")
    code, state = _state(row)
    if code in {4, 5, 7}:
        diagnostic = {"stage": "image_poll", "image_task": dict(receipt), "wire_status": code}
        detail = decode_rpc_status(state[1] if len(state) > 1 else None)
        if detail:
            diagnostic.update(detail)
        message = diagnostic.get("public_error") or (
            "Image generation cancelled" if code == 5 else "Image generation failed")
        raise AngularImageTaskFailed(message, diagnostics=diagnostic)
    if code != 3:
        return None
    try:
        url = row[6][0][13]
    except (IndexError, TypeError):
        return None
    if not url:
        return None
    if not verified_image_url(url, receipt["media_id"]):
        raise AngularProtocolError("Flow image result URL is unconfirmed")
    return {"media": [{"name": receipt["media_id"], "image": {"generatedImage": {"fifeUrl": url}}}],
            "transport": "angular", "image_task": dict(receipt)}
