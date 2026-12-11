from ..core.flow_image_models import resolve_image_thinking_level
"""API routes for OpenAI-compatible and Gemini generateContent endpoints."""

from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Set
import asyncio
import base64
import json
import mimetypes
import os
import re
import time
import uuid
from urllib.parse import unquote, urlparse

from curl_cffi.requests import AsyncSession
from curl_cffi import CurlOpt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import AliasChoices, BaseModel, Field

from ..core.auth import AuthManager, verify_api_key_flexible
from ..core.config import config
from ..core.async_queue import (
    AsyncQueueDeferred, AsyncQueueExpired, QUEUE_TIMEOUT_MESSAGE, QUEUE_SUBMISSION_UNCERTAIN_MESSAGE,
    can_defer_queued_submission, queue_submission_guard,
)
from ..core.logger import debug_logger
from ..core.media_errors import (
    sanitize_public_error_message,
)
from ..core.model_resolver import extract_generation_params, get_base_model_aliases, resolve_model_name
from ..core.models import (
    ChatCompletionRequest,
    ChatMessage,
    GeminiContent,
    GeminiGenerateContentRequest,
    Task,
)
from ..services.generation_handler import (
    MODEL_CONFIG,
    GenerationHandler,
    _validate_reference_video_duration,
    video_credit_reservation,
)
from ..services.browser_captcha_extension import ExtensionCaptchaService
from ..services.image_preparation import upload_ordered
from ..services.model_capabilities import (
    log_capability_rejection, supports_flow_model, transport_enabled, uses_flow_only_protocol,
)

router = APIRouter()

MARKDOWN_IMAGE_RE = re.compile(r"!\[.*?\]\((.*?)\)")
HTML_VIDEO_RE = re.compile(r"<video[^>]+src=['\"](.*?)['\"]", re.IGNORECASE)
DATA_URL_RE = re.compile(r"^data:(?P<mime>[^;]+);base64,(?P<data>.+)$", re.DOTALL)
MEDIA_PROMPT_TOOL_BLOCK_RE = re.compile(r"<tools>.*?</tools>", re.IGNORECASE | re.DOTALL)
MEDIA_SYSTEM_INSTRUCTION_MARKERS = (
    "<tools>",
    "</tools>",
    "function calling ai model",
    "function signatures",
    "\"$schema\"",
    "\"additionalproperties\"",
)
VIDEO_IMAGE_PAYLOAD_KEYS = [
    "input_reference",
    "image",
    "image_url",
    "images",
    "image_urls",
    "reference_image",
    "reference_image_url",
    "reference_images",
    "reference_image_urls",
]
VIDEO_VIDEO_PAYLOAD_KEYS = [
    "video_url",
    "video_urls",
    "videos",
    "reference_video",
    "reference_video_url",
]
IMAGE_RESPONSE_WORKER: Optional[asyncio.Task] = None
IMAGE_RESPONSE_WAKE_EVENT: Optional[asyncio.Event] = None
IMAGE_RESPONSE_REQUEST_MAX_BYTES = 128 * 1024
IMAGE_RESPONSE_MAX_REFERENCES = 8
ROUTE_BACKGROUND_TASKS: Set[asyncio.Task] = set()
ASYNC_TASK_QUEUE_WORKER: Optional[asyncio.Task] = None
ASYNC_TASK_QUEUE_WAKE_EVENT: Optional[asyncio.Event] = None
ASYNC_TASK_QUEUE_RETRY_SECONDS = 2.0
ASYNC_TASK_QUEUE_UNUSUAL_ACTIVITY_MAX_ATTEMPTS = 3
REMOTE_MEDIA_DOWNLOAD_MAX_ATTEMPTS = 3
REMOTE_MEDIA_DOWNLOAD_RETRY_DELAYS = (0.5, 1.0)
IMAGE_LOAD_FAILURE_MESSAGE = "参考图片下载失败，请确认素材链接有效且可公开访问，或稍后重试"
VIDEO_LOAD_FAILURE_MESSAGE = "参考视频下载失败，请确认素材链接有效且可公开访问，或稍后重试"


def _spawn_route_background_task(coro: Any) -> asyncio.Task:
    """Keep fire-and-forget route work alive until it reaches a terminal state."""
    task = asyncio.create_task(coro)
    ROUTE_BACKGROUND_TASKS.add(task)
    task.add_done_callback(ROUTE_BACKGROUND_TASKS.discard)
    return task


MEDIA_PROMPT_PREAMBLE_PATTERNS = (
    re.compile(r"^you are a function calling ai model\.?$", re.IGNORECASE),
    re.compile(
        r"^you are provided with function signatures within .* xml tags\.?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^you may call one or more functions to assist with the user query\.?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^don't make assumptions about what values to plug into functions\.?$",
        re.IGNORECASE,
    ),
    re.compile(r"^here are the available tools:.*$", re.IGNORECASE),
)
GEMINI_STATUS_MAP = {
    400: "INVALID_ARGUMENT",
    401: "UNAUTHENTICATED",
    403: "PERMISSION_DENIED",
    404: "NOT_FOUND",
    409: "ABORTED",
    429: "RESOURCE_EXHAUSTED",
    500: "INTERNAL",
    502: "UNAVAILABLE",
    503: "UNAVAILABLE",
    504: "DEADLINE_EXCEEDED",
}

# Dependency injection will be set up in main.py
generation_handler: GenerationHandler = None


@dataclass
class NormalizedGenerationRequest:
    """Internal request shape shared by OpenAI and Gemini entrypoints."""

    model: str
    prompt: str
    images: List[bytes]
    messages: Optional[List[ChatMessage]] = None
    video_media_id: Optional[str] = None
    video_bytes: Optional[bytes] = None
    video_mime_type: Optional[str] = None
    video_file_name: Optional[str] = None
    aspect_ratio_override: Optional[str] = None
    image_thinking_level: Optional[str] = None
    watermark: bool = False
    image_uris: Optional[List[str]] = None


class WatermarkRemovalRequest(BaseModel):
    source_url: str = Field(
        min_length=1,
        max_length=4096,
        validation_alias=AliasChoices("source_url", "video_url"),
    )


class WatermarkRemovalResponse(BaseModel):
    id: str
    object: str = "video.watermark_removal"
    status: str = "completed"
    source_url: str
    video_url: str


def set_generation_handler(handler: GenerationHandler):
    """Set generation handler instance."""
    global generation_handler
    generation_handler = handler


async def start_async_task_queue() -> None:
    """Start bounded FIFO dispatchers and recover interrupted queue claims."""
    global ASYNC_TASK_QUEUE_WORKER, ASYNC_TASK_QUEUE_WAKE_EVENT
    if ASYNC_TASK_QUEUE_WORKER is not None and not ASYNC_TASK_QUEUE_WORKER.done():
        if ASYNC_TASK_QUEUE_WAKE_EVENT is not None:
            ASYNC_TASK_QUEUE_WAKE_EVENT.set()
        return

    handler = _ensure_generation_handler()
    recovered = await handler.db.reset_submitting_async_tasks()
    if recovered:
        debug_logger.log_warning(
            f"[ASYNC QUEUE] Recovered {recovered} interrupted submission(s)"
        )
    ASYNC_TASK_QUEUE_WAKE_EVENT = asyncio.Event()
    worker_count = _async_task_queue_dispatch_concurrency()
    debug_logger.log_info(
        f"[ASYNC QUEUE] Starting {worker_count} ordered dispatcher(s)"
    )
    ASYNC_TASK_QUEUE_WORKER = _spawn_route_background_task(
        _run_async_task_queue_workers(worker_count)
    )
    await start_image_response_queue()


async def stop_async_task_queue() -> None:
    """Stop the FIFO dispatcher during application shutdown."""
    global ASYNC_TASK_QUEUE_WORKER, ASYNC_TASK_QUEUE_WAKE_EVENT
    worker = ASYNC_TASK_QUEUE_WORKER
    ASYNC_TASK_QUEUE_WORKER = None
    if ASYNC_TASK_QUEUE_WAKE_EVENT is not None:
        ASYNC_TASK_QUEUE_WAKE_EVENT.set()
    if worker is not None and not worker.done():
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
    ASYNC_TASK_QUEUE_WAKE_EVENT = None
    await stop_image_response_queue()


def _image_response_queue_capacity() -> int:
    try:
        return max(1, min(1000, int(os.getenv("FLOW_IMAGE_RESPONSE_QUEUE_CAPACITY", "100"))))
    except ValueError:
        return 100


def _image_response_worker_count() -> int:
    try:
        return max(1, min(30, int(os.getenv("FLOW_IMAGE_RESPONSE_WORKERS", "1"))))
    except ValueError:
        return 1


async def start_image_response_queue() -> None:
    global IMAGE_RESPONSE_WORKER, IMAGE_RESPONSE_WAKE_EVENT
    if IMAGE_RESPONSE_WORKER is not None and not IMAGE_RESPONSE_WORKER.done():
        IMAGE_RESPONSE_WAKE_EVENT.set()
        return
    handler = _ensure_generation_handler()
    recovered = await handler.db.fail_interrupted_image_response_tasks()
    await handler.db.prune_image_response_tasks()
    if recovered:
        debug_logger.log_warning(
            f"[RESPONSES IMAGE] Marked {recovered} interrupted task(s) as uncertain"
        )
    IMAGE_RESPONSE_WAKE_EVENT = asyncio.Event()
    IMAGE_RESPONSE_WORKER = _spawn_route_background_task(
        _run_image_response_workers(_image_response_worker_count())
    )


async def stop_image_response_queue() -> None:
    global IMAGE_RESPONSE_WORKER, IMAGE_RESPONSE_WAKE_EVENT
    worker = IMAGE_RESPONSE_WORKER
    IMAGE_RESPONSE_WORKER = None
    if IMAGE_RESPONSE_WAKE_EVENT is not None:
        IMAGE_RESPONSE_WAKE_EVENT.set()
    if worker is not None and not worker.done():
        worker.cancel()
        try:
            await worker
        except asyncio.CancelledError:
            pass
    IMAGE_RESPONSE_WAKE_EVENT = None


async def _run_image_response_workers(count: int) -> None:
    await asyncio.gather(*(_run_image_response_worker() for _ in range(count)))


async def _run_image_response_worker() -> None:
    handler = _ensure_generation_handler()
    while True:
        try:
            item = await handler.db.claim_next_image_response_task()
            if item is not None:
                await _run_async_image_response_task(item)
                continue
            event = IMAGE_RESPONSE_WAKE_EVENT
            if event is None:
                return
            try:
                await asyncio.wait_for(event.wait(), timeout=2.0)
            except asyncio.TimeoutError:
                pass
            event.clear()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            debug_logger.log_error(
                f"[RESPONSES IMAGE] Queue worker failed: {type(exc).__name__}: {exc}"
            )
            await asyncio.sleep(2.0)


def _notify_async_task_queue() -> None:
    event = ASYNC_TASK_QUEUE_WAKE_EVENT
    if event is not None:
        event.set()


def _async_task_queue_dispatch_concurrency() -> int:
    """Reuse the existing global video launch limit as the queue safety cap."""
    try:
        configured_limit = int(config.flow_video_launch_soft_limit)
    except (TypeError, ValueError):
        configured_limit = 1
    if configured_limit <= 0:
        configured_limit = 2
    return max(1, min(30, configured_limit))


def _ensure_generation_handler() -> GenerationHandler:
    if generation_handler is None:
        raise HTTPException(status_code=500, detail="Generation handler not initialized")
    return generation_handler


def _build_model_description(model_config: Dict[str, Any]) -> str:
    """Build a human-readable description for model listing endpoints."""
    description = f"{model_config['type'].capitalize()} generation"
    if model_config.get("model_key", "").startswith("macaron_cookie_"):
        return f"Omni 1.2 Flash - {model_config['model_key']}"
    if model_config["type"] == "image":
        description += f" - {model_config['model_name']}"
    else:
        description += f" - {model_config['model_key']}"
    return description


