"""Flow official video downloads, refreshed through the owning browser.

Resolve in the owning browser; download through that same account's egress.
Only reads completed media. Never submit generation or return private URLs.
"""
import asyncio
import json
import math
import re
import uuid
from pathlib import Path
from urllib.parse import urlsplit

from curl_cffi.requests import AsyncSession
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


async def download_video_file(resolve, cache_dir, timeout=180):
    """Resolve fresh signed URLs and stream to a private partial file, at most twice."""
    directory = Path(cache_dir)
    directory.mkdir(parents=True, exist_ok=True)
    filename = uuid.uuid4().hex + ".mp4"
    destination = directory / filename
    temporary = destination.with_suffix(".download")
    diagnostic = {"stage": "video_download", "attempts": 0}
    try:
        for attempt in range(2):
            diagnostic["attempts"] = attempt + 1
            try:
                diagnostic["stage"] = "resolve_original"
                binding = await resolve()
                if not verified_video_download_url(binding.get("url")):
                    raise AngularProtocolError("Flow video download URL is unrecognized")
                headers = {"Accept": "video/mp4", "Referer": "https://flow.google.com/"}
                if binding.get("user_agent"):
                    headers["User-Agent"] = binding["user_agent"]
                async with asyncio.timeout(timeout):
                    async with AsyncSession(trust_env=False) as session:
                        diagnostic["stage"] = "download_headers"
                        async with session.stream("GET", binding["url"], proxy=binding.get("proxy_url"),
                                                  headers=headers, timeout=timeout, allow_redirects=False,
                                                  impersonate="chrome120") as response:
                            diagnostic["http_status"] = response.status_code
                            if response.status_code != 200:
                                raise AngularProtocolError("Flow original video download rejected")
                            mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                            expected = int(response.headers.get("content-length") or 0)
                            diagnostic["mime"] = mime if mime in {"video/mp4", "application/octet-stream", "image/jpeg", "text/html"} else "other"
                            if mime not in {"video/mp4", "application/octet-stream"} or expected > MAX_VIDEO_BYTES or expected < 0:
                                raise AngularProtocolError("Flow original video response is invalid")
                            length = 0
                            diagnostic["stage"] = "download_body"
                            with temporary.open("wb") as output:
                                async for chunk in response.aiter_content():
                                    length += len(chunk)
                                    diagnostic["bytes"] = length
                                    if length > MAX_VIDEO_BYTES:
                                        raise AngularProtocolError("Flow video exceeds download limit")
                                    output.write(chunk)
                            if not length or (expected and length != expected):
                                raise AngularProtocolError("Flow video download is incomplete")
                diagnostic["stage"] = "validate_video"
                metadata = await validate_video_file(temporary)
                temporary.replace(destination)
                return {"filename": filename, "bytes": length, **metadata}
            except Exception as exc:
                diagnostic["error_type"] = type(exc).__name__
                temporary.unlink(missing_ok=True)
                if attempt == 0:
                    await asyncio.sleep(1)
        raise AngularProtocolError("Flow video generated but authenticated download failed", diagnostics=diagnostic) from None
    finally:
        temporary.unlink(missing_ok=True)
