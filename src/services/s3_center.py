"""S3 Center index-mode control API and bounded, streaming object transfers."""
import asyncio
from datetime import datetime
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx


class ResultStorageError(RuntimeError):
    """Safe delivery failure; never retry generation or penalize an account."""

    def __init__(self, reason="transfer_failed"):
        self.reason = reason
        super().__init__("生成结果转存失败，请联系管理员处理，请勿重复提交。")


SINGLE_LIMIT = 256 * 1024 * 1024
PART_SIZE = 16 * 1024 * 1024


def checked_url(value):
    value = str(value or "")
    p = urlsplit(value)
    if p.scheme not in {"https", "http"} or not p.hostname or p.username or p.password or p.fragment:
        raise ResultStorageError("invalid_storage_url")
    return value


def expiry(value):
    try:
        date = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        if date.tzinfo is None:
            raise ValueError()
        return date.timestamp()
    except (ValueError, TypeError):
        raise ResultStorageError("invalid_expiry") from None


def grant(value, method):
    import time
    if not isinstance(value, dict) or value.get("method") != method:
        raise ResultStorageError("invalid_signed_method")
    url = checked_url(value.get("url"))
    expires = expiry(value.get("expires_at"))
    if expires <= time.time():
        raise ResultStorageError("expired_grant")
    headers = value.get("headers") or {}
    if not isinstance(headers, dict) or (method == "GET" and headers):
        raise ResultStorageError("unsupported_signed_headers")
    pairs = []
    for name, values in headers.items():
        if not isinstance(name, str) or not name.strip() or "\n" in name or "\r" in name:
            raise ResultStorageError("invalid_signed_header")
        for item in (values if isinstance(values, list) else [values]):
            if not isinstance(item, str) or "\n" in item or "\r" in item:
                raise ResultStorageError("invalid_signed_header")
            pairs.append((name, item))
    return url, pairs, expires


async def file_chunks(path, offset=0, size=None):
    with Path(path).open("rb") as source:
        source.seek(offset)
        remaining = size
        while remaining is None or remaining > 0:
            chunk = await asyncio.to_thread(source.read, min(1024 * 1024, remaining) if remaining is not None else 1024 * 1024)
            if not chunk:
                if remaining:
                    raise ResultStorageError("file_truncated")
                break
            yield chunk
            if remaining is not None:
                remaining -= len(chunk)