def _get_openai_model_catalog(*, flow_only: bool = False) -> List[Dict[str, str]]:
    """Collect OpenAI-compatible model list entries."""
    aliases = ([{"id": "omni-flash-1.2", "description": "Omni 1.2 Flash 720p; 4–15s text/reference, 4–10s first/last frames"}]
               if config.captcha_method == "native_cdp" else [])
    return aliases + [
        {
            "id": model_id,
            "description": _build_model_description(model_config),
        }
        for model_id, model_config in MODEL_CONFIG.items()
        if (not flow_only or supports_flow_model(model_config))
        and transport_enabled(model_config)
    ]


def _get_model_alias_catalog(*, flow_only: bool = False) -> Dict[str, str]:
    aliases = get_base_model_aliases()
    result = {}
    for alias, description in aliases.items():
        resolved = resolve_model_name(alias, model_config=MODEL_CONFIG)
        model_config = MODEL_CONFIG.get(resolved)
        if model_config and transport_enabled(model_config) and (not flow_only or supports_flow_model(model_config)):
            result[alias] = description
    return result


def _get_gemini_model_catalog(*, flow_only: bool = False) -> Dict[str, str]:
    """Collect Gemini-compatible model metadata for /models endpoints."""
    catalog: Dict[str, str] = {}

    for alias_id, description in _get_model_alias_catalog(flow_only=flow_only).items():
        catalog[alias_id] = description

    for model in _get_openai_model_catalog(flow_only=flow_only):
        catalog.setdefault(model["id"], model["description"])

    return catalog


def _build_gemini_model_resource(model_id: str, description: str) -> Dict[str, Any]:
    """Build a Gemini-compatible model resource payload."""
    return {
        "name": f"models/{model_id}",
        "displayName": model_id,
        "description": description,
        "version": "flow2api",
        "inputTokenLimit": 0,
        "outputTokenLimit": 0,
        "supportedGenerationMethods": [
            "generateContent",
            "streamGenerateContent",
        ],
    }


def _decode_data_url(data_url: str) -> tuple[str, bytes]:
    match = DATA_URL_RE.match(data_url)
    if not match:
        raise HTTPException(status_code=400, detail="Invalid data URL")
    return match.group("mime"), base64.b64decode(match.group("data"))


def _detect_image_mime_type(image_bytes: bytes, fallback: str = "image/png") -> str:
    if image_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if image_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if image_bytes.startswith(b"GIF87a") or image_bytes.startswith(b"GIF89a"):
        return "image/gif"
    if image_bytes.startswith(b"RIFF") and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return fallback


def _guess_mime_type(uri: str, fallback: str) -> str:
    guessed, _ = mimetypes.guess_type(urlparse(uri).path)
    return guessed or fallback


def _remote_media_source_label(url: str) -> str:
    """Return a log-safe source label without paths, queries, or credentials."""
    try:
        return urlparse(url).hostname or "unknown"
    except Exception:
        return "unknown"


def _build_remote_media_headers(url: str, media_type: str) -> Dict[str, str]:
    if media_type == "video":
        accept = "video/mp4,video/*,*/*;q=0.8"
        accept_encoding = "identity;q=1, *;q=0"
    else:
        accept = "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8"
        accept_encoding = "gzip, deflate, br"

    headers = {
        "Accept": accept,
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Accept-Encoding": accept_encoding,
        "Connection": "keep-alive",
    }

    try:
        parsed = urlparse(url)
        hostname = (parsed.hostname or "").lower()
        port = parsed.port
    except (TypeError, ValueError):
        return headers

    google_media_hosts = {
        "labs.google",
        "google.com",
        "googleapis.com",
        "googleusercontent.com",
    }
    is_google_media_host = hostname in google_media_hosts or hostname.endswith(
        (".labs.google", ".google.com", ".googleapis.com", ".googleusercontent.com")
    )
    if is_google_media_host:
        headers["Referer"] = "https://labs.google/"
    elif parsed.scheme in {"http", "https"} and hostname:
        # Third-party material should not be sent with an unrelated Google referer.
        origin_host = f"[{hostname}]" if ":" in hostname else hostname
        default_port = 80 if parsed.scheme == "http" else 443
        origin_port = f":{port}" if port and port != default_port else ""
        headers["Referer"] = f"{parsed.scheme}://{origin_host}{origin_port}/"

    return headers


def _remote_media_payload_is_valid(response: Any, media_type: str) -> bool:
    content = response.content or b""
    if not content:
        return False

    content_type = (
        str(response.headers.get("content-type", ""))
        .split(";", 1)[0]
        .strip()
        .lower()
    )
    if content_type.startswith("text/") or content_type in {
        "application/json",
        "application/problem+json",
        "application/xml",
        "application/xhtml+xml",
    }:
        return False

    if media_type == "image":
        detected_type = _detect_image_mime_type(content, fallback="")
        return bool(detected_type or content_type.startswith("image/"))

    return True


def _remote_media_status_is_retryable(status_code: int) -> bool:
    # A newly created media URL can return 404 briefly while the object is
    # propagating. Retrying also gives another egress route a chance to work.
    return status_code in {404, 408, 425, 429} or 500 <= status_code <= 599


async def _resolve_remote_media_proxy_candidates(
    file_cache: Any,
    media_type: str,
) -> List[tuple[str, Optional[str]]]:
    """Reference media starts direct, then switches to configured proxy routes."""
    candidates: List[tuple[str, Optional[str]]] = [("direct", None)]
    preferred_proxy = None
    request_proxy = None

    try:
        if file_cache and hasattr(file_cache, "_resolve_download_proxy"):
            preferred_proxy = await file_cache._resolve_download_proxy(media_type)
    except Exception as exc:
        debug_logger.log_warning(
            f"[CONTEXT] Resolve {media_type} download proxy failed: {str(exc)}"
        )

    proxy_manager = getattr(file_cache, "proxy_manager", None) if file_cache else None
    try:
        if proxy_manager and hasattr(proxy_manager, "get_request_proxy_url"):
            request_proxy = await proxy_manager.get_request_proxy_url()
    except Exception as exc:
        debug_logger.log_warning(
            f"[CONTEXT] Resolve request proxy for {media_type} download failed: {str(exc)}"
        )

    if preferred_proxy:
        preferred_label = (
            "request_proxy" if preferred_proxy == request_proxy else "media_proxy"
        )
        candidates.append((preferred_label, preferred_proxy))
    if request_proxy and request_proxy != preferred_proxy:
        candidates.append(("request_proxy", request_proxy))
    return candidates


async def _download_remote_media_data(
    url: str,
    media_type: str,
    timeout: int,
    file_cache: Any,
) -> Optional[bytes]:
    candidates = await _resolve_remote_media_proxy_candidates(file_cache, media_type)
    attempt_candidates: List[tuple[str, Optional[str]]] = []
    while len(attempt_candidates) < REMOTE_MEDIA_DOWNLOAD_MAX_ATTEMPTS:
        attempt_candidates.extend(candidates)
    attempt_candidates = attempt_candidates[:REMOTE_MEDIA_DOWNLOAD_MAX_ATTEMPTS]

    source = _remote_media_source_label(url)
    headers = _build_remote_media_headers(url, media_type)

    for attempt_index, (route_label, proxy_url) in enumerate(attempt_candidates, start=1):
        started_at = time.monotonic()
        try:
            # Keep the direct candidate independent of process-wide proxy vars.
            async with AsyncSession(trust_env=False, curl_options={
                CurlOpt.LOW_SPEED_LIMIT: 16 * 1024, CurlOpt.LOW_SPEED_TIME: 5,
            }) as session:
                response = await session.get(
                    url,
                    timeout=(min(8, timeout), timeout),
                    proxy=proxy_url,
                    headers=headers,
                    allow_redirects=True,
                    impersonate="chrome120",
                    verify=False,
                )

            elapsed_ms = int((time.monotonic() - started_at) * 1000)
            status_code = int(response.status_code)
            if status_code == 200 and _remote_media_payload_is_valid(response, media_type):
                debug_logger.log_info(
                    f"[CONTEXT] {media_type} download succeeded: source={source}, "
                    f"route={route_label}, attempt={attempt_index}, "
                    f"bytes={len(response.content)}, elapsed_ms={elapsed_ms}"
                )
                return response.content

            invalid_payload = status_code == 200
            debug_logger.log_warning(
                f"[CONTEXT] {media_type} download failed: source={source}, "
                f"route={route_label}, attempt={attempt_index}, status={status_code}, "
                f"invalid_payload={invalid_payload}, elapsed_ms={elapsed_ms}"
            )
            if not invalid_payload and not _remote_media_status_is_retryable(status_code):
                # A 403 from one proxy does not prove the public URL is
                # inaccessible from the request proxy or direct route.
                alternative_route = any(
                    later_proxy != proxy_url
                    for _, later_proxy in attempt_candidates[attempt_index:]
                )
                if not alternative_route:
                    return None
                continue
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - started_at) * 1000)
            debug_logger.log_warning(
                f"[CONTEXT] {media_type} download exception: source={source}, "
                f"route={route_label}, attempt={attempt_index}, "
                f"error_type={type(exc).__name__}, elapsed_ms={elapsed_ms}"
            )

        if attempt_index < len(attempt_candidates):
            delay_index = min(
                attempt_index - 1,
                len(REMOTE_MEDIA_DOWNLOAD_RETRY_DELAYS) - 1,
            )
            await asyncio.sleep(REMOTE_MEDIA_DOWNLOAD_RETRY_DELAYS[delay_index])

    return None


async def retrieve_image_data(url: str) -> Optional[bytes]:
    """Read image bytes from local /tmp cache or remote URL."""
    file_cache = getattr(generation_handler, "file_cache", None)
    try:
        if "/tmp/" in url and file_cache:
            path = urlparse(url).path
            filename = path.split("/tmp/")[-1]
            local_file_path = file_cache.cache_dir / filename

            if local_file_path.exists() and local_file_path.is_file():
                data = local_file_path.read_bytes()
                if data:
                    return data
    except Exception as exc:
        debug_logger.log_warning(f"[CONTEXT] 本地缓存读取失败: {str(exc)}")

    async def download():
        return await _download_remote_media_data(url, "image", 60, file_cache)
    coordinator = getattr(file_cache, "reference_downloads", None)
    if coordinator is not None:
        return await coordinator.get((0, url), download)
    return await download()


async def retrieve_video_data(url: str) -> Optional[bytes]:
    """Read video bytes from local /tmp cache or remote URL."""
    file_cache = getattr(generation_handler, "file_cache", None)
    try:
        if "/tmp/" in url and file_cache:
            path = urlparse(url).path
            filename = path.split("/tmp/")[-1]
            local_file_path = file_cache.cache_dir / filename

            if local_file_path.exists() and local_file_path.is_file():
                data = local_file_path.read_bytes()
                if data:
                    return data
    except Exception as exc:
        debug_logger.log_warning(f"[CONTEXT] local video cache read failed: {str(exc)}")

    return await _download_remote_media_data(url, "video", 120, file_cache)


async def _load_image_bytes_from_uri(uri: str) -> bytes:
    if not uri:
        raise HTTPException(status_code=400, detail="Image URI cannot be empty")

    if uri.startswith("data:image"):
        _, image_bytes = _decode_data_url(uri)
        return image_bytes

    if uri.startswith("http://") or uri.startswith("https://") or "/tmp/" in uri:
        image_bytes = await retrieve_image_data(uri)
        if image_bytes:
            return image_bytes
        raise HTTPException(status_code=400, detail=IMAGE_LOAD_FAILURE_MESSAGE)

    raise HTTPException(status_code=400, detail="不支持的参考图片地址格式")


async def _load_reference_images(sources: List[Any]) -> List[bytes]:
    async def load(source):
        return source if isinstance(source, bytes) else await _load_image_bytes_from_uri(source)
    return await upload_ordered(sources, load, config.image_download_concurrency)


