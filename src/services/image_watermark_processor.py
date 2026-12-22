"""Detect visible Gemini corner marks before image delivery (never force removal)."""
import asyncio
import os
import shutil
import signal
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PIL import Image, ImageChops

from ..core.config import config
from .s3_center import ResultStorageError


class ImageWatermarkProcessor:
    def __init__(self, file_cache):
        self.file_cache = file_cache
        self._condition = asyncio.Condition()
        self._active = 0
        self._capabilities = None
        self._probe_lock = asyncio.Lock()

    @asynccontextmanager
    async def _slot(self):
        # Read the live limit without replacing a semaphore with active holders.
        async with self._condition:
            while self._active >= config.gwt_image_concurrency:
                try:
                    await asyncio.wait_for(self._condition.wait(), 0.5)
                except asyncio.TimeoutError:
                    pass
            self._active += 1
        try:
            yield
        finally:
            async with self._condition:
                self._active -= 1
                self._condition.notify_all()

    async def ensure_available(self):
        command = config.gwt_image_command
        executable = shutil.which(command)
        if not executable:
            raise ResultStorageError("image_processing_tool_unavailable")
        stat = Path(executable).stat()
        identity = (executable, stat.st_mtime_ns, stat.st_size)
        async with self._probe_lock:
            if self._capabilities and self._capabilities[0] == identity:
                return self._capabilities[1:]
            code, output = await self._execute([executable, "--help"], timeout=10)
            if code != 0 or any(flag not in output for flag in (
                "--fallback-region", "--snap-threshold", "--snap-max-size", "--denoise", "--strength"
            )):
                raise ResultStorageError("image_processing_tool_incompatible")
            self._capabilities = (identity, executable, "--cpu" in output)
            return self._capabilities[1:]

    async def _execute(self, args, timeout=90):
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                **({"start_new_session": True} if os.name != "nt" else {}),
            )
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
            return process.returncode, (stdout + stderr).decode("utf-8", errors="replace")
        except asyncio.TimeoutError:
            raise ResultStorageError("image_processing_timeout") from None
        except OSError:
            raise ResultStorageError("image_processing_tool_unavailable") from None
        finally:
            if process is not None and process.returncode is None:
                try:
                    if os.name == "nt":
                        process.kill()
                    else:
                        os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                await process.communicate()

    def _cache_path(self, filename):
        root = Path(self.file_cache.cache_dir).resolve()
        if not filename or Path(filename).name != filename or "\\" in filename:
            raise ResultStorageError("image_processing_input_invalid")
        path = root / filename
        if path.is_symlink() or path.resolve().parent != root or not path.is_file():
            raise ResultStorageError("image_processing_input_invalid")
        return path

    async def _source(self, url, base_url):
        source, base = urlsplit(url), urlsplit(base_url.rstrip("/"))
        prefix = base.path.rstrip("/") + "/tmp/"
        if (source.scheme, source.netloc) == (base.scheme, base.netloc) and source.path.startswith(prefix):
            return self._cache_path(unquote(source.path[len(prefix):]))
        filename = await self.file_cache.download_and_cache(url, "image")
        return self._cache_path(filename)

    @staticmethod
    def _inspect(path):
        if path.stat().st_size > 64 * 1024 * 1024:
            raise ResultStorageError("image_processing_input_invalid")
        with Image.open(path) as image:
            width, height = image.size
            if min(width, height) < 32 or width * height > 40_000_000:
                raise ResultStorageError("image_processing_input_invalid")
            # OpenCV's image decoder discards alpha and animation: preserve those originals.
            supported = (image.format in {"PNG", "JPEG", "WEBP"} and image.mode == "RGB"
                         and "transparency" not in image.info and getattr(image, "n_frames", 1) == 1
                         and image.getexif().get(274, 1) == 1)
        with Image.open(path) as image:
            image.verify()
        return width, height, supported

    @staticmethod
    def _region(width, height):
        # Flow's marks can be inset ~100px at 1K; br:auto misses that location.
        side = min(width, height, max(160, min(1024, int(min(width, height) * 0.4))))
        return width - side, height - side, side, side

    @staticmethod
    def _validate_output(source, output, region):
        with Image.open(source) as original, Image.open(output) as processed:
            if processed.format != "PNG" or processed.mode != "RGB" or processed.size != original.size:
                raise ResultStorageError("image_processing_output_invalid")
            processed.load()
            box = ImageChops.difference(original, processed).getbbox()
            if box:
                x, y, width, height = region
                if box[0] < x or box[1] < y or box[2] > x + width or box[3] > y + height:
                    raise ResultStorageError("image_processing_output_invalid")
            return box is not None

    async def prepare(self, url, public_base_url, diagnostics):
        """Return original bytes/URL on a confident skip; only publish checked PNGs."""
        started = time.monotonic()
        diagnostics.update(status="pending")
        partial = None
        try:
            executable, cpu = await self.ensure_available()
            async with self._slot():
                diagnostics["queue_ms"] = round((time.monotonic() - started) * 1000)
                source = await self._source(url, public_base_url)
                width, height, supported = await asyncio.to_thread(self._inspect, source)
                if not supported:
                    diagnostics.update(status="skipped", reason="unsupported_image_mode")
                    return url
                region = self._region(width, height)
                final = source.parent / (uuid.uuid4().hex + ".gwt.png")
                partial = final.with_name(final.stem + ".partial.png")
                max_size = min(320, max(160, round(min(width, height) / 756 * 160)))
                args = [executable, "--no-banner", "--quiet"]
                if cpu:
                    args.append("--cpu")
                args += ["--fallback-region", ",".join(map(str, region)), "--snap",
                         "--snap-threshold", "0.65", "--snap-min-size", "16",
                         "--snap-max-size", str(max_size), "--denoise", "ai", "--strength", "120",
                         "-i", str(source), "-o", str(partial)]
                code, message = await self._execute(args)
                verified_region = None
                if code == 1 and "[SKIP]" in message and not any(
                    value in message for value in ("[ERROR]", "[FAIL]", "[FAILED]")
                ):
                    # Spatial matching can miss a white star crossing a bright
                    # background and dark subject. Verify its visible contour
                    # independently before permitting a tightly bounded repair.
                    from .image_watermark_detector import detect_corner_mark, restored_edges_are_safe
                    match = await asyncio.to_thread(detect_corner_mark, source, region)
                    if match is None:
                        diagnostics.update(status="skipped", reason="no_confident_watermark")
                        return url
                    verified_region = match["region"]
                    diagnostics.update(detector="verified_edges", edge_support=round(match["support"], 3),
                                       region=list(verified_region))
                    partial.unlink(missing_ok=True)
                    # Force only this independently verified position. Never
                    # force a guessed/default location or a legacy video mask.
                    directed = [executable, "--no-banner", "--quiet", "--no-legacy",
                                "--force", "--region", ",".join(map(str, verified_region)),
                                "--denoise", "ai", "--strength", "120",
                                "-i", str(source), "-o", str(partial)]
                    if cpu:
                        directed.append("--cpu")
                    code, message = await self._execute(directed)
                if code != 0:
                    raise ResultStorageError("image_processing_failed")
                changed = await asyncio.to_thread(self._validate_output, source, partial, region)
                if verified_region and not await asyncio.to_thread(
                    restored_edges_are_safe, source, partial, verified_region
                ):
                    diagnostics.update(status="skipped", reason="postprocess_quality_rejected")
                    return url
                if not changed:
                    diagnostics.update(status="skipped", reason="unchanged")
                    return url
                partial.replace(final)
                diagnostics.update(status="removed", width=width, height=height)
                return f"{public_base_url.rstrip('/')}/tmp/{final.name}"
        except asyncio.CancelledError:
            diagnostics.update(status="cancelled")
            raise
        except Exception as exc:
            reason = exc.reason if isinstance(exc, ResultStorageError) else "image_processing_failed"
            diagnostics.update(status="failed", reason=reason)
            raise ResultStorageError(reason) from None
        finally:
            if partial is not None:
                partial.unlink(missing_ok=True)
            diagnostics["total_ms"] = round((time.monotonic() - started) * 1000)
