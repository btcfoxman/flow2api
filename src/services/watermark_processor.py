"""Video URL post-processing for Flow2API async video tasks."""

import asyncio
import os
import re
import signal
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

from ..core.config import config
from ..core.result_urls import rewrite_result_url
from ..core.logger import debug_logger
from .s3_uploader import S3Uploader
from .s3_center import ResultStorageError
from .flow_video_download import validate_video_file


FLOW_GOOGLE_ORIGIN = "https://flow-content.google"
FLOW_GOOGLE_PROXY_ORIGIN = "https://file-vercel-fl-go.aiid.edu.kg"
AIID_ROOT_DOMAIN = "aiid.edu.kg"


class WatermarkProcessor:
    """Apply the caller's watermark policy to completed Google video URLs."""

    def __init__(self, result_storage=None) -> None:
        self.result_storage = result_storage
        self._semaphore = self._build_semaphore()
        self._s3_uploader = self.result_storage or S3Uploader()

    def _build_semaphore(self) -> asyncio.Semaphore:
        concurrency = getattr(config, "gwt_video_concurrency", 1)
        try:
            concurrency = max(1, int(concurrency))
        except Exception:
            concurrency = 1
        return asyncio.Semaphore(concurrency)

    def refresh_runtime_config(self) -> None:
        self._semaphore = self._build_semaphore()
        self._s3_uploader = self.result_storage or S3Uploader()

    def proxy_google_url(self, url: str) -> str:
        if not isinstance(url, str):
            return url
        proxy_origin = getattr(config, "flow_content_proxy_base", "") or FLOW_GOOGLE_PROXY_ORIGIN
        return url.replace(FLOW_GOOGLE_ORIGIN, proxy_origin.rstrip("/"))

    def validate_source_url(self, url: str) -> str:
        normalized = str(url or "").strip()
        parsed = urlparse(normalized)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("source_url must be a valid HTTPS URL") from exc
        if (
            parsed.scheme.lower() != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or port not in {None, 443}
        ):
            raise ValueError("source_url must be a valid HTTPS URL")

        proxy_origin = getattr(config, "flow_content_proxy_base", "") or FLOW_GOOGLE_PROXY_ORIGIN
        allowed_hosts = {
            urlparse(FLOW_GOOGLE_ORIGIN).hostname,
            urlparse(proxy_origin).hostname,
        }
        hostname = parsed.hostname.lower()
        is_aiid_host = hostname == AIID_ROOT_DOMAIN or hostname.endswith(
            f".{AIID_ROOT_DOMAIN}"
        )
        if (
            hostname not in {str(host).lower() for host in allowed_hosts if host}
            and not is_aiid_host
        ):
            raise ValueError(
                "source_url host must be flow-content.google, aiid.edu.kg, "
                "an aiid.edu.kg subdomain, or the configured Flow content proxy"
            )
        return normalized

    async def remove_watermark(
        self,
        *,
        url: str,
        file_cache,
        public_base_url: str,
    ) -> str:
        return await self._remove_video_watermark(
            url=self.validate_source_url(url),
            file_cache=file_cache,
            public_base_url=public_base_url,
        )

    async def apply_policy(
        self,
        *,
        url: str,
        watermark: bool,
        file_cache,
        public_base_url: str,
        input_filename: str = None,
    ) -> str:
        if not url:
            return url
        if input_filename is not None:
            # Authenticated FIFE results have already been downloaded through
            # their owner. A local filename must not bypass watermark policy.
            input_path = Path(file_cache.cache_dir) / input_filename
            if Path(input_filename).name != input_filename or not input_path.is_file():
                raise ResultStorageError("video_processing_input_invalid")
            if watermark:
                return f"{public_base_url.rstrip('/')}/tmp/{input_filename}"
            try:
                self._s3_uploader.ensure_available()
                return await self._process_local_video(input_path)
            except ResultStorageError:
                raise
            except Exception:
                # A private FIFE URL is a poster/authenticated asset, never a
                # usable fallback for a processing or mandatory upload failure.
                raise ResultStorageError("video_processing_or_transfer_failed") from None
        if watermark:
            if rewrite_result_url(url, config.result_storage_config["result_url_rewrite_map"]) != url:
                return url
            return self.proxy_google_url(url)
        if FLOW_GOOGLE_ORIGIN not in url:
            return url
        try:
            return await self._remove_video_watermark(
                url=url,
                file_cache=file_cache,
                public_base_url=public_base_url,
            )
        except Exception as exc:
            if isinstance(exc, ResultStorageError):
                # A processed video's mandatory upload must not downgrade to its original.
                raise
            if self.result_storage and self.result_storage.enabled:
                raise ResultStorageError("video_processing_or_transfer_failed") from None
            debug_logger.log_warning(
                f"[GWT] watermark removal/upload failed, falling back to proxy URL: {exc}"
            )
            if rewrite_result_url(url, config.result_storage_config["result_url_rewrite_map"]) != url:
                return url
            return self.proxy_google_url(url)

    async def _remove_video_watermark(
        self,
        *,
        url: str,
        file_cache,
        public_base_url: str,
    ) -> str:
        self._s3_uploader.ensure_available()
        download_url = self.proxy_google_url(url)
        try:
            input_filename = await file_cache.download_and_cache(download_url, "video")
        except Exception:
            if download_url == url:
                raise
            debug_logger.log_warning(
                "[GWT] proxy download failed, retrying original flow-content URL"
            )
            input_filename = await file_cache.download_and_cache(url, "video")
        input_path = Path(file_cache.cache_dir) / input_filename
        return await self._process_local_video(input_path)

    async def _process_local_video(self, input_path: Path) -> str:
        output_path = self._build_output_path(input_path)
        queued_at = time.monotonic()
        async with self._semaphore:
            debug_logger.log_runtime_event("video_postprocessing_slot_acquired", stage="watermark_queue",
                                           duration_ms=int((time.monotonic() - queued_at) * 1000))
            valid_cached_output = False
            if output_path.exists():
                try:
                    await validate_video_file(output_path)
                    valid_cached_output = True
                except Exception:
                    # An interrupted older process may have left an MP4 header.
                    output_path.unlink(missing_ok=True)
            if not valid_cached_output:
                await self._run_gwt_video(input_path=input_path, output_path=output_path)

        return await self._upload_processed_video(output_path)

    def _build_output_path(self, input_path: Path) -> Path:
        suffix = input_path.suffix or ".mp4"
        # Do not reuse files produced by the former forced/legacy policy.
        return input_path.with_name(f"{input_path.stem}.gwt-auto-v2{suffix}")

    async def _run_gwt_video(self, *, input_path: Path, output_path: Path) -> None:
        command = (
            os.getenv("FLOW2API_GWT_VIDEO_BIN")
            or getattr(config, "gwt_video_command", "")
            or "gwt-video"
        )
        temporary = output_path.with_name(f"{output_path.stem}.{uuid.uuid4().hex}.partial.mp4")
        started_at = time.monotonic()
        debug_logger.log_info(f"[GWT] queue processing: {input_path.name}")
        try:
            # Auto detects both the current diamond and small Veo wordmark.
            # Legacy mode blindly subtracts the old text template even when
            # absent, leaving a dark "Veo" on previously unmarked videos.
            args = [command, "--no-banner", "--quiet", "--veo", "--mark", "auto", "--cpu",
                    "-i", str(input_path), "-o", str(temporary)]
            code, stdout, stderr = await self._execute_gwt(args)
            message = re.sub(r"\x1b\[[0-9;]*m", "", (stdout + stderr).decode("utf-8", errors="replace"))
            skipped = self._is_unmarked_video(code, message)
            if skipped:
                temporary.unlink(missing_ok=True)
                # Preserve audio, timing and every byte; mandatory S3 delivery
                # still runs after this step, with no upstream resubmission.
                await asyncio.to_thread(shutil.copyfile, input_path, temporary)
            elif code != 0:
                debug_logger.log_runtime_event("video_postprocessing_failed", stage="watermark",
                                               reason="auto", status_code=code)
                raise ResultStorageError("video_processing_failed")
            try:
                await validate_video_file(temporary)
            except Exception:
                raise ResultStorageError("video_processing_output_invalid") from None
            temporary.replace(output_path)
            debug_logger.log_runtime_event("video_postprocessing_completed", stage="watermark",
                                           reason="no_watermark_preserved" if skipped else "auto_detected",
                                           duration_ms=int((time.monotonic() - started_at) * 1000))
        except FileNotFoundError as exc:
            raise ResultStorageError("video_processor_unavailable") from exc
        finally:
            temporary.unlink(missing_ok=True)

    @staticmethod
    def _is_unmarked_video(code: int, message: str) -> bool:
        return (code == 1 and "[SKIP]" in message
                and ("no Gemini 3.5 diamond detected" in message or "no watermark detected" in message.lower())
                and not any(marker in message for marker in ("[ERROR]", "[FAIL]", "[FAILED]")))

    async def _execute_gwt(self, args):
        # CPU-only processing can legitimately exceed five minutes while other
        # services are busy. Keep a hard, configurable ceiling; never retry the
        # upstream generation or publish an incomplete/untreated file on timeout.
        try:
            timeout = max(300, min(900, int(os.getenv("FLOW2API_GWT_VIDEO_TIMEOUT_SECONDS", "900"))))
        except (TypeError, ValueError):
            timeout = 900
        debug_logger.log_runtime_event("video_postprocessing_started", stage="watermark",
                                       timeout_seconds=timeout)
        process = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            **({"start_new_session": True} if os.name != "nt" else {}),
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
            return process.returncode, stdout, stderr
        except asyncio.TimeoutError:
            raise ResultStorageError("video_processing_timeout") from None
        finally:
            if process.returncode is None:
                try:
                    if os.name != "nt":
                        os.killpg(process.pid, signal.SIGKILL)
                    else:
                        process.kill()
                except ProcessLookupError:
                    pass
                await process.communicate()

    async def _upload_processed_video(self, output_path: Path) -> str:
        debug_logger.log_info(f"[GWT] uploading processed video to S3: {output_path.name}")
        return await self._s3_uploader.upload_file(output_path, content_type="video/mp4")