async def _load_video_bytes_from_uri(uri: str) -> tuple[bytes, str, str]:
    if not uri:
        raise HTTPException(status_code=400, detail="Video URI cannot be empty")

    if uri.startswith("data:"):
        mime_type, video_bytes = _decode_data_url(uri)
        if not (mime_type.startswith("video/") or mime_type == "application/octet-stream"):
            raise HTTPException(status_code=400, detail=f"Unsupported video data URL mime type: {mime_type}")
        extension = mimetypes.guess_extension(mime_type) or ".mp4"
        return video_bytes, mime_type, f"upload{extension}"

    if uri.startswith("http://") or uri.startswith("https://") or "/tmp/" in uri:
        video_bytes = await retrieve_video_data(uri)
        if video_bytes:
            mime_type = _guess_mime_type(uri, "video/mp4")
            file_name = urlparse(uri).path.rsplit("/", 1)[-1] or "upload.mp4"
            return video_bytes, mime_type, file_name
        raise HTTPException(status_code=400, detail=VIDEO_LOAD_FAILURE_MESSAGE)

    raise HTTPException(status_code=400, detail="不支持的参考视频地址格式")


def _decode_video_payload(value: str) -> tuple[bytes, str, str]:
    if not value:
        raise HTTPException(status_code=400, detail="Video payload cannot be empty")

    if value.startswith("data:"):
        mime_type, video_bytes = _decode_data_url(value)
        if not (mime_type.startswith("video/") or mime_type == "application/octet-stream"):
            raise HTTPException(status_code=400, detail=f"Unsupported video mime type: {mime_type}")
        extension = mimetypes.guess_extension(mime_type) or ".mp4"
        return video_bytes, mime_type, f"upload{extension}"

    return base64.b64decode(value), "video/mp4", "upload.mp4"


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"true", "1", "yes", "y", "on"}:
        return True
    if text in {"false", "0", "no", "n", "off"}:
        return False
    return default


def _extract_url_value(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, dict):
        for key in ("url", "uri", "image_url", "video_url", "fileUri", "file_uri"):
            nested = _extract_url_value(value.get(key))
            if nested:
                return nested
    return None


def _collect_media_values(payload: Dict[str, Any], keys: List[str]) -> List[str]:
    values: List[str] = []

    def add(value: Any) -> None:
        if value is None:
            return
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return
            try:
                parsed = json.loads(stripped)
            except Exception:
                values.append(stripped)
                return
            add(parsed)
            return
        if isinstance(value, list):
            for item in value:
                add(item)
            return
        extracted = _extract_url_value(value)
        if extracted:
            values.append(extracted)

    for key in keys:
        add(payload.get(key))
    return values


def _parse_jsonish_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    text = value.strip()
    if not text or text[0] not in "[{":
        return value
    try:
        return json.loads(text)
    except Exception:
        return value


def _append_video_payload_media_items(
    payload: Dict[str, Any], content: List[Dict[str, Any]]
) -> None:
    for image_url in _collect_media_values(payload, VIDEO_IMAGE_PAYLOAD_KEYS):
        content.append({"type": "image_url", "image_url": {"url": image_url}})
    for video_url in _collect_media_values(payload, VIDEO_VIDEO_PAYLOAD_KEYS):
        content.append({"type": "video_url", "video_url": {"url": video_url}})


def _video_aspect_override_from_request(request: Any) -> Optional[str]:
    aspect_ratio, _ = extract_generation_params(request)
    if aspect_ratio == "landscape":
        return "VIDEO_ASPECT_RATIO_LANDSCAPE"
    if aspect_ratio == "portrait":
        return "VIDEO_ASPECT_RATIO_PORTRAIT"
    return None


def _coerce_gemini_contents(raw_contents: Optional[List[Any]]) -> List[GeminiContent]:
    contents: List[GeminiContent] = []
    for item in raw_contents or []:
        if isinstance(item, GeminiContent):
            contents.append(item)
        else:
            contents.append(GeminiContent.model_validate(item))
    return contents


def _extract_text_from_gemini_content(content: Optional[GeminiContent]) -> str:
    if content is None:
        return ""
    text_parts = [part.text.strip() for part in content.parts if part.text]
    return "\n".join(part for part in text_parts if part).strip()


def _should_ignore_media_system_instruction(system_instruction: str) -> bool:
    """Drop agent/tool scaffolding before sending media prompts upstream."""
    if not system_instruction:
        return False

    normalized = system_instruction.lower()
    if len(system_instruction) > 1200:
        return True

    return any(marker in normalized for marker in MEDIA_SYSTEM_INSTRUCTION_MARKERS)


def _sanitize_media_prompt(prompt: str) -> str:
    """Strip agent/tool scaffolding that image/video models cannot use."""
    if not prompt:
        return ""

    sanitized = MEDIA_PROMPT_TOOL_BLOCK_RE.sub(" ", prompt.strip())
    cleaned_lines: List[str] = []
    for raw_line in sanitized.splitlines():
        line = raw_line.strip()
        if not line:
            if cleaned_lines and cleaned_lines[-1] != "":
                cleaned_lines.append("")
            continue
        if any(pattern.fullmatch(line) for pattern in MEDIA_PROMPT_PREAMBLE_PATTERNS):
            continue
        cleaned_lines.append(line)

    sanitized = "\n".join(cleaned_lines).strip()
    sanitized = re.sub(r"\n{3,}", "\n\n", sanitized)
    return sanitized.strip()


async def _extract_prompt_and_images_from_openai_messages(
    messages: List[ChatMessage],
) -> tuple[str, List[bytes], Optional[str], Optional[bytes], Optional[str], Optional[str]]:
    """Extract prompt and media from OpenAI-compatible messages."""
    last_message = messages[-1]
    content = last_message.content
    prompt_parts: List[str] = []
    image_sources: List[str] = []
    video_media_id: Optional[str] = None
    video_bytes: Optional[bytes] = None
    video_mime_type: Optional[str] = None
    video_file_name: Optional[str] = None

    if isinstance(content, str):
        prompt_parts.append(content)
    elif isinstance(content, list):
        for item in content:
            item_type = item.get("type")
            if item_type == "text":
                text = item.get("text", "").strip()
                if text:
                    prompt_parts.append(text)
            elif item_type == "image_url":
                image_url = _extract_url_value(item.get("image_url")) or ""
                # extend://MEDIA_ID 用于视频续写
                if image_url.startswith("extend://"):
                    video_media_id = image_url[len("extend://"):]
                else:
                    image_sources.append(image_url)
            elif item_type == "video_url":
                video_url = _extract_url_value(item.get("video_url")) or ""
                if video_url.startswith("extend://"):
                    video_media_id = video_url[len("extend://"):]
                else:
                    video_bytes, video_mime_type, video_file_name = await _load_video_bytes_from_uri(video_url)

    prompt = "\n".join(part for part in prompt_parts if part).strip()
    images = await _load_reference_images(image_sources)
    return prompt, images, video_media_id, video_bytes, video_mime_type, video_file_name


async def _append_openai_reference_images(
    model: str,
    messages: List[ChatMessage],
    images: List[bytes],
) -> List[bytes]:
    model_config = MODEL_CONFIG.get(model)
    if not model_config or model_config["type"] != "image" or len(messages) <= 1:
        return images

    debug_logger.log_info(f"[CONTEXT] 开始查找历史参考图，消息数量: {len(messages)}")

    for msg in reversed(messages[:-1]):
        if msg.role == "assistant" and isinstance(msg.content, str):
            matches = MARKDOWN_IMAGE_RE.findall(msg.content)
            if not matches:
                continue

            for image_url in reversed(matches):
                if not image_url.startswith("http") and "/tmp/" not in image_url:
                    continue
                try:
                    downloaded_bytes = await retrieve_image_data(image_url)
                    if downloaded_bytes:
                        images.insert(0, downloaded_bytes)
                        debug_logger.log_info(
                            f"[CONTEXT] ✅ 添加历史参考图: {image_url}"
                        )
                        return images
                    debug_logger.log_warning(
                        f"[CONTEXT] 图片下载失败或为空，尝试下一个: {image_url}"
                    )
                except Exception as exc:
                    debug_logger.log_error(
                        f"[CONTEXT] 处理参考图时出错: {str(exc)}"
                    )
    return images


async def _extract_prompt_and_images_from_gemini_contents(
    contents: List[GeminiContent],
) -> tuple[str, List[bytes], Optional[bytes], Optional[str], Optional[str]]:
    if not contents:
        raise HTTPException(status_code=400, detail="contents cannot be empty")

    target_content = next(
        (content for content in reversed(contents) if (content.role or "user") == "user"),
        contents[-1],
    )

    prompt_parts: List[str] = []
    image_sources: List[Any] = []
    video_bytes: Optional[bytes] = None
    video_mime_type: Optional[str] = None
    video_file_name: Optional[str] = None

    for part in target_content.parts:
        if part.text:
            text = part.text.strip()
            if text:
                prompt_parts.append(text)
        elif part.inlineData is not None:
            mime_type = part.inlineData.mimeType.lower()
            if mime_type.startswith("image/"):
                image_sources.append(base64.b64decode(part.inlineData.data))
            elif mime_type.startswith("video/") or mime_type == "application/octet-stream":
                video_bytes = base64.b64decode(part.inlineData.data)
                video_mime_type = part.inlineData.mimeType
                extension = mimetypes.guess_extension(video_mime_type) or ".mp4"
                video_file_name = f"upload{extension}"
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported inlineData mime type: {part.inlineData.mimeType}",
                )
        elif part.fileData is not None:
            mime_type = (part.fileData.mimeType or "").lower()
            if not mime_type:
                mime_type = _guess_mime_type(part.fileData.fileUri, "").lower()
            if mime_type.startswith("video/") or mime_type == "application/octet-stream":
                video_bytes, video_mime_type, video_file_name = await _load_video_bytes_from_uri(part.fileData.fileUri)
            elif not mime_type or mime_type.startswith("image/"):
                image_sources.append(part.fileData.fileUri)
            else:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported fileData mime type: {part.fileData.mimeType}",
                )

    prompt = "\n".join(part for part in prompt_parts if part).strip()
    images = await _load_reference_images(image_sources)
    return prompt, images, video_bytes, video_mime_type, video_file_name


def _resolve_request_model(model: str, request: Any) -> str:
    try:
        resolved_model = resolve_model_name(model=model, request=request, model_config=MODEL_CONFIG)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    if resolved_model != model:
        debug_logger.log_info(f"[ROUTE] 模型名已转换: {model} → {resolved_model}")
    return resolved_model


def _get_request_base_url(request: Request) -> Optional[str]:
    """根据实际请求头推导对外可访问的基础地址。"""
    forwarded_proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip()
    forwarded_host = (request.headers.get("x-forwarded-host") or "").split(",")[0].strip()
    host = (forwarded_host or request.headers.get("host") or "").strip()

    if not host:
        return None

    proto = forwarded_proto or request.url.scheme or "http"
    return f"{proto}://{host}"


def _image_thinking_level(request, model):
    try:
        return resolve_image_thinking_level(request, model)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _normalize_openai_request(
    request: ChatCompletionRequest,
) -> NormalizedGenerationRequest:
    if request.model == "omni-flash-1.2":
        payload = request.model_dump(exclude_none=True)
        if request.messages:
            payload["content"] = request.messages[-1].content
        return await _normalize_omni12_create_payload(payload)
    if request.messages:
        (
            prompt,
            images,
            video_media_id,
            video_bytes,
            video_mime_type,
            video_file_name,
        ) = await _extract_prompt_and_images_from_openai_messages(
            request.messages
        )
        if request.image and not images:
            images.append(await _load_image_bytes_from_uri(request.image))
        if request.video and not video_media_id and video_bytes is None:
            video_bytes, video_mime_type, video_file_name = _decode_video_payload(request.video)
        model = _resolve_request_model(request.model, request)
        model_config = MODEL_CONFIG.get(model)
        if model_config and model_config.get("type") in {"image", "video"}:
            prompt = _sanitize_media_prompt(prompt)
        images = await _append_openai_reference_images(model, request.messages, images)
        return NormalizedGenerationRequest(
            model=model,
            prompt=prompt,
            images=images,
            messages=request.messages,
            video_media_id=video_media_id,
            video_bytes=video_bytes,
            video_mime_type=video_mime_type,
            video_file_name=video_file_name,
            aspect_ratio_override=_video_aspect_override_from_request(request),
            image_thinking_level=_image_thinking_level(request, request.model),
            watermark=_coerce_bool(getattr(request, "watermark", None), False),
        )

    if request.contents:
        gemini_request = GeminiGenerateContentRequest(
            contents=_coerce_gemini_contents(request.contents),
            generationConfig=request.generationConfig,
        )
        normalized = await _normalize_gemini_request(request.model, gemini_request)
        normalized.messages = request.messages
        normalized.image_thinking_level = _image_thinking_level(request, request.model)
        if request.video and not normalized.video_media_id and normalized.video_bytes is None:
            (
                normalized.video_bytes,
                normalized.video_mime_type,
                normalized.video_file_name,
            ) = _decode_video_payload(request.video)
        normalized.watermark = _coerce_bool(getattr(request, "watermark", None), False)
        return normalized

    raise HTTPException(status_code=400, detail="Messages or contents cannot be empty")


