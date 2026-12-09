"""Token manager for Flow2API with AT auto-refresh"""
import asyncio
import hashlib
import time
from contextlib import AsyncExitStack
from datetime import datetime, timedelta, timezone
from typing import Optional, List
from ..core.database import Database
from ..core.config import config
from ..core.credits import (
    get_minimum_generation_credits,
    has_minimum_generation_credits,
    normalize_credits,
)
from ..core.models import Token, Project
from ..core.logger import debug_logger
from ..core.monitoring import record_token_refresh
from ..core.session_availability import SessionAvailability
from .flow_client import FlowClient
from .proxy_manager import ProxyManager


class TokenManager:
    """Token lifecycle manager with AT auto-refresh"""

    def __init__(self, db: Database, flow_client: FlowClient):
        self.db = db
        self.flow_client = flow_client
        self._refresh_lock_guard = asyncio.Lock()
        self._project_lock_guard = asyncio.Lock()
        self._refresh_locks: dict[int, asyncio.Lock] = {}
        self._project_locks: dict[int, asyncio.Lock] = {}
        self._refresh_futures: dict[int, asyncio.Task] = {}
        self._credits_refresh_futures: dict[int, asyncio.Task] = {}
        self._credits_refresh_round_lock = asyncio.Lock()
        self._periodic_credits_refresh_task: Optional[asyncio.Task] = None
        self.native_sessions = SessionAvailability()
        self._flow_verified = {}
        self._flow_project_snapshots = {}
        self._flow_account_reads: dict[tuple, asyncio.Task] = {}
        self._flow_account_waiters: dict[asyncio.Task, int] = {}
        self._flow_sync_lock = asyncio.Lock()

    @staticmethod
    def uses_flow_session(token) -> bool:
        return getattr(token, "auth_mode", "labs") == "flow"

    def _flow_verification_fresh(self, token) -> bool:
        revision, checked = self._flow_verified.get(token.id, (None, 0))
        return revision == self.native_sessions._revision(token) and time.monotonic() - checked < 60

    def _project_snapshot_identity(self, token):
        return self.native_sessions._revision(token), str(getattr(token, "email", "") or "").strip().lower()

    async def _read_flow_account(self, token):
        """Share only in-flight probes of the same account/credential revision.

        One cancelled caller must not cancel another caller's verification. The
        last departing caller still cancels and awaits browser work, so timeouts
        and shutdown cannot leave detached probes running.
        """
        key = (token.id, *self._project_snapshot_identity(token))
        task = self._flow_account_reads.get(key)
        if task is None or task.done():
            task = asyncio.create_task(self._read_flow_account_once(token))
            self._flow_account_reads[key] = task
        self._flow_account_waiters[task] = self._flow_account_waiters.get(task, 0) + 1
        try:
            return await asyncio.shield(task)
        finally:
            remaining = self._flow_account_waiters[task] - 1
            if remaining:
                self._flow_account_waiters[task] = remaining
            else:
                self._flow_account_waiters.pop(task, None)
                if self._flow_account_reads.get(key) is task:
                    self._flow_account_reads.pop(key, None)
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _read_flow_account_once(self, token):
        from .browser_captcha_native_cdp import BrowserCaptchaService
        if config.captcha_method != "native_cdp":
            raise ValueError("Flow session accounts require native_cdp")
        service = await BrowserCaptchaService.get_instance(self.db)
        try:
            snapshot = await service.flow_account_snapshot(token.id, token.email)
        except BaseException:
            cached = self._flow_project_snapshots.get(token.id)
            if cached and cached[0] == self._project_snapshot_identity(token):
                self._flow_project_snapshots.pop(token.id, None)
            raise
        current = await self.db.get_token(token.id)
        if current is None or self._project_snapshot_identity(current) != self._project_snapshot_identity(token):
            raise ValueError("Flow credentials changed during verification")
        await self.db.update_token(token.id, credits=snapshot["credits"], user_paygate_tier=snapshot["userPaygateTier"])
        self._flow_verified[token.id] = (self.native_sessions._revision(token), time.monotonic())
        self.native_sessions.verified(token)
        self._flow_project_snapshots[token.id] = (
            self._project_snapshot_identity(token), time.monotonic(),
            [dict(project) for project in snapshot["projects"]],
        )
        return snapshot

    def _cached_flow_projects(self, token):
        cached = self._flow_project_snapshots.get(token.id)
        ttl = config.flow_project_cache_ttl_seconds
        if (cached and ttl > 0 and cached[0] == self._project_snapshot_identity(token)
                and time.monotonic() - cached[1] < ttl
                and self._flow_verification_fresh(token) and self.native_sessions.available(token)):
            return [dict(project) for project in cached[2]]
        return None

    async def sync_flow_session(self, cookies, proxy_url, *, expected_email="", auto_enable=True):
        """New-site-only sync. Identity is verified before looking up/writing an account."""
        from .browser_captcha_native_cdp import BrowserCaptchaService, NativeCdpAccountBrowser
        from ..core.native_session_state import local_session_state
        from ..core.generation_errors import NativeSessionError
        if self._flow_sync_lock.locked():
            raise NativeSessionError("flow_account_busy", protocol="angular")
        async with self._flow_sync_lock:
            if expected_email:
                candidates = await self.db.get_all_tokens()
                if any(str(t.email or '').strip().lower() == expected_email.strip().lower()
                       and local_session_state(t.id) for t in candidates):
                    raise NativeSessionError("local_session_external_sync_forbidden", protocol="angular")
            service = await BrowserCaptchaService.get_instance(self.db)
            snapshot = await service.verify_flow_import(cookies, proxy_url, expected_email)
            email = snapshot["email"]
            matches = [t for t in await self.db.get_all_tokens() if str(t.email or "").strip().lower() == email]
            if len(matches) > 1:
                raise NativeSessionError("flow_identity_ambiguous", protocol="angular")
            existing = matches[0] if matches else None
            if existing and local_session_state(existing.id):
                raise NativeSessionError("local_session_external_sync_forbidden", protocol="angular")
            project = snapshot["projects"][0] if snapshot["projects"] else {}
            identity_key = "flow:" + hashlib.sha256(email.encode()).hexdigest()
            fields = dict(auth_mode="flow", at=None, at_expires=None, google_cookies=snapshot["google_cookies"],
                          captcha_proxy_url=proxy_url, credits=snapshot["credits"],
                          user_paygate_tier=snapshot["userPaygateTier"], is_active=False,
                          current_project_id=project.get("project_id"), current_project_name=project.get("project_name"))
            async with AsyncExitStack() as stack:
                if existing:
                    token_id = existing.id
                    worker = service._workers.get(token_id)
                    if worker is None:
                        worker = NativeCdpAccountBrowser(token_id, self.db)
                        service._workers[token_id] = worker
                    if worker.is_busy:
                        raise NativeSessionError("flow_account_busy", protocol="angular")
                    await stack.enter_async_context(worker.solve_lock)
                    # Do not test is_busy after acquiring our own lock: it includes
                    # solve_lock.locked(). Keep the lock through the credential write.
                    if worker.busy_count or worker._video_submit_reservations:
                        raise NativeSessionError("flow_account_busy", protocol="angular")
                    await worker.stop(reason="flow_session_import")
                    await self.db.update_token(token_id, st=identity_key, **fields)
                else:
                    # Compatibility with the legacy UNIQUE NOT NULL ST column. This is
                    # a non-secret database identity, NEVER an OAuth/session credential.
                    token_id = await self.db.add_token(Token(st=identity_key, email=email, name=email.split("@")[0], **fields))
            self.native_sessions.discard(token_id)
            self._flow_verified.pop(token_id, None)
            verified = await self.verify_native_session(token_id)
            active = bool(verified and (auto_enable or (existing and existing.is_active)))
            if active:
                await self.enable_token(token_id)
            return {"token_id": token_id, "email": email, "action": "updated" if existing else "added",
                    "native_session_verified": verified, "account_active": active,
                    "auth_mode": "flow", "flow_identity_verified": True}

    async def _get_token_lock(
        self,
        lock_map: dict[int, asyncio.Lock],
        guard: asyncio.Lock,
        token_id: int,
    ) -> asyncio.Lock:
        """按 token 维度获取锁，避免不同 token 之间串行阻塞。"""
        async with guard:
            lock = lock_map.get(token_id)
            if lock is None:
                lock = asyncio.Lock()
                lock_map[token_id] = lock
            return lock

    def _get_project_pool_size(self) -> int:
        """读取当前生效的单 Token 项目池大小配置。"""
        try:
            return max(1, min(50, int(config.personal_project_pool_size or 4)))
        except Exception:
            return 4

    def _sort_projects(self, projects: List[Project]) -> List[Project]:
        """Sort projects in a stable order for round-robin selection."""
        return sorted(projects, key=lambda project: (project.id or 0, project.project_id))

    def _normalize_project_name_base(self, project_name: Optional[str] = None) -> str:
        """Normalize a project base name for pooled creation."""
        raw_name = (project_name or "").strip()
        if raw_name:
            parts = raw_name.rsplit(" ", 1)
            if len(parts) == 2 and parts[1].startswith("P") and parts[1][1:].isdigit():
                return parts[0]
            return raw_name
        return datetime.now().strftime("%b %d - %H:%M")

    def _build_project_name(self, pool_index: int, base_name: Optional[str] = None) -> str:
        """Build a project name for the pool."""
        normalized_base = self._normalize_project_name_base(base_name)
        return f"{normalized_base} P{pool_index}"

    async def get_personal_warmup_project_ids(
        self,
        tokens: Optional[List[Token]] = None,
        limit: Optional[int] = None,
    ) -> List[str]:
        """返回 personal 模式启动时建议预热的项目 ID 列表。"""
        token_list = tokens if tokens is not None else await self.get_all_tokens()
        pool_size = self._get_project_pool_size()
        warmup_ids: List[str] = []
        seen_projects: set[str] = set()

        try:
            warmup_limit = None if limit is None else max(1, int(limit))
        except Exception:
            warmup_limit = None

        for token in token_list:
            if not token or not token.is_active:
                continue

            candidate_ids: List[str] = []
            current_project_id = str(token.current_project_id or "").strip()
            if current_project_id:
                candidate_ids.append(current_project_id)

            projects = [project for project in await self.db.get_projects_by_token(token.id) if project.is_active]
            for project in self._sort_projects(projects):
                project_id = str(project.project_id or "").strip()
                if project_id and project_id not in candidate_ids:
                    candidate_ids.append(project_id)

            for project_id in candidate_ids[:pool_size]:
                if project_id in seen_projects:
                    continue
                seen_projects.add(project_id)
                warmup_ids.append(project_id)
                if warmup_limit is not None and len(warmup_ids) >= warmup_limit:
                    return warmup_ids

        return warmup_ids

    async def _create_project_for_token(self, token: Token, pool_index: int, base_name: Optional[str] = None) -> Project:
        """Create a new pooled project for a token and persist it."""
        project_name = self._build_project_name(pool_index, base_name)
        project_id = await self.flow_client.create_project(token.st, project_name)
        debug_logger.log_info(
            f"[PROJECT] Created pooled project for token {token.id}: {project_name} ({project_id})"
        )
        project = Project(
            project_id=project_id,
            token_id=token.id,
            project_name=project_name,
        )
        project.id = await self.db.add_project(project)
        return project

    def _select_next_project(self, token: Token, projects: List[Project]) -> Project:
        """Select the next project from the pool in round-robin order."""
        ordered_projects = self._sort_projects(projects)
        if not ordered_projects:
            raise ValueError("No available projects for token")

        if len(ordered_projects) == 1:
            return ordered_projects[0]

        if token.current_project_id:
            for index, project in enumerate(ordered_projects):
                if project.project_id == token.current_project_id:
                    return ordered_projects[(index + 1) % len(ordered_projects)]

        return ordered_projects[0]

    # ========== Token CRUD ==========

    async def get_all_tokens(self) -> List[Token]:
        """Get all tokens"""
        return await self.db.get_all_tokens()

    async def get_active_tokens(self) -> List[Token]:
        """Get all active tokens"""
        return await self.db.get_active_tokens()

    async def get_token(self, token_id: int) -> Optional[Token]:
        """Get token by ID"""
        return await self.db.get_token(token_id)

    async def verify_native_session(self, token_id: int) -> bool:
        """A sync receipt is not a target-browser authentication verdict."""
        from .browser_captcha_native_cdp import BrowserCaptchaService
        from ..core.generation_errors import NativeSessionError
        token = await self.db.get_token(token_id)
        if token is None:
            return False
        revision = self.native_sessions._revision(token)
        self.native_sessions.checking(token)
        try:
            service = await BrowserCaptchaService.get_instance(self.db)
            if self.uses_flow_session(token):
                async def verify_flow():
                    snapshot = await self._read_flow_account(token)
                    if not snapshot["projects"]:
                        await self.ensure_project_exists(token_id)
                await asyncio.wait_for(verify_flow(), timeout=60)
            else:
                await asyncio.wait_for(service.verify_session(token.id, token.current_project_id or ""), timeout=45)
        except Exception as exc:
            current = await self.db.get_token(token_id)
            if current is not None and self.native_sessions._revision(current) == revision:
                self.native_sessions.reject(token, exc)
            debug_logger.log_runtime_event("sync_session_unverified", token_id=token_id,
                **(exc.diagnostic() if isinstance(exc, NativeSessionError) else
                   {"stage": "browser_preflight", "reason": "verification_unavailable"}))
            return False
        current = await self.db.get_token(token_id)
        if current is None or self.native_sessions._revision(current) != revision:
            return False
        self.native_sessions.verified(current)
        return True

    async def delete_token(self, token_id: int):
        """Delete token"""
        token = await self.db.get_token(token_id)
        project_ids: List[str] = []
        if token:
            current_project_id = str(token.current_project_id or "").strip()
            if current_project_id:
                project_ids.append(current_project_id)

        for project in await self.db.get_projects_by_token(token_id):
            project_id = str(project.project_id or "").strip()
            if project_id and project_id not in project_ids:
                project_ids.append(project_id)

        await self.db.delete_token(token_id)
        self.native_sessions.discard(token_id)
        self._flow_verified.pop(token_id, None)
        self._flow_project_snapshots.pop(token_id, None)

        probes = [task for key, task in self._flow_account_reads.items() if key[0] == token_id]
        for task in probes:
            task.cancel()
        if probes:
            await asyncio.gather(*probes, return_exceptions=True)

        refresh_task = self._refresh_futures.pop(token_id, None)
        if refresh_task and not refresh_task.done():
            refresh_task.cancel()
            try:
                await refresh_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass

        credits_refresh_task = self._credits_refresh_futures.pop(token_id, None)
        if credits_refresh_task and not credits_refresh_task.done():
            credits_refresh_task.cancel()
            try:
                await credits_refresh_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._refresh_locks.pop(token_id, None)
        self._project_locks.pop(token_id, None)

        if config.captcha_method == "personal" and project_ids:
            try:
                from .browser_captcha_personal import BrowserCaptchaService
                service = await BrowserCaptchaService.get_instance(self.db)
                for project_id in project_ids:
                    await service.stop_resident_mode(project_id)
            except Exception as e:
                debug_logger.log_warning(f"[DELETE_TOKEN] 清理 personal 浏览器状态失败: {e}")
        elif config.captcha_method == "native_cdp":
            try:
                from .browser_captcha_native_cdp import BrowserCaptchaService
                service = await BrowserCaptchaService.get_instance(self.db)
                await service.remove_token(token_id)
            except Exception as e:
                debug_logger.log_warning(f"[DELETE_TOKEN] 清理 native_cdp 浏览器状态失败: {e}")

    async def enable_token(self, token_id: int):
        """Enable a token and reset error count"""
        # Enable the token
        await self.db.update_token(token_id, is_active=True, ban_reason=None, banned_at=None)
        # Reset error count when enabling (only reset total error_count, keep today_error_count)
        await self.db.reset_error_count(token_id)

    async def disable_token(self, token_id: int):
        """Disable a token"""
        await self.db.update_token(token_id, is_active=False)

    # ========== Token添加 (支持Project创建) ==========

    async def add_token(
        self,
        st: str,
        project_id: Optional[str] = None,
        project_name: Optional[str] = None,
        remark: Optional[str] = None,
        image_enabled: bool = True,
        video_enabled: bool = True,
        image_concurrency: int = -1,
        video_concurrency: int = -1,
        captcha_proxy_url: Optional[str] = None,
        extension_route_key: Optional[str] = None,
        google_cookies: Optional[str] = None,
    ) -> Token:
        """Add a new token and prepare its pooled projects."""
        existing_token = await self.db.get_token_by_st(st)
        if existing_token:
            raise ValueError(f"Token already exists: {existing_token.email}")

        debug_logger.log_info(f"[ADD_TOKEN] Converting ST to AT...")
        try:
            result = await self.flow_client.st_to_at(st)
            at = result["access_token"]
            expires = result.get("expires")
            user_info = result.get("user", {})
            email = user_info.get("email", "")
            name = user_info.get("name", email.split("@")[0] if email else "")
            at_expires = None
            if expires:
                try:
                    at_expires = datetime.fromisoformat(expires.replace('Z', '+00:00'))
                except Exception:
                    pass
        except Exception as e:
            raise ValueError(f"ST to AT failed: {str(e)}")

        try:
            credits_result = await self.flow_client.get_credits(at)
            credits = credits_result.get("credits", 0)
            user_paygate_tier = credits_result.get("userPaygateTier")
        except Exception:
            credits = 0
            user_paygate_tier = None

        base_project_name = self._normalize_project_name_base(project_name)
        project_pool_size = self._get_project_pool_size()
        pooled_projects: List[Project] = []

        if project_id:
            first_project_name = self._build_project_name(1, base_project_name)
            debug_logger.log_info(f"[ADD_TOKEN] Using provided project_id as pooled project #1: {project_id}")
            pooled_projects.append(Project(
                project_id=project_id,
                token_id=0,
                project_name=first_project_name,
                tool_name="PINHOLE"
            ))
        else:
            try:
                first_project_name = self._build_project_name(1, base_project_name)
                first_project_id = await self.flow_client.create_project(st, first_project_name)
                debug_logger.log_info(f"[ADD_TOKEN] Created pooled project #1: {first_project_name} (ID: {first_project_id})")
                pooled_projects.append(Project(
                    project_id=first_project_id,
                    token_id=0,
                    project_name=first_project_name,
                    tool_name="PINHOLE"
                ))
            except Exception as e:
                raise ValueError(f"Create Flow project failed: {str(e)}")

        token = Token(
            st=st,
            at=at,
            at_expires=at_expires,
            email=email,
            name=name,
            remark=remark,
            is_active=True,
            credits=credits,
            user_paygate_tier=user_paygate_tier,
            current_project_id=pooled_projects[0].project_id,
            current_project_name=pooled_projects[0].project_name,
            image_enabled=image_enabled,
            video_enabled=video_enabled,
            image_concurrency=image_concurrency,
            video_concurrency=video_concurrency,
            captcha_proxy_url=captcha_proxy_url,
            extension_route_key=extension_route_key,
            google_cookies=google_cookies,
        )

        token_id = await self.db.add_token(token)
        token.id = token_id

        pooled_projects[0].token_id = token_id
        pooled_projects[0].id = await self.db.add_project(pooled_projects[0])

        while len(pooled_projects) < project_pool_size:
            new_project = await self._create_project_for_token(token, len(pooled_projects) + 1, base_project_name)
            pooled_projects.append(new_project)

        debug_logger.log_info(
            f"[ADD_TOKEN] Token added successfully (ID: {token_id}, Email: {email}, pooled_projects={len(pooled_projects)})"
        )
        return token
    async def update_token(
        self,
        token_id: int,
        st: Optional[str] = None,
        at: Optional[str] = None,
        at_expires: Optional[datetime] = None,
        project_id: Optional[str] = None,
        project_name: Optional[str] = None,
        remark: Optional[str] = None,
        image_enabled: Optional[bool] = None,
        video_enabled: Optional[bool] = None,
        image_concurrency: Optional[int] = None,
        video_concurrency: Optional[int] = None,
        captcha_proxy_url: Optional[str] = None,
        extension_route_key: Optional[str] = None,
        google_cookies: Optional[str] = None,
        credits: Optional[int] = None,
        user_paygate_tier: Optional[str] = None,
    ):
        """Update token (支持修改project_id和project_name)

        当用户编辑保存token时，如果token未过期，自动清空429禁用状态
        """
        from ..core.native_session_state import local_session_state, validate_local_session_proxy
        from ..core.generation_errors import NativeSessionError
        ownership = local_session_state(token_id)
        if ownership:
            if captcha_proxy_url is not None:
                validate_local_session_proxy(ownership, captcha_proxy_url)
            if any(value is not None for value in (st, at, at_expires, google_cookies)):
                raise NativeSessionError("local_session_external_sync_forbidden", protocol="angular")
        update_fields = {}
        if credits is not None:
            update_fields["credits"] = credits
        if user_paygate_tier is not None:
            update_fields["user_paygate_tier"] = user_paygate_tier
        if google_cookies is not None:
            update_fields["google_cookies"] = google_cookies

        if st is not None:
            update_fields["st"] = st
        if at is not None:
            update_fields["at"] = at
        if at_expires is not None:
            update_fields["at_expires"] = at_expires
        if project_id is not None:
            update_fields["current_project_id"] = project_id
        if project_name is not None:
            update_fields["current_project_name"] = project_name
        if remark is not None:
            update_fields["remark"] = remark
        if image_enabled is not None:
            update_fields["image_enabled"] = image_enabled
        if video_enabled is not None:
            update_fields["video_enabled"] = video_enabled
        if image_concurrency is not None:
            update_fields["image_concurrency"] = image_concurrency
        if video_concurrency is not None:
            update_fields["video_concurrency"] = video_concurrency
        if captcha_proxy_url is not None:
            update_fields["captcha_proxy_url"] = captcha_proxy_url
        if extension_route_key is not None:
            update_fields["extension_route_key"] = extension_route_key

        # 检查token是否因429被禁用，如果是且未过期，则清空429状态
        token = await self.db.get_token(token_id)
        if token and token.ban_reason == "429_rate_limit":
            # 检查token是否过期
            is_expired = False
            if token.at_expires:
                now = datetime.now(timezone.utc)
                if token.at_expires.tzinfo is None:
                    at_expires_aware = token.at_expires.replace(tzinfo=timezone.utc)
                else:
                    at_expires_aware = token.at_expires
                is_expired = at_expires_aware <= now

            # 如果未过期，清空429禁用状态
            if not is_expired:
                debug_logger.log_info(f"[UPDATE_TOKEN] Token {token_id} 编辑保存，清空429禁用状态")
                update_fields["ban_reason"] = None
                update_fields["banned_at"] = None

        if update_fields:
            await self.db.update_token(token_id, **update_fields)

    # ========== AT自动刷新逻辑 (核心) ==========

    def _should_refresh_at(self, token: Token) -> bool:
        """根据当前 token 快照判断是否需要刷新 AT。"""
        if self.uses_flow_session(token):
            return not self._flow_verification_fresh(token)
        if not token.at:
            debug_logger.log_info(f"[AT_CHECK] Token {token.id}: AT不存在,需要刷新")
            return True

        if not token.at_expires:
            debug_logger.log_info(f"[AT_CHECK] Token {token.id}: AT过期时间未知,尝试刷新")
            return True

        now = datetime.now(timezone.utc)
        if token.at_expires.tzinfo is None:
            at_expires_aware = token.at_expires.replace(tzinfo=timezone.utc)
        else:
            at_expires_aware = token.at_expires

        time_until_expiry = at_expires_aware - now
        if time_until_expiry.total_seconds() < 3600:
            debug_logger.log_info(
                f"[AT_CHECK] Token {token.id}: AT即将过期 "
                f"(剩余 {time_until_expiry.total_seconds():.0f} 秒),需要刷新"
            )
            return True

        return False

    def needs_at_refresh(self, token: Optional[Token]) -> bool:
        """供调度层快速判断当前 token 是否大概率会触发 AT 刷新。"""
        if not token:
            return True
        return self._should_refresh_at(token)

    async def ensure_valid_token(self, token: Optional[Token]) -> Optional[Token]:
        """确保 token 的 AT 可用，并在必要时返回刷新后的最新对象。"""
        if not token:
            return None

        if self.uses_flow_session(token):
            if config.captcha_method != "native_cdp" or not self.native_sessions.available(token):
                return None
            if self._flow_verification_fresh(token):
                return token
            lock = await self._get_token_lock(self._refresh_locks, self._refresh_lock_guard, token.id)
            async with lock:
                # Another scheduler/probe may have rejected or replaced this
                # session while we waited. Never re-probe a stale candidate.
                current = await self.db.get_token(token.id)
                if (current is None or not current.is_active
                        or self.native_sessions._revision(current) != self.native_sessions._revision(token)
                        or not self.native_sessions.available(current)):
                    return None
                token = current
                try:
                    if not self._flow_verification_fresh(token):
                        await self._read_flow_account(token)
                    current = await self.db.get_token(token.id)
                    if (current is not None and current.is_active
                            and self.native_sessions._revision(current) == self.native_sessions._revision(token)
                            and self.native_sessions.available(current)):
                        return current
                    return None
                except Exception as exc:
                    current = await self.db.get_token(token.id)
                    if current is not None and self.native_sessions._revision(current) == self.native_sessions._revision(token):
                        self.native_sessions.reject(token, exc)
                    debug_logger.log_runtime_event("flow_session_unavailable", token_id=token.id,
                                                   stage="account_verification", reason=getattr(exc, "reason", "verification_unavailable"))
                    return None

        if not self._should_refresh_at(token):
            return token

        if not await self._refresh_at(token.id):
            return None

        return await self.db.get_token(token.id)

    async def is_at_valid(self, token_id: int, token: Optional[Token] = None) -> bool:
        """检查AT是否有效,如果无效或即将过期则自动刷新

        Returns:
            True if AT is valid or refreshed successfully
            False if AT cannot be refreshed
        """
        token_obj = token if token and token.id == token_id else await self.db.get_token(token_id)
        if not token_obj:
            return False

        valid_token = await self.ensure_valid_token(token_obj)
        return valid_token is not None


    async def _refresh_at_inner(self, token_id: int) -> bool:
        """Perform exactly one real AT refresh attempt."""
        refresh_lock = await self._get_token_lock(
            self._refresh_locks,
            self._refresh_lock_guard,
            token_id,
        )
        async with refresh_lock:
            token = await self.db.get_token(token_id)
            if not token:
                return False

            if self.uses_flow_session(token):
                return await self.verify_native_session(token_id)

            result = await self._do_refresh_at(token_id, token.st)
            if result:
                return True

            debug_logger.log_info(f"[AT_REFRESH] Token {token_id}: first AT refresh failed, trying ST refresh...")
            new_st = await self._try_refresh_st(token_id, token)
            if new_st:
                debug_logger.log_info(f"[AT_REFRESH] Token {token_id}: ST refreshed, retrying AT refresh...")
                result = await self._do_refresh_at(token_id, new_st)
                if result:
                    return True

            debug_logger.log_error(f"[AT_REFRESH] Token {token_id}: all refresh attempts failed, disabling token")
            await self.disable_token(token_id)
            return False

    async def _refresh_at(self, token_id: int) -> bool:
        """Coalesce concurrent AT refresh calls for the same token."""
        existing_task = self._refresh_futures.get(token_id)
        if existing_task:
            return await existing_task

        async def runner() -> bool:
            try:
                return await self._refresh_at_inner(token_id)
            finally:
                current = self._refresh_futures.get(token_id)
                if current is task:
                    self._refresh_futures.pop(token_id, None)

        task = asyncio.create_task(runner())
        self._refresh_futures[token_id] = task
        return await task

    async def _do_refresh_at(self, token_id: int, st: str) -> bool:
        if config.captcha_method == 'native_cdp':
            async with self.flow_client.native_account_proxy_context(token_id):
                return await self._do_refresh_at_on_bound_proxy(token_id, st)
        return await self._do_refresh_at_on_bound_proxy(token_id, st)

    async def _do_refresh_at_on_bound_proxy(self, token_id: int, st: str) -> bool:
        """执行 AT 刷新的核心逻辑

        Args:
            token_id: Token ID
            st: Session Token

        Returns:
            True if refresh successful AND AT is valid, False otherwise
        """
        try:
            debug_logger.log_info(f"[AT_REFRESH] Token {token_id}: 开始刷新AT...")

            # 使用ST转AT
            result = await self.flow_client.st_to_at(st)
            new_at = result["access_token"]
            expires = result.get("expires")

            # 解析过期时间
            new_at_expires = None
            if expires:
                try:
                    new_at_expires = datetime.fromisoformat(expires.replace('Z', '+00:00'))
                except:
                    pass

            # 更新数据库
            await self.db.update_token(
                token_id,
                at=new_at,
                at_expires=new_at_expires
            )

            debug_logger.log_info(f"[AT_REFRESH] Token {token_id}: AT刷新成功")
            debug_logger.log_info(f"  - 新过期时间: {new_at_expires}")

            # 验证 AT 有效性：通过 get_credits 测试
            try:
                credits_result = await self.flow_client.get_credits(new_at)
                await self.db.update_token(
                    token_id,
                    credits=credits_result.get("credits", 0),
                    user_paygate_tier=credits_result.get("userPaygateTier"),
                )
                debug_logger.log_info(f"[AT_REFRESH] Token {token_id}: AT 验证成功（余额: {credits_result.get('credits', 0)}）")
                record_token_refresh("at", "success")
                return True
            except Exception as verify_err:
                # AT 验证失败（可能返回 401），说明 ST 已过期
                error_msg = str(verify_err)
                if "401" in error_msg or "UNAUTHENTICATED" in error_msg:
                    debug_logger.log_warning(f"[AT_REFRESH] Token {token_id}: AT 验证失败 (401)，ST 可能已过期")
                    record_token_refresh("at", "failure")
                    return False
                else:
                    # 其他错误（如网络问题），仍视为成功
                    debug_logger.log_warning(f"[AT_REFRESH] Token {token_id}: AT 验证时发生非认证错误: {error_msg}")
                    record_token_refresh("at", "success")
                    return True

        except Exception as e:
            debug_logger.log_error(f"[AT_REFRESH] Token {token_id}: AT刷新失败 - {str(e)}")
            record_token_refresh("at", "failure")
            return False

    async def _try_refresh_st(self, token_id: int, token) -> Optional[str]:
        """尝试通过浏览器刷新 Session Token

        使用常驻 tab 获取新的 __Secure-next-auth.session-token

        Args:
            token_id: Token ID
            token: Token 对象

        Returns:
            新的 ST 字符串，如果失败返回 None
        """
        try:
            from ..core.config import config

            # 仅在 personal 模式下支持 ST 自动刷新
            if config.captcha_method != "personal":
                debug_logger.log_info(f"[ST_REFRESH] 非 personal 模式，跳过 ST 自动刷新")
                return None

            if not token.current_project_id:
                debug_logger.log_warning(f"[ST_REFRESH] Token {token_id} 没有 project_id，无法刷新 ST")
                return None

            debug_logger.log_info(f"[ST_REFRESH] Token {token_id}: 尝试通过浏览器刷新 ST...")

            from .browser_captcha_personal import BrowserCaptchaService
            service = await BrowserCaptchaService.get_instance(self.db)

            refresh_timeout_seconds = 45.0
            try:
                new_st = await asyncio.wait_for(
                    service.refresh_session_token(token.current_project_id),
                    timeout=refresh_timeout_seconds,
                )
            except asyncio.TimeoutError:
                debug_logger.log_error(
                    f"[ST_REFRESH] Token {token_id}: 刷新 ST 超时 ({refresh_timeout_seconds:.0f}s)"
                )
                record_token_refresh("st", "failure")
                return None
            if new_st and new_st != token.st:
                # 更新数据库中的 ST
                await self.db.update_token(token_id, st=new_st)
                debug_logger.log_info(f"[ST_REFRESH] Token {token_id}: ST 已自动更新")
                record_token_refresh("st", "success")
                return new_st
            elif new_st == token.st:
                debug_logger.log_warning(f"[ST_REFRESH] Token {token_id}: 获取到的 ST 与原 ST 相同，可能登录已失效")
                record_token_refresh("st", "failure")
                return None
            else:
                debug_logger.log_warning(f"[ST_REFRESH] Token {token_id}: 无法获取新 ST")
                record_token_refresh("st", "failure")
                return None

        except Exception as e:
            debug_logger.log_error(f"[ST_REFRESH] Token {token_id}: 刷新 ST 失败 - {str(e)}")
            record_token_refresh("st", "failure")
            return None

    async def ensure_project_exists(self, token_id: int) -> str:
        token = await self.db.get_token(token_id)
        if token and self.uses_flow_session(token):
            lock = await self._get_token_lock(self._project_locks, self._project_lock_guard, token_id)
            async with lock:
                token = await self.db.get_token(token_id)
                if not token or not self.uses_flow_session(token):
                    raise ValueError("Flow account changed during project initialization")
                projects = self._cached_flow_projects(token)
                if projects is None:
                    snapshot = await self._read_flow_account(token)
                    projects = snapshot["projects"]
                if projects:
                    selected = next((p for p in projects if p["project_id"] == token.current_project_id), projects[0])
                else:
                    # One request, no Labs fallback; list again on a later attempt
                    # to discover a project whose creation response was interrupted.
                    try:
                        selected = await self.flow_client.create_flow_project(token_id, self._build_project_name(1))
                    except BaseException:
                        # A lost creation receipt requires a fresh list before
                        # any later attempt; an empty snapshot cannot be reused.
                        self._flow_project_snapshots.pop(token_id, None)
                        raise
                    self._flow_project_snapshots[token_id] = (
                        self._project_snapshot_identity(token), time.monotonic(), [dict(selected)],
                    )
                current = await self.db.get_token(token_id)
                if current is None or self._project_snapshot_identity(current) != self._project_snapshot_identity(token):
                    raise ValueError("Flow credentials changed during project initialization")
                if not any(p.project_id == selected["project_id"] for p in await self.db.get_projects_by_token(token_id)):
                    await self.db.add_project(Project(project_id=selected["project_id"], token_id=token_id,
                                                       project_name=selected["project_name"]))
                if (current.current_project_id != selected["project_id"]
                        or current.current_project_name != selected["project_name"]):
                    await self.db.update_token(token_id, current_project_id=selected["project_id"], current_project_name=selected["project_name"])
                return selected["project_id"]
        if config.captcha_method == 'native_cdp':
            async with self.flow_client.native_account_proxy_context(token_id):
                return await self._ensure_project_exists_on_bound_proxy(token_id)
        return await self._ensure_project_exists_on_bound_proxy(token_id)

    async def _ensure_project_exists_on_bound_proxy(self, token_id: int) -> str:
        """Ensure a token has a pooled set of projects and return one in round-robin order."""
        project_lock = await self._get_token_lock(
            self._project_locks,
            self._project_lock_guard,
            token_id,
        )
        async with project_lock:
            token = await self.db.get_token(token_id)
            if not token:
                raise ValueError("Token not found")

            projects = [project for project in await self.db.get_projects_by_token(token_id) if project.is_active]
            projects = self._sort_projects(projects)

            try:
                project_pool_size = self._get_project_pool_size()
                while len(projects) < project_pool_size:
                    new_project = await self._create_project_for_token(token, len(projects) + 1)
                    projects.append(new_project)
                    projects = self._sort_projects(projects)

                selectable_projects = projects[:project_pool_size]
                selected_project = self._select_next_project(token, selectable_projects)
                await self.db.update_token(
                    token_id,
                    current_project_id=selected_project.project_id,
                    current_project_name=selected_project.project_name,
                )
                return selected_project.project_id
            except Exception as e:
                raise ValueError(f"Failed to prepare project pool: {str(e)}")

    async def record_usage(self, token_id: int, is_video: bool = False):
        """Record token usage"""
        await self.db.update_token(token_id, use_count=1, last_used_at=datetime.now())

        if is_video:
            await self.db.increment_token_stats(token_id, "video")
        else:
            await self.db.increment_token_stats(token_id, "image")

    async def record_error(self, token_id: int):
        """Record token error and auto-disable if threshold reached"""
        await self.db.increment_token_stats(token_id, "error")

        # Check if should auto-disable token (based on consecutive errors)
        stats = await self.db.get_token_stats(token_id)
        admin_config = await self.db.get_admin_config()

        if stats and stats.consecutive_error_count >= admin_config.error_ban_threshold:
            debug_logger.log_runtime_event("token_auto_disabled", token_id=token_id,
                                           stage="account_health", reason="consecutive_error_threshold")
            debug_logger.log_warning(
                f"[TOKEN_BAN] Token {token_id} consecutive error count ({stats.consecutive_error_count}) "
                f"reached threshold ({admin_config.error_ban_threshold}), auto-disabling"
            )
            await self.disable_token(token_id)

    async def record_success(self, token_id: int):
        """Record successful request (reset consecutive error count)

        This method resets error_count to 0, which is used for auto-disable threshold checking.
        Note: today_error_count and historical statistics are NOT reset.
        """
        await self.db.reset_error_count(token_id)

    async def ban_token_for_429(self, token_id: int):
        """因429错误立即禁用token

        Args:
            token_id: Token ID
        """
        debug_logger.log_warning(f"[429_BAN] 禁用Token {token_id} (原因: 429 Rate Limit)")
        await self.db.update_token(
            token_id,
            is_active=False,
            ban_reason="429_rate_limit",
            banned_at=datetime.now(timezone.utc)
        )

    async def auto_unban_429_tokens(self):
        """自动解禁因429被禁用的token

        规则:
        - 距离禁用时间12小时后自动解禁
        - 仅解禁未过期的token
        - 仅解禁因429被禁用的token
        """
        all_tokens = await self.db.get_all_tokens()
        now = datetime.now(timezone.utc)

        for token in all_tokens:
            # 跳过非429禁用的token
            if token.ban_reason != "429_rate_limit":
                continue

            # 跳过未禁用的token
            if token.is_active:
                continue

            # 跳过没有禁用时间的token
            if not token.banned_at:
                continue

            # 检查token是否已过期
            if token.at_expires:
                # 确保时区一致
                if token.at_expires.tzinfo is None:
                    at_expires_aware = token.at_expires.replace(tzinfo=timezone.utc)
                else:
                    at_expires_aware = token.at_expires

                # 如果已过期，跳过
                if at_expires_aware <= now:
                    debug_logger.log_info(f"[AUTO_UNBAN] Token {token.id} 已过期，跳过解禁")
                    continue

            # 确保banned_at时区一致
            if token.banned_at.tzinfo is None:
                banned_at_aware = token.banned_at.replace(tzinfo=timezone.utc)
            else:
                banned_at_aware = token.banned_at

            # 检查是否已过12小时
            time_since_ban = now - banned_at_aware
            if time_since_ban.total_seconds() >= 12 * 3600:  # 12小时
                if self.uses_flow_session(token) and not await self.verify_native_session(token.id):
                    continue
                debug_logger.log_info(
                    f"[AUTO_UNBAN] 解禁Token {token.id} (禁用时间: {banned_at_aware}, "
                    f"已过 {time_since_ban.total_seconds() / 3600:.1f} 小时)"
                )
                await self.db.update_token(
                    token.id,
                    is_active=True,
                    ban_reason=None,
                    banned_at=None
                )
                # 重置错误计数
                await self.db.reset_error_count(token.id)

    # ========== 余额刷新 ==========

    async def _refresh_credits_inner(self, token_id: int) -> tuple[bool, int]:
        token = await self.db.get_token(token_id)
        if token and self.uses_flow_session(token):
            try:
                snapshot = await self._read_flow_account(token)
                return True, snapshot["credits"]
            except Exception as exc:
                current = await self.db.get_token(token_id)
                if current is not None and self.native_sessions._revision(current) == self.native_sessions._revision(token):
                    self.native_sessions.reject(token, exc)
                from ..core.generation_errors import NativeSessionError
                debug_logger.log_runtime_event("native_account_verification_failed", token_id=token_id,
                    **(exc.diagnostic() if isinstance(exc, NativeSessionError) else
                       {"stage": "account_verification", "reason": "verification_unavailable"}))
                return False, token.credits
        if config.captcha_method == 'native_cdp':
            async with self.flow_client.native_account_proxy_context(token_id):
                return await self._refresh_credits_on_bound_proxy(token_id)
        return await self._refresh_credits_on_bound_proxy(token_id)

    async def _refresh_credits_on_bound_proxy(self, token_id: int) -> tuple[bool, int]:
        """Perform one balance refresh and preserve a success indicator."""
        token = await self.db.get_token(token_id)
        if not token:
            return False, 0

        # 确保AT有效
        token = await self.ensure_valid_token(token)
        if not token:
            return False, 0

        try:
            result = await self.flow_client.get_credits(token.at)
            credits = result.get("credits", 0)
            user_paygate_tier = result.get("userPaygateTier")

            # 更新数据库
            await self.db.update_token(
                token_id,
                credits=credits,
                user_paygate_tier=user_paygate_tier,
            )

            return True, credits
        except Exception as e:
            debug_logger.log_error(f"Failed to refresh credits for token {token_id}: {str(e)}")
            return False, 0

    async def _refresh_credits_with_status(self, token_id: int) -> tuple[bool, int]:
        """Coalesce concurrent balance refreshes for the same token."""
        existing_task = self._credits_refresh_futures.get(token_id)
        if existing_task and not existing_task.done():
            return await existing_task

        task: asyncio.Task

        async def runner() -> tuple[bool, int]:
            try:
                return await self._refresh_credits_inner(token_id)
            finally:
                current = self._credits_refresh_futures.get(token_id)
                if current is task:
                    self._credits_refresh_futures.pop(token_id, None)

        task = asyncio.create_task(runner())
        self._credits_refresh_futures[token_id] = task
        return await task

    async def refresh_credits(self, token_id: int) -> int:
        """刷新Token余额并兼容原有仅返回余额的调用接口。"""
        _, credits = await self._refresh_credits_with_status(token_id)
        return credits

    async def refresh_all_active_credits(
        self,
        concurrency: Optional[int] = None,
    ) -> dict[str, int]:
        """Refresh every active token balance with bounded concurrency."""
        try:
            refresh_concurrency = max(
                1,
                min(
                    20,
                    int(
                        config.credits_refresh_concurrency
                        if concurrency is None
                        else concurrency
                    ),
                ),
            )
        except (TypeError, ValueError):
            refresh_concurrency = 3

        async with self._credits_refresh_round_lock:
            active_tokens = [
                token
                for token in await self.get_active_tokens()
                if token.id is not None
            ]
            # Confirmed rejected imported sessions need a source sync, not a
            # new Chromium every balance-poll round. Manual refresh is unchanged;
            # changed credentials and locally-owned retry windows remain eligible.
            def skip_session(token):
                return (self.uses_flow_session(token)
                        and not self.native_sessions.available(token)
                        and self.native_sessions.status(token)["session_status"] in {"refresh_required", "checking"})

            tokens = self.native_sessions.prioritize_preflight([
                token for token in active_tokens if not skip_session(token)
            ])
            skipped = len(active_tokens) - len(tokens)
            semaphore = asyncio.Semaphore(refresh_concurrency)

            async def refresh_one(token_id: int) -> Optional[bool]:
                async with semaphore:
                    try:
                        # Eligibility can change while waiting behind other
                        # browser probes. Re-read both credentials and status.
                        token = await self.db.get_token(token_id)
                        if token is None or not token.is_active or skip_session(token):
                            return None
                        success, _ = await self._refresh_credits_with_status(token_id)
                        return success
                    except asyncio.CancelledError:
                        current_task = asyncio.current_task()
                        if current_task and current_task.cancelling():
                            raise
                        debug_logger.log_warning(
                            f"[CREDITS] Refresh cancelled for removed token {token_id}"
                        )
                        return False
                    except Exception as exc:
                        debug_logger.log_error(
                            f"[CREDITS] Periodic refresh failed for token {token_id}: "
                            f"{type(exc).__name__}: {str(exc)}"
                        )
                        return False

            results = await asyncio.gather(
                *(refresh_one(int(token.id)) for token in tokens)
            )
            succeeded = sum(1 for result in results if result is True)
            skipped += sum(1 for result in results if result is None)
            summary = {
                "total": len(active_tokens),
                "succeeded": succeeded,
                "failed": sum(1 for result in results if result is False),
                "skipped": skipped,
            }
            debug_logger.log_info(
                "[CREDITS] Periodic active-token refresh completed: "
                f"total={summary['total']}, succeeded={summary['succeeded']}, "
                f"failed={summary['failed']}, skipped={summary['skipped']}"
            )
            return summary

    async def _run_periodic_credits_refresh(
        self,
        interval_seconds: float,
        concurrency: int,
    ) -> None:
        while True:
            try:
                await self.refresh_all_active_credits(concurrency=concurrency)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                debug_logger.log_error(
                    "[CREDITS] Periodic refresh round failed: "
                    f"{type(exc).__name__}: {str(exc)}"
                )
            await asyncio.sleep(interval_seconds)

    def start_periodic_credits_refresh(
        self,
        interval_seconds: Optional[float] = None,
        concurrency: Optional[int] = None,
    ) -> bool:
        """Start the singleton periodic balance refresh task."""
        if self._periodic_credits_refresh_task and not self._periodic_credits_refresh_task.done():
            return True

        configured_interval = (
            config.credits_refresh_interval_seconds
            if interval_seconds is None
            else interval_seconds
        )
        try:
            normalized_interval = float(configured_interval)
        except (TypeError, ValueError):
            normalized_interval = 900.0
        if normalized_interval <= 0:
            return False

        try:
            normalized_concurrency = max(
                1,
                min(
                    20,
                    int(
                        config.credits_refresh_concurrency
                        if concurrency is None
                        else concurrency
                    ),
                ),
            )
        except (TypeError, ValueError):
            normalized_concurrency = 3

        self._periodic_credits_refresh_task = asyncio.create_task(
            self._run_periodic_credits_refresh(
                normalized_interval,
                normalized_concurrency,
            ),
            name="periodic-token-credits-refresh",
        )
        return True

    async def stop_periodic_credits_refresh(self) -> None:
        """Stop and await the periodic balance refresh task."""
        task = self._periodic_credits_refresh_task
        self._periodic_credits_refresh_task = None
        if not task or task.done():
            return

        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    async def mark_quota_exhausted(
        self,
        token_id: int,
        minimum_credits: Optional[int] = None,
    ) -> int:
        """Refresh credits after upstream reports quota exhaustion.

        If the refresh itself fails, keep scheduling conservative by writing 0
        so the low-credit filter will not select this token again.
        """
        refreshed_credits = await self.refresh_credits(token_id)
        token = await self.db.get_token(token_id)
        stored_credits = int(getattr(token, "credits", refreshed_credits) or 0) if token else refreshed_credits

        if refreshed_credits <= 0 and (not token or stored_credits > 0):
            await self.db.update_token(token_id, credits=0)
            stored_credits = 0

        minimum_credits = (
            get_minimum_generation_credits()
            if minimum_credits is None
            else max(0, normalize_credits(minimum_credits))
        )
        if not has_minimum_generation_credits(stored_credits, minimum_credits):
            debug_logger.log_warning(
                f"[QUOTA] Token {token_id} credits={stored_credits} below minimum "
                f"{minimum_credits}; it will be excluded from generation scheduling"
            )
        else:
            debug_logger.log_warning(
                f"[QUOTA] Token {token_id} reported quota exhausted but refreshed credits={stored_credits}"
            )

        return stored_credits
