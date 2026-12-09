"""Explicit local history/cache cleanup; credentials and cloud indexes are retained."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
import re

from fastapi import HTTPException
from starlette.responses import JSONResponse


class MaintenanceGate:
    def __init__(self):
        self.active_requests = 0
        self.cleaning = False

    @asynccontextmanager
    async def exclusive(self):
        # No await between checking and setting: atomic on the app event loop.
        if self.cleaning or self.active_requests:
            raise HTTPException(409, "仍有请求正在处理，请稍后清理")
        self.cleaning = True
        try:
            yield
        finally:
            self.cleaning = False


maintenance_gate = MaintenanceGate()


class MaintenanceMiddleware:
    def __init__(self, app, gate=maintenance_gate):
        self.app, self.gate = app, gate

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        protected = path.startswith(("/v1/", "/v1beta/", "/models/", "/api/v3/", "/tmp/"))
        if scope["type"] != "http" or not protected:
            return await self.app(scope, receive, send)
        if self.gate.cleaning:
            response = JSONResponse({"error": {"message": "服务正在清理，请稍后重试", "code": "maintenance"}},
                                    status_code=503, headers={"Retry-After": "5"})
            return await response(scope, receive, send)
        self.gate.active_requests += 1
        try:
            # Track the entire streaming response, not just its headers.
            await self.app(scope, receive, send)
        finally:
            self.gate.active_requests -= 1


TASK_TABLES = ("tasks", "async_task_queue", "image_response_tasks")
TERMINAL = "status IN ('completed','failed')"
# FileCache's own hash names, optional upscale/watermark output and staging suffix.
CACHE_NAME = re.compile(r"^[a-f0-9]{32}(?:_[124][kK])?(?:\.gwt)?\.[a-zA-Z0-9]{1,8}(?:\.part|\.[a-f0-9]{32}\.download)?$")


def cache_files(cache_dir):
    root = Path(cache_dir).resolve(strict=True)
    for path in root.iterdir():
        if CACHE_NAME.fullmatch(path.name) and not path.is_symlink() and path.is_file():
            if path.resolve().parent == root:
                yield path


def cache_summary(cache_dir):
    files = list(cache_files(cache_dir))
    return {"files": len(files), "bytes": sum(p.stat().st_size for p in files if p.exists())}


async def history_counts(connection):
    counts, active = {}, 0
    for table in TASK_TABLES:
        total, running = await (await connection.execute(
            f"SELECT COUNT(*), COALESCE(SUM(CASE WHEN {TERMINAL} THEN 0 ELSE 1 END),0) FROM {table}"
        )).fetchone()
        counts[table] = total - running
        active += running
    total, running = await (await connection.execute(
        "SELECT COUNT(*), COALESCE(SUM(CASE WHEN status_code=102 THEN 1 ELSE 0 END),0) FROM request_logs"
    )).fetchone()
    counts["request_logs"] = total - running
    return {"records": counts, "active_tasks": active, "active_logs": running}


async def preview(db, cache_dir):
    async with db._connect() as connection:
        state = await history_counts(connection)
    state["cache"] = await asyncio.to_thread(cache_summary, cache_dir)
    state["active_requests"] = maintenance_gate.active_requests
    return state


def clear_cache(cache_dir):
    removed, size, failed = 0, 0, 0
    for path in cache_files(cache_dir):
        try:
            length = path.stat().st_size
            path.unlink()
            removed += 1
            size += length
        except FileNotFoundError:
            pass
        except OSError:
            failed += 1
    return {"files": removed, "bytes": size, "failed_files": failed}


def clear_debug_log(logger):
    # Truncate the existing open log under its handler lock; never remove a
    # directory or follow a symlink. Docker-managed container logs are external.
    for handler in logger.logger.handlers:
        if getattr(handler, "baseFilename", None) != str(logger.log_file.resolve()):
            continue
        handler.acquire()
        try:
            if logger.log_file.is_symlink():
                continue
            if handler.stream is not None:
                handler.flush()
                handler.stream.seek(0)
                handler.stream.truncate(0)
        finally:
            handler.release()


async def cleanup(db, cache_dir, scope, *, gate=maintenance_gate, logger=None):
    if scope not in {"tasks", "cache", "all"}:
        raise HTTPException(422, "不支持的清理范围")
    operation = asyncio.create_task(_cleanup(db, cache_dir, scope, gate=gate, logger=logger))
    try:
        return await asyncio.shield(operation)
    except asyncio.CancelledError:
        # A client disconnect must not release admission while a file-deletion
        # thread is still running. Finish the already confirmed operation.
        await operation
        raise


async def _cleanup(db, cache_dir, scope, *, gate, logger):
    async with gate.exclusive():
        async with db._connect(write=True) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            state = await history_counts(connection)
            if state["active_tasks"] or state["active_logs"]:
                raise HTTPException(409, "仍有排队或执行中的任务，请等待任务结束后清理")
            deleted = {}
            if scope in {"tasks", "all"}:
                for table in TASK_TABLES:
                    cursor = await connection.execute(f"DELETE FROM {table} WHERE {TERMINAL}")
                    deleted[table] = cursor.rowcount
                cursor = await connection.execute("DELETE FROM request_logs WHERE status_code<>102")
                deleted["request_logs"] = cursor.rowcount
                await db._set_app_metadata_value(connection, "request_logs_cleared_at",
                    str(datetime.now(timezone.utc).timestamp()))
            await connection.commit()
        cache = {"files": 0, "bytes": 0, "failed_files": 0}
        if scope in {"cache", "all"}:
            cache = await asyncio.to_thread(clear_cache, cache_dir)
        if scope == "all" and logger is not None:
            await asyncio.to_thread(clear_debug_log, logger)
        return {"success": True, "deleted": deleted, "cache": cache}