async def _normalize_gemini_request(
    model: str,
    request: GeminiGenerateContentRequest,
) -> NormalizedGenerationRequest:
    resolved_model = _resolve_request_model(model, request)
    prompt, images, video_bytes, video_mime_type, video_file_name = await _extract_prompt_and_images_from_gemini_contents(request.contents)
    system_instruction = _extract_text_from_gemini_content(request.systemInstruction)
    model_config = MODEL_CONFIG.get(resolved_model)
    media_model = bool(model_config and model_config.get("type") in {"image", "video"})

    if media_model:
        prompt = _sanitize_media_prompt(prompt)

    if system_instruction:
        if media_model and _should_ignore_media_system_instruction(system_instruction):
            debug_logger.log_warning(
                f"[GEMINI] 忽略媒体模型的 systemInstruction: model={resolved_model}, len={len(system_instruction)}"
            )
        else:
            if media_model:
                system_instruction = _sanitize_media_prompt(system_instruction)
            prompt = f"{system_instruction}\n\n{prompt}".strip()

    return NormalizedGenerationRequest(
        model=resolved_model,
        prompt=prompt,
        images=images,
        video_bytes=video_bytes,
        video_mime_type=video_mime_type,
        video_file_name=video_file_name,
        aspect_ratio_override=_video_aspect_override_from_request(request),
        image_thinking_level=_image_thinking_level(request, str(getattr(request, "model", "") or model)),
        watermark=_coerce_bool(getattr(request, "watermark", None), False),
    )


async def _read_request_payload(raw_request: Request) -> Dict[str, Any]:
    content_type = (raw_request.headers.get("content-type") or "").lower()
    if "application/x-www-form-urlencoded" in content_type or "multipart/form-data" in content_type:
        form = await raw_request.form()
        return {key: value for key, value in form.items()}

    raw_body = await raw_request.body()
    if not raw_body:
        return {}
    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid JSON body: {exc}")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Request body must be a JSON object")
    return payload


