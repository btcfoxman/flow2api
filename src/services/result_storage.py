"""One delivery boundary for generated images, videos and local result files."""
import asyncio
import hashlib
import json
import mimetypes
import time
import uuid
import weakref
from pathlib import Path
from urllib.parse import unquote, urlsplit

from ..core.config import config
from ..core.result_urls import rewrite_result_url
from .s3_center import ResultStorageError, S3CenterClient, checked_url
from .s3_uploader import S3Uploader


def file_digest(path):
    value = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def result_content_type(path):
    with path.open("rb") as source:
        header = source.read(16)
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if header.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "image/webp"
    if header.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return mimetypes.guess_type(path.name)[0] or "application/octet-stream"


class ResultStorage:
    def __init__(self, db, file_cache):
        self.db, self.file_cache = db, file_cache
        self._schema_ready = False
        self._schema_lock = asyncio.Lock()
        self._locks = weakref.WeakValueDictionary()
        self._slots = asyncio.Semaphore(4)

    @property
    def enabled(self):
        return config.result_storage_config["result_transfer_enabled"]

    def ensure_available(self):
        cfg = config.result_storage_config
        if cfg["s3_backend"] == "s3":
            S3Uploader().ensure_available()
        elif cfg["s3_backend"] == "s3_center":
            checked_url(cfg["s3_center_api_base"])
            if not cfg["s3_center_token"] or not cfg["s3_center_bucket"]:
                raise ResultStorageError("missing_center_configuration")
        else:
            raise ResultStorageError("invalid_storage_backend")

    def _lock(self, identity):
        lock = self._locks.get(identity)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[identity] = lock
        return lock

    async def _schema(self):
        if self._schema_ready:
            return
        async with self._schema_lock:
            if not self._schema_ready:
                async with self.db._connect(write=True) as db:
                    await db.execute("CREATE TABLE IF NOT EXISTS result_storage_objects (id TEXT PRIMARY KEY, metadata TEXT NOT NULL)")
                    await db.execute("CREATE TABLE IF NOT EXISTS result_storage_aliases (url_hash TEXT PRIMARY KEY, object_id TEXT NOT NULL)")
                    await db.commit()
                self._schema_ready = True

    async def _record(self, identity):
        await self._schema()
        async with self.db._connect() as db:
            row = await (await db.execute("SELECT metadata FROM result_storage_objects WHERE id=?", (identity,))).fetchone()
            return json.loads(row[0]) if row else None

    async def _save(self, record):
        await self._schema()
        async with self.db._connect(write=True) as db:
            await db.execute("INSERT OR REPLACE INTO result_storage_objects (id,metadata) VALUES (?,?)",
                             (record["id"], json.dumps(record)))
            if record.get("url"):
                await db.execute("INSERT OR REPLACE INTO result_storage_aliases (url_hash,object_id) VALUES (?,?)",
                                 (hashlib.sha256(record["url"].encode()).hexdigest(), record["id"]))
            await db.commit()

    async def _lookup_url(self, url):
        await self._schema()
        async with self.db._connect() as db:
            row = await (await db.execute("SELECT object_id FROM result_storage_aliases WHERE url_hash=?",
                (hashlib.sha256(url.encode()).hexdigest(),))).fetchone()
        return row[0] if row else None

    async def _remember_source(self, source_url, stored_url):
        identity = await self._lookup_url(stored_url)
        if identity:
            async with self.db._connect(write=True) as db:
                await db.execute("INSERT OR REPLACE INTO result_storage_aliases (url_hash,object_id) VALUES (?,?)",
                    (hashlib.sha256(source_url.encode()).hexdigest(), identity))
                await db.commit()

    async def _fresh(self, record):
        if record.get("url") and (record["backend"] == "s3" or record.get("expires_at", 0) > time.time() + 30):
            return record["url"]
        cfg = config.result_storage_config
        if record["api_base"] != cfg["s3_center_api_base"].rstrip("/"):
            raise ResultStorageError("center_configuration_changed")
        async with S3CenterClient(record["api_base"], cfg["s3_center_token"]) as client:
            record["url"], record["expires_at"] = await client.presign(record)
        await self._save(record)
        return record["url"]

    async def refresh_url(self, url):
        """Refresh historical URLs even after transfer is disabled/backend switches."""
        identity = await self._lookup_url(url)
        if identity is None:
            return url
        async with self._lock(identity):
            return await self._fresh(await self._record(identity))

    async def refresh_payload(self, payload, media_type="image", public_base_url=""):
        """Only replace URL fields; do not inspect/alter prompts or arbitrary text."""
        if isinstance(payload, list):
            return [await self.refresh_payload(value, media_type, public_base_url) for value in payload]
        if isinstance(payload, dict):
            result = {}
            for key, value in payload.items():
                if key in {"url", "result_url", "video_url", "image_url", "fileUri"} and isinstance(value, str):
                    # Historical completed tasks may predate storage. Migrate once on read.
                    kind = "video" if key == "video_url" else media_type
                    if await self._lookup_url(value):
                        result[key] = await self.refresh_url(value)
                    else:
                        result[key] = await self.deliver(value, kind, public_base_url)
                else:
                    result[key] = await self.refresh_payload(value, media_type, public_base_url)
            return result
        return payload

    async def upload_file(self, path, *, content_type=None):
        """Forced upload used by processed videos regardless of global switch."""
        path = Path(path)
        try:
            self.ensure_available()
            size = path.stat().st_size
            if size <= 0:
                raise ResultStorageError("empty_result")
            digest = await asyncio.to_thread(file_digest, path)
            cfg = config.result_storage_config
            classic = S3Uploader()._load_config()
            backend = cfg["s3_backend"]
            bucket = cfg["s3_center_bucket"] if backend == "s3_center" else classic.bucket
            prefix = cfg["s3_center_prefix"] if backend == "s3_center" else classic.prefix
            destination = cfg["s3_center_api_base"].rstrip("/") if backend == "s3_center" else classic.endpoint
            content_type = content_type or result_content_type(path)
            # Content + destination + extension distinguish processed files and formats.
            identity = hashlib.sha256(json.dumps([backend, destination, bucket, prefix, digest, path.suffix, content_type]).encode()).hexdigest()
            async with self._lock(identity):
                record = await self._record(identity)
                if record is None:
                    key = "/".join(filter(None, [prefix.strip("/"), identity + path.suffix.lower()]))
                    if any(part in {".", ".."} for part in key.split("/")):
                        raise ResultStorageError("invalid_object_prefix")
                    record = {"id": identity, "backend": backend, "api_base": destination, "bucket": bucket,
                              "key": key, "size": size, "content_type": content_type, "status": "pending",
                              "idempotency_key": "flow2api:" + uuid.uuid4().hex}
                    await self._save(record)
                if record["status"] != "committed":
                    async with self._slots:
                        if backend == "s3_center":
                            async with S3CenterClient(destination, cfg["s3_center_token"]) as client:
                                await client.upload(path, record, self._save)
                        else:
                            record["url"] = await S3Uploader().upload_file(path, content_type=content_type, object_key=record["key"])
                            record["status"] = "committed"
                            await self._save(record)
                return await self._fresh(record)
        except ResultStorageError:
            raise
        except Exception:
            raise ResultStorageError() from None

    async def deliver(self, url, media_type, public_base_url):
        if not self.enabled:
            mapping = config.result_storage_config["result_url_rewrite_map"]
            if mapping and mapping.strip() != "{}":
                # Forced processed-video uploads must never have their signed URL rewritten.
                if await self._lookup_url(url):
                    return await self.refresh_url(url)
                return rewrite_result_url(url, mapping)
            return url
        # A poll burst for one historical URL should download/upload only once.
        async with self._lock("source:" + hashlib.sha256(url.encode()).hexdigest()):
            return await self._deliver_and_remember(url, media_type, public_base_url)

    async def _deliver_and_remember(self, url, media_type, public_base_url):
        try:
            if await self._lookup_url(url):
                return await self.refresh_url(url)
            self.ensure_available()
            parsed, base = urlsplit(url), urlsplit(public_base_url)
            cache_prefix = base.path.rstrip("/") + "/tmp/"
            if parsed.scheme == base.scheme and parsed.netloc == base.netloc and parsed.path.startswith(cache_prefix):
                filename = unquote(parsed.path[len(cache_prefix):])
                path = Path(self.file_cache.cache_dir) / filename
                if (not filename or "/" in filename or "\\" in filename or path.is_symlink()
                        or path.resolve().parent != Path(self.file_cache.cache_dir).resolve()):
                    raise ResultStorageError("invalid_local_result_path")
            elif url.startswith("data:image/"):
                filename = await self.file_cache.cache_base64_image(url.split(",", 1)[1], "result")
                path = Path(self.file_cache.cache_dir) / filename
            else:
                filename = await self.file_cache.download_and_cache(url, media_type)
                path = Path(self.file_cache.cache_dir) / filename
            stored_url = await self.upload_file(path)
            await self._remember_source(url, stored_url)
            return stored_url
        except ResultStorageError:
            raise
        except Exception:
            raise ResultStorageError("result_download_failed") from None