class S3CenterClient:
    def __init__(self, api_base, token, *, transport=None):
        self.base = checked_url(api_base).rstrip("/")
        if urlsplit(self.base).query:
            raise ResultStorageError("invalid_center_base")
        if not token:
            raise ResultStorageError("missing_center_token")
        self.token = token
        self.http = httpx.AsyncClient(timeout=httpx.Timeout(300, connect=20),
                                      follow_redirects=False, trust_env=False, transport=transport)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.http.aclose()

    async def control(self, method, path, body=None, idempotency=None):
        headers = {"Authorization": f"Bearer {self.token}"}
        if idempotency:
            headers["Idempotency-Key"] = idempotency
        for attempt in range(3):
            try:
                response = await self.http.request(method, self.base + path, headers=headers, json=body)
            except httpx.TransportError:
                response = None
            if response is not None and 200 <= response.status_code < 300:
                if response.status_code == 204:
                    return {}
                try:
                    result = response.json()
                    if isinstance(result, dict):
                        return result
                except ValueError:
                    pass
                raise ResultStorageError("invalid_control_response")
            retry = response is None or response.status_code in {408, 425, 429} or response.status_code >= 500
            if not retry or attempt == 2:
                status = response.status_code if response is not None else "transport"
                raise ResultStorageError(f"control_{status}") from None
            await asyncio.sleep(attempt + 1)

    async def put(self, signed, path, offset, size):
        url, headers, _ = grant(signed, "PUT")
        if not any(k.lower() == "content-length" for k, _ in headers):
            headers.append(("Content-Length", str(size)))
        for attempt in range(3):
            try:
                response = await self.http.put(url, headers=headers, content=file_chunks(path, offset, size))
            except httpx.TransportError:
                response = None
            if response is not None and 200 <= response.status_code < 300:
                return response.headers.get("etag")
            retry = response is None or response.status_code in {408, 425, 429} or response.status_code >= 500
            if not retry or attempt == 2:
                raise ResultStorageError("object_put_failed") from None
            await asyncio.sleep(attempt + 1)

    def validate_committed(self, value, record):
        if (value.get("id") != record["session_id"] or value.get("status") != "committed"
                or value.get("logical_key") != f'{record["bucket"]}/{record["key"]}'
                or value.get("declared_bytes") != record["size"]):
            raise ResultStorageError("commit_mismatch")

    async def upload(self, path, record, save):
        """Persist creation/commit before proceeding, including ambiguous complete recovery."""
        if record.get("status") == "committed":
            return
        multipart = record["size"] > SINGLE_LIMIT
        root = "/v1/multipart" if multipart else "/v1/uploads"
        if record.get("session_id"):
            state = await self.control("GET", f'{root}/{quote(record["session_id"], safe="")}')
            if state.get("status") == "committed":
                self.validate_committed(state, record)
                record["status"] = "committed"
                await save(record)
                return
        created = await self.control("POST", root, {"bucket": record["bucket"], "key": record["key"],
            "size": record["size"], "content_type": record["content_type"]}, record["idempotency_key"])
        session_id = created.get("id")
        if not isinstance(session_id, str) or not session_id or len(session_id) > 200:
            raise ResultStorageError("invalid_session_id")
        record["session_id"] = session_id
        await save(record)
        if created.get("status") == "committed":
            self.validate_committed(created, record)
            record["status"] = "committed"
            await save(record)
            return
        complete_started = False
        try:
            if created.get("status") != "url_issued" or created.get("declared_bytes") != record["size"]:
                raise ResultStorageError("session_mismatch")
            if created.get("logical_key", f'{record["bucket"]}/{record["key"]}') != f'{record["bucket"]}/{record["key"]}':
                raise ResultStorageError("session_key_mismatch")
            endpoint = f'{root}/{quote(session_id, safe="")}'
            if multipart:
                parts = []
                count = (record["size"] + PART_SIZE - 1) // PART_SIZE
                if count > 10000:
                    raise ResultStorageError("too_many_parts")
                for number in range(1, count + 1):
                    signed = await self.control("POST", endpoint + "/parts/presign", {"part_number": number})
                    offset = (number - 1) * PART_SIZE
                    etag = await self.put(signed.get("request"), path, offset, min(PART_SIZE, record["size"] - offset))
                    if not etag:
                        raise ResultStorageError("missing_part_etag")
                    parts.append({"part_number": number, "etag": etag})
                body = {"parts": parts}
            else:
                await self.put(created.get("upload"), path, 0, record["size"])
                body = None
            complete_started = True
            completed = await self.control("POST", endpoint + "/complete", body)
            self.validate_committed(completed, record)
            record["status"] = "committed"
            await save(record)
        except BaseException:
            # Never abort a possibly committed upload after complete/timeout/cancellation.
            if not complete_started:
                try:
                    await self.control("DELETE", f'{root}/{quote(session_id, safe="")}' + ("/abort" if multipart else ""))
                    import uuid
                    record.update(session_id=None, idempotency_key=uuid.uuid4().hex)
                    await save(record)
                except Exception:
                    pass
            raise

    async def presign(self, record):
        value = await self.control("POST", "/v1/objects/presign", {
            "bucket": record["bucket"], "key": record["key"], "method": "GET"})
        if (value.get("bucket") != record["bucket"] or value.get("key") != record["key"]
                or value.get("size_bytes") != record["size"]):
            raise ResultStorageError("presign_object_mismatch")
        url, _, expires = grant(value.get("request"), "GET")
        return url, expires
