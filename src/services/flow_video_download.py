"""Flow official video downloads, refreshed through the owning browser.

Resolve in the owning browser; transfer the verified signed file over HTTP/1.1.
Only reads completed media. Never submit generation or return private URLs.
"""
import asyncio
import json
import math
import re
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from .flow_angular import AngularProtocolError, verified_image_url, verified_video_download_url

MAX_VIDEO_BYTES = 512 * 1024 * 1024


def requires_flow_video_download(url):
    if verified_video_download_url(url):
        return True
    return (verified_image_url(url, "")
            and bool(re.fullmatch(r"lh[1-6]\.googleusercontent\.com", urlsplit(url).netloc)))


async def validate_video_file(path):
    """Require an actual local video stream, never an HTML error or poster."""
    process = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-protocol_whitelist", "file,pipe", "-select_streams", "v:0",
        "-show_entries", "stream=codec_type,width,height:format=duration,format_name", "-of", "json", str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=20)
        info = json.loads(stdout)
        stream = info["streams"][0]
        duration = float(info["format"]["duration"])
        if (process.returncode or stream.get("codec_type") != "video"
                or "mp4" not in info["format"].get("format_name", "").split(",")
                or not math.isfinite(duration) or duration <= 0
                or stream.get("width", 0) <= 0 or stream.get("height", 0) <= 0):
            raise ValueError()
        return {"width": stream["width"], "height": stream["height"], "duration": duration}
    except (ValueError, TypeError, KeyError, IndexError):
        raise AngularProtocolError("Flow downloaded result is not a complete video") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.communicate()


async def download_video_file(resolve, cache_dir, timeout=180, *, fallback_proxy_url=None):
    """Bounded direct/account/media fallback, with validator-checked resumption.

    Only the signed CDN file is fetched directly. Authentication and original-URL
    resolution remain in the owning account's browser and proxy. HTTP/1.1 avoids
    the observed slow HTTP/2 transfer/stream-cancellation path in curl-cffi.
    """
    directory = Path(cache_dir)
    directory.mkdir(parents=True, exist_ok=True)
    filename = uuid.uuid4().hex + ".mp4"
    destination = directory / filename
    temporary = destination.with_suffix(".download")
    diagnostic = {"stage": "video_download", "attempts": 0}
    started = time.monotonic()
    length, expected, validator = 0, 0, None
    # A single overall deadline includes retries, browser resolution and closing
    # HTTP streams. A slow route must not get another full 180-second budget.
    deadline = started + timeout

    def reset_partial():
        nonlocal length, expected, validator
        length, expected, validator = 0, 0, None
        diagnostic.pop("resumed_bytes", None)
        temporary.unlink(missing_ok=True)

    try:
        for resolution_attempt in range(2):
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                diagnostic["stage"] = "resolve_original"
                async with asyncio.timeout(min(35, remaining)):
                    binding = await resolve()
                if not verified_video_download_url(binding.get("url")):
                    raise AngularProtocolError("Flow video download URL is unrecognized")
            except Exception as exc:
                diagnostic["error_type"] = type(exc).__name__
                continue
            routes = [("direct", None)]
            for label, proxy in (("account_proxy", binding.get("proxy_url")), ("media_proxy", fallback_proxy_url)):
                if proxy and proxy not in [p for _, p in routes]:
                    routes.append((label, proxy))
            for route, proxy in routes:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                diagnostic.update(attempts=diagnostic["attempts"] + 1, route=route)
                headers = {"Accept": "video/mp4", "Referer": "https://flow.google.com/", "Accept-Encoding": "identity"}
                if binding.get("user_agent"):
                    headers["User-Agent"] = binding["user_agent"]
                if length and validator:
                    headers.update(Range=f"bytes={length}-", **{"If-Range": validator})
                else:
                    reset_partial()
                try:
                    # Leave time for alternative routes; preserve verified ranges
                    # so a timeout near the end never forces a full re-download.
                    # The verified 6.7 MB sample needs ~71 s over the faster
                    # direct route. Avoid cutting a healthy transfer at 60 s;
                    # the shared deadline still bounds every fallback together.
                    route_budget = min(90 if route == "direct" else 60, remaining)
                    async with asyncio.timeout(route_budget):
                        async with httpx.AsyncClient(trust_env=False, proxy=proxy, http2=False,
                                                     timeout=httpx.Timeout(min(15, route_budget), connect=min(5, route_budget))) as session:
                            diagnostic["stage"] = "download_headers"
                            async with session.stream("GET", binding["url"], headers=headers, follow_redirects=False) as response:
                                diagnostic["http_status"] = response.status_code
                                if response.status_code in (401, 403):
                                    # Refresh an expired signed URL in the owning browser.
                                    break
                                if response.status_code not in (200, 206):
                                    raise AngularProtocolError("Flow original video download rejected")
                                mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                                diagnostic["mime"] = mime if mime in {"video/mp4", "application/octet-stream", "image/jpeg", "text/html"} else "other"
                                if (mime not in {"video/mp4", "application/octet-stream"}
                                        or response.headers.get("content-encoding", "identity").lower() != "identity"):
                                    reset_partial()
                                    raise AngularProtocolError("Flow original video response is invalid")
                                etag = response.headers.get("etag")
                                etag = etag if etag and not etag.startswith("W/") else None
                                content_length = int(response.headers.get("content-length") or 0)
                                append = response.status_code == 206
                                if append:
                                    match = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", response.headers.get("content-range", ""))
                                    if (not length or not validator or not match or etag != validator
                                            or int(match[1]) != length or int(match[3]) != expected
                                            or int(match[2]) != expected - 1
                                            or (content_length and content_length != expected - length)):
                                        reset_partial()
                                        raise AngularProtocolError("Flow video resume response is invalid")
                                    diagnostic["resumed_bytes"] = length
                                else:
                                    # Range ignored or validator changed: replace, never append.
                                    reset_partial()
                                    expected, validator = content_length, etag
                                if expected > MAX_VIDEO_BYTES or expected < 0:
                                    reset_partial()
                                    raise AngularProtocolError("Flow video exceeds download limit")
                                diagnostic["stage"] = "download_body"
                                with temporary.open("ab" if append else "wb") as output:
                                    async for chunk in response.aiter_bytes():
                                        length += len(chunk)
                                        diagnostic["bytes"] = length
                                        if length > MAX_VIDEO_BYTES or (expected and length > expected):
                                            raise AngularProtocolError("Flow video exceeds download limit")
                                        output.write(chunk)
                                if not length or (expected and length != expected):
                                    raise AngularProtocolError("Flow video download is incomplete")
                    diagnostic["stage"] = "validate_video"
                    metadata = await validate_video_file(temporary)
                    temporary.replace(destination)
                    return {"filename": filename, "bytes": length, **metadata,
                            "route": route, "attempts": diagnostic["attempts"],
                            "resumed_bytes": diagnostic.get("resumed_bytes", 0),
                            "duration_ms": round((time.monotonic() - started) * 1000)}
                except Exception as exc:
                    diagnostic["error_type"] = type(exc).__name__
                    if (diagnostic["stage"] == "validate_video" or not validator or not expected
                            or length >= expected):
                        reset_partial()
        diagnostic["duration_ms"] = round((time.monotonic() - started) * 1000)
        raise AngularProtocolError("Flow video generated but authenticated download failed", diagnostics=diagnostic) from None
    finally:
        temporary.unlink(missing_ok=True)