async def _normalize_omni12_create_payload(payload: Dict[str, Any]) -> NormalizedGenerationRequest:
    from ..core.omni12 import plan_request
    from ..services.video_probe import probe_video

    try:
        plan = plan_request(payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None
    video_bytes = video_mime_type = video_file_name = None
    if plan["videos"]:
        video_bytes, video_mime_type, video_file_name = await _load_video_bytes_from_uri(plan["videos"][0])
        try:
            # Reject unreadable media here; retiming belongs in the generation
            # worker so an async submit does not wait for an FFmpeg encode.
            await asyncio.to_thread(probe_video, video_bytes)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None
    images = await _load_reference_images(plan["images"])
    return NormalizedGenerationRequest(
        model=plan["model"], prompt=plan["prompt"], images=images,
        video_bytes=video_bytes, video_mime_type=video_mime_type, video_file_name=video_file_name,
        aspect_ratio_override=plan["aspect_ratio"], watermark=_coerce_bool(payload.get("watermark"), False),
    )


async def _normalize_video_create_payload(payload: Dict[str, Any]) -> NormalizedGenerationRequest:
    if payload.get("model") == "omni-flash-1.2":
        return await _normalize_omni12_create_payload(payload)
    if payload.get("messages") or payload.get("contents"):
        return await _normalize_openai_request(ChatCompletionRequest.model_validate(payload))

    model = str(payload.get("model") or "").strip()
    raw_content = _parse_jsonish_value(payload.get("content"))
    prompt = str(payload.get("prompt") or "").strip()
    if not prompt and isinstance(raw_content, str):
        prompt = raw_content.strip()
    if not model:
        raise HTTPException(status_code=400, detail="model is required")
    if not prompt and not isinstance(raw_content, (list, dict)):
        raise HTTPException(status_code=400, detail="prompt is required")

    if isinstance(raw_content, (list, dict)):
        content_items = list(raw_content) if isinstance(raw_content, list) else [raw_content]
        if prompt and not any(
            isinstance(item, dict) and item.get("type") == "text"
            for item in content_items
        ):
            content_items = [{"type": "text", "text": prompt}, *content_items]
        _append_video_payload_media_items(payload, content_items)
        request_payload = dict(payload)
        request_payload["model"] = model
        request_payload["messages"] = [
            {
                "role": "user",
                "content": content_items,
            }
        ]
        request = ChatCompletionRequest.model_validate(request_payload)
        return await _normalize_openai_request(request)

    content: List[Dict[str, Any]] = [{"type": "text", "text": prompt}]
    _append_video_payload_media_items(payload, content)

    request_payload = dict(payload)
    request_payload["model"] = model
    request_payload["messages"] = [
        {
            "role": "user",
            "content": content if len(content) > 1 else prompt,
        }
    ]
    request = ChatCompletionRequest.model_validate(request_payload)
    return await _normalize_openai_request(request)


def _to_seedance_task_status(status: Any) -> str:
    normalized = str(status or "").strip().lower()
    if normalized in {"completed", "success", "succeeded", "done", "finished"}:
        return "succeeded"
    if normalized in {"failed", "fail", "error", "cancelled", "canceled"}:
        return "failed"
    if normalized in {"processing", "in_progress", "running", "working"}:
        return "running"
    return "queued"


def _format_seedance_task_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    formatted: Dict[str, Any] = {
        "id": payload.get("id", ""),
        "status": _to_seedance_task_status(payload.get("status")),
    }
    for source_key, target_key in (
        ("model", "model"),
        ("created_at", "created_at"),
        ("completed_at", "updated_at"),
        ("progress", "progress"),
        ("queue_position", "queue_position"),
        ("queue_capacity", "queue_capacity"),
    ):
        if payload.get(source_key) is not None:
            formatted[target_key] = payload[source_key]
    content: Dict[str, Any] = {}
    if payload.get("video_url"):
        content["video_url"] = payload["video_url"]
    if content:
        formatted["content"] = content
    if payload.get("error") is not None:
        formatted["error"] = payload["error"]
    if payload.get("billing_usage") is not None:
        formatted["billing_usage"] = payload["billing_usage"]
    return formatted


async def _collect_non_stream_result(
    model: str,
    prompt: str,
    images: List[bytes],
    base_url_override: Optional[str] = None,
    video_media_id: Optional[str] = None,
    video_bytes: Optional[bytes] = None,
    video_mime_type: Optional[str] = None,
    video_file_name: Optional[str] = None,
    aspect_ratio_override: Optional[str] = None,
    watermark: bool = False,
    image_thinking_level: Optional[str] = None,
) -> str:
    handler = _ensure_generation_handler()
    result = None
    async for chunk in handler.handle_generation(
        model=model,
        prompt=prompt,
        images=images if images else None,
        stream=False,
        base_url_override=base_url_override,
        video_media_id=video_media_id,
        video_bytes=video_bytes,
        video_mime_type=video_mime_type,
        video_file_name=video_file_name,
        aspect_ratio_override=aspect_ratio_override,
        **({"image_thinking_level": image_thinking_level} if image_thinking_level else {}),
        watermark=watermark,
    ):
        result = chunk

    if result is None:
        raise HTTPException(status_code=500, detail="Generation failed: No response")

    return result


async def _collect_async_video_task_result(
    normalized: NormalizedGenerationRequest,
    base_url_override: Optional[str] = None,
) -> Dict[str, Any]:
    handler = _ensure_generation_handler()
    result = None
    async for chunk in handler.handle_generation(
        model=normalized.model,
        prompt=normalized.prompt,
        images=normalized.images if normalized.images else None,
        stream=False,
        base_url_override=base_url_override,
        video_media_id=normalized.video_media_id,
        video_bytes=normalized.video_bytes,
        video_mime_type=normalized.video_mime_type,
        video_file_name=normalized.video_file_name,
        aspect_ratio_override=normalized.aspect_ratio_override,
        **({"image_thinking_level": normalized.image_thinking_level} if normalized.image_thinking_level else {}),
        async_video_task=True,
        watermark=normalized.watermark,
    ):
        result = chunk

    if result is None:
        raise HTTPException(status_code=500, detail="Video task creation failed: No response")

    return _parse_handler_result(result)


def _video_model_response_name(model: str) -> str:
    model_config = MODEL_CONFIG.get(model, {})
    return str(model_config.get("model_key") or model)


def _new_deferred_video_task_id() -> str:
    return f"flow2api-submit-{uuid.uuid4().hex}"


def _extract_error_message(payload: Dict[str, Any]) -> str:
    error = payload.get("error")
    if isinstance(error, dict):
        message = error.get("message") or error.get("error") or error.get("detail")
        if message:
            return sanitize_public_error_message(message)
    if isinstance(error, str) and error.strip():
        return sanitize_public_error_message(error)
    message = payload.get("message") or payload.get("detail")
    if message:
        return sanitize_public_error_message(message)
    return "视频任务提交失败，请稍后重试"


def _extract_upstream_video_task_id(payload: Dict[str, Any]) -> Optional[str]:
    for key in ("id", "task_id"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _video_task_validation_error(
    normalized: NormalizedGenerationRequest,
) -> Optional[Dict[str, Any]]:
    model_config = MODEL_CONFIG.get(normalized.model, {})
    video_type = model_config.get("video_type")
    min_images = int(model_config.get("min_images") or 0)
    max_images = model_config.get("max_images")
    max_images = int(max_images) if max_images is not None else None
    image_count = len(normalized.images or [])
    has_video_input = bool(normalized.video_media_id or normalized.video_bytes)
    message: Optional[str] = None

    if video_type == "i2v":
        if image_count < min_images or (max_images is not None and image_count > max_images):
            message = f"❌ 首尾帧模型需要 {min_images}-{max_images} 张图片,当前提供了 {image_count} 张"
    elif video_type == "r2v":
        if image_count < min_images or (max_images is not None and image_count > max_images):
            message = f"❌ 多图视频模型需要 {min_images}-{max_images} 张参考图,当前提供了 {image_count} 张"
    elif video_type == "v2v":
        if not has_video_input:
            message = "❌ 视频编辑模型需要提供参考视频"
        elif image_count < min_images or (max_images is not None and image_count > max_images):
            message = f"❌ 视频编辑模型需要 {min_images}-{max_images} 张参考图,当前提供了 {image_count} 张"
        elif normalized.video_bytes and not model_config.get("source_output_seconds"):
            try:
                _validate_reference_video_duration(normalized.video_bytes)
            except ValueError as exc:
                message = f"❌ {exc}"
    elif video_type == "extend" and not normalized.video_media_id:
        message = "❌ 视频续写需要提供源视频的 mediaGenerationId，请在 image_url 中传入 extend://VIDEO_MEDIA_ID"

    if not message:
        return None
    return {
        "error": {
            "message": message,
            "type": "invalid_request_error",
            "code": "generation_failed",
            "status_code": 400,
        }
    }


def _serialize_normalized_generation_request(
    normalized: NormalizedGenerationRequest,
) -> str:
    """Serialize downloaded media so queued work survives a process restart."""
    payload = {
        "model": normalized.model,
        "prompt": normalized.prompt,
        "images": [base64.b64encode(value).decode("ascii") for value in normalized.images],
        "video_media_id": normalized.video_media_id,
        "video_bytes": (
            base64.b64encode(normalized.video_bytes).decode("ascii")
            if normalized.video_bytes is not None
            else None
        ),
        "video_mime_type": normalized.video_mime_type,
        "video_file_name": normalized.video_file_name,
        "aspect_ratio_override": normalized.aspect_ratio_override,
        "image_thinking_level": normalized.image_thinking_level,
        "watermark": bool(normalized.watermark),
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _deserialize_normalized_generation_request(
    request_payload: str,
) -> NormalizedGenerationRequest:
    payload = json.loads(request_payload)
    if not isinstance(payload, dict):
        raise ValueError("queued request payload is not an object")
    encoded_images = payload.get("images") or []
    if not isinstance(encoded_images, list):
        raise ValueError("queued request images are invalid")
    video_payload = payload.get("video_bytes")
    return NormalizedGenerationRequest(
        model=str(payload.get("model") or ""),
        prompt=str(payload.get("prompt") or ""),
        images=[
            base64.b64decode(str(value), validate=True)
            for value in encoded_images
        ],
        video_media_id=payload.get("video_media_id"),
        video_bytes=(
            base64.b64decode(str(video_payload), validate=True)
            if video_payload is not None
            else None
        ),
        video_mime_type=payload.get("video_mime_type"),
        video_file_name=payload.get("video_file_name"),
        aspect_ratio_override=payload.get("aspect_ratio_override"),
        image_thinking_level=payload.get("image_thinking_level"),
        watermark=bool(payload.get("watermark", False)),
    )


async def _build_queued_video_task_payload(
    queue_item: Dict[str, Any],
) -> Dict[str, Any]:
    handler = _ensure_generation_handler()
    await handler.db.expire_async_tasks(queue_item["task_id"])
    queue_item = await handler.db.get_async_task(queue_item["task_id"]) or queue_item
    queue_status = str(queue_item.get("status") or "queued")
    # A claim alone is still waiting; only the atomic upstream admission ends
    # queue waiting. Admitted work is governed by the generation timeout.
    status = queue_status
    if queue_status == "submitting":
        status = "processing" if queue_item.get("submission_started_at") else "queued"
    payload: Dict[str, Any] = {
        "id": queue_item["task_id"],
        "object": "video",
        "status": status,
        "created_at": int(queue_item.get("created_at_epoch") or time.time()),
        "model": _video_model_response_name(str(queue_item.get("model") or "")),
        "progress": 100 if status == "failed" else 0,
        "queue_capacity": config.async_task_queue_capacity,
        "queue_expires_at": int(queue_item.get("expires_at") or 0),
    }
    if status == "queued":
        position = await handler.db.get_async_task_position(queue_item["task_id"])
        if position is not None:
            payload["queue_position"] = position
    if queue_status == "failed":
        payload["error"] = {
            "code": "QUEUE_TIMEOUT" if queue_item.get("last_error") == QUEUE_TIMEOUT_MESSAGE else "FAILED",
            "message": sanitize_public_error_message(
                queue_item.get("last_error") or "视频任务提交失败，请重新提交"
            ),
        }
    return payload


async def _create_deferred_async_video_task(
    normalized: NormalizedGenerationRequest,
    base_url_override: Optional[str] = None,
) -> Dict[str, Any]:
    handler = _ensure_generation_handler()
    from ..services.model_capabilities import model_transport_error
    capability_error = await model_transport_error(handler.db, MODEL_CONFIG.get(normalized.model, {}))
    if capability_error:
        log_capability_rejection(normalized.model, MODEL_CONFIG, stage="video_queue_entry")
        return capability_error
    local_task_id = _new_deferred_video_task_id()
    enqueued = await handler.db.enqueue_async_task(
        task_id=local_task_id,
        task_type="video",
        model=normalized.model,
        prompt=normalized.prompt,
        request_payload=_serialize_normalized_generation_request(normalized),
        base_url_override=base_url_override,
        capacity=config.async_task_queue_capacity,
        timeout_seconds=config.video_timeout,
    )
    if enqueued is None:
        return {
            "error": {
                "message": "异步任务排队池已满，请稍后重试。",
                "type": "rate_limit_error",
                "code": "task_queue_full",
                "status_code": 429,
            }
        }

    _notify_async_task_queue()
    return {
        "id": local_task_id,
        "object": "video",
        "status": "queued",
        "created_at": int(time.time()),
        "model": _video_model_response_name(normalized.model),
        "progress": 0,
        "queue_position": enqueued["position"],
        "queue_capacity": enqueued["capacity"],
        "queue_expires_at": int(enqueued["expires_at"]),
    }


async def _run_async_task_queue_workers(worker_count: int) -> None:
    """Run a small dispatcher group while retaining FIFO claim order."""
    normalized_count = max(1, min(30, int(worker_count or 1)))
    workers = [
        asyncio.create_task(
            _run_async_task_queue_worker(
                max_submitting=normalized_count,
                worker_id=index + 1,
            )
        )
        for index in range(normalized_count)
    ]
    # Independent from submit workers: a stalled account refresh/preparation must
    # not prevent the rest of the waiting pool from reaching its deadline.
    workers.append(asyncio.create_task(_run_async_task_queue_expirer()))
    try:
        await asyncio.gather(*workers)
    finally:
        for worker in workers:
            if not worker.done():
                worker.cancel()
        await asyncio.gather(*workers, return_exceptions=True)


async def _run_async_task_queue_expirer() -> None:
    handler = _ensure_generation_handler()
    while True:
        try:
            await handler.db.expire_async_tasks()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            debug_logger.log_error(f"[ASYNC QUEUE] Expiration sweep failed: {type(exc).__name__}")
        await asyncio.sleep(ASYNC_TASK_QUEUE_RETRY_SECONDS)


async def _run_async_task_queue_worker(
    *,
    max_submitting: int = 1,
    worker_id: int = 1,
) -> None:
    """Dispatch persistent queue items in FIFO claim order."""
    handler = _ensure_generation_handler()
    while True:
        queue_item: Optional[Dict[str, Any]] = None
        try:
            event = ASYNC_TASK_QUEUE_WAKE_EVENT
            if event is not None:
                event.clear()
            queue_item = await handler.db.claim_next_async_task(
                "video",
                max_submitting=max_submitting,
            )
            if queue_item is None:
                if event is None:
                    await asyncio.sleep(ASYNC_TASK_QUEUE_RETRY_SECONDS)
                else:
                    try:
                        await asyncio.wait_for(
                            event.wait(),
                            timeout=ASYNC_TASK_QUEUE_RETRY_SECONDS,
                        )
                    except asyncio.TimeoutError:
                        pass
                continue

            retry_delay = await _process_async_video_queue_item(queue_item)
            if retry_delay > 0:
                await asyncio.sleep(retry_delay)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            debug_logger.log_error(
                f"[ASYNC QUEUE] Dispatcher {worker_id} error: {exc}"
            )
            if queue_item is not None:
                try:
                    current = await handler.db.get_async_task(queue_item["task_id"])
                    uncertain = bool(current and current.get("submission_started_at")
                                     and not current.get("upstream_task_id"))
                    await handler.db.update_async_task(
                        queue_item["task_id"],
                        status="failed" if uncertain else "queued",
                        last_error=QUEUE_SUBMISSION_UNCERTAIN_MESSAGE if uncertain else (str(exc) or exc.__class__.__name__),
                        retry_after_seconds=ASYNC_TASK_QUEUE_RETRY_SECONDS,
                        increment_attempt=True,
                        **({"request_payload": "{}"} if uncertain else {}),
                    )
                except Exception as recovery_exc:
                    debug_logger.log_error(
                        f"[ASYNC QUEUE] Unable to release queue claim "
                        f"task={queue_item.get('task_id')}: {recovery_exc}"
                    )
            await asyncio.sleep(ASYNC_TASK_QUEUE_RETRY_SECONDS)


async def _process_async_video_queue_item(queue_item: Dict[str, Any]) -> float:
    """Try to submit one claimed video item; return a retry delay in seconds."""
    handler = _ensure_generation_handler()
    local_task_id = str(queue_item["task_id"])
    await handler.db.expire_async_tasks(local_task_id)
    queue_item = await handler.db.get_async_task(local_task_id)
    if queue_item is None or queue_item["status"] == "failed":
        return 0.0
    try:
        normalized = _deserialize_normalized_generation_request(
            str(queue_item.get("request_payload") or "")
        )
    except Exception as exc:
        error_message = f"排队任务数据损坏，无法继续提交：{exc}"
        await handler.db.update_async_task(
            local_task_id,
            status="failed",
            last_error=error_message,
            request_payload="{}",
        )
        debug_logger.log_error(f"[ASYNC QUEUE] task={local_task_id}: {error_message}")
        return 0.0

    upstream_task_id = str(queue_item.get("upstream_task_id") or "").strip()
    if upstream_task_id:
        attached = await _attach_queued_video_task(
            queue_item=queue_item,
            normalized=normalized,
            upstream_task_id=upstream_task_id,
        )
        if attached:
            return 0.0
        await handler.db.update_async_task(
            local_task_id,
            status="queued",
            last_error="已提交的上游任务尚未写入本地任务表",
            retry_after_seconds=ASYNC_TASK_QUEUE_RETRY_SECONDS,
        )
        return ASYNC_TASK_QUEUE_RETRY_SECONDS

    model_config = MODEL_CONFIG.get(normalized.model)
    if not model_config or model_config.get("type") != "video":
        await handler.db.update_async_task(
            local_task_id,
            status="failed",
            last_error=f"排队任务使用了已失效的视频模型：{normalized.model}",
            request_payload="{}",
        )
        return 0.0

    from ..services.model_capabilities import model_transport_error
    capability_error = await model_transport_error(handler.db, model_config)
    if capability_error:
        log_capability_rejection(normalized.model, MODEL_CONFIG, stage="video_queue_dispatch")
        await handler.db.update_async_task(local_task_id, status="failed",
            last_error=capability_error["error"]["message"], request_payload="{}")
        return 0.0

    required_credits = video_credit_reservation(model_config, normalized.video_bytes, normalized.video_media_id)
    token = await handler.load_balancer.select_token(
        for_video_generation=True,
        model=normalized.model,
        reserve=False,
        enforce_concurrency_filter=False,
        track_pending=False,
        minimum_credits=required_credits,
        advance_polling_state=False,
    )
    # Selection can wait for an account refresh. Do not start the generation
    # pipeline using a stale claim after a deadline/sweeper has ended the task.
    await handler.db.expire_async_tasks(local_task_id)
    current = await handler.db.get_async_task(local_task_id)
    if current is None or current["status"] == "failed":
        return 0.0
    if token is None or token.id is None:
        unavailable_reason = "当前没有可执行该视频任务的账号"
        if hasattr(handler.load_balancer, "get_unavailable_reason"):
            reason = await handler.load_balancer.get_unavailable_reason(
                for_video_generation=True,
                model=normalized.model,
                minimum_credits=required_credits,
            )
            if reason:
                unavailable_reason = str(reason)
        return await _defer_async_video_queue_item(queue_item, unavailable_reason)

    with queue_submission_guard(lambda: handler.db.admit_async_task_submission(local_task_id), task_id=local_task_id):
        try:
            result = await _collect_async_video_task_result(
                normalized,
                queue_item.get("base_url_override"),
            )
        except AsyncQueueExpired:
            return 0.0
        except AsyncQueueDeferred as exc:
            if not can_defer_queued_submission():
                # Fail closed if a future caller misuses this signal after
                # admission; worker recovery will preserve submit uncertainty.
                raise
            return await _defer_async_video_queue_item(queue_item, str(exc))
    current = await handler.db.get_async_task(local_task_id)
    if current is None or current["status"] == "failed":
        return 0.0
    if "error" in result:
        status_code = _get_error_status_code(result)
        error_message = _extract_error_message(result)
        error = result.get("error")
        error_code = error.get("code") if isinstance(error, dict) else None
        attempt = int(queue_item.get("attempt_count") or 0) + 1
        if (
            status_code == 429
            and error_code == "upstream_unusual_activity"
            and attempt >= ASYNC_TASK_QUEUE_UNUSUAL_ACTIVITY_MAX_ATTEMPTS
        ):
            # A definitive Google risk verdict is safe to retry on another
            # account briefly, but repeated queue-wide fanout makes it worse.
            await handler.db.update_async_task(
                local_task_id,
                status="failed",
                last_error=error_message,
                request_payload="{}",
                increment_attempt=True,
            )
            debug_logger.log_warning(
                f"[ASYNC QUEUE] upstream unusual activity task={local_task_id} "
                f"ended after {attempt} submissions"
            )
            return 0.0
        if status_code in {429, 503}:
            retry_delay = min(
                30.0,
                ASYNC_TASK_QUEUE_RETRY_SECONDS * (2 ** min(attempt - 1, 4)),
            )
            await handler.db.update_async_task(
                local_task_id,
                status="queued",
                last_error=error_message,
                retry_after_seconds=retry_delay,
                increment_attempt=True,
            )
            debug_logger.log_warning(
                f"[ASYNC QUEUE] transient submit failure task={local_task_id} "
                f"status={status_code}; retry in {retry_delay:.0f}s"
            )
            return retry_delay

        await handler.db.update_async_task(
            local_task_id,
            status="failed",
            last_error=error_message,
            request_payload="{}",
            increment_attempt=True,
        )
        return 0.0

    upstream_task_id = _extract_upstream_video_task_id(result)
    if not upstream_task_id:
        await handler.db.update_async_task(
            local_task_id,
            status="failed",
            last_error="视频任务提交失败：生成服务未返回 task_id",
            request_payload="{}",
            increment_attempt=True,
        )
        return 0.0

    # Persist the upstream id before creating the wrapper, so a restart does not
    # submit the same queued request twice.
    await handler.db.update_async_task(
        local_task_id,
        upstream_task_id=upstream_task_id,
        last_error=None,
        increment_attempt=True,
    )
    queue_item["upstream_task_id"] = upstream_task_id
    attached = await _attach_queued_video_task(
        queue_item=queue_item,
        normalized=normalized,
        upstream_task_id=upstream_task_id,
    )
    if not attached:
        await handler.db.update_async_task(
            local_task_id,
            status="queued",
            last_error="上游任务已提交，等待本地任务记录同步",
            retry_after_seconds=ASYNC_TASK_QUEUE_RETRY_SECONDS,
        )
        return ASYNC_TASK_QUEUE_RETRY_SECONDS
    return 0.0


async def _defer_async_video_queue_item(queue_item: Dict[str, Any], reason: str) -> float:
    """Keep ordinary capacity waits out of failed-generation/retry accounting."""
    handler = _ensure_generation_handler()
    task_id = str(queue_item["task_id"])
    if reason != queue_item.get("last_error"):
        debug_logger.log_info(f"[ASYNC QUEUE] task={task_id} remains queued: {reason}")
    # update_async_task atomically honors expiry/terminal state. A deadline
    # reached during selection must never be revived by this release.
    await handler.db.update_async_task(task_id, status="queued", last_error=reason,
                                     retry_after_seconds=ASYNC_TASK_QUEUE_RETRY_SECONDS)
    return ASYNC_TASK_QUEUE_RETRY_SECONDS


async def _attach_queued_video_task(
    *,
    queue_item: Dict[str, Any],
    normalized: NormalizedGenerationRequest,
    upstream_task_id: str,
) -> bool:
    """Attach a submitted upstream task to the stable public queue task id."""
    handler = _ensure_generation_handler()
    upstream_task = await handler.db.get_task(upstream_task_id)
    if upstream_task is None:
        return False

    local_task_id = str(queue_item["task_id"])
    local_task = await handler.db.get_task(local_task_id)
    operations = upstream_task.operations or [
        {"operation": {"name": upstream_task_id}}
    ]
    if local_task is None:
        await handler.db.create_task(
            Task(
                task_id=local_task_id,
                token_id=upstream_task.token_id,
                model=upstream_task.model,
                prompt=normalized.prompt,
                status=upstream_task.status,
                progress=int(upstream_task.progress or 1),
                scene_id=upstream_task.scene_id,
                project_id=upstream_task.project_id,
                operations=operations,
                watermark=upstream_task.watermark,
            )
        )

    update_fields: Dict[str, Any] = {
        "token_id": upstream_task.token_id,
        "model": upstream_task.model,
        "status": upstream_task.status,
        "progress": 100 if upstream_task.status in {"completed", "failed"} else int(upstream_task.progress or 1),
        "scene_id": upstream_task.scene_id,
        "project_id": upstream_task.project_id,
        "operations": operations,
        "watermark": upstream_task.watermark,
    }
    if upstream_task.result_urls:
        update_fields["result_urls"] = upstream_task.result_urls
    if upstream_task.error_message:
        update_fields["error_message"] = upstream_task.error_message
    if upstream_task.status in {"completed", "failed"}:
        update_fields["completed_at"] = time.time()
    await handler.db.update_task(local_task_id, **update_fields)
    await handler.db.delete_async_task(local_task_id)

    if upstream_task.status not in {"completed", "failed"}:
        _spawn_route_background_task(
            _mirror_upstream_video_task(
                local_task_id=local_task_id,
                upstream_task_id=upstream_task_id,
            )
        )
    debug_logger.log_info(
        f"[ASYNC QUEUE] submitted task={local_task_id} upstream={upstream_task_id}"
    )
    return True


async def _mirror_upstream_video_task(
    *,
    local_task_id: str,
    upstream_task_id: str,
    timeout_seconds: float = 7200.0,
    interval_seconds: float = 2.0,
) -> None:
    handler = _ensure_generation_handler()
    deadline = time.monotonic() + max(60.0, timeout_seconds)
    last_progress = 1

    while time.monotonic() < deadline:
        upstream_task = await handler.db.get_task(upstream_task_id)
        if upstream_task is None:
            await asyncio.sleep(interval_seconds)
            continue

        update_fields: Dict[str, Any] = {
            "token_id": upstream_task.token_id,
            "model": upstream_task.model,
            "status": upstream_task.status,
            "progress": max(int(upstream_task.progress or 0), last_progress),
            "scene_id": upstream_task.scene_id,
            "project_id": upstream_task.project_id,
            "watermark": upstream_task.watermark,
        }
        if upstream_task.operations:
            update_fields["operations"] = upstream_task.operations
        if upstream_task.result_urls:
            update_fields["result_urls"] = upstream_task.result_urls
        if upstream_task.error_message:
            update_fields["error_message"] = upstream_task.error_message
        if upstream_task.status in {"completed", "failed"}:
            update_fields["progress"] = 100
            update_fields["completed_at"] = time.time()

        last_progress = int(update_fields.get("progress") or last_progress)
        await handler.db.update_task(local_task_id, **update_fields)

        if upstream_task.status in {"completed", "failed"}:
            return

        await asyncio.sleep(interval_seconds)

    await handler.db.update_task(
        local_task_id,
        status="failed",
        progress=100,
        error_message="视频任务提交后同步结果超时",
        completed_at=time.time(),
    )


def _parse_handler_result(result: str) -> Dict[str, Any]:
    try:
        return json.loads(result)
    except json.JSONDecodeError:
        return {"result": result}


def _get_error_status_code(payload: Dict[str, Any]) -> int:
    error = payload.get("error")
    if isinstance(error, dict):
        status_code = error.get("status_code")
        if isinstance(status_code, int):
            return status_code
        if isinstance(status_code, str) and status_code.isdigit():
            return int(status_code)
        return 400
    return 200


def _build_openai_json_response(payload: Dict[str, Any]) -> JSONResponse:
    public_payload = payload
    error = payload.get("error")
    if isinstance(error, dict):
        public_payload = dict(payload)
        public_error = dict(error)
        if public_error.get("message"):
            public_error["message"] = sanitize_public_error_message(public_error["message"])
        public_payload["error"] = public_error
    elif isinstance(error, str):
        public_payload = dict(payload)
        public_payload["error"] = sanitize_public_error_message(error)
    return JSONResponse(content=public_payload, status_code=_get_error_status_code(public_payload))


def _new_image_response_id() -> str:
    return f"resp_{uuid.uuid4().hex}"


def _extract_responses_image_uri(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, dict):
        for key in ("url", "image_url", "uri", "src", "data", "fileUri"):
            uri = _extract_responses_image_uri(value.get(key))
            if uri:
                return uri
    return None


def _collect_responses_image_uris(value: Any) -> List[str]:
    if value is None:
        return []
    if isinstance(value, list):
        uris: List[str] = []
        for item in value:
            uris.extend(_collect_responses_image_uris(item))
        return uris
    uri = _extract_responses_image_uri(value)
    return [uri] if uri else []


def _append_responses_input_parts(
    value: Any,
    prompt_parts: List[str],
    image_uris: List[str],
) -> None:
    if value is None:
        return
    if isinstance(value, str):
        text = value.strip()
        if text:
            prompt_parts.append(text)
        return
    if isinstance(value, list):
        for item in value:
            _append_responses_input_parts(item, prompt_parts, image_uris)
        return
    if not isinstance(value, dict):
        return

    item_type = str(value.get("type") or "").strip()
    if item_type in {"input_text", "text"}:
        text = value.get("text") or value.get("input_text")
        if isinstance(text, str) and text.strip():
            prompt_parts.append(text.strip())
    elif item_type in {"input_image", "image_url", "reference_image"}:
        image_uris.extend(
            _collect_responses_image_uris(value.get("image_url") or value.get("url") or value)
        )

    content = value.get("content")
    if isinstance(content, (list, dict, str)):
        _append_responses_input_parts(content, prompt_parts, image_uris)


def _responses_image_output_format(payload: Dict[str, Any]) -> str:
    candidates: List[Any] = [
        payload.get("response_format"),
        payload.get("output_format"),
        payload.get("format"),
    ]
    tools = payload.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict) and tool.get("type") in {
                "image_generation",
                "image_generation_call",
            }:
                candidates.extend(
                    [
                        tool.get("response_format"),
                        tool.get("output_format"),
                        tool.get("format"),
                    ]
                )
    for candidate in candidates:
        normalized = str(candidate or "").strip().lower()
        if normalized in {"b64_json", "base64", "base64_json"}:
            return "b64_json"
    return "url"


async def _normalize_responses_image_request(
    payload: Dict[str, Any],
) -> NormalizedGenerationRequest:
    model = str(payload.get("model") or "").strip()
    if not model:
        raise HTTPException(status_code=400, detail="model is required")

    prompt_parts: List[str] = []
    image_uris: List[str] = []
    prompt = payload.get("prompt")
    if isinstance(prompt, str) and prompt.strip():
        prompt_parts.append(prompt.strip())
    _append_responses_input_parts(payload.get("input"), prompt_parts, image_uris)

    for key in (
        "image",
        "image_url",
        "image_urls",
        "images",
        "input_image",
        "input_images",
        "input_reference",
        "input_references",
        "reference_image",
        "reference_images",
    ):
        image_uris.extend(_collect_responses_image_uris(payload.get(key)))

    prompt_text = "\n".join(part for part in prompt_parts if part).strip()
    if not prompt_text:
        raise HTTPException(status_code=400, detail="Prompt cannot be empty")

    unique_image_uris = list(dict.fromkeys(uri for uri in image_uris if uri))
    if any(not uri.startswith(("https://", "http://")) for uri in unique_image_uris):
        raise HTTPException(
            status_code=400,
            detail="Background image input must use HTTP(S) URLs",
        )
    if _responses_image_output_format(payload) != "url":
        raise HTTPException(
            status_code=400,
            detail="Background image output must use URL format",
        )
    content: List[Dict[str, Any]] = [{"type": "text", "text": prompt_text}]
    for uri in unique_image_uris:
        content.append({"type": "image_url", "image_url": {"url": uri}})
    request_payload = dict(payload)
    request_payload["model"] = model
    request_payload["messages"] = [{
        "role": "user",
        "content": content if len(content) > 1 else prompt_text,
    }]
    request = ChatCompletionRequest.model_validate(request_payload)
    resolved_model = _resolve_request_model(model, request)
    max_references = MODEL_CONFIG.get(resolved_model, {}).get("max_images", IMAGE_RESPONSE_MAX_REFERENCES)
    if len(unique_image_uris) > max_references:
        raise HTTPException(status_code=400, detail=f"At most {max_references} reference images are supported")
    return NormalizedGenerationRequest(
        model=resolved_model,
        prompt=_sanitize_media_prompt(prompt_text),
        images=[],
        image_uris=unique_image_uris,
        aspect_ratio_override=_video_aspect_override_from_request(request),
        image_thinking_level=_image_thinking_level(request, str(getattr(request, "model", "") or model)),
        watermark=_coerce_bool(getattr(request, "watermark", None), False),
    )


def _build_responses_image_payload(task: Dict[str, Any]) -> Dict[str, Any]:
    response_id = str(task.get("id") or "")
    status = str(task.get("status") or "queued")
    error_message = task.get("error")
    response_error = None
    output: List[Dict[str, Any]] = []

    if status == "failed":
        response_error = {
            "message": sanitize_public_error_message(error_message or "Image generation failed"),
            "type": "server_error",
            "code": "generation_failed",
        }
    elif status == "completed":
        item: Dict[str, Any] = {
            "id": f"ig_{response_id}_0",
            "type": "image_generation_call",
            "status": "completed",
            "result": None,
        }
        image_url = task.get("result_url") or task.get("url")
        if image_url:
            item["url"] = image_url
        output.append(item)

    return {
        "id": response_id,
        "object": "response",
        "created_at": int(task.get("created_at") or time.time()),
        "status": status,
        "error": response_error,
        "incomplete_details": None,
        "instructions": None,
        "metadata": {
            "task_id": response_id,
        },
        "model": task.get("model"),
        "output": output,
        "parallel_tool_calls": True,
        "temperature": None,
        "tool_choice": None,
        "tools": task.get("tools"),
        "top_p": None,
        "max_output_tokens": None,
        "previous_response_id": None,
        "reasoning": None,
        "text": None,
        "truncation": None,
        "usage": None,
        "user": None,
        "store": None,
    }


def _image_response_task_from_row(row: Dict[str, Any]) -> Dict[str, Any]:
    request_payload = json.loads(row["request_payload"])
    return {
        "id": row["id"],
        "created_at": row["created_at"],
        "status": row["status"],
        "model": row["model"],
        "tools": request_payload.get("tools"),
        "result_url": row.get("result_url"),
        "error": row.get("error"),
    }


async def _run_async_image_response_task(
    item: Dict[str, Any],
) -> None:
    response_id = item["id"]
    db = _ensure_generation_handler().db
    try:
        request_payload = json.loads(item["request_payload"])
        image_uris = request_payload.get("image_uris") or []
        images = await _load_reference_images(image_uris)
        payload = _enrich_payload_with_direct_url(
            _parse_handler_result(
                await _collect_non_stream_result(
                    item["model"],
                    request_payload["prompt"],
                    images,
                    base_url_override=request_payload.get("base_url_override"),
                    aspect_ratio_override=request_payload.get("aspect_ratio_override"),
                    image_thinking_level=request_payload.get("image_thinking_level"),
                    watermark=bool(request_payload.get("watermark")),
                )
            )
        )
        if "error" in payload:
            await db.finish_image_response_task(
                response_id,
                status="failed",
                error=_extract_error_message(payload),
            )
            return

        image_url = _extract_url_from_openai_payload(payload)
        if not image_url or not image_url.startswith(("https://", "http://")):
            await db.finish_image_response_task(
                response_id,
                status="failed",
                error="Image task completed without a downloadable image URL",
            )
            return

        await db.finish_image_response_task(
            response_id,
            status="completed",
            result_url=image_url,
        )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        debug_logger.log_error(
            f"[RESPONSES IMAGE] task failed id={response_id}: {type(exc).__name__}"
        )
        await db.finish_image_response_task(
            response_id,
            status="failed",
            error=sanitize_public_error_message(str(exc) or exc.__class__.__name__),
        )


async def _create_async_image_response_task(
    normalized: NormalizedGenerationRequest,
    payload: Dict[str, Any],
    base_url_override: Optional[str],
) -> Dict[str, Any]:
    response_id = _new_image_response_id()
    request_payload = json.dumps(
        {
            "prompt": normalized.prompt,
            "image_uris": normalized.image_uris or [],
            "aspect_ratio_override": normalized.aspect_ratio_override,
            "image_thinking_level": normalized.image_thinking_level,
            "watermark": normalized.watermark,
            "base_url_override": base_url_override,
            "tools": payload.get("tools"),
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )
    db = _ensure_generation_handler().db
    accepted = await db.enqueue_image_response_task(
        response_id=response_id,
        model=normalized.model,
        request_payload=request_payload,
        capacity=_image_response_queue_capacity(),
    )
    if not accepted:
        raise HTTPException(status_code=429, detail="Image generation queue is full")
    if IMAGE_RESPONSE_WAKE_EVENT is not None:
        IMAGE_RESPONSE_WAKE_EVENT.set()
    task = await db.get_image_response_task(response_id)
    return _build_responses_image_payload(_image_response_task_from_row(task))


def _build_gemini_error_payload(status_code: int, message: str) -> Dict[str, Any]:
    return {
        "error": {
            "code": status_code,
            "message": sanitize_public_error_message(message),
            "status": GEMINI_STATUS_MAP.get(status_code, "UNKNOWN"),
        }
    }


def _build_gemini_error_response_from_handler(payload: Dict[str, Any]) -> JSONResponse:
    error = payload.get("error", {})
    status_code = _get_error_status_code(payload)
    message = error.get("message", "Generation failed")
    return JSONResponse(
        status_code=status_code,
        content=_build_gemini_error_payload(status_code, message),
    )


def _extract_openai_message_content(payload: Dict[str, Any]) -> str:
    choices = payload.get("choices", [])
    if not choices:
        return payload.get("result", "")

    message = choices[0].get("message", {})
    content = message.get("content", "")
    return content if isinstance(content, str) else ""


def _extract_url_from_openai_payload(payload: Dict[str, Any]) -> Optional[str]:
    direct_url = payload.get("url")
    if isinstance(direct_url, str) and direct_url.strip():
        return direct_url.strip()

    content = _extract_openai_message_content(payload).strip()
    if not content:
        return None

    image_match = MARKDOWN_IMAGE_RE.search(content)
    if image_match:
        return image_match.group(1).strip()

    video_match = HTML_VIDEO_RE.search(content)
    if video_match:
        return video_match.group(1).strip()

    return None


def _enrich_payload_with_direct_url(payload: Dict[str, Any]) -> Dict[str, Any]:
    extracted_url = _extract_url_from_openai_payload(payload)
    if extracted_url and not payload.get("url"):
        payload["url"] = extracted_url
    return payload


async def _build_image_parts_from_uri(uri: str) -> List[Dict[str, Any]]:
    if config.result_storage_config["result_transfer_enabled"]:
        return [{"fileData": {"mimeType": _guess_mime_type(uri, "image/png"), "fileUri": uri}}]
    if uri.startswith("data:image"):
        mime_type, _ = _decode_data_url(uri)
        match = DATA_URL_RE.match(uri)
        if match:
            return [{"inlineData": {"mimeType": mime_type, "data": match.group("data")}}]

    image_bytes = await retrieve_image_data(uri)
    if image_bytes:
        mime_type = _detect_image_mime_type(
            image_bytes,
            fallback=_guess_mime_type(uri, "image/png"),
        )
        return [
            {
                "inlineData": {
                    "mimeType": mime_type,
                    "data": base64.b64encode(image_bytes).decode("ascii"),
                }
            }
        ]

    return [
        {
            "fileData": {
                "mimeType": _guess_mime_type(uri, "image/png"),
                "fileUri": uri,
            }
        },
        {"text": uri},
    ]


def _build_video_parts_from_uri(uri: str) -> List[Dict[str, Any]]:
    return [
        {
            "fileData": {
                "mimeType": _guess_mime_type(uri, "video/mp4"),
                "fileUri": uri,
            }
        }
    ]


async def _build_gemini_parts_from_output(output: str) -> List[Dict[str, Any]]:
    if not output:
        return []

    image_matches = MARKDOWN_IMAGE_RE.findall(output)
    if image_matches:
        parts: List[Dict[str, Any]] = []
        for uri in image_matches:
            parts.extend(await _build_image_parts_from_uri(uri))
        return parts

    video_matches = HTML_VIDEO_RE.findall(output)
    if video_matches:
        parts: List[Dict[str, Any]] = []
        for uri in video_matches:
            parts.extend(_build_video_parts_from_uri(uri))
        return parts

    return [{"text": output}]


async def _build_gemini_success_payload(
    payload: Dict[str, Any],
    response_model: str,
) -> Dict[str, Any]:
    output = _extract_openai_message_content(payload)
    return {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": await _build_gemini_parts_from_output(output),
                },
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "modelVersion": response_model,
    }


def _normalize_finish_reason(reason: Optional[str]) -> Optional[str]:
    if reason is None:
        return None
    mapping = {
        "stop": "STOP",
        "length": "MAX_TOKENS",
        "content_filter": "SAFETY",
    }
    return mapping.get(reason, "STOP")


async def _convert_openai_stream_chunk_to_gemini_event(
    payload: Dict[str, Any],
    response_model: str,
) -> Optional[str]:
    choices = payload.get("choices", [])
    if not choices:
        return None

    choice = choices[0]
    delta = choice.get("delta", {})
    text = delta.get("reasoning_content") or delta.get("content") or ""
    finish_reason = _normalize_finish_reason(choice.get("finish_reason"))

    candidate: Dict[str, Any] = {"index": choice.get("index", 0)}
    if text:
        candidate["content"] = {
            "role": "model",
            "parts": await _build_gemini_parts_from_output(text),
        }
    if finish_reason:
        candidate["finishReason"] = finish_reason

    if len(candidate) == 1:
        return None

    chunk = {
        "candidates": [candidate],
        "modelVersion": response_model,
    }
    return f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"


async def _iterate_openai_stream(
    normalized: NormalizedGenerationRequest,
    base_url_override: Optional[str] = None,
):
    handler = _ensure_generation_handler()
    async for chunk in handler.handle_generation(
        model=normalized.model,
        prompt=normalized.prompt,
        images=normalized.images if normalized.images else None,
        stream=True,
        base_url_override=base_url_override,
        video_media_id=normalized.video_media_id,
        video_bytes=normalized.video_bytes,
        video_mime_type=normalized.video_mime_type,
        video_file_name=normalized.video_file_name,
        aspect_ratio_override=normalized.aspect_ratio_override,
        **({"image_thinking_level": normalized.image_thinking_level} if normalized.image_thinking_level else {}),
        watermark=normalized.watermark,
    ):
        if chunk.startswith("data: "):
            yield chunk
            continue

        payload = _parse_handler_result(chunk)
        yield f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"

    yield "data: [DONE]\n\n"


async def _iterate_gemini_stream(
    normalized: NormalizedGenerationRequest,
    response_model: str,
    base_url_override: Optional[str] = None,
):
    handler = _ensure_generation_handler()
    async for chunk in handler.handle_generation(
        model=normalized.model,
        prompt=normalized.prompt,
        images=normalized.images if normalized.images else None,
        stream=True,
        base_url_override=base_url_override,
        video_media_id=normalized.video_media_id,
        video_bytes=normalized.video_bytes,
        video_mime_type=normalized.video_mime_type,
        video_file_name=normalized.video_file_name,
        aspect_ratio_override=normalized.aspect_ratio_override,
        **({"image_thinking_level": normalized.image_thinking_level} if normalized.image_thinking_level else {}),
        watermark=normalized.watermark,
    ):
        if chunk.startswith("data: "):
            payload_text = chunk[6:].strip()
            if payload_text == "[DONE]":
                continue
            payload = _parse_handler_result(payload_text)
            if "error" in payload:
                yield (
                    f"data: {json.dumps(_build_gemini_error_payload(_get_error_status_code(payload), payload['error'].get('message', 'Generation failed')), ensure_ascii=False)}\n\n"
                )
                return

            event = await _convert_openai_stream_chunk_to_gemini_event(
                payload,
                response_model,
            )
            if event:
                yield event
            continue

        payload = _parse_handler_result(chunk)
        if "error" in payload:
            yield (
                f"data: {json.dumps(_build_gemini_error_payload(_get_error_status_code(payload), payload['error'].get('message', 'Generation failed')), ensure_ascii=False)}\n\n"
            )
            return

        event = await _convert_openai_stream_chunk_to_gemini_event(
            payload,
            response_model,
        )
        if event:
            yield event


@router.get("/v1/models")
async def list_models(api_key: str = Depends(verify_api_key_flexible)):
    """List available models."""
    flow_only = await uses_flow_only_protocol(_ensure_generation_handler().db)
    models = [
        {
            "id": model["id"],
            "object": "model",
            "owned_by": "flow2api",
            "description": model["description"],
        }
        for model in _get_openai_model_catalog(flow_only=flow_only)
    ]

    return {"object": "list", "data": models}


@router.get("/v1/models/aliases")
async def list_model_aliases(api_key: str = Depends(verify_api_key_flexible)):
    """List simplified model aliases for generationConfig-based resolution."""
    flow_only = await uses_flow_only_protocol(_ensure_generation_handler().db)
    aliases = _get_model_alias_catalog(flow_only=flow_only)
    alias_models = []
    for alias_id, description in aliases.items():
        alias_models.append(
            {
                "id": alias_id,
                "object": "model",
                "owned_by": "flow2api",
                "description": description,
                "is_alias": True,
            }
        )
    return {"object": "list", "data": alias_models}


@router.get("/v1beta/models")
@router.get("/models")
async def list_gemini_models(api_key: str = Depends(verify_api_key_flexible)):
    """List available models using Gemini-compatible response shape."""
    flow_only = await uses_flow_only_protocol(_ensure_generation_handler().db)
    catalog = _get_gemini_model_catalog(flow_only=flow_only)
    return {
        "models": [
            _build_gemini_model_resource(model_id, description)
            for model_id, description in catalog.items()
        ]
    }


@router.get("/v1beta/models/{model}")
@router.get("/models/{model}")
async def get_gemini_model(model: str, api_key: str = Depends(verify_api_key_flexible)):
    """Return a single model using Gemini-compatible response shape."""
    flow_only = await uses_flow_only_protocol(_ensure_generation_handler().db)
    catalog = _get_gemini_model_catalog(flow_only=flow_only)
    description = catalog.get(model)
    if not description:
        return JSONResponse(
            status_code=404,
            content=_build_gemini_error_payload(404, f"Model not found: {model}"),
        )

    return _build_gemini_model_resource(model, description)


@router.post("/v1/chat/completions")
async def create_chat_completion(
    request: ChatCompletionRequest,
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """OpenAI-compatible unified generation endpoint."""
    try:
        normalized = await _normalize_openai_request(request)
        if not normalized.prompt:
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)

        if request.stream:
            return StreamingResponse(
                _iterate_openai_stream(normalized, request_base_url),
                media_type="text/event-stream",
                headers={
                    "Cache-Control": "no-cache",
                    "Connection": "keep-alive",
                    "X-Accel-Buffering": "no",
                },
            )

        payload = _parse_handler_result(
            await _collect_non_stream_result(
                normalized.model,
                normalized.prompt,
                normalized.images,
                base_url_override=request_base_url,
                video_media_id=normalized.video_media_id,
                video_bytes=normalized.video_bytes,
                video_mime_type=normalized.video_mime_type,
                video_file_name=normalized.video_file_name,
                aspect_ratio_override=normalized.aspect_ratio_override,
                **({"image_thinking_level": normalized.image_thinking_level} if normalized.image_thinking_level else {}),
                watermark=normalized.watermark,
            )
        )
        return _build_openai_json_response(payload)

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=sanitize_public_error_message(exc))


@router.post("/v1/responses")
async def create_image_response(
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    try:
        raw_body = bytearray()
        async for chunk in raw_request.stream():
            if len(raw_body) + len(chunk) > IMAGE_RESPONSE_REQUEST_MAX_BYTES:
                raise HTTPException(status_code=413, detail="Image response request is too large; use image URLs")
            raw_body.extend(chunk)
        try:
            payload = json.loads(raw_body) if raw_body else {}
        except (ValueError, UnicodeDecodeError):
            raise HTTPException(status_code=400, detail="Invalid JSON body")
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="Request body must be a JSON object")
        normalized = await _normalize_responses_image_request(payload)
        if MODEL_CONFIG.get(normalized.model, {}).get("type") != "image":
            raise HTTPException(status_code=400, detail=f"Model is not an image model: {normalized.model}")
        from ..services.model_capabilities import model_transport_error
        capability_error = await model_transport_error(_ensure_generation_handler().db, MODEL_CONFIG[normalized.model])
        if capability_error:
            log_capability_rejection(normalized.model, MODEL_CONFIG, stage="image_response_entry")
            return _build_openai_json_response(capability_error)
        result = await _create_async_image_response_task(
            normalized=normalized,
            payload=payload,
            base_url_override=_get_request_base_url(raw_request),
        )
        return JSONResponse(content=result)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=sanitize_public_error_message(exc))


@router.get("/v1/responses/{response_id:path}")
async def get_image_response(
    response_id: str,
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    response_id = unquote(response_id)
    task = await _ensure_generation_handler().db.get_image_response_task(response_id)
    if not task:
        raise HTTPException(status_code=404, detail=f"Response not found: {response_id}")
    payload = _build_responses_image_payload(_image_response_task_from_row(task))
    return JSONResponse(content=await _refresh_stored_results(payload, "image", _get_request_base_url(raw_request)))


@router.post("/v1/videos")
@router.post("/api/v3/contents/generations/tasks")
async def create_video_task(
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    try:
        payload = await _read_request_payload(raw_request)
        normalized = await _normalize_video_create_payload(payload)
        if MODEL_CONFIG.get(normalized.model, {}).get("type") != "video":
            raise HTTPException(status_code=400, detail=f"Model is not a video model: {normalized.model}")
        validation_error = _video_task_validation_error(normalized)
        if validation_error:
            return _build_openai_json_response(validation_error)

        result = await _create_deferred_async_video_task(
            normalized,
            _get_request_base_url(raw_request),
        )
        if "error" in result:
            return _build_openai_json_response(result)

        if raw_request.url.path.startswith("/api/v3/contents/generations/tasks"):
            return JSONResponse(content=_format_seedance_task_payload(result))
        return JSONResponse(content=result)

    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=500, detail=sanitize_public_error_message(exc))


@router.post(
    "/v1/videos/remove-watermark",
    response_model=WatermarkRemovalResponse,
    responses={
        400: {"description": "Invalid or unsupported video URL"},
        502: {"description": "Watermark processing failed"},
        503: {"description": "Watermark service is not configured"},
    },
)
async def remove_video_watermark(
    request: WatermarkRemovalRequest,
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Remove a Flow video watermark and return the uploaded output URL."""
    handler = _ensure_generation_handler()
    try:
        output_url = await handler.watermark_processor.remove_watermark(
            url=request.source_url,
            file_cache=handler.file_cache,
            public_base_url=_get_request_base_url(raw_request),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=sanitize_public_error_message(exc),
        ) from exc
    except RuntimeError as exc:
        debug_logger.log_error(
            error_message=f"Public watermark removal failed: {exc}",
            status_code=0,
            response_text="",
        )
        message = str(exc).lower()
        if (
            "s3 upload is disabled" in message
            or "s3 upload config missing" in message
            or "gwt-video not found" in message
        ):
            raise HTTPException(
                status_code=503,
                detail="Watermark removal service is not configured",
            ) from exc
        raise HTTPException(status_code=502, detail="Watermark removal failed") from exc
    except Exception as exc:
        debug_logger.log_error(
            error_message=f"Public watermark removal failed: {exc}",
            status_code=0,
            response_text="",
        )
        raise HTTPException(status_code=502, detail="Watermark removal failed") from exc

    return {
        "id": f"wmr_{uuid.uuid4().hex}",
        "object": "video.watermark_removal",
        "status": "completed",
        "source_url": request.source_url,
        "video_url": output_url,
    }


@router.get("/v1/videos/{task_id:path}")
@router.get("/api/v3/contents/generations/tasks/{task_id:path}")
async def get_video_task(
    task_id: str,
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    handler = _ensure_generation_handler()
    decoded_task_id = unquote(task_id)
    payload = await handler.get_video_task_payload(decoded_task_id)
    if payload is None:
        queue_item = await handler.db.get_async_task(decoded_task_id)
        if queue_item is not None:
            payload = await _build_queued_video_task_payload(queue_item)
    if payload is None:
        raise HTTPException(status_code=404, detail=f"Video task not found: {task_id}")

    payload = await _refresh_stored_results(payload, "video", _get_request_base_url(raw_request))
    if raw_request.url.path.startswith("/api/v3/contents/generations/tasks"):
        return JSONResponse(content=_format_seedance_task_payload(payload))
    return JSONResponse(content=payload)


async def _refresh_stored_results(payload, media_type="image", public_base_url=""):
    from ..services.result_storage import ResultStorage
    from ..services.s3_center import ResultStorageError
    storage = getattr(_ensure_generation_handler(), "result_storage", None)
    if not isinstance(storage, ResultStorage):
        return payload
    try:
        return await storage.refresh_payload(payload, media_type, config.cache_base_url or public_base_url or "")
    except ResultStorageError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None


@router.post("/v1beta/models/{model}:generateContent")
@router.post("/models/{model}:generateContent")
async def generate_content(
    model: str,
    request: GeminiGenerateContentRequest,
    raw_request: Request,
    api_key: str = Depends(verify_api_key_flexible),
):
    """Gemini official generateContent endpoint."""
    try:
        normalized = await _normalize_gemini_request(model, request)
        if not normalized.prompt:
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)

        payload = _enrich_payload_with_direct_url(
            _parse_handler_result(
                await _collect_non_stream_result(
                    normalized.model,
                    normalized.prompt,
                    normalized.images,
                    base_url_override=request_base_url,
                    video_media_id=normalized.video_media_id,
                    video_bytes=normalized.video_bytes,
                    video_mime_type=normalized.video_mime_type,
                    video_file_name=normalized.video_file_name,
                    aspect_ratio_override=normalized.aspect_ratio_override,
                    **({"image_thinking_level": normalized.image_thinking_level} if normalized.image_thinking_level else {}),
                    watermark=normalized.watermark,
                )
            )
        )
        if "error" in payload:
            return _build_gemini_error_response_from_handler(payload)

        return JSONResponse(
            content=await _build_gemini_success_payload(payload, normalized.model)
        )

    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_gemini_error_payload(exc.status_code, str(exc.detail)),
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content=_build_gemini_error_payload(500, str(exc)),
        )


@router.post("/v1beta/models/{model}:streamGenerateContent")
@router.post("/models/{model}:streamGenerateContent")
async def stream_generate_content(
    model: str,
    request: GeminiGenerateContentRequest,
    raw_request: Request,
    alt: Optional[str] = Query(None),
    api_key: str = Depends(verify_api_key_flexible),
):
    """Gemini official streamGenerateContent endpoint."""
    try:
        normalized = await _normalize_gemini_request(model, request)
        if not normalized.prompt:
            raise HTTPException(status_code=400, detail="Prompt cannot be empty")

        request_base_url = _get_request_base_url(raw_request)

        return StreamingResponse(
            _iterate_gemini_stream(normalized, normalized.model, request_base_url),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content=_build_gemini_error_payload(exc.status_code, str(exc.detail)),
        )
    except Exception as exc:
        return JSONResponse(
            status_code=500,
            content=_build_gemini_error_payload(500, str(exc)),
        )

@router.websocket("/captcha_ws")
async def captcha_websocket_endpoint(websocket: WebSocket):
    from ..core.logger import debug_logger
    api_key = (
        websocket.query_params.get("key")
        or websocket.query_params.get("api_key")
        or websocket.headers.get("x-goog-api-key")
        or ""
    ).strip()
    authorization = (websocket.headers.get("authorization") or "").strip()
    if authorization.lower().startswith("bearer "):
        api_key = authorization[7:].strip()

    if not api_key or not AuthManager.verify_api_key(api_key):
        await websocket.close(code=1008)
        return

    service = await ExtensionCaptchaService.get_instance()
    await service.connect(websocket)
    try:
        while True:
            data = await websocket.receive_text()
            await service.handle_message(websocket, data)
    except WebSocketDisconnect:
        service.disconnect(websocket)
    except Exception as e:
        debug_logger.log_error(f"WebSocket error: {e}")
        service.disconnect(websocket)
