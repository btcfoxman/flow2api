"""Database storage layer for Flow2API"""
import asyncio
import aiosqlite
import json
import time
from contextlib import asynccontextmanager
from datetime import date, datetime, timezone
from typing import Optional, List, Dict, Any
from pathlib import Path
from .config import (DEFAULT_YESCAPTCHA_TASK_TYPE, normalize_yescaptcha_task_type,
                     IMAGE_PREPARATION_LIMITS, normalize_image_preparation)
from .async_queue import QUEUE_TIMEOUT_MESSAGE, QUEUE_SUBMISSION_UNCERTAIN_MESSAGE, normalize_queue_timeout
from .media_errors import (
    media_generation_failure_reason,
    media_generation_failure_response,
)
from .models import Token, TokenStats, Task, RequestLog, AdminConfig, ProxyConfig, GenerationConfig, CacheConfig, WatermarkConfig, Project, CaptchaConfig, PluginConfig, CallLogicConfig


class Database:
    """SQLite database manager"""

    def __init__(self, db_path: str = None):
        if db_path is None:
            # Store database in data directory
            data_dir = Path(__file__).parent.parent.parent / "data"
            data_dir.mkdir(exist_ok=True)
            db_path = str(data_dir / "flow.db")
        self.db_path = db_path
        self._write_lock = asyncio.Lock()
        self._connect_timeout = 30
        self._busy_timeout_ms = 30000

    def db_exists(self) -> bool:
        """Check if database file exists"""
        return Path(self.db_path).exists()

    async def _configure_connection(self, db):
        """Apply SQLite runtime settings for better concurrent behavior."""
        await db.execute(f"PRAGMA busy_timeout = {self._busy_timeout_ms}")
        await db.execute("PRAGMA foreign_keys = ON")

    def _current_stats_date(self) -> str:
        """Return the logical date used by daily token statistics."""
        return date.today().isoformat()

    @asynccontextmanager
    async def _connect(self, *, write: bool = False):
        """Open a configured SQLite connection and optionally serialize writes."""
        if write:
            async with self._write_lock:
                async with aiosqlite.connect(self.db_path, timeout=self._connect_timeout) as db:
                    await self._configure_connection(db)
                    yield db
            return

        async with aiosqlite.connect(self.db_path, timeout=self._connect_timeout) as db:
            await self._configure_connection(db)
            yield db

    async def _table_exists(self, db, table_name: str) -> bool:
        """Check if a table exists in the database"""
        cursor = await db.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,)
        )
        result = await cursor.fetchone()
        return result is not None

    async def _column_exists(self, db, table_name: str, column_name: str) -> bool:
        """Check if a column exists in a table"""
        try:
            cursor = await db.execute(f"PRAGMA table_info({table_name})")
            columns = await cursor.fetchall()
            return any(col[1] == column_name for col in columns)
        except:
            return False

    async def _ensure_config_rows(self, db, config_dict: dict = None):
        """Ensure all config tables have their default rows

        Args:
            db: Database connection
            config_dict: Configuration dictionary from setting.toml (optional)
                        If None, use default values instead of reading from TOML.
        """
        # Ensure admin_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM admin_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            admin_username = "admin"
            admin_password = "admin"
            api_key = "han1234"
            error_ban_threshold = 3
            minimum_generation_credits = 15

            if config_dict:
                global_config = config_dict.get("global", {})
                admin_username = global_config.get("admin_username", "admin")
                admin_password = global_config.get("admin_password", "admin")
                api_key = global_config.get("api_key", "han1234")

                admin_config = config_dict.get("admin", {})
                error_ban_threshold = admin_config.get("error_ban_threshold", 3)
                minimum_generation_credits = admin_config.get(
                    "minimum_generation_credits",
                    15,
                )

            await db.execute("""
                INSERT INTO admin_config (
                    id, username, password, api_key, error_ban_threshold,
                    minimum_generation_credits
                )
                VALUES (1, ?, ?, ?, ?, ?)
            """, (
                admin_username,
                admin_password,
                api_key,
                error_ban_threshold,
                minimum_generation_credits,
            ))

        # Ensure proxy_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM proxy_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            proxy_enabled = False
            proxy_url = None
            media_proxy_enabled = False
            media_proxy_url = None

            if config_dict:
                proxy_config = config_dict.get("proxy", {})
                proxy_enabled = proxy_config.get("proxy_enabled", False)
                proxy_url = proxy_config.get("proxy_url", "")
                proxy_url = proxy_url if proxy_url else None
                media_proxy_enabled = proxy_config.get(
                    "media_proxy_enabled",
                    proxy_config.get("image_io_proxy_enabled", False)
                )
                media_proxy_url = proxy_config.get(
                    "media_proxy_url",
                    proxy_config.get("image_io_proxy_url", "")
                )
                media_proxy_url = media_proxy_url if media_proxy_url else None

            await db.execute("""
                INSERT INTO proxy_config (id, enabled, proxy_url, media_proxy_enabled, media_proxy_url)
                VALUES (1, ?, ?, ?, ?)
            """, (proxy_enabled, proxy_url, media_proxy_enabled, media_proxy_url))

        # Ensure generation_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM generation_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            image_timeout = 300
            video_timeout = 1500
            max_retries = 3
            async_task_queue_capacity = 50

            if config_dict:
                generation_config = config_dict.get("generation", {})
                flow_config = config_dict.get("flow", {})
                image_timeout = generation_config.get("image_timeout", 300)
                video_timeout = generation_config.get("video_timeout", 1500)
                async_task_queue_capacity = generation_config.get(
                    "async_task_queue_capacity",
                    50,
                )
                max_retries = flow_config.get("max_retries", 3)

            try:
                max_retries = max(1, int(max_retries))
            except Exception:
                max_retries = 3
            try:
                async_task_queue_capacity = max(
                    1,
                    min(1000, int(async_task_queue_capacity)),
                )
            except Exception:
                async_task_queue_capacity = 50

            await db.execute("""
                INSERT INTO generation_config (
                    id, image_timeout, video_timeout, max_retries,
                    async_task_queue_capacity
                )
                VALUES (1, ?, ?, ?, ?)
            """, (
                image_timeout,
                video_timeout,
                max_retries,
                async_task_queue_capacity,
            ))

            for name in IMAGE_PREPARATION_LIMITS:
                value = (config_dict or {}).get("generation", {}).get(name)
                await db.execute(f"UPDATE generation_config SET {name} = ? WHERE id = 1",
                                 (normalize_image_preparation(name, value),))

        # Ensure call_logic_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM call_logic_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            call_mode = "default"
            polling_mode_enabled = False

            if config_dict:
                call_logic_config = config_dict.get("call_logic", {})
                call_mode = call_logic_config.get("call_mode", "default")
                if call_mode not in ("default", "polling"):
                    polling_mode_enabled = call_logic_config.get("polling_mode_enabled", False)
                    call_mode = "polling" if polling_mode_enabled else "default"
                else:
                    polling_mode_enabled = call_mode == "polling"

            await db.execute("""
                INSERT INTO call_logic_config (id, call_mode, polling_mode_enabled)
                VALUES (1, ?, ?)
            """, (call_mode, polling_mode_enabled))

        # Ensure cache_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM cache_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            cache_enabled = False
            cache_timeout = 7200
            cache_base_url = None

            if config_dict:
                cache_config = config_dict.get("cache", {})
                cache_enabled = cache_config.get("enabled", False)
                cache_timeout = cache_config.get("timeout", 7200)
                cache_base_url = cache_config.get("base_url", "")
                # Convert empty string to None
                cache_base_url = cache_base_url if cache_base_url else None

            await db.execute("""
                INSERT INTO cache_config (id, cache_enabled, cache_timeout, cache_base_url)
                VALUES (1, ?, ?, ?)
            """, (cache_enabled, cache_timeout, cache_base_url))

        # Ensure watermark_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM watermark_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            watermark_config = config_dict.get("watermark", {}) if config_dict else {}
            flow_content_proxy_base = watermark_config.get(
                "flow_content_proxy_base",
                "https://file-vercel-fl-go.aiid.edu.kg",
            )
            gwt_video_command = watermark_config.get("gwt_video_command", "/app/bin/gwt-video")
            gwt_video_concurrency = watermark_config.get("gwt_video_concurrency", 1)
            s3_enabled = watermark_config.get("s3_enabled", False)
            s3_endpoint = watermark_config.get("s3_endpoint", "")
            s3_region = watermark_config.get("s3_region", "auto")
            s3_bucket = watermark_config.get("s3_bucket", "")
            s3_access_key = watermark_config.get("s3_access_key", "")
            s3_secret_key = watermark_config.get("s3_secret_key", "")
            s3_prefix = watermark_config.get("s3_prefix", "flow2api/watermark/")
            s3_public_base_url = watermark_config.get("s3_public_base_url", "")
            s3_force_path_style = watermark_config.get("s3_force_path_style", True)
            s3_acl = watermark_config.get("s3_acl", "")

            try:
                gwt_video_concurrency = max(1, min(16, int(gwt_video_concurrency)))
            except Exception:
                gwt_video_concurrency = 1

            await db.execute("""
                INSERT INTO watermark_config (
                    id, flow_content_proxy_base, gwt_video_command, gwt_video_concurrency,
                    s3_enabled, s3_endpoint, s3_region, s3_bucket, s3_access_key, s3_secret_key,
                    s3_prefix, s3_public_base_url, s3_force_path_style, s3_acl
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                flow_content_proxy_base,
                gwt_video_command,
                gwt_video_concurrency,
                bool(s3_enabled),
                s3_endpoint,
                s3_region,
                s3_bucket,
                s3_access_key,
                s3_secret_key,
                s3_prefix,
                s3_public_base_url,
                bool(s3_force_path_style),
                s3_acl,
            ))
            for name in ("result_transfer_enabled", "result_url_rewrite_map", "s3_backend", "s3_center_api_base",
                         "s3_center_token", "s3_center_bucket", "s3_center_prefix",
                         "gwt_image_enabled", "gwt_image_command", "gwt_image_concurrency"):
                if name in watermark_config:
                    await db.execute(f"UPDATE watermark_config SET {name}=? WHERE id=1", (watermark_config[name],))


        # Ensure debug_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM debug_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            debug_enabled = False
            log_requests = True
            log_responses = True
            mask_token = True

            if config_dict:
                debug_config = config_dict.get("debug", {})
                debug_enabled = debug_config.get("enabled", False)
                log_requests = debug_config.get("log_requests", True)
                log_responses = debug_config.get("log_responses", True)
                mask_token = debug_config.get("mask_token", True)

            await db.execute("""
                INSERT INTO debug_config (id, enabled, log_requests, log_responses, mask_token)
                VALUES (1, ?, ?, ?, ?)
            """, (debug_enabled, log_requests, log_responses, mask_token))

        # Ensure captcha_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM captcha_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            captcha_method = "adspower"
            captcha_max_retries = 5
            yescaptcha_api_key = ""
            yescaptcha_base_url = "https://api.yescaptcha.com"
            yescaptcha_task_type = DEFAULT_YESCAPTCHA_TASK_TYPE
            remote_browser_base_url = ""
            remote_browser_api_key = ""
            remote_browser_timeout = 60
            adspower_api_url = "http://127.0.0.1:50325"
            adspower_api_key = ""
            adspower_api_use_auth = False
            adspower_profile_ids = ""
            adspower_launch_args = ""
            adspower_headless = True
            browser_count = 1
            personal_project_pool_size = 4
            personal_max_resident_tabs = 5
            browser_personal_fresh_restart_every_n_solves = 10
            personal_idle_tab_ttl_seconds = 600
            native_cdp_idle_ttl_seconds = 600

            if config_dict:
                captcha_config = config_dict.get("captcha", {})
                captcha_method = captcha_config.get("captcha_method", "adspower")
                captcha_max_retries = captcha_config.get("captcha_max_retries", 5)
                yescaptcha_api_key = captcha_config.get("yescaptcha_api_key", "")
                yescaptcha_base_url = captcha_config.get("yescaptcha_base_url", "https://api.yescaptcha.com")
                yescaptcha_task_type = normalize_yescaptcha_task_type(captcha_config.get("yescaptcha_task_type"))
                remote_browser_base_url = captcha_config.get("remote_browser_base_url", "")
                remote_browser_api_key = captcha_config.get("remote_browser_api_key", "")
                remote_browser_timeout = captcha_config.get("remote_browser_timeout", 60)
                adspower_api_url = captcha_config.get("adspower_api_url", "http://127.0.0.1:50325")
                adspower_api_key = captcha_config.get("adspower_api_key", "")
                adspower_api_use_auth = captcha_config.get("adspower_api_use_auth", False)
                adspower_profile_ids = captcha_config.get("adspower_profile_ids", "")
                adspower_launch_args = captcha_config.get("adspower_launch_args", "")
                adspower_headless = captcha_config.get("adspower_headless", True)
                browser_count = captcha_config.get("browser_count", 1)
                personal_project_pool_size = captcha_config.get("personal_project_pool_size", 4)
                personal_max_resident_tabs = captcha_config.get("personal_max_resident_tabs", 5)
                browser_personal_fresh_restart_every_n_solves = captcha_config.get("browser_personal_fresh_restart_every_n_solves", 10)
                personal_idle_tab_ttl_seconds = captcha_config.get("personal_idle_tab_ttl_seconds", 600)
                native_cdp_idle_ttl_seconds = captcha_config.get("native_cdp_idle_ttl_seconds", 600)
            try:
                captcha_max_retries = max(1, min(20, int(captcha_max_retries)))
            except Exception:
                captcha_max_retries = 5
            try:
                remote_browser_timeout = max(5, int(remote_browser_timeout))
            except Exception:
                remote_browser_timeout = 60
            try:
                browser_count = max(1, int(browser_count))
            except Exception:
                browser_count = 1
            try:
                personal_project_pool_size = max(1, min(50, int(personal_project_pool_size)))
            except Exception:
                personal_project_pool_size = 4
            try:
                personal_max_resident_tabs = max(1, min(50, int(personal_max_resident_tabs)))
            except Exception:
                personal_max_resident_tabs = 5
            try:
                browser_personal_fresh_restart_every_n_solves = max(0, int(browser_personal_fresh_restart_every_n_solves))
            except Exception:
                browser_personal_fresh_restart_every_n_solves = 10
            try:
                personal_idle_tab_ttl_seconds = max(60, int(personal_idle_tab_ttl_seconds))
            except Exception:
                personal_idle_tab_ttl_seconds = 600
            try:
                native_cdp_idle_ttl_seconds = max(60, int(native_cdp_idle_ttl_seconds))
            except Exception:
                native_cdp_idle_ttl_seconds = 600

            await db.execute("""
                INSERT INTO captcha_config (
                    id, captcha_method, captcha_max_retries, yescaptcha_api_key, yescaptcha_base_url,
                    yescaptcha_task_type,
                    remote_browser_base_url, remote_browser_api_key, remote_browser_timeout,
                    adspower_api_url, adspower_api_key, adspower_api_use_auth,
                    adspower_profile_ids, adspower_launch_args, adspower_headless,
                    browser_count, personal_project_pool_size,
                    personal_max_resident_tabs, browser_personal_fresh_restart_every_n_solves,
                    personal_idle_tab_ttl_seconds, native_cdp_idle_ttl_seconds
                )
                VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                captcha_method,
                captcha_max_retries,
                yescaptcha_api_key,
                yescaptcha_base_url,
                yescaptcha_task_type,
                remote_browser_base_url,
                remote_browser_api_key,
                remote_browser_timeout,
                (adspower_api_url or "").strip() or "http://127.0.0.1:50325",
                (adspower_api_key or "").strip(),
                bool(adspower_api_use_auth),
                adspower_profile_ids or "",
                adspower_launch_args or "",
                bool(adspower_headless),
                browser_count,
                personal_project_pool_size,
                personal_max_resident_tabs,
                browser_personal_fresh_restart_every_n_solves,
                personal_idle_tab_ttl_seconds,
                native_cdp_idle_ttl_seconds,
            ))

        # Ensure plugin_config has a row
        cursor = await db.execute("SELECT COUNT(*) FROM plugin_config")
        count = await cursor.fetchone()
        if count[0] == 0:
            await db.execute("""
                INSERT INTO plugin_config (id, connection_token, auto_enable_on_update)
                VALUES (1, '', 1)
            """)

    async def check_and_migrate_db(self, config_dict: dict = None):
        """Check database integrity and perform migrations if needed

        This method is called during upgrade mode to:
        1. Create missing tables (if they don't exist)
        2. Add missing columns to existing tables
        3. Ensure all config tables have default rows

        Args:
            config_dict: Configuration dictionary from setting.toml (optional)
                        Used only to initialize missing config rows with default values.
                        Existing config rows will NOT be overwritten.
        """
        async with self._connect(write=True) as db:
            print("Checking database integrity and performing migrations...")
            await db.execute("PRAGMA journal_mode = WAL")
            await db.execute("PRAGMA synchronous = NORMAL")

            # ========== Step 1: Create missing tables ==========
            # Check and create cache_config table if missing
            if not await self._table_exists(db, "cache_config"):
                print("  ✓ Creating missing table: cache_config")
                await db.execute("""
                    CREATE TABLE cache_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        cache_enabled BOOLEAN DEFAULT 0,
                        cache_timeout INTEGER DEFAULT 7200,
                        cache_base_url TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create watermark_config table if missing
            if not await self._table_exists(db, "watermark_config"):
                print("  Creating missing table: watermark_config")
                await db.execute("""
                    CREATE TABLE watermark_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        flow_content_proxy_base TEXT DEFAULT 'https://file-vercel-fl-go.aiid.edu.kg',
                        gwt_video_command TEXT DEFAULT '/app/bin/gwt-video',
                        gwt_video_concurrency INTEGER DEFAULT 1,
                        gwt_image_enabled BOOLEAN DEFAULT 0,
                        gwt_image_command TEXT DEFAULT '',
                        gwt_image_concurrency INTEGER DEFAULT 2,
                        result_transfer_enabled BOOLEAN DEFAULT 0,
                        result_url_rewrite_map TEXT DEFAULT '{}',
                        s3_backend TEXT DEFAULT 's3',
                        s3_center_api_base TEXT DEFAULT '',
                        s3_center_token TEXT DEFAULT '',
                        s3_center_bucket TEXT DEFAULT 'assets',
                        s3_center_prefix TEXT DEFAULT 'flow2api/results/',
                        s3_enabled BOOLEAN DEFAULT 0,
                        s3_endpoint TEXT DEFAULT '',
                        s3_region TEXT DEFAULT 'auto',
                        s3_bucket TEXT DEFAULT '',
                        s3_access_key TEXT DEFAULT '',
                        s3_secret_key TEXT DEFAULT '',
                        s3_prefix TEXT DEFAULT 'flow2api/watermark/',
                        s3_public_base_url TEXT DEFAULT '',
                        s3_force_path_style BOOLEAN DEFAULT 1,
                        s3_acl TEXT DEFAULT '',
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create proxy_config table if missing
            if not await self._table_exists(db, "proxy_config"):
                print("  ✓ Creating missing table: proxy_config")
                await db.execute("""
                    CREATE TABLE proxy_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        enabled BOOLEAN DEFAULT 0,
                        proxy_url TEXT,
                        media_proxy_enabled BOOLEAN DEFAULT 0,
                        media_proxy_url TEXT,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create call_logic_config table if missing
            if not await self._table_exists(db, "call_logic_config"):
                print("  Creating missing table: call_logic_config")
                await db.execute("""
                    CREATE TABLE call_logic_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        call_mode TEXT DEFAULT 'default',
                        polling_mode_enabled BOOLEAN DEFAULT 0,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create captcha_config table if missing
            if not await self._table_exists(db, "captcha_config"):
                print("  ✓ Creating missing table: captcha_config")
                await db.execute("""
                    CREATE TABLE captcha_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        captcha_method TEXT DEFAULT 'adspower',
                        captcha_max_retries INTEGER DEFAULT 5,
                        yescaptcha_api_key TEXT DEFAULT '',
                        yescaptcha_base_url TEXT DEFAULT 'https://api.yescaptcha.com',
                        yescaptcha_task_type TEXT DEFAULT 'RecaptchaV3TaskProxylessM1',
                        capmonster_api_key TEXT DEFAULT '',
                        capmonster_base_url TEXT DEFAULT 'https://api.capmonster.cloud',
                        ezcaptcha_api_key TEXT DEFAULT '',
                        ezcaptcha_base_url TEXT DEFAULT 'https://api.ez-captcha.com',
                        capsolver_api_key TEXT DEFAULT '',
                        capsolver_base_url TEXT DEFAULT 'https://api.capsolver.com',
                        remote_browser_base_url TEXT DEFAULT '',
                        remote_browser_api_key TEXT DEFAULT '',
                        remote_browser_timeout INTEGER DEFAULT 60,
                        adspower_api_url TEXT DEFAULT 'http://127.0.0.1:50325',
                        adspower_api_key TEXT DEFAULT '',
                        adspower_api_use_auth BOOLEAN DEFAULT 0,
                        adspower_profile_ids TEXT DEFAULT '',
                        adspower_launch_args TEXT DEFAULT '',
                        adspower_headless BOOLEAN DEFAULT 1,
                        website_key TEXT DEFAULT '6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV',
                        page_action TEXT DEFAULT 'IMAGE_GENERATION',
                        browser_proxy_enabled BOOLEAN DEFAULT 0,
                        browser_proxy_url TEXT,
                        browser_count INTEGER DEFAULT 1,
                        personal_project_pool_size INTEGER DEFAULT 4,
                        personal_max_resident_tabs INTEGER DEFAULT 5,
                        browser_personal_fresh_restart_every_n_solves INTEGER DEFAULT 10,
                        personal_idle_tab_ttl_seconds INTEGER DEFAULT 600,
                        native_cdp_idle_ttl_seconds INTEGER DEFAULT 600,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            # Check and create plugin_config table if missing
            if not await self._table_exists(db, "plugin_config"):
                print("  ✓ Creating missing table: plugin_config")
                await db.execute("""
                    CREATE TABLE plugin_config (
                        id INTEGER PRIMARY KEY DEFAULT 1,
                        connection_token TEXT DEFAULT '',
                        auto_enable_on_update BOOLEAN DEFAULT 1,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)

            if not await self._table_exists(db, "async_task_queue"):
                print("  Creating missing table: async_task_queue")
                await db.execute("""
                    CREATE TABLE async_task_queue (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        task_id TEXT UNIQUE NOT NULL,
                        task_type TEXT NOT NULL DEFAULT 'video',
                        model TEXT NOT NULL,
                        prompt TEXT NOT NULL,
                        request_payload TEXT NOT NULL,
                        base_url_override TEXT,
                        status TEXT NOT NULL DEFAULT 'queued',
                        upstream_task_id TEXT,
                        attempt_count INTEGER NOT NULL DEFAULT 0,
                        next_attempt_at REAL NOT NULL DEFAULT 0,
                        expires_at REAL,
                        submission_started_at REAL,
                        last_error TEXT,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                await db.execute("""
                    CREATE INDEX IF NOT EXISTS idx_async_task_queue_fifo
                    ON async_task_queue (status, id)
                """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS image_response_tasks (
                    id TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    request_payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    result_url TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    completed_at REAL
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_image_response_tasks_queue
                ON image_response_tasks (status, created_at)
            """)

            if not await self._table_exists(db, "generation_outcomes"):
                print("  Creating missing table: generation_outcomes")
                await db.execute("""
                    CREATE TABLE generation_outcomes (
                        request_log_id INTEGER PRIMARY KEY,
                        generation_type TEXT NOT NULL,
                        outcome TEXT NOT NULL,
                        completed_at REAL NOT NULL
                    )
                """)

            # ========== Step 2: Add missing columns to existing tables ==========
            # Check and add missing columns to tokens table
            if await self._table_exists(db, "tokens"):
                columns_to_add = [
                    ("google_cookies", "TEXT"),
                    ("at", "TEXT"),  # Access Token
                    ("at_expires", "TIMESTAMP"),  # AT expiration time
                    ("credits", "INTEGER DEFAULT 0"),  # Balance
                    ("user_paygate_tier", "TEXT"),  # User tier
                    ("current_project_id", "TEXT"),  # Current project UUID
                    ("current_project_name", "TEXT"),  # Project name
                    ("image_enabled", "BOOLEAN DEFAULT 1"),
                    ("video_enabled", "BOOLEAN DEFAULT 1"),
                    ("image_concurrency", "INTEGER DEFAULT -1"),
                    ("video_concurrency", "INTEGER DEFAULT -1"),
                    ("captcha_proxy_url", "TEXT"),  # token级打码代理
                    ("auth_mode", "TEXT NOT NULL DEFAULT 'labs'"),
                    ("extension_route_key", "TEXT"),  # extension 模式路由键
                    ("ban_reason", "TEXT"),  # 禁用原因
                    ("banned_at", "TIMESTAMP"),  # 禁用时间
                ]

                for col_name, col_type in columns_to_add:
                    if not await self._column_exists(db, "tokens", col_name):
                        try:
                            await db.execute(f"ALTER TABLE tokens ADD COLUMN {col_name} {col_type}")
                            print(f"  ✓ Added column '{col_name}' to tokens table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            if await self._table_exists(db, "tasks"):
                task_columns_to_add = [
                    ("project_id", "TEXT"),
                    ("operations", "TEXT"),
                    ("watermark", "BOOLEAN DEFAULT 0"),
                ]
                for col_name, col_type in task_columns_to_add:
                    if not await self._column_exists(db, "tasks", col_name):
                        try:
                            await db.execute(f"ALTER TABLE tasks ADD COLUMN {col_name} {col_type}")
                            print(f"  Added column '{col_name}' to tasks table")
                        except Exception as e:
                            print(f"  Failed to add column '{col_name}' to tasks table: {e}")

            if await self._table_exists(db, "async_task_queue"):
                queue_columns_to_add = [
                    ("next_attempt_at", "REAL NOT NULL DEFAULT 0"),
                    ("expires_at", "REAL"),
                    ("submission_started_at", "REAL"),
                ]
                for col_name, col_type in queue_columns_to_add:
                    if not await self._column_exists(db, "async_task_queue", col_name):
                        try:
                            await db.execute(
                                f"ALTER TABLE async_task_queue ADD COLUMN {col_name} {col_type}"
                            )
                            print(f"  Added column '{col_name}' to async_task_queue table")
                        except Exception as e:
                            print(
                                f"  Failed to add column '{col_name}' "
                                f"to async_task_queue table: {e}"
                            )

                # Legacy tasks keep their original age; deployment is not a fresh
                # waiting window. Never overwrite an already persisted deadline.
                cursor = await db.execute("SELECT video_timeout FROM generation_config WHERE id = 1")
                row = await cursor.fetchone()
                fallback_timeout = (config_dict or {}).get("generation", {}).get("video_timeout", 1500)
                queue_timeout = normalize_queue_timeout(row[0] if row else fallback_timeout)
                await db.execute(
                    """UPDATE async_task_queue
                       SET expires_at = COALESCE(CAST(strftime('%s', created_at) AS INTEGER), 0) + ?
                       WHERE expires_at IS NULL""",
                    (queue_timeout,),
                )

            # Check and add missing columns to admin_config table
            if await self._table_exists(db, "admin_config"):
                if not await self._column_exists(db, "admin_config", "error_ban_threshold"):
                    try:
                        await db.execute("ALTER TABLE admin_config ADD COLUMN error_ban_threshold INTEGER DEFAULT 3")
                        print("  ✓ Added column 'error_ban_threshold' to admin_config table")
                    except Exception as e:
                        print(f"  ✗ Failed to add column 'error_ban_threshold': {e}")
                if not await self._column_exists(db, "admin_config", "minimum_generation_credits"):
                    try:
                        await db.execute(
                            "ALTER TABLE admin_config ADD COLUMN "
                            "minimum_generation_credits INTEGER DEFAULT 15"
                        )
                        print("  Added column 'minimum_generation_credits' to admin_config table")
                    except Exception as e:
                        print(f"  Failed to add column 'minimum_generation_credits': {e}")

            # Check and add missing columns to proxy_config table
            if await self._table_exists(db, "proxy_config"):
                proxy_columns_to_add = [
                    ("media_proxy_enabled", "BOOLEAN DEFAULT 0"),
                    ("media_proxy_url", "TEXT"),
                ]

                for col_name, col_type in proxy_columns_to_add:
                    if not await self._column_exists(db, "proxy_config", col_name):
                        try:
                            await db.execute(f"ALTER TABLE proxy_config ADD COLUMN {col_name} {col_type}")
                            print(f"  ✓ Added column '{col_name}' to proxy_config table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to generation_config table
            if await self._table_exists(db, "generation_config"):
                generation_columns_to_add = [
                    ("max_retries", "INTEGER DEFAULT 3"),
                    ("async_task_queue_capacity", "INTEGER DEFAULT 50"),
                    ("flow_project_cache_ttl_seconds", "INTEGER DEFAULT 60"),
                    ("image_download_concurrency", "INTEGER DEFAULT 4"),
                    ("image_download_global_concurrency", "INTEGER DEFAULT 12"),
                    ("image_upload_concurrency", "INTEGER DEFAULT 2"),
                    ("image_upload_global_concurrency", "INTEGER DEFAULT 12"),
                    ("image_upload_cache_ttl_seconds", "INTEGER DEFAULT 300"),
                ]

                for col_name, col_type in generation_columns_to_add:
                    if not await self._column_exists(db, "generation_config", col_name):
                        try:
                            await db.execute(f"ALTER TABLE generation_config ADD COLUMN {col_name} {col_type}")
                            print(f"  ✓ Added column '{col_name}' to generation_config table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to captcha_config table
            if await self._table_exists(db, "captcha_config"):
                captcha_columns_to_add = [
                    ("captcha_max_retries", "INTEGER DEFAULT 5"),
                    ("browser_proxy_enabled", "BOOLEAN DEFAULT 0"),
                    ("browser_proxy_url", "TEXT"),
                    ("yescaptcha_task_type", "TEXT DEFAULT 'RecaptchaV3TaskProxylessM1'"),
                    ("capmonster_api_key", "TEXT DEFAULT ''"),
                    ("capmonster_base_url", "TEXT DEFAULT 'https://api.capmonster.cloud'"),
                    ("ezcaptcha_api_key", "TEXT DEFAULT ''"),
                    ("ezcaptcha_base_url", "TEXT DEFAULT 'https://api.ez-captcha.com'"),
                    ("capsolver_api_key", "TEXT DEFAULT ''"),
                    ("capsolver_base_url", "TEXT DEFAULT 'https://api.capsolver.com'"),
                    ("browser_count", "INTEGER DEFAULT 1"),
                    ("remote_browser_base_url", "TEXT DEFAULT ''"),
                    ("remote_browser_api_key", "TEXT DEFAULT ''"),
                    ("remote_browser_timeout", "INTEGER DEFAULT 60"),
                    ("adspower_api_url", "TEXT DEFAULT 'http://127.0.0.1:50325'"),
                    ("adspower_api_key", "TEXT DEFAULT ''"),
                    ("adspower_api_use_auth", "BOOLEAN DEFAULT 0"),
                    ("adspower_profile_ids", "TEXT DEFAULT ''"),
                    ("adspower_launch_args", "TEXT DEFAULT ''"),
                    ("adspower_headless", "BOOLEAN DEFAULT 1"),
                    ("native_cdp_idle_ttl_seconds", "INTEGER DEFAULT 600"),
                ]

                for col_name, col_type in captcha_columns_to_add:
                    if not await self._column_exists(db, "captcha_config", col_name):
                        try:
                            await db.execute(f"ALTER TABLE captcha_config ADD COLUMN {col_name} {col_type}")
                            print(f"  ✓ Added column '{col_name}' to captcha_config table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to token_stats table
            if await self._table_exists(db, "token_stats"):
                stats_columns_to_add = [
                    ("today_image_count", "INTEGER DEFAULT 0"),
                    ("today_video_count", "INTEGER DEFAULT 0"),
                    ("today_error_count", "INTEGER DEFAULT 0"),
                    ("today_date", "DATE"),
                    ("consecutive_error_count", "INTEGER DEFAULT 0"),  # 🆕 连续错误计数
                ]

                for col_name, col_type in stats_columns_to_add:
                    if not await self._column_exists(db, "token_stats", col_name):
                        try:
                            await db.execute(f"ALTER TABLE token_stats ADD COLUMN {col_name} {col_type}")
                            print(f"  ✓ Added column '{col_name}' to token_stats table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to plugin_config table
            if await self._table_exists(db, "plugin_config"):
                plugin_columns_to_add = [
                    ("auto_enable_on_update", "BOOLEAN DEFAULT 1"),  # 默认开启
                ]

                for col_name, col_type in plugin_columns_to_add:
                    if not await self._column_exists(db, "plugin_config", col_name):
                        try:
                            await db.execute(f"ALTER TABLE plugin_config ADD COLUMN {col_name} {col_type}")
                            print(f"  ✓ Added column '{col_name}' to plugin_config table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to captcha_config table
            if await self._table_exists(db, "captcha_config"):
                captcha_columns_to_add = [
                    ("personal_project_pool_size", "INTEGER DEFAULT 4"),
                    ("personal_max_resident_tabs", "INTEGER DEFAULT 5"),
                    ("browser_personal_fresh_restart_every_n_solves", "INTEGER DEFAULT 10"),
                    ("personal_idle_tab_ttl_seconds", "INTEGER DEFAULT 600"),
                ]

                for col_name, col_type in captcha_columns_to_add:
                    if not await self._column_exists(db, "captcha_config", col_name):
                        try:
                            await db.execute(f"ALTER TABLE captcha_config ADD COLUMN {col_name} {col_type}")
                            print(f"  ✓ Added column '{col_name}' to captcha_config table")
                        except Exception as e:
                            print(f"  ✗ Failed to add column '{col_name}': {e}")

            # Check and add missing columns to watermark_config table
            if await self._table_exists(db, "watermark_config"):
                watermark_columns_to_add = [
                    ("result_transfer_enabled", "BOOLEAN DEFAULT 0"),
                    ("result_url_rewrite_map", "TEXT DEFAULT '{}'"),
                    ("s3_backend", "TEXT DEFAULT 's3'"),
                    ("s3_center_api_base", "TEXT DEFAULT ''"),
                    ("s3_center_token", "TEXT DEFAULT ''"),
                    ("s3_center_bucket", "TEXT DEFAULT 'assets'"),
                    ("s3_center_prefix", "TEXT DEFAULT 'flow2api/results/'"),
                    ("flow_content_proxy_base", "TEXT DEFAULT 'https://file-vercel-fl-go.aiid.edu.kg'"),
                    ("gwt_video_command", "TEXT DEFAULT '/app/bin/gwt-video'"),
                    ("gwt_video_concurrency", "INTEGER DEFAULT 1"),
                    ("gwt_image_enabled", "BOOLEAN DEFAULT 0"),
                    ("gwt_image_command", "TEXT DEFAULT ''"),
                    ("gwt_image_concurrency", "INTEGER DEFAULT 2"),
                    ("s3_enabled", "BOOLEAN DEFAULT 0"),
                    ("s3_endpoint", "TEXT DEFAULT ''"),
                    ("s3_region", "TEXT DEFAULT 'auto'"),
                    ("s3_bucket", "TEXT DEFAULT ''"),
                    ("s3_access_key", "TEXT DEFAULT ''"),
                    ("s3_secret_key", "TEXT DEFAULT ''"),
                    ("s3_prefix", "TEXT DEFAULT 'flow2api/watermark/'"),
                    ("s3_public_base_url", "TEXT DEFAULT ''"),
                    ("s3_force_path_style", "BOOLEAN DEFAULT 1"),
                    ("s3_acl", "TEXT DEFAULT ''"),
                    ("created_at", "TIMESTAMP"),
                    ("updated_at", "TIMESTAMP"),
                ]

                for col_name, col_type in watermark_columns_to_add:
                    if not await self._column_exists(db, "watermark_config", col_name):
                        try:
                            await db.execute(f"ALTER TABLE watermark_config ADD COLUMN {col_name} {col_type}")
                            print(f"  Added column '{col_name}' to watermark_config table")
                        except Exception as e:
                            print(f"  Failed to add column '{col_name}' to watermark_config table: {e}")

            # ========== Step 3: Ensure all config tables have default rows ==========
            # Note: This will NOT overwrite existing config rows
            # It only ensures missing rows are created with default values from setting.toml
            await self._ensure_config_rows(db, config_dict=config_dict)

            await db.commit()
            print("Database migration check completed.")

    async def init_db(self):
        """Initialize database tables"""
        async with self._connect(write=True) as db:
            await db.execute("PRAGMA journal_mode = WAL")
            await db.execute("PRAGMA synchronous = NORMAL")
            # Tokens table (Flow2API版本)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS tokens (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    st TEXT UNIQUE NOT NULL,
                    auth_mode TEXT NOT NULL DEFAULT 'labs',
                    at TEXT,
                    at_expires TIMESTAMP,
                    email TEXT NOT NULL,
                    name TEXT,
                    remark TEXT,
                    is_active BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_used_at TIMESTAMP,
                    use_count INTEGER DEFAULT 0,
                    credits INTEGER DEFAULT 0,
                    user_paygate_tier TEXT,
                    current_project_id TEXT,
                    current_project_name TEXT,
                    image_enabled BOOLEAN DEFAULT 1,
                    video_enabled BOOLEAN DEFAULT 1,
                    image_concurrency INTEGER DEFAULT -1,
                    video_concurrency INTEGER DEFAULT -1,
                    captcha_proxy_url TEXT,
                    google_cookies TEXT,
                    extension_route_key TEXT,
                    ban_reason TEXT,
                    banned_at TIMESTAMP
                )
            """)

            # Projects table (新增)
            await db.execute("""
                CREATE TABLE IF NOT EXISTS projects (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id TEXT UNIQUE NOT NULL,
                    token_id INTEGER NOT NULL,
                    project_name TEXT NOT NULL,
                    tool_name TEXT DEFAULT 'PINHOLE',
                    is_active BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (token_id) REFERENCES tokens(id)
                )
            """)

            # Token stats table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS token_stats (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_id INTEGER NOT NULL,
                    image_count INTEGER DEFAULT 0,
                    video_count INTEGER DEFAULT 0,
                    success_count INTEGER DEFAULT 0,
                    error_count INTEGER DEFAULT 0,
                    last_success_at TIMESTAMP,
                    last_error_at TIMESTAMP,
                    today_image_count INTEGER DEFAULT 0,
                    today_video_count INTEGER DEFAULT 0,
                    today_error_count INTEGER DEFAULT 0,
                    today_date DATE,
                    consecutive_error_count INTEGER DEFAULT 0,
                    FOREIGN KEY (token_id) REFERENCES tokens(id)
                )
            """)

            # Tasks table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS tasks (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT UNIQUE NOT NULL,
                    token_id INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'processing',
                    progress INTEGER DEFAULT 0,
                    result_urls TEXT,
                    error_message TEXT,
                    scene_id TEXT,
                    project_id TEXT,
                    operations TEXT,
                    watermark BOOLEAN DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    completed_at TIMESTAMP,
                    FOREIGN KEY (token_id) REFERENCES tokens(id)
                )
            """)

            # Persistent queue for async submissions that do not have an account yet.
            await db.execute("""
                CREATE TABLE IF NOT EXISTS async_task_queue (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT UNIQUE NOT NULL,
                    task_type TEXT NOT NULL DEFAULT 'video',
                    model TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    request_payload TEXT NOT NULL,
                    base_url_override TEXT,
                    status TEXT NOT NULL DEFAULT 'queued',
                    upstream_task_id TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL DEFAULT 0,
                    expires_at REAL,
                    submission_started_at REAL,
                    last_error TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_async_task_queue_fifo
                ON async_task_queue (status, id)
            """)

            await db.execute("""
                CREATE TABLE IF NOT EXISTS image_response_tasks (
                    id TEXT PRIMARY KEY,
                    model TEXT NOT NULL,
                    request_payload TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'queued',
                    result_url TEXT,
                    error TEXT,
                    created_at REAL NOT NULL,
                    completed_at REAL
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_image_response_tasks_queue
                ON image_response_tasks (status, created_at)
            """)

            # Request logs table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS request_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token_id INTEGER,
                    operation TEXT NOT NULL,
                    request_body TEXT,
                    response_body TEXT,
                    status_code INTEGER NOT NULL,
                    duration FLOAT NOT NULL,
                    status_text TEXT DEFAULT '',
                    progress INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (token_id) REFERENCES tokens(id)
                )
            """)

            # Durable terminal generation outcomes. These remain available when
            # verbose request logs are cleared from the management page.
            await db.execute("""
                CREATE TABLE IF NOT EXISTS generation_outcomes (
                    request_log_id INTEGER PRIMARY KEY,
                    generation_type TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    completed_at REAL NOT NULL
                )
            """)

            # App metadata table for lightweight migration/runtime markers
            await db.execute("""
                CREATE TABLE IF NOT EXISTS app_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Admin config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS admin_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    username TEXT DEFAULT 'admin',
                    password TEXT DEFAULT 'admin',
                    api_key TEXT DEFAULT 'han1234',
                    error_ban_threshold INTEGER DEFAULT 3,
                    minimum_generation_credits INTEGER DEFAULT 15,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Proxy config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS proxy_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    enabled BOOLEAN DEFAULT 0,
                    proxy_url TEXT,
                    media_proxy_enabled BOOLEAN DEFAULT 0,
                    media_proxy_url TEXT,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Generation config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS generation_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    image_timeout INTEGER DEFAULT 300,
                    video_timeout INTEGER DEFAULT 1500,
                    max_retries INTEGER DEFAULT 3,
                    async_task_queue_capacity INTEGER DEFAULT 50,
                    flow_project_cache_ttl_seconds INTEGER DEFAULT 60,
                    image_download_concurrency INTEGER DEFAULT 4,
                    image_download_global_concurrency INTEGER DEFAULT 12,
                    image_upload_concurrency INTEGER DEFAULT 2,
                    image_upload_global_concurrency INTEGER DEFAULT 12,
                    image_upload_cache_ttl_seconds INTEGER DEFAULT 300,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Call logic config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS call_logic_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    call_mode TEXT DEFAULT 'default',
                    polling_mode_enabled BOOLEAN DEFAULT 0,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Cache config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS cache_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    cache_enabled BOOLEAN DEFAULT 0,
                    cache_timeout INTEGER DEFAULT 7200,
                    cache_base_url TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Watermark and S3 upload config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS watermark_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    flow_content_proxy_base TEXT DEFAULT 'https://file-vercel-fl-go.aiid.edu.kg',
                    gwt_video_command TEXT DEFAULT '/app/bin/gwt-video',
                    gwt_video_concurrency INTEGER DEFAULT 1,
                    gwt_image_enabled BOOLEAN DEFAULT 0,
                    gwt_image_command TEXT DEFAULT '',
                    gwt_image_concurrency INTEGER DEFAULT 2,
                    result_transfer_enabled BOOLEAN DEFAULT 0,
                    result_url_rewrite_map TEXT DEFAULT '{}',
                    s3_backend TEXT DEFAULT 's3',
                    s3_center_api_base TEXT DEFAULT '',
                    s3_center_token TEXT DEFAULT '',
                    s3_center_bucket TEXT DEFAULT 'assets',
                    s3_center_prefix TEXT DEFAULT 'flow2api/results/',
                    s3_enabled BOOLEAN DEFAULT 0,
                    s3_endpoint TEXT DEFAULT '',
                    s3_region TEXT DEFAULT 'auto',
                    s3_bucket TEXT DEFAULT '',
                    s3_access_key TEXT DEFAULT '',
                    s3_secret_key TEXT DEFAULT '',
                    s3_prefix TEXT DEFAULT 'flow2api/watermark/',
                    s3_public_base_url TEXT DEFAULT '',
                    s3_force_path_style BOOLEAN DEFAULT 1,
                    s3_acl TEXT DEFAULT '',
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Debug config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS debug_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    enabled BOOLEAN DEFAULT 0,
                    log_requests BOOLEAN DEFAULT 1,
                    log_responses BOOLEAN DEFAULT 1,
                    mask_token BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Captcha config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS captcha_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    captcha_method TEXT DEFAULT 'adspower',
                    captcha_max_retries INTEGER DEFAULT 5,
                    yescaptcha_api_key TEXT DEFAULT '',
                    yescaptcha_base_url TEXT DEFAULT 'https://api.yescaptcha.com',
                    yescaptcha_task_type TEXT DEFAULT 'RecaptchaV3TaskProxylessM1',
                    capmonster_api_key TEXT DEFAULT '',
                    capmonster_base_url TEXT DEFAULT 'https://api.capmonster.cloud',
                    ezcaptcha_api_key TEXT DEFAULT '',
                    ezcaptcha_base_url TEXT DEFAULT 'https://api.ez-captcha.com',
                    capsolver_api_key TEXT DEFAULT '',
                    capsolver_base_url TEXT DEFAULT 'https://api.capsolver.com',
                    remote_browser_base_url TEXT DEFAULT '',
                    remote_browser_api_key TEXT DEFAULT '',
                    remote_browser_timeout INTEGER DEFAULT 60,
                    adspower_api_url TEXT DEFAULT 'http://127.0.0.1:50325',
                    adspower_api_key TEXT DEFAULT '',
                    adspower_api_use_auth BOOLEAN DEFAULT 0,
                    adspower_profile_ids TEXT DEFAULT '',
                    adspower_launch_args TEXT DEFAULT '',
                    adspower_headless BOOLEAN DEFAULT 1,
                    website_key TEXT DEFAULT '6LdsFiUsAAAAAIjVDZcuLhaHiDn5nnHVXVRQGeMV',
                    page_action TEXT DEFAULT 'IMAGE_GENERATION',

                    browser_proxy_enabled BOOLEAN DEFAULT 0,
                    browser_proxy_url TEXT,
                    browser_count INTEGER DEFAULT 1,
                    personal_project_pool_size INTEGER DEFAULT 4,
                    personal_max_resident_tabs INTEGER DEFAULT 5,
                    browser_personal_fresh_restart_every_n_solves INTEGER DEFAULT 10,
                    personal_idle_tab_ttl_seconds INTEGER DEFAULT 600,
                    native_cdp_idle_ttl_seconds INTEGER DEFAULT 600,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Plugin config table
            await db.execute("""
                CREATE TABLE IF NOT EXISTS plugin_config (
                    id INTEGER PRIMARY KEY DEFAULT 1,
                    connection_token TEXT DEFAULT '',
                    auto_enable_on_update BOOLEAN DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            """)

            # Create indexes
            await db.execute("CREATE INDEX IF NOT EXISTS idx_task_id ON tasks(task_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_token_st ON tokens(st)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_project_id ON projects(project_id)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tokens_email ON tokens(email)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_tokens_is_active_last_used_at ON tokens(is_active, last_used_at)")

            # Migrate request_logs table if needed
            await self._migrate_request_logs(db)

            # Request logs query indexes (列表按 created_at 排序 / token 过滤)
            await db.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_created_at ON request_logs(created_at DESC)")
            await db.execute("CREATE INDEX IF NOT EXISTS idx_request_logs_token_id_created_at ON request_logs(token_id, created_at DESC)")
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_request_logs_generation_outcome "
                "ON request_logs(operation, status_text, updated_at)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_generation_outcomes_completed_at "
                "ON generation_outcomes(completed_at)"
            )
            await self._init_async_generation_outcomes(db)
            await self._backfill_generation_outcomes(db)

            # Token stats lookup index
            await db.execute("CREATE INDEX IF NOT EXISTS idx_token_stats_token_id ON token_stats(token_id)")

            await db.commit()

    async def _migrate_request_logs(self, db):
        """Migrate request_logs table from old schema to new schema"""
        try:
            has_model = await self._column_exists(db, "request_logs", "model")
            has_operation = await self._column_exists(db, "request_logs", "operation")

            if has_model and not has_operation:
                print("?? ?????request_logs???,????...")
                await db.execute("ALTER TABLE request_logs RENAME TO request_logs_old")
                await db.execute("""
                    CREATE TABLE request_logs (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        token_id INTEGER,
                        operation TEXT NOT NULL,
                        request_body TEXT,
                        response_body TEXT,
                        status_code INTEGER NOT NULL,
                        duration FLOAT NOT NULL,
                        status_text TEXT DEFAULT '',
                        progress INTEGER DEFAULT 0,
                        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                        FOREIGN KEY (token_id) REFERENCES tokens(id)
                    )
                """)
                await db.execute("""
                    INSERT INTO request_logs (token_id, operation, request_body, status_code, duration, status_text, progress, created_at, updated_at)
                    SELECT
                        token_id,
                        model as operation,
                        json_object('model', model, 'prompt', substr(prompt, 1, 100)) as request_body,
                        CASE
                            WHEN status = 'completed' THEN 200
                            WHEN status = 'failed' THEN 500
                            ELSE 102
                        END as status_code,
                        response_time as duration,
                        CASE
                            WHEN status = 'completed' THEN 'completed'
                            WHEN status = 'failed' THEN 'failed'
                            ELSE 'processing'
                        END as status_text,
                        CASE
                            WHEN status = 'completed' THEN 100
                            WHEN status = 'failed' THEN 0
                            ELSE 0
                        END as progress,
                        created_at,
                        created_at
                    FROM request_logs_old
                """)
                await db.execute("DROP TABLE request_logs_old")
                print("? request_logs?????")

            if not await self._column_exists(db, "request_logs", "status_text"):
                await db.execute("ALTER TABLE request_logs ADD COLUMN status_text TEXT DEFAULT ''")
            if not await self._column_exists(db, "request_logs", "progress"):
                await db.execute("ALTER TABLE request_logs ADD COLUMN progress INTEGER DEFAULT 0")
            if not await self._column_exists(db, "request_logs", "updated_at"):
                await db.execute("ALTER TABLE request_logs ADD COLUMN updated_at TIMESTAMP")
            await db.execute("UPDATE request_logs SET updated_at = created_at WHERE updated_at IS NULL")
        except Exception as e:
            print(f"?? request_logs?????: {e}")
            # Continue even if migration fails

    async def _init_async_generation_outcomes(self, db) -> None:
        """Account for newly accepted queued jobs, not individual submit attempts.

        Triggers share the state-changing transaction (including expiry and crash
        recovery). The ledger survives queue attachment and request-log cleanup.
        Historical jobs without a stable log association retain legacy accounting.
        """
        await db.execute("""
            CREATE TABLE IF NOT EXISTS async_generation_outcomes (
                task_id TEXT PRIMARY KEY,
                generation_type TEXT NOT NULL,
                outcome TEXT NOT NULL DEFAULT 'pending',
                completed_at REAL
            )
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS async_outcome_accepted
            AFTER INSERT ON async_task_queue BEGIN
                INSERT OR IGNORE INTO async_generation_outcomes (task_id, generation_type)
                VALUES (NEW.task_id, NEW.task_type);
            END
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS async_outcome_queue_failed
            AFTER UPDATE OF status ON async_task_queue WHEN NEW.status = 'failed' BEGIN
                UPDATE async_generation_outcomes
                SET outcome = 'failed', completed_at = CAST(strftime('%s', 'now') AS REAL)
                WHERE task_id = NEW.task_id AND outcome = 'pending';
            END
        """)
        for event in ("INSERT", "UPDATE OF status"):
            suffix = "insert" if event == "INSERT" else "update"
            await db.execute(f"""
                CREATE TRIGGER IF NOT EXISTS async_outcome_task_{suffix}
                AFTER {event} ON tasks WHEN NEW.status IN ('completed', 'failed', 'cancelled') BEGIN
                    UPDATE async_generation_outcomes
                    SET outcome = CASE WHEN NEW.status = 'completed' THEN 'completed' ELSE 'failed' END,
                        completed_at = CASE
                            WHEN typeof(NEW.completed_at) IN ('integer', 'real') THEN CAST(NEW.completed_at AS REAL)
                            ELSE COALESCE(CAST(strftime('%s', NEW.completed_at) AS REAL),
                                          CAST(strftime('%s', 'now') AS REAL)) END
                    WHERE task_id = NEW.task_id AND outcome = 'pending';
                END
            """)

    async def _backfill_generation_outcomes(self, db) -> None:
        """Seed the durable outcome ledger from existing terminal request logs."""
        await db.execute(
            """
            INSERT OR IGNORE INTO generation_outcomes (
                request_log_id, generation_type, outcome, completed_at
            )
            SELECT
                id,
                CASE
                    WHEN operation = 'generate_image' THEN 'image'
                    ELSE 'video'
                END,
                CASE
                    WHEN LOWER(TRIM(COALESCE(status_text, ''))) = 'completed'
                        THEN 'completed'
                    ELSE 'failed'
                END,
                COALESCE(
                    CASE
                        WHEN typeof(COALESCE(updated_at, created_at)) IN ('integer', 'real')
                            THEN CAST(COALESCE(updated_at, created_at) AS REAL)
                        ELSE CAST(strftime('%s', COALESCE(updated_at, created_at)) AS REAL)
                    END,
                    CAST(strftime('%s', 'now') AS REAL)
                )
            FROM request_logs
            WHERE operation IN (
                'generate_image',
                'generate_video',
                'extend_video',
                'generate_video_async_result'
            )
              AND NOT EXISTS (
                SELECT 1 FROM async_generation_outcomes q
                WHERE q.task_id = CASE WHEN json_valid(request_body)
                    THEN json_extract(request_body, '$.queue_task_id') END
              )
              AND (
                LOWER(TRIM(COALESCE(status_text, ''))) = 'failed'
                OR (
                    LOWER(TRIM(COALESCE(status_text, ''))) = 'completed'
                    AND COALESCE(status_code, 0) BETWEEN 200 AND 299
                    AND COALESCE(progress, 0) >= 100
                )
              )
            """
        )

    @staticmethod
    def _generation_type_for_operation(operation: Any) -> Optional[str]:
        normalized = str(operation or "").strip()
        if normalized == "generate_image":
            return "image"
        if normalized in {
            "generate_video",
            "extend_video",
            "generate_video_async_result",
        }:
            return "video"
        return None

    async def _upsert_generation_outcome_from_log(self, db, log_id: int) -> None:
        """Persist one terminal log outcome without retaining its payload."""
        cursor = await db.execute(
            """
            SELECT operation, status_text, status_code, progress,
                   created_at, updated_at, request_body
            FROM request_logs
            WHERE id = ?
            """,
            (log_id,),
        )
        row = await cursor.fetchone()
        if row is None:
            return

        try:
            payload = json.loads(row[6] or '{}')
            queue_id = payload.get('queue_task_id') if isinstance(payload, dict) else None
        except (ValueError, TypeError):
            queue_id = None
        if isinstance(queue_id, str):
            tracked = await db.execute("SELECT 1 FROM async_generation_outcomes WHERE task_id = ?", (queue_id,))
            if await tracked.fetchone():
                # The stable public job owns the outcome, even for a terminal
                # async-result log. Never count both the attempt and the job.
                await db.execute("DELETE FROM generation_outcomes WHERE request_log_id = ?", (log_id,))
                return

        generation_type = self._generation_type_for_operation(row[0])
        final_status = str(row[1] or "").strip().lower()
        status_code = int(row[2] or 0)
        progress = int(row[3] or 0)
        if generation_type is None:
            return
        if final_status == "completed" and 200 <= status_code < 300 and progress >= 100:
            outcome = "completed"
        elif final_status == "failed":
            outcome = "failed"
        else:
            return

        completed_at = self._timestamp_seconds(row[5] or row[4])
        if completed_at is None:
            completed_at = datetime.now(timezone.utc).timestamp()
        await db.execute(
            """
            INSERT OR REPLACE INTO generation_outcomes (
                request_log_id, generation_type, outcome, completed_at
            ) VALUES (?, ?, ?, ?)
            """,
            (log_id, generation_type, outcome, completed_at),
        )

    # Token operations
    async def add_token(self, token: Token) -> int:
        """Add a new token"""
        async with self._connect(write=True) as db:
            cursor = await db.execute("""
                INSERT INTO tokens (st, at, at_expires, email, name, remark, is_active,
                                   credits, user_paygate_tier, current_project_id, current_project_name,
                                   image_enabled, video_enabled, image_concurrency, video_concurrency,
                                   captcha_proxy_url, extension_route_key, google_cookies, auth_mode)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (token.st, token.at, token.at_expires, token.email, token.name, token.remark,
                  token.is_active, token.credits, token.user_paygate_tier,
                  token.current_project_id, token.current_project_name,
                  token.image_enabled, token.video_enabled,
                  token.image_concurrency, token.video_concurrency,
                  token.captcha_proxy_url, token.extension_route_key, token.google_cookies, token.auth_mode))
            await db.commit()
            token_id = cursor.lastrowid

            # Create stats entry
            await db.execute("""
                INSERT INTO token_stats (token_id) VALUES (?)
            """, (token_id,))
            await db.commit()

            return token_id

    async def get_token(self, token_id: int) -> Optional[Token]:
        """Get token by ID"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tokens WHERE id = ?", (token_id,))
            row = await cursor.fetchone()
            if row:
                return Token(**dict(row))
            return None

    async def get_token_by_st(self, st: str) -> Optional[Token]:
        """Get token by ST"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tokens WHERE st = ?", (st,))
            row = await cursor.fetchone()
            if row:
                return Token(**dict(row))
            return None

    async def get_token_by_email(self, email: str) -> Optional[Token]:
        """Get token by email"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tokens WHERE email = ?", (email,))
            row = await cursor.fetchone()
            if row:
                return Token(**dict(row))
            return None

    async def get_all_tokens(self) -> List[Token]:
        """Get all tokens"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tokens ORDER BY created_at DESC")
            rows = await cursor.fetchall()
            return [Token(**dict(row)) for row in rows]

    async def get_all_tokens_with_stats(self) -> List[Dict[str, Any]]:
        """Get all tokens with merged statistics in one query"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            today = self._current_stats_date()
            cursor = await db.execute("""
                SELECT
                    t.*,
                    COALESCE(ts.image_count, 0) AS image_count,
                    COALESCE(ts.video_count, 0) AS video_count,
                    COALESCE(ts.error_count, 0) AS error_count,
                    COALESCE(CASE WHEN ts.today_date = ? THEN ts.today_image_count ELSE 0 END, 0) AS today_image_count,
                    COALESCE(CASE WHEN ts.today_date = ? THEN ts.today_video_count ELSE 0 END, 0) AS today_video_count,
                    COALESCE(CASE WHEN ts.today_date = ? THEN ts.today_error_count ELSE 0 END, 0) AS today_error_count,
                    COALESCE(ts.consecutive_error_count, 0) AS consecutive_error_count,
                    ts.last_error_at AS last_error_at
                FROM tokens t
                LEFT JOIN token_stats ts ON ts.token_id = t.id
                ORDER BY t.created_at DESC
            """, (today, today, today))
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_dashboard_stats(self) -> Dict[str, int]:
        """Get dashboard counters with aggregated SQL queries"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            today = self._current_stats_date()

            token_cursor = await db.execute("""
                SELECT
                    COUNT(*) AS total_tokens,
                    COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0) AS active_tokens
                FROM tokens
            """)
            token_row = await token_cursor.fetchone()

            stats_cursor = await db.execute("""
                SELECT
                    COALESCE(SUM(image_count), 0) AS total_images,
                    COALESCE(SUM(video_count), 0) AS total_videos,
                    COALESCE(SUM(error_count), 0) AS total_errors,
                    COALESCE(SUM(CASE WHEN today_date = ? THEN today_image_count ELSE 0 END), 0) AS today_images,
                    COALESCE(SUM(CASE WHEN today_date = ? THEN today_video_count ELSE 0 END), 0) AS today_videos,
                    COALESCE(SUM(CASE WHEN today_date = ? THEN today_error_count ELSE 0 END), 0) AS today_errors
                FROM token_stats
            """, (today, today, today))
            stats_row = await stats_cursor.fetchone()

            token_data = dict(token_row) if token_row else {}
            stats_data = dict(stats_row) if stats_row else {}

            return {
                "total_tokens": int(token_data.get("total_tokens") or 0),
                "active_tokens": int(token_data.get("active_tokens") or 0),
                "total_images": int(stats_data.get("total_images") or 0),
                "total_videos": int(stats_data.get("total_videos") or 0),
                "total_errors": int(stats_data.get("total_errors") or 0),
                "today_images": int(stats_data.get("today_images") or 0),
                "today_videos": int(stats_data.get("today_videos") or 0),
                "today_errors": int(stats_data.get("today_errors") or 0)
            }

    async def get_generation_outcome_stats(self) -> Dict[str, int]:
        """Count only terminal generation outcomes from the durable ledger.

        Async video submission logs stop at ``video_submitted`` and therefore do
        not qualify as successes here. Their separate async-result log is counted
        only after it reaches ``completed`` or ``failed``.
        """
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            today = self._current_stats_date()
            cursor = await db.execute(
                """
                SELECT
                    COALESCE(SUM(CASE
                        WHEN generation_type = 'image'
                         AND outcome = 'completed' THEN 1 ELSE 0 END), 0) AS total_images,
                    COALESCE(SUM(CASE
                        WHEN generation_type = 'video'
                         AND outcome = 'completed' THEN 1 ELSE 0 END), 0) AS total_videos,
                    COALESCE(SUM(CASE
                        WHEN outcome = 'completed' THEN 1 ELSE 0 END), 0) AS total_successes,
                    COALESCE(SUM(CASE
                        WHEN outcome = 'failed' THEN 1 ELSE 0 END), 0) AS total_failed_tasks,
                    COALESCE(SUM(CASE
                        WHEN generation_type = 'image'
                         AND outcome = 'completed'
                         AND DATE(completed_at, 'unixepoch', 'localtime') = ?
                        THEN 1 ELSE 0 END), 0) AS today_images,
                    COALESCE(SUM(CASE
                        WHEN generation_type = 'video'
                         AND outcome = 'completed'
                         AND DATE(completed_at, 'unixepoch', 'localtime') = ?
                        THEN 1 ELSE 0 END), 0) AS today_videos,
                    COALESCE(SUM(CASE
                        WHEN outcome = 'completed'
                         AND DATE(completed_at, 'unixepoch', 'localtime') = ?
                        THEN 1 ELSE 0 END), 0) AS today_successes,
                    COALESCE(SUM(CASE
                        WHEN outcome = 'failed'
                         AND DATE(completed_at, 'unixepoch', 'localtime') = ?
                        THEN 1 ELSE 0 END), 0) AS today_failed_tasks
                FROM (
                    SELECT generation_type, outcome, completed_at FROM generation_outcomes
                    UNION ALL
                    SELECT generation_type, outcome, completed_at FROM async_generation_outcomes
                    WHERE outcome IN ('completed', 'failed')
                )
                """,
                (today, today, today, today),
            )
            row = await cursor.fetchone()
            data = dict(row) if row else {}
            return {
                "total_images": int(data.get("total_images") or 0),
                "total_videos": int(data.get("total_videos") or 0),
                "total_successes": int(data.get("total_successes") or 0),
                "total_failed_tasks": int(data.get("total_failed_tasks") or 0),
                "today_images": int(data.get("today_images") or 0),
                "today_videos": int(data.get("today_videos") or 0),
                "today_successes": int(data.get("today_successes") or 0),
                "today_failed_tasks": int(data.get("today_failed_tasks") or 0),
            }

    async def get_system_info_stats(self) -> Dict[str, int]:
        """Get lightweight system counters used by admin dashboard"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("""
                SELECT
                    COUNT(*) AS total_tokens,
                    COALESCE(SUM(CASE WHEN is_active = 1 THEN 1 ELSE 0 END), 0) AS active_tokens,
                    COALESCE(SUM(CASE WHEN is_active = 1 THEN credits ELSE 0 END), 0) AS total_credits
                FROM tokens
            """)
            row = await cursor.fetchone()
            data = dict(row) if row else {}
            return {
                "total_tokens": int(data.get("total_tokens") or 0),
                "active_tokens": int(data.get("active_tokens") or 0),
                "total_credits": int(data.get("total_credits") or 0)
            }

    async def get_active_tokens(self) -> List[Token]:
        """Get all active tokens"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tokens WHERE is_active = 1 ORDER BY last_used_at ASC")
            rows = await cursor.fetchall()
            return [Token(**dict(row)) for row in rows]

    async def update_token(self, token_id: int, **kwargs):
        """Update token fields"""
        async with self._connect(write=True) as db:
            updates = []
            params = []

            for key, value in kwargs.items():
                updates.append(f"{key} = ?")
                params.append(value)

            if updates:
                params.append(token_id)
                query = f"UPDATE tokens SET {', '.join(updates)} WHERE id = ?"
                await db.execute(query, params)
                await db.commit()

    async def delete_token(self, token_id: int):
        """Delete token and related data"""
        async with self._connect(write=True) as db:
            await db.execute("UPDATE request_logs SET token_id = NULL WHERE token_id = ?", (token_id,))
            await db.execute("DELETE FROM tasks WHERE token_id = ?", (token_id,))
            await db.execute("DELETE FROM token_stats WHERE token_id = ?", (token_id,))
            await db.execute("DELETE FROM projects WHERE token_id = ?", (token_id,))
            await db.execute("DELETE FROM tokens WHERE id = ?", (token_id,))
            await db.commit()

    # Project operations
    async def add_project(self, project: Project) -> int:
        """Add a new project"""
        async with self._connect(write=True) as db:
            cursor = await db.execute("""
                INSERT INTO projects (project_id, token_id, project_name, tool_name, is_active)
                VALUES (?, ?, ?, ?, ?)
            """, (project.project_id, project.token_id, project.project_name,
                  project.tool_name, project.is_active))
            await db.commit()
            return cursor.lastrowid

    async def get_project_by_id(self, project_id: str) -> Optional[Project]:
        """Get project by UUID"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM projects WHERE project_id = ?", (project_id,))
            row = await cursor.fetchone()
            if row:
                return Project(**dict(row))
            return None

    async def get_projects_by_token(self, token_id: int) -> List[Project]:
        """Get all projects for a token"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM projects WHERE token_id = ? ORDER BY created_at DESC",
                (token_id,)
            )
            rows = await cursor.fetchall()
            return [Project(**dict(row)) for row in rows]

    async def delete_project(self, project_id: str):
        """Delete project"""
        async with self._connect(write=True) as db:
            await db.execute("DELETE FROM projects WHERE project_id = ?", (project_id,))
            await db.commit()

    # Task operations
    async def enqueue_image_response_task(
        self, *, response_id: str, model: str, request_payload: str,
        capacity: int,
    ) -> bool:
        """Persist a small URL-based request before acknowledging it to the caller."""
        normalized_capacity = max(1, min(1000, int(capacity)))
        async with self._connect(write=True) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                "SELECT COUNT(*) FROM image_response_tasks WHERE status IN ('queued', 'in_progress')"
            )
            active_count = int((await cursor.fetchone())[0] or 0)
            if active_count >= normalized_capacity:
                await db.commit()
                return False
            await db.execute(
                """INSERT INTO image_response_tasks
                   (id, model, request_payload, status, created_at)
                   VALUES (?, ?, ?, 'queued', ?)""",
                (response_id, model, request_payload, time.time()),
            )
            await db.commit()
            return True

    async def claim_next_image_response_task(self) -> Optional[Dict[str, Any]]:
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                """SELECT * FROM image_response_tasks
                   WHERE status = 'queued' ORDER BY created_at, rowid LIMIT 1"""
            )
            row = await cursor.fetchone()
            if row is None:
                await db.commit()
                return None
            await db.execute(
                "UPDATE image_response_tasks SET status = 'in_progress' WHERE id = ?",
                (row["id"],),
            )
            await db.commit()
            result = dict(row)
            result["status"] = "in_progress"
            return result

    async def get_image_response_task(self, response_id: str) -> Optional[Dict[str, Any]]:
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                "SELECT * FROM image_response_tasks WHERE id = ?", (response_id,)
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def finish_image_response_task(
        self, response_id: str, *, status: str, result_url: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        if status not in {"completed", "failed"}:
            raise ValueError("image response task must finish as completed or failed")
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                "SELECT request_payload FROM image_response_tasks WHERE id = ?",
                (response_id,),
            )
            row = await cursor.fetchone()
            try:
                tools = json.loads(row[0]).get("tools") if row else None
            except (TypeError, ValueError, AttributeError):
                tools = None
            await db.execute(
                """UPDATE image_response_tasks
                   SET status = ?, result_url = ?, error = ?, completed_at = ?,
                       request_payload = ?
                   WHERE id = ? AND status = 'in_progress'""",
                (status, result_url, error, time.time(),
                 json.dumps({"tools": tools}, separators=(",", ":")), response_id),
            )
            await db.commit()

    async def fail_interrupted_image_response_tasks(self) -> int:
        """Do not resubmit work whose upstream outcome is unknown after a restart."""
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                """UPDATE image_response_tasks
                   SET status = 'failed',
                       error = 'Image task outcome unknown after service restart; automatic resubmission stopped',
                       completed_at = ?, request_payload = '{}'
                   WHERE status = 'in_progress'""",
                (time.time(),),
            )
            await db.commit()
            return cursor.rowcount

    async def prune_image_response_tasks(self, max_age_seconds: int = 30 * 86400) -> int:
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                """DELETE FROM image_response_tasks
                   WHERE status IN ('completed', 'failed') AND completed_at < ?""",
                (time.time() - max_age_seconds,),
            )
            await db.commit()
            return cursor.rowcount

    async def enqueue_async_task(
        self,
        *,
        task_id: str,
        task_type: str,
        model: str,
        prompt: str,
        request_payload: str,
        base_url_override: Optional[str],
        capacity: int,
        timeout_seconds: int = 1500,
    ) -> Optional[Dict[str, Any]]:
        """Atomically append an item to the bounded persistent FIFO queue."""
        try:
            normalized_capacity = max(1, min(1000, int(capacity)))
        except (TypeError, ValueError):
            normalized_capacity = 50
        expires_at = time.time() + normalize_queue_timeout(timeout_seconds)

        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            await self._expire_async_tasks_on_connection(db)
            cursor = await db.execute(
                """
                SELECT COUNT(*)
                FROM async_task_queue
                WHERE status IN ('queued', 'submitting')
                """
            )
            active_count = int((await cursor.fetchone())[0] or 0)
            if active_count >= normalized_capacity:
                await db.commit()  # Keep any expired entries terminal, even if still full.
                return None

            cursor = await db.execute(
                """
                INSERT INTO async_task_queue (
                    task_id, task_type, model, prompt, request_payload,
                    base_url_override, status, expires_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'queued', ?)
                """,
                (
                    task_id,
                    task_type,
                    model,
                    prompt,
                    request_payload,
                    base_url_override,
                    expires_at,
                ),
            )
            queue_id = int(cursor.lastrowid)
            position = active_count + 1
            await db.commit()
            return {
                "id": queue_id,
                "task_id": task_id,
                "position": position,
                "capacity": normalized_capacity,
                "expires_at": expires_at,
            }

    async def claim_next_async_task(
        self,
        task_type: str = "video",
        max_submitting: int = 1,
    ) -> Optional[Dict[str, Any]]:
        """Claim the next FIFO item within a bounded parallel dispatch window."""
        try:
            submitting_limit = max(1, min(16, int(max_submitting)))
        except (TypeError, ValueError):
            submitting_limit = 1

        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            await db.execute("BEGIN IMMEDIATE")
            await self._expire_async_tasks_on_connection(db)
            cursor = await db.execute(
                """
                SELECT COUNT(*)
                FROM async_task_queue
                WHERE task_type = ? AND status = 'submitting'
                """,
                (task_type,),
            )
            submitting_count = int((await cursor.fetchone())[0] or 0)
            if submitting_count >= submitting_limit:
                await db.commit()
                return None

            cursor = await db.execute(
                """
                SELECT *, CAST(strftime('%s', created_at) AS INTEGER) AS created_at_epoch
                FROM async_task_queue
                WHERE task_type = ? AND status = 'queued'
                ORDER BY id ASC
                LIMIT 1
                """,
                (task_type,),
            )
            row = await cursor.fetchone()
            if row is None:
                await db.commit()
                return None

            retry_not_before = float(row["next_attempt_at"] or 0)
            if retry_not_before > datetime.now(timezone.utc).timestamp():
                await db.commit()
                return None

            cursor = await db.execute(
                """
                UPDATE async_task_queue
                SET status = 'submitting',
                    next_attempt_at = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND status = 'queued'
                """,
                (row["id"],),
            )
            if cursor.rowcount != 1:
                await db.rollback()
                return None
            await db.commit()
            item = dict(row)
            item["status"] = "submitting"
            return item

    async def _expire_async_tasks_on_connection(self, db, task_id: Optional[str] = None) -> int:
        """Expire all unsubmitted waiting work, including claimed preparation.

        The final upstream admission and this sweep use the same SQLite write
        transaction boundary. An admitted or attached job is never swept.
        """
        sql = """UPDATE async_task_queue
                 SET status = 'failed', last_error = ?, request_payload = '{}',
                     next_attempt_at = 0, updated_at = CURRENT_TIMESTAMP
                 WHERE status IN ('queued', 'submitting')
                   AND COALESCE(TRIM(upstream_task_id), '') = ''
                   AND submission_started_at IS NULL
                   AND (expires_at IS NULL OR expires_at <= ?)"""
        params = [QUEUE_TIMEOUT_MESSAGE, time.time()]
        if task_id is not None:
            sql += " AND task_id = ?"
            params.append(task_id)
        cursor = await db.execute(sql, params)
        return cursor.rowcount or 0

    async def expire_async_tasks(self, task_id: Optional[str] = None) -> int:
        async with self._connect(write=True) as db:
            await db.execute("BEGIN IMMEDIATE")
            count = await self._expire_async_tasks_on_connection(db, task_id)
            await db.commit()
            return count

    async def admit_async_task_submission(self, task_id: str) -> bool:
        """Last atomic gate before upstream generation; terminal tasks cannot pass."""
        async with self._connect(write=True) as db:
            await db.execute("BEGIN IMMEDIATE")
            await self._expire_async_tasks_on_connection(db, task_id)
            admitted_at = time.time()
            cursor = await db.execute(
                """UPDATE async_task_queue
                   SET submission_started_at = COALESCE(submission_started_at, ?),
                       updated_at = CURRENT_TIMESTAMP
                   WHERE task_id = ? AND status = 'submitting'
                     AND COALESCE(TRIM(upstream_task_id), '') = ''
                     AND (submission_started_at IS NOT NULL OR expires_at > ?)""",
                (admitted_at, task_id, admitted_at),
            )
            if cursor.rowcount != 1:
                await self._expire_async_tasks_on_connection(db, task_id)
            await db.commit()
            return cursor.rowcount == 1

    async def get_async_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Return one queued/submitting/failed async submission."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                SELECT *, CAST(strftime('%s', created_at) AS INTEGER) AS created_at_epoch
                FROM async_task_queue
                WHERE task_id = ?
                """,
                (task_id,),
            )
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def get_async_task_position(self, task_id: str) -> Optional[int]:
        """Return the one-based position among active FIFO entries."""
        async with self._connect() as db:
            cursor = await db.execute(
                """
                SELECT COUNT(*)
                FROM async_task_queue
                WHERE status IN ('queued', 'submitting')
                  AND id <= (
                      SELECT id FROM async_task_queue WHERE task_id = ?
                  )
                """,
                (task_id,),
            )
            count = int((await cursor.fetchone())[0] or 0)
            return count or None

    async def update_async_task(self, task_id: str, **kwargs) -> bool:
        """Update queue state using a small explicit column allowlist."""
        allowed_columns = {
            "status",
            "upstream_task_id",
            "last_error",
            "request_payload",
            "next_attempt_at",
        }
        updates: List[str] = []
        params: List[Any] = []
        for key, value in kwargs.items():
            if key == "increment_attempt" and value:
                updates.append("attempt_count = attempt_count + 1")
            elif key == "retry_after_seconds":
                try:
                    retry_delay = max(0.0, float(value or 0))
                except (TypeError, ValueError):
                    retry_delay = 0.0
                updates.append("next_attempt_at = ?")
                params.append(datetime.now(timezone.utc).timestamp() + retry_delay)
            elif key in allowed_columns:
                updates.append(f"{key} = ?")
                params.append(value)
        if not updates:
            return False

        updates.append("updated_at = CURRENT_TIMESTAMP")
        if kwargs.get("status") == "queued":
            # Only an explicitly retryable result goes back to waiting. The
            # original deadline remains unchanged across every retry.
            updates.append("submission_started_at = NULL")
        params.append(task_id)
        async with self._connect(write=True) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                f"UPDATE async_task_queue SET {', '.join(updates)} WHERE task_id = ? AND status != 'failed'",
                params,
            )
            await self._expire_async_tasks_on_connection(db, task_id)
            await db.commit()
            return cursor.rowcount == 1

    async def delete_async_task(self, task_id: str) -> bool:
        """Remove an item after it has been attached to the normal task table."""
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                "DELETE FROM async_task_queue WHERE task_id = ?",
                (task_id,),
            )
            await db.commit()
            return cursor.rowcount == 1

    async def reset_submitting_async_tasks(self) -> int:
        """Recover queue claims interrupted by the previous process."""
        async with self._connect(write=True) as db:
            await db.execute("BEGIN IMMEDIATE")
            # A crash after upstream admission has an unknown result. Do not
            # silently launch the same generation again after restarting.
            await db.execute(
                """UPDATE async_task_queue
                   SET status = 'failed', last_error = ?, request_payload = '{}',
                       next_attempt_at = 0, updated_at = CURRENT_TIMESTAMP
                   WHERE status = 'submitting' AND submission_started_at IS NOT NULL
                     AND COALESCE(TRIM(upstream_task_id), '') = ''""",
                (QUEUE_SUBMISSION_UNCERTAIN_MESSAGE,),
            )
            await self._expire_async_tasks_on_connection(db)
            cursor = await db.execute(
                """
                UPDATE async_task_queue
                SET status = 'queued',
                    next_attempt_at = 0,
                    updated_at = CURRENT_TIMESTAMP
                WHERE status = 'submitting'
                """
            )
            await db.commit()
            return cursor.rowcount or 0

    async def get_async_task_queue_stats(self) -> Dict[str, Any]:
        """Return lightweight queue metrics for the management API."""
        async with self._connect() as db:
            cursor = await db.execute(
                "SELECT status, COUNT(*) FROM async_task_queue GROUP BY status"
            )
            counts = {str(row[0]): int(row[1]) for row in await cursor.fetchall()}
            cursor = await db.execute(
                """
                SELECT CAST(strftime('%s', MIN(created_at)) AS INTEGER)
                FROM async_task_queue
                WHERE status IN ('queued', 'submitting')
                """
            )
            oldest_created_at = (await cursor.fetchone())[0]
        return {
            "queued": counts.get("queued", 0),
            "submitting": counts.get("submitting", 0),
            "failed": counts.get("failed", 0),
            "active": counts.get("queued", 0) + counts.get("submitting", 0),
            "oldest_created_at": oldest_created_at,
        }

    async def get_image_response_queue_stats(self) -> Dict[str, int]:
        async with self._connect() as db:
            rows = await (await db.execute(
                "SELECT status, COUNT(*) FROM image_response_tasks GROUP BY status"
            )).fetchall()
        counts = dict(rows)
        queued, running = counts.get("queued", 0), counts.get("in_progress", 0)
        return {"queued": queued, "in_progress": running, "active": queued + running}

    async def create_task(self, task: Task) -> int:
        """Create a new task"""
        async with self._connect(write=True) as db:
            cursor = await db.execute("""
                INSERT INTO tasks (
                    task_id, token_id, model, prompt, status, progress, scene_id,
                    project_id, operations, watermark
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (task.task_id, task.token_id, task.model, task.prompt,
                  task.status, task.progress, task.scene_id, task.project_id,
                  json.dumps(task.operations, ensure_ascii=False) if task.operations is not None else None,
                  1 if task.watermark else 0))
            await db.commit()
            return cursor.lastrowid

    async def get_task(self, task_id: str) -> Optional[Task]:
        """Get task by ID"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
            row = await cursor.fetchone()
            if row:
                task_dict = dict(row)
                # Parse result_urls from JSON
                if task_dict.get("result_urls"):
                    task_dict["result_urls"] = json.loads(task_dict["result_urls"])
                if task_dict.get("operations"):
                    task_dict["operations"] = json.loads(task_dict["operations"])
                return Task(**task_dict)
            return None

    async def list_admin_tasks(self, limit: int = 50) -> List[Dict[str, Any]]:
        """List caller-visible tasks without duplicating their upstream task rows."""
        limit = max(1, min(int(limit), 500))
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """
                WITH recent_video AS (
                    SELECT * FROM tasks ORDER BY id DESC LIMIT ?
                ), public_tasks AS (
                    SELECT task_id, 'video' AS task_type, model, status, progress,
                           token_id, error_message, created_at, completed_at,
                           0 AS attempt_count, operations, result_urls
                    FROM recent_video t
                    WHERE t.task_id NOT IN (
                        SELECT COALESCE(json_extract(alias.operations, '$[0].operation.name'), '')
                        FROM tasks alias
                        WHERE alias.task_id LIKE 'flow2api-submit-%'
                          AND json_valid(alias.operations)
                    )
                    UNION ALL
                    SELECT task_id, task_type, model, status, 0, NULL, last_error,
                           created_at, NULL, attempt_count, NULL, NULL
                    FROM (SELECT * FROM async_task_queue ORDER BY id DESC LIMIT ?)
                    UNION ALL
                    SELECT id, 'image', model, status,
                           CASE WHEN status IN ('completed', 'failed') THEN 100 ELSE 0 END,
                           NULL, error, datetime(created_at, 'unixepoch'),
                           datetime(completed_at, 'unixepoch'), 0, NULL, result_url
                    FROM (SELECT * FROM image_response_tasks ORDER BY created_at DESC LIMIT ?)
                )
                SELECT p.task_id, p.task_type, p.model, p.status, p.progress,
                       p.token_id, p.error_message, p.created_at, p.completed_at,
                       p.attempt_count, tok.email AS token_email, tok.name AS token_name
                FROM public_tasks p LEFT JOIN tokens tok ON tok.id = p.token_id
                ORDER BY p.created_at DESC, p.task_id DESC LIMIT ?
                """,
                (limit * 3, limit, limit, limit),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def get_admin_task_record(self, task_id: str) -> Optional[Dict[str, Any]]:
        """Get one public video or image task with account and result metadata."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """SELECT t.*, tok.email AS token_email, tok.name AS token_name
                   FROM tasks t LEFT JOIN tokens tok ON tok.id = t.token_id
                   WHERE t.task_id = ?""",
                (task_id,),
            )
            row = await cursor.fetchone()
            if row:
                result = dict(row)
                result['task_type'] = 'video'
                result['upstream_task_id'] = self._async_video_canonical_id(result)
                return result
            cursor = await db.execute(
                """SELECT * FROM async_task_queue WHERE task_id = ?""", (task_id,)
            )
            row = await cursor.fetchone()
            if row:
                result = dict(row)
                result['error_message'] = result.get('last_error')
                result['progress'] = 0
                return result
            cursor = await db.execute(
                """SELECT id AS task_id, model, status, result_url, error AS error_message,
                          datetime(created_at, 'unixepoch') AS created_at,
                          datetime(completed_at, 'unixepoch') AS completed_at
                   FROM image_response_tasks WHERE id = ?""",
                (task_id,),
            )
            row = await cursor.fetchone()
            if row:
                result = dict(row)
                result['task_type'] = 'image'
                result['progress'] = 100 if result['status'] in ('completed', 'failed') else 0
                return result
            return None

    async def get_admin_task_request_logs(
        self, task_id: str, upstream_task_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Load all matching attempt logs; the admin API redacts their payloads."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute(
                """SELECT rl.id, rl.operation, rl.token_id, rl.status_code, rl.duration,
                          rl.status_text, rl.progress, rl.created_at, rl.updated_at,
                          CASE WHEN rl.status_code >= 400
                               THEN substr(COALESCE(rl.response_body, ''), 1, 8192)
                               ELSE NULL END AS response_body,
                          tok.email AS token_email, tok.name AS token_name
                   FROM request_logs rl LEFT JOIN tokens tok ON tok.id = rl.token_id
                   WHERE (json_valid(rl.request_body) AND (
                       json_extract(rl.request_body, '$.queue_task_id') = ?
                       OR json_extract(rl.request_body, '$.task_id') IN (?, ?)
                       OR json_extract(rl.request_body, '$.response_id') = ?
                   ))
                   ORDER BY rl.id ASC LIMIT 200""",
                (task_id, task_id, upstream_task_id or task_id, task_id),
            )
            return [dict(row) for row in await cursor.fetchall()]

    async def update_task(self, task_id: str, **kwargs):
        """Update task"""
        async with self._connect(write=True) as db:
            updates = []
            params = []

            for key, value in kwargs.items():
                if value is not None:
                    # Convert list to JSON string for JSON columns
                    if key in {"result_urls", "operations"} and isinstance(value, list):
                        value = json.dumps(value)
                    updates.append(f"{key} = ?")
                    params.append(value)

            if updates:
                params.append(task_id)
                query = f"UPDATE tasks SET {', '.join(updates)} WHERE task_id = ?"
                await db.execute(query, params)
                await db.commit()

    async def normalize_finished_task_progress(self) -> int:
        """Ensure terminal tasks do not remain at a submitted/in-progress percentage."""
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                """
                UPDATE tasks
                SET progress = 100
                WHERE status IN ('completed', 'failed')
                  AND COALESCE(progress, 0) < 100
                """
            )
            await db.commit()
            return cursor.rowcount or 0

    async def fail_stale_processing_tasks(
        self,
        stale_after_seconds: int = 7200,
        error_message: str = "任务后台执行已中断且超过恢复时限，请重新提交",
    ) -> int:
        """Close orphaned processing rows so they cannot remain at 45% forever."""
        safe_timeout = max(300, int(stale_after_seconds or 7200))
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                """
                UPDATE tasks
                SET status = 'failed',
                    progress = 100,
                    error_message = ?,
                    completed_at = CURRENT_TIMESTAMP
                WHERE status = 'processing'
                  AND created_at <= datetime('now', ?)
                """,
                (error_message, f"-{safe_timeout} seconds"),
            )
            await db.commit()
            return cursor.rowcount or 0

    async def fail_stale_processing_image_logs(
        self,
        stale_after_seconds: int = 7200,
        error_message: str = "图片生成请求已中断且超过恢复时限，请重新提交",
    ) -> int:
        """Close old image request rows that were cancelled before final logging."""
        safe_timeout = max(300, int(stale_after_seconds or 7200))
        response_body = json.dumps({"error": error_message}, ensure_ascii=False)
        async with self._connect(write=True) as db:
            cursor = await db.execute(
                """
                UPDATE request_logs
                SET response_body = ?,
                    status_code = 499,
                    duration = MAX(
                        COALESCE(duration, 0),
                        (julianday('now') - julianday(created_at)) * 86400.0
                    ),
                    status_text = 'failed',
                    progress = 100,
                    updated_at = CURRENT_TIMESTAMP
                WHERE operation = 'generate_image'
                  AND status_code = 102
                  AND created_at <= datetime('now', ?)
                """,
                (response_body, f"-{safe_timeout} seconds"),
            )
            await db.commit()
            return cursor.rowcount or 0

    async def backfill_async_video_result_logs(self, limit: int = 500) -> int:
        """Backfill final request-log rows for async video tasks created by older builds."""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            await self._archive_duplicate_async_alias_logs(db)
            await db.commit()
            clear_cutoff = await self._get_app_metadata_value(db, "request_logs_cleared_at")
            clear_cutoff_seconds = self._timestamp_seconds(clear_cutoff)
            query_limit = limit if clear_cutoff_seconds is None else max(limit * 5, limit)
            cursor = await db.execute(
                """
                SELECT task.*
                FROM tasks task
                WHERE task.status IN ('completed', 'failed')
                  AND (
                    ? IS NULL
                    OR task.completed_at IS NOT NULL
                  )
                  AND (
                    EXISTS (
                      SELECT 1
                      FROM request_logs rl
                      WHERE rl.operation = 'generate_video'
                        AND rl.status_text = 'video_submitted'
                        AND (
                          COALESCE(rl.request_body, '') LIKE '%' || task.task_id || '%'
                          OR COALESCE(rl.response_body, '') LIKE '%' || task.task_id || '%'
                        )
                    )
                    OR (
                      task.status = 'failed'
                      AND COALESCE(task.progress, 0) >= 45
                      AND COALESCE(task.operations, '') != ''
                    )
                  )
                  AND NOT EXISTS (
                    SELECT 1
                    FROM request_logs rl2
                    WHERE rl2.operation = 'generate_video_async_result'
                      AND (
                        COALESCE(rl2.request_body, '') LIKE '%' || task.task_id || '%'
                        OR COALESCE(rl2.response_body, '') LIKE '%' || task.task_id || '%'
                      )
                )
                ORDER BY task.id DESC
                LIMIT ?
                """,
                (clear_cutoff_seconds, query_limit),
            )
            rows = await cursor.fetchall()
            if not rows:
                return 0

            inserted = 0
            for row in rows:
                task = dict(row)
                task_id = str(task.get("task_id") or "")
                if not task_id:
                    continue
                canonical_id = self._async_video_canonical_id(task)
                if canonical_id:
                    canonical = await db.execute('SELECT 1 FROM tasks WHERE task_id = ?', (canonical_id,))
                    if await canonical.fetchone():
                        # Queue wrappers expose the original task, not a second
                        # generation. Only its canonical task needs a result log.
                        continue
                if clear_cutoff_seconds is not None:
                    completed_seconds = self._timestamp_seconds(task.get("completed_at"))
                    if completed_seconds is None or completed_seconds <= clear_cutoff_seconds:
                        continue

                prompt = str(task.get("prompt") or "")
                request_payload = {
                    "task_id": task_id,
                    "model": task.get("model"),
                    "prompt": prompt if len(prompt) <= 2000 else f"{prompt[:2000]}...(truncated)",
                    "project_id": task.get("project_id"),
                    "scene_id": task.get("scene_id"),
                    "operations": self._json_or_none(task.get("operations")),
                    "watermark": bool(task.get("watermark", 0)),
                    "async_video_task": True,
                    "backfilled": True,
                }

                status = str(task.get("status") or "")
                result_urls = self._json_or_empty_list(task.get("result_urls"))
                if status == "completed":
                    response_body = {
                        "status": "completed",
                        "task_id": task_id,
                        "video_url": result_urls[0] if result_urls else None,
                        "video_urls": result_urls,
                    }
                    status_code = 200
                    status_text = "completed"
                    progress = 100
                else:
                    upstream_error = str(task.get("error_message") or "").strip()
                    error_message = self._readable_video_error_message(upstream_error)
                    response_body = {
                        "status": "failed",
                        "task_id": task_id,
                        "error": error_message,
                    }
                    failure_reason = media_generation_failure_reason(upstream_error)
                    if failure_reason:
                        response_body["failure_reason"] = failure_reason
                        response_body["upstream_error"] = upstream_error
                        status_code = media_generation_failure_response(
                            "video",
                            upstream_error,
                        )[1]
                    else:
                        # Keep the historic status for task rows that were already
                        # sanitized before raw upstream errors were persisted.
                        status_code = 400 if "内容安全策略" in error_message else 502
                    status_text = "failed"
                    progress = max(int(task.get("progress") or 0), 100)

                await db.execute(
                    """
                    INSERT INTO request_logs (
                        token_id, operation, request_body, response_body,
                        status_code, duration, status_text, progress,
                        created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                    """,
                    (
                        task.get("token_id"),
                        "generate_video_async_result",
                        json.dumps(request_payload, ensure_ascii=False),
                        json.dumps(response_body, ensure_ascii=False),
                        status_code,
                        self._task_duration_seconds(task.get("created_at"), task.get("completed_at")),
                        status_text,
                        progress,
                    ),
                )
                inserted += 1
                if inserted >= limit:
                    break

            await db.commit()
            return inserted

    @classmethod
    def _async_video_canonical_id(cls, task):
        task_id = str(task.get('task_id') or '')
        if not task_id.startswith('flow2api-submit-'):
            return None
        operations = cls._json_or_none(task.get('operations'))
        if not isinstance(operations, list) or not operations or not isinstance(operations[0], dict):
            return None
        operation = operations[0].get('operation')
        canonical_id = operation.get('name') if isinstance(operation, dict) else None
        return canonical_id if isinstance(canonical_id, str) and canonical_id and canonical_id != task_id else None

    async def _archive_duplicate_async_alias_logs(self, db):
        """Keep proven duplicate backfills as audit logs, not extra task outcomes."""
        cursor = await db.execute("SELECT id, token_id, request_body FROM request_logs WHERE operation = 'generate_video_async_result'")
        for row in await cursor.fetchall():
            payload = self._json_or_none(row['request_body'])
            if not isinstance(payload, dict) or payload.get('backfilled') is not True:
                continue
            canonical_id = self._async_video_canonical_id(payload)
            if not canonical_id:
                continue
            candidates = await db.execute(
                "SELECT id, request_body, response_body FROM request_logs "
                "WHERE operation = 'generate_video_async_result' AND token_id = ? AND id != ? "
                "AND status_text IN ('completed','failed') AND progress >= 100 "
                "AND (request_body LIKE ? OR response_body LIKE ?)",
                (row['token_id'], row['id'], '%'+canonical_id+'%', '%'+canonical_id+'%'),
            )
            canonical_log = None
            for candidate in await candidates.fetchall():
                bodies = [self._json_or_none(candidate[key]) for key in ('request_body','response_body')]
                if any(isinstance(body, dict) and body.get('task_id') == canonical_id for body in bodies):
                    canonical_log = candidate['id']
                    break
            if canonical_log is None:
                continue
            payload['duplicate_of_log_id'] = canonical_log
            payload['original_operation'] = 'generate_video_async_result'
            await db.execute(
                "UPDATE request_logs SET operation = 'generate_video_alias_audit', request_body = ? WHERE id = ?",
                (json.dumps(payload, ensure_ascii=False), row['id']),
            )
            # This is a duplicate derived counter only. Original task/log data
            # stays available, including the link needed to reverse the archive.
            await db.execute('DELETE FROM generation_outcomes WHERE request_log_id = ?', (row['id'],))

    async def _get_app_metadata_value(self, db, key: str) -> Optional[str]:
        try:
            cursor = await db.execute("SELECT value FROM app_metadata WHERE key = ?", (key,))
            row = await cursor.fetchone()
            if not row:
                return None
            if isinstance(row, aiosqlite.Row):
                return row["value"]
            return row[0]
        except Exception:
            return None

    async def _set_app_metadata_value(self, db, key: str, value: str):
        await db.execute(
            """
            INSERT INTO app_metadata (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET
                value = excluded.value,
                updated_at = CURRENT_TIMESTAMP
            """,
            (key, value),
        )

    @staticmethod
    def _json_or_none(value):
        if not value:
            return None
        if isinstance(value, (dict, list)):
            return value
        try:
            return json.loads(value)
        except Exception:
            return None

    @classmethod
    def _json_or_empty_list(cls, value):
        parsed = cls._json_or_none(value)
        return parsed if isinstance(parsed, list) else []

    @staticmethod
    def _readable_video_error_message(error_message) -> str:
        message = str(error_message or "").strip()
        if not message:
            return "视频生成失败，请重试"
        if media_generation_failure_reason(message):
            return media_generation_failure_response("video", message)[0]
        return message

    @staticmethod
    def _task_duration_seconds(created_at, completed_at) -> float:
        start = Database._timestamp_seconds(created_at)
        end = Database._timestamp_seconds(completed_at)
        if start is None or end is None or end < start:
            return 0.0
        return end - start

    @staticmethod
    def _timestamp_seconds(value) -> Optional[float]:
        if value is None:
            return None
        if isinstance(value, (int, float)):
            return float(value)
        if isinstance(value, datetime):
            parsed = value
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        text = str(value).strip()
        if not text:
            return None
        try:
            return float(text)
        except ValueError:
            pass
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                # SQLite CURRENT_TIMESTAMP is stored as a UTC value without a zone suffix.
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        except ValueError:
            return None

    # Token stats operations (kept for compatibility, now delegates to specific methods)
    async def increment_token_stats(self, token_id: int, stat_type: str):
        """Increment token statistics (delegates to specific methods)"""
        if stat_type == "image":
            await self.increment_image_count(token_id)
        elif stat_type == "video":
            await self.increment_video_count(token_id)
        elif stat_type == "error":
            await self.increment_error_count(token_id)

    async def get_token_stats(self, token_id: int) -> Optional[TokenStats]:
        """Get token statistics"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM token_stats WHERE token_id = ?", (token_id,))
            row = await cursor.fetchone()
            if row:
                return TokenStats(**dict(row))
            return None

    async def increment_image_count(self, token_id: int):
        """Increment image generation count with daily reset"""
        async with self._connect(write=True) as db:
            today = self._current_stats_date()
            # Get current stats
            cursor = await db.execute("SELECT today_date FROM token_stats WHERE token_id = ?", (token_id,))
            row = await cursor.fetchone()

            # If date changed, reset all daily counters before recording today's image usage.
            if row and row[0] != today:
                await db.execute("""
                    UPDATE token_stats
                    SET image_count = image_count + 1,
                        today_image_count = 1,
                        today_video_count = 0,
                        today_error_count = 0,
                        today_date = ?
                    WHERE token_id = ?
                """, (today, token_id))
            else:
                # Same day, just increment both
                await db.execute("""
                    UPDATE token_stats
                    SET image_count = image_count + 1,
                        today_image_count = today_image_count + 1,
                        today_date = ?
                    WHERE token_id = ?
                """, (today, token_id))
            await db.commit()

    async def increment_video_count(self, token_id: int):
        """Increment video generation count with daily reset"""
        async with self._connect(write=True) as db:
            today = self._current_stats_date()
            # Get current stats
            cursor = await db.execute("SELECT today_date FROM token_stats WHERE token_id = ?", (token_id,))
            row = await cursor.fetchone()

            # If date changed, reset all daily counters before recording today's video usage.
            if row and row[0] != today:
                await db.execute("""
                    UPDATE token_stats
                    SET video_count = video_count + 1,
                        today_image_count = 0,
                        today_video_count = 1,
                        today_error_count = 0,
                        today_date = ?
                    WHERE token_id = ?
                """, (today, token_id))
            else:
                # Same day, just increment both
                await db.execute("""
                    UPDATE token_stats
                    SET video_count = video_count + 1,
                        today_video_count = today_video_count + 1,
                        today_date = ?
                    WHERE token_id = ?
                """, (today, token_id))
            await db.commit()

    async def increment_error_count(self, token_id: int):
        """Increment error count with daily reset

        Updates two counters:
        - error_count: Historical total errors (never reset)
        - consecutive_error_count: Consecutive errors (reset on success/enable)
        - today_error_count: Today's errors (reset on date change)
        """
        async with self._connect(write=True) as db:
            today = self._current_stats_date()
            # Get current stats
            cursor = await db.execute("SELECT today_date FROM token_stats WHERE token_id = ?", (token_id,))
            row = await cursor.fetchone()

            # If date changed, reset all daily counters before recording today's error.
            if row and row[0] != today:
                await db.execute("""
                    UPDATE token_stats
                    SET error_count = error_count + 1,
                        consecutive_error_count = consecutive_error_count + 1,
                        today_image_count = 0,
                        today_video_count = 0,
                        today_error_count = 1,
                        today_date = ?,
                        last_error_at = CURRENT_TIMESTAMP
                    WHERE token_id = ?
                """, (today, token_id))
            else:
                # Same day, just increment all counters
                await db.execute("""
                    UPDATE token_stats
                    SET error_count = error_count + 1,
                        consecutive_error_count = consecutive_error_count + 1,
                        today_error_count = today_error_count + 1,
                        today_date = ?,
                        last_error_at = CURRENT_TIMESTAMP
                    WHERE token_id = ?
                """, (today, token_id))
            await db.commit()

    async def reset_error_count(self, token_id: int):
        """Reset consecutive error count (only reset consecutive_error_count, keep error_count and today_error_count)

        This is called when:
        - Token is manually enabled by admin
        - Request succeeds (resets consecutive error counter)

        Note: error_count (total historical errors) is NEVER reset
        """
        async with self._connect(write=True) as db:
            await db.execute("""
                UPDATE token_stats SET consecutive_error_count = 0 WHERE token_id = ?
            """, (token_id,))
            await db.commit()

    # Config operations
    async def get_admin_config(self) -> Optional[AdminConfig]:
        """Get admin configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM admin_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return AdminConfig(**dict(row))
            return None

    async def update_admin_config(self, **kwargs):
        """Update admin configuration"""
        async with self._connect(write=True) as db:
            updates = []
            params = []

            for key, value in kwargs.items():
                if value is not None:
                    updates.append(f"{key} = ?")
                    params.append(value)

            if updates:
                updates.append("updated_at = CURRENT_TIMESTAMP")
                query = f"UPDATE admin_config SET {', '.join(updates)} WHERE id = 1"
                await db.execute(query, params)
                await db.commit()

    async def get_proxy_config(self) -> Optional[ProxyConfig]:
        """Get proxy configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM proxy_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return ProxyConfig(**dict(row))
            return None

    async def update_proxy_config(
        self,
        enabled: bool,
        proxy_url: Optional[str] = None,
        media_proxy_enabled: Optional[bool] = None,
        media_proxy_url: Optional[str] = None
    ):
        """Update proxy configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM proxy_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                current = dict(row)
                new_media_proxy_enabled = (
                    media_proxy_enabled
                    if media_proxy_enabled is not None
                    else current.get("media_proxy_enabled", False)
                )
                new_media_proxy_url = (
                    media_proxy_url
                    if media_proxy_url is not None
                    else current.get("media_proxy_url")
                )

                await db.execute("""
                    UPDATE proxy_config
                    SET enabled = ?, proxy_url = ?,
                        media_proxy_enabled = ?, media_proxy_url = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """, (enabled, proxy_url, new_media_proxy_enabled, new_media_proxy_url))
            else:
                new_media_proxy_enabled = media_proxy_enabled if media_proxy_enabled is not None else False
                new_media_proxy_url = media_proxy_url
                await db.execute("""
                    INSERT INTO proxy_config (id, enabled, proxy_url, media_proxy_enabled, media_proxy_url)
                    VALUES (1, ?, ?, ?, ?)
                """, (enabled, proxy_url, new_media_proxy_enabled, new_media_proxy_url))

            await db.commit()

    async def get_generation_config(self) -> Optional[GenerationConfig]:
        """Get generation configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM generation_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return GenerationConfig(**dict(row))
            return None

    async def update_generation_config(
        self,
        image_timeout: Optional[int] = None,
        video_timeout: Optional[int] = None,
        max_retries: Optional[int] = None,
        async_task_queue_capacity: Optional[int] = None,
        flow_project_cache_ttl_seconds: Optional[int] = None,
        image_download_concurrency: Optional[int] = None,
        image_download_global_concurrency: Optional[int] = None,
        image_upload_concurrency: Optional[int] = None,
        image_upload_global_concurrency: Optional[int] = None,
        image_upload_cache_ttl_seconds: Optional[int] = None,
    ):
        """Update generation configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM generation_config WHERE id = 1")
            row = await cursor.fetchone()
            current = dict(row) if row else {}

            normalized_image_timeout = (
                image_timeout
                if image_timeout is not None
                else current.get("image_timeout", 300)
            )
            normalized_video_timeout = (
                video_timeout
                if video_timeout is not None
                else current.get("video_timeout", 1500)
            )
            try:
                normalized_max_retries = (
                    max(1, int(max_retries))
                    if max_retries is not None
                    else max(1, int(current.get("max_retries", 3)))
                )
            except Exception:
                normalized_max_retries = 3
            try:
                normalized_async_task_queue_capacity = (
                    max(1, min(1000, int(async_task_queue_capacity)))
                    if async_task_queue_capacity is not None
                    else max(
                        1,
                        min(1000, int(current.get("async_task_queue_capacity", 50))),
                    )
                )
            except Exception:
                normalized_async_task_queue_capacity = 50

            if row:
                await db.execute("""
                    UPDATE generation_config
                    SET image_timeout = ?, video_timeout = ?, max_retries = ?,
                        async_task_queue_capacity = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """, (
                    normalized_image_timeout,
                    normalized_video_timeout,
                    normalized_max_retries,
                    normalized_async_task_queue_capacity,
                ))
            else:
                await db.execute("""
                    INSERT INTO generation_config (
                        id, image_timeout, video_timeout, max_retries,
                        async_task_queue_capacity
                    )
                    VALUES (1, ?, ?, ?, ?)
                """, (
                    normalized_image_timeout,
                    normalized_video_timeout,
                    normalized_max_retries,
                    normalized_async_task_queue_capacity,
                ))
            preparation = {"flow_project_cache_ttl_seconds": flow_project_cache_ttl_seconds,
                           "image_download_concurrency": image_download_concurrency,
                           "image_download_global_concurrency": image_download_global_concurrency,
                           "image_upload_concurrency": image_upload_concurrency,
                           "image_upload_global_concurrency": image_upload_global_concurrency,
                           "image_upload_cache_ttl_seconds": image_upload_cache_ttl_seconds}
            for name, value in preparation.items():
                if value is None:
                    value = current.get(name)
                await db.execute(f"UPDATE generation_config SET {name} = ? WHERE id = 1",
                                 (normalize_image_preparation(name, value),))
            await db.commit()

    async def get_call_logic_config(self) -> CallLogicConfig:
        """Get token call logic configuration."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM call_logic_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                row_dict = dict(row)
                mode = row_dict.get("call_mode")
                if mode not in ("default", "polling"):
                    row_dict["call_mode"] = "polling" if row_dict.get("polling_mode_enabled") else "default"
                return CallLogicConfig(**row_dict)
            return CallLogicConfig(call_mode="default", polling_mode_enabled=False)

    async def update_call_logic_config(self, call_mode: str):
        """Update token call logic configuration."""
        normalized = "polling" if call_mode == "polling" else "default"
        polling_mode_enabled = normalized == "polling"
        async with self._connect(write=True) as db:
            await db.execute("""
                INSERT OR REPLACE INTO call_logic_config (id, call_mode, polling_mode_enabled, updated_at)
                VALUES (1, ?, ?, CURRENT_TIMESTAMP)
            """, (normalized, polling_mode_enabled))
            await db.commit()

    # Request log operations
    async def add_request_log(self, log: RequestLog) -> int:
        """Add request log and return log id"""
        async with self._connect(write=True) as db:
            cursor = await db.execute("""
                INSERT INTO request_logs (token_id, operation, request_body, response_body, status_code, duration, status_text, progress)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                log.token_id,
                log.operation,
                log.request_body,
                log.response_body,
                log.status_code,
                log.duration,
                log.status_text or "",
                log.progress,
            ))
            log_id = int(cursor.lastrowid)
            if str(log.status_text or "").strip().lower() in {"completed", "failed"}:
                await self._upsert_generation_outcome_from_log(db, log_id)
            await db.commit()
            return log_id

    async def update_request_log(self, log_id: int, **kwargs):
        """Update an existing request log row."""
        if not kwargs:
            return

        allowed_fields = {
            "token_id",
            "operation",
            "request_body",
            "response_body",
            "status_code",
            "duration",
            "status_text",
            "progress",
        }
        update_fields = {key: value for key, value in kwargs.items() if key in allowed_fields}
        if not update_fields:
            return

        clauses = []
        values = []
        for key, value in update_fields.items():
            clauses.append(f"{key} = ?")
            values.append(value)
        clauses.append("updated_at = CURRENT_TIMESTAMP")
        values.append(log_id)

        async with self._connect(write=True) as db:
            await db.execute(
                f"UPDATE request_logs SET {', '.join(clauses)} WHERE id = ?",
                values,
            )
            if str(update_fields.get("status_text") or "").strip().lower() in {
                "completed",
                "failed",
            }:
                await self._upsert_generation_outcome_from_log(db, log_id)
            await db.commit()

    async def get_logs(self, limit: int = 100, token_id: Optional[int] = None, include_payload: bool = False):
        """Get request logs with token info, optionally including payload fields"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            payload_columns = "rl.request_body, rl.response_body," if include_payload else ""
            response_excerpt_column = "substr(COALESCE(rl.response_body, ''), 1, 2048) as response_body_excerpt,"
            has_status_text = await self._column_exists(db, "request_logs", "status_text")
            has_progress = await self._column_exists(db, "request_logs", "progress")
            has_updated_at = await self._column_exists(db, "request_logs", "updated_at")
            status_text_column = "rl.status_text," if has_status_text else "'' as status_text,"
            progress_column = "rl.progress," if has_progress else "0 as progress,"
            updated_at_column = "rl.updated_at," if has_updated_at else "rl.created_at as updated_at,"
            order_timestamp = "COALESCE(rl.updated_at, rl.created_at)" if has_updated_at else "rl.created_at"

            if token_id:
                cursor = await db.execute(f"""
                    SELECT
                        rl.id,
                        rl.token_id,
                        rl.operation,
                        {payload_columns}
                        {response_excerpt_column}
                        rl.status_code,
                        rl.duration,
                        {status_text_column}
                        {progress_column}
                        rl.created_at,
                        {updated_at_column}
                        t.email as token_email,
                        t.name as token_username
                    FROM request_logs rl
                    LEFT JOIN tokens t ON rl.token_id = t.id
                    WHERE rl.token_id = ?
                    ORDER BY {order_timestamp} DESC, rl.id DESC
                    LIMIT ?
                """, (token_id, limit))
            else:
                cursor = await db.execute(f"""
                    SELECT
                        rl.id,
                        rl.token_id,
                        rl.operation,
                        {payload_columns}
                        {response_excerpt_column}
                        rl.status_code,
                        rl.duration,
                        {status_text_column}
                        {progress_column}
                        rl.created_at,
                        {updated_at_column}
                        t.email as token_email,
                        t.name as token_username
                    FROM request_logs rl
                    LEFT JOIN tokens t ON rl.token_id = t.id
                    ORDER BY {order_timestamp} DESC, rl.id DESC
                    LIMIT ?
                """, (limit,))

            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_log_detail(self, log_id: int) -> Optional[Dict[str, Any]]:
        """Get single request log detail including payload fields"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            has_status_text = await self._column_exists(db, "request_logs", "status_text")
            has_progress = await self._column_exists(db, "request_logs", "progress")
            has_updated_at = await self._column_exists(db, "request_logs", "updated_at")
            status_text_column = "rl.status_text," if has_status_text else "'' as status_text,"
            progress_column = "rl.progress," if has_progress else "0 as progress,"
            updated_at_column = "rl.updated_at," if has_updated_at else "rl.created_at as updated_at,"
            cursor = await db.execute(f"""
                SELECT
                    rl.id,
                    rl.token_id,
                    rl.operation,
                    rl.request_body,
                    rl.response_body,
                    rl.status_code,
                    rl.duration,
                    {status_text_column}
                    {progress_column}
                    rl.created_at,
                    {updated_at_column}
                    t.email as token_email,
                    t.name as token_username
                FROM request_logs rl
                LEFT JOIN tokens t ON rl.token_id = t.id
                WHERE rl.id = ?
                LIMIT 1
            """, (log_id,))
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def clear_all_logs(self):
        """Clear all request logs"""
        async with self._connect(write=True) as db:
            await db.execute("DELETE FROM request_logs")
            await self._set_app_metadata_value(
                db,
                "request_logs_cleared_at",
                str(datetime.now(timezone.utc).timestamp()),
            )
            await db.commit()

    async def init_config_from_toml(self, config_dict: dict, is_first_startup: bool = True):
        """
        Initialize database configuration from setting.toml

        Args:
            config_dict: Configuration dictionary from setting.toml
            is_first_startup: If True, initialize all config rows from setting.toml.
                            If False (upgrade mode), only ensure missing config rows exist with default values.
        """
        async with self._connect(write=True) as db:
            if is_first_startup:
                # First startup: Initialize all config tables with values from setting.toml
                await self._ensure_config_rows(db, config_dict)
            else:
                # Upgrade mode: Only ensure missing config rows exist (with default values, not from TOML)
                await self._ensure_config_rows(db, config_dict=None)

            await db.commit()

    async def reload_config_to_memory(self):
        """
        Reload all configuration from database to in-memory Config instance.
        This should be called after any configuration update to ensure hot-reload.

        Includes:
        - Admin config (username, password, api_key)
        - Cache config (enabled, timeout, base_url)
        - Generation config (image_timeout, video_timeout)
        - Proxy config will be handled by ProxyManager
        """
        from .config import config

        # Reload admin config
        admin_config = await self.get_admin_config()
        if admin_config:
            config.set_admin_username_from_db(admin_config.username)
            config.set_admin_password_from_db(admin_config.password)
            config.api_key = admin_config.api_key
            config.set_minimum_generation_credits(
                admin_config.minimum_generation_credits
            )

        # Reload cache config
        cache_config = await self.get_cache_config()
        if cache_config:
            config.set_cache_enabled(cache_config.cache_enabled)
            config.set_cache_timeout(cache_config.cache_timeout)
            config.set_cache_base_url(cache_config.cache_base_url or "")

        # Reload watermark/S3 config
        watermark_config = await self.get_watermark_config()
        if watermark_config:
            config.set_watermark_config(**watermark_config.model_dump(
                exclude={"id", "created_at", "updated_at"}))

        # Reload generation config
        generation_config = await self.get_generation_config()
        if generation_config:
            config.set_image_timeout(generation_config.image_timeout)
            config.set_video_timeout(generation_config.video_timeout)
            config.set_flow_max_retries(generation_config.max_retries)
            for name in IMAGE_PREPARATION_LIMITS:
                config.set_image_preparation(name, getattr(generation_config, name))
            config.set_async_task_queue_capacity(
                generation_config.async_task_queue_capacity
            )

        # Reload call logic config
        call_logic_config = await self.get_call_logic_config()
        if call_logic_config:
            config.set_call_logic_mode(call_logic_config.call_mode)

        # Reload debug config
        debug_config = await self.get_debug_config()
        if debug_config:
            config.set_debug_enabled(debug_config.enabled)

        # Reload captcha config
        captcha_config = await self.get_captcha_config()
        if captcha_config:
            config.set_captcha_method(captcha_config.captcha_method)
            config.set_captcha_max_retries(captcha_config.captcha_max_retries)
            config.set_yescaptcha_api_key(captcha_config.yescaptcha_api_key)
            config.set_yescaptcha_base_url(captcha_config.yescaptcha_base_url)
            config.set_yescaptcha_task_type(captcha_config.yescaptcha_task_type)
            config.set_capmonster_api_key(captcha_config.capmonster_api_key)
            config.set_capmonster_base_url(captcha_config.capmonster_base_url)
            config.set_ezcaptcha_api_key(captcha_config.ezcaptcha_api_key)
            config.set_ezcaptcha_base_url(captcha_config.ezcaptcha_base_url)
            config.set_capsolver_api_key(captcha_config.capsolver_api_key)
            config.set_capsolver_base_url(captcha_config.capsolver_base_url)
            config.set_remote_browser_base_url(captcha_config.remote_browser_base_url)
            config.set_remote_browser_api_key(captcha_config.remote_browser_api_key)
            config.set_remote_browser_timeout(captcha_config.remote_browser_timeout)
            config.set_adspower_api_url(captcha_config.adspower_api_url)
            config.set_adspower_api_key(captcha_config.adspower_api_key)
            config.set_adspower_api_use_auth(captcha_config.adspower_api_use_auth)
            config.set_adspower_profile_ids(captcha_config.adspower_profile_ids)
            config.set_adspower_launch_args(captcha_config.adspower_launch_args)
            config.set_adspower_headless(captcha_config.adspower_headless)
            config.set_browser_count(captcha_config.browser_count)
            config.set_personal_project_pool_size(captcha_config.personal_project_pool_size)
            config.set_personal_max_resident_tabs(captcha_config.personal_max_resident_tabs)
            config.set_browser_personal_fresh_restart_every_n_solves(
                captcha_config.browser_personal_fresh_restart_every_n_solves
            )
            config.set_personal_idle_tab_ttl_seconds(captcha_config.personal_idle_tab_ttl_seconds)
            config.set_native_cdp_idle_ttl_seconds(captcha_config.native_cdp_idle_ttl_seconds)

    # Cache config operations
    async def get_cache_config(self) -> CacheConfig:
        """Get cache configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM cache_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return CacheConfig(**dict(row))
            # Return default if not found
            return CacheConfig(cache_enabled=False, cache_timeout=7200)

    async def update_cache_config(self, enabled: bool = None, timeout: int = None, base_url: Optional[str] = None):
        """Update cache configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            # Get current values
            cursor = await db.execute("SELECT * FROM cache_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                current = dict(row)
                # Use new values if provided, otherwise keep existing
                new_enabled = enabled if enabled is not None else current.get("cache_enabled", False)
                new_timeout = timeout if timeout is not None else current.get("cache_timeout", 7200)
                new_base_url = base_url if base_url is not None else current.get("cache_base_url")

                # If base_url is explicitly set to empty string, treat as None
                if base_url == "":
                    new_base_url = None

                await db.execute("""
                    UPDATE cache_config
                    SET cache_enabled = ?, cache_timeout = ?, cache_base_url = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """, (new_enabled, new_timeout, new_base_url))
            else:
                # Insert default row if not exists
                new_enabled = enabled if enabled is not None else False
                new_timeout = timeout if timeout is not None else 7200
                new_base_url = base_url if base_url is not None else None

                await db.execute("""
                    INSERT INTO cache_config (id, cache_enabled, cache_timeout, cache_base_url)
                    VALUES (1, ?, ?, ?)
                """, (new_enabled, new_timeout, new_base_url))

            await db.commit()

    # Watermark/S3 config operations
    async def get_watermark_config(self) -> WatermarkConfig:
        """Get watermark and S3 upload configuration."""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM watermark_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return WatermarkConfig(**dict(row))
            return WatermarkConfig()

    async def update_watermark_config(self, **changes):
        """Update allowlisted fields without erasing omitted storage credentials."""
        fields = WatermarkConfig.model_fields.keys() - {"id", "created_at", "updated_at"}
        if changes.keys() - fields:
            raise ValueError("Unknown watermark/storage setting")
        async with self._connect(write=True) as db:
            await db.execute("INSERT OR IGNORE INTO watermark_config (id) VALUES (1)")
            for name, value in changes.items():
                if value is not None:
                    await db.execute(f"UPDATE watermark_config SET {name}=?, updated_at=CURRENT_TIMESTAMP WHERE id=1", (value,))
            await db.commit()

    # Debug config operations
    async def get_debug_config(self) -> 'DebugConfig':
        """Get debug configuration"""
        from .models import DebugConfig
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM debug_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return DebugConfig(**dict(row))
            # Return default if not found
            return DebugConfig(enabled=False, log_requests=True, log_responses=True, mask_token=True)

    async def update_debug_config(
        self,
        enabled: bool = None,
        log_requests: bool = None,
        log_responses: bool = None,
        mask_token: bool = None
    ):
        """Update debug configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            # Get current values
            cursor = await db.execute("SELECT * FROM debug_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                current = dict(row)
                # Use new values if provided, otherwise keep existing
                new_enabled = enabled if enabled is not None else current.get("enabled", False)
                new_log_requests = log_requests if log_requests is not None else current.get("log_requests", True)
                new_log_responses = log_responses if log_responses is not None else current.get("log_responses", True)
                new_mask_token = mask_token if mask_token is not None else current.get("mask_token", True)

                await db.execute("""
                    UPDATE debug_config
                    SET enabled = ?, log_requests = ?, log_responses = ?, mask_token = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """, (new_enabled, new_log_requests, new_log_responses, new_mask_token))
            else:
                # Insert default row if not exists
                new_enabled = enabled if enabled is not None else False
                new_log_requests = log_requests if log_requests is not None else True
                new_log_responses = log_responses if log_responses is not None else True
                new_mask_token = mask_token if mask_token is not None else True

                await db.execute("""
                    INSERT INTO debug_config (id, enabled, log_requests, log_responses, mask_token)
                    VALUES (1, ?, ?, ?, ?)
                """, (new_enabled, new_log_requests, new_log_responses, new_mask_token))

            await db.commit()

    # Captcha config operations
    async def get_captcha_config(self) -> CaptchaConfig:
        """Get captcha configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM captcha_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return CaptchaConfig(**dict(row))
            return CaptchaConfig()

    async def update_captcha_config(
        self,
        captcha_method: str = None,
        captcha_max_retries: int = None,
        yescaptcha_api_key: str = None,
        yescaptcha_base_url: str = None,
        yescaptcha_task_type: str = None,
        capmonster_api_key: str = None,
        capmonster_base_url: str = None,
        ezcaptcha_api_key: str = None,
        ezcaptcha_base_url: str = None,
        capsolver_api_key: str = None,
        capsolver_base_url: str = None,
        remote_browser_base_url: str = None,
        remote_browser_api_key: str = None,
        remote_browser_timeout: int = None,
        adspower_api_url: str = None,
        adspower_api_key: str = None,
        adspower_api_use_auth: bool = None,
        adspower_profile_ids: str = None,
        adspower_launch_args: str = None,
        adspower_headless: bool = None,
        browser_proxy_enabled: bool = None,
        browser_proxy_url: str = None,
        browser_count: int = None,
        personal_project_pool_size: int = None,
        personal_max_resident_tabs: int = None,
        browser_personal_fresh_restart_every_n_solves: int = None,
        personal_idle_tab_ttl_seconds: int = None,
        native_cdp_idle_ttl_seconds: int = None
    ):
        """Update captcha configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM captcha_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                current = dict(row)
                new_method = captcha_method if captcha_method is not None else current.get("captcha_method", "adspower")
                new_captcha_max_retries = captcha_max_retries if captcha_max_retries is not None else current.get("captcha_max_retries", 5)
                new_yes_key = yescaptcha_api_key if yescaptcha_api_key is not None else current.get("yescaptcha_api_key", "")
                new_yes_url = yescaptcha_base_url if yescaptcha_base_url is not None else current.get("yescaptcha_base_url", "https://api.yescaptcha.com")
                new_yes_task_type = normalize_yescaptcha_task_type(
                    yescaptcha_task_type if yescaptcha_task_type is not None else current.get("yescaptcha_task_type")
                )
                new_cap_key = capmonster_api_key if capmonster_api_key is not None else current.get("capmonster_api_key", "")
                new_cap_url = capmonster_base_url if capmonster_base_url is not None else current.get("capmonster_base_url", "https://api.capmonster.cloud")
                new_ez_key = ezcaptcha_api_key if ezcaptcha_api_key is not None else current.get("ezcaptcha_api_key", "")
                new_ez_url = ezcaptcha_base_url if ezcaptcha_base_url is not None else current.get("ezcaptcha_base_url", "https://api.ez-captcha.com")
                new_cs_key = capsolver_api_key if capsolver_api_key is not None else current.get("capsolver_api_key", "")
                new_cs_url = capsolver_base_url if capsolver_base_url is not None else current.get("capsolver_base_url", "https://api.capsolver.com")
                new_remote_base_url = remote_browser_base_url if remote_browser_base_url is not None else current.get("remote_browser_base_url", "")
                new_remote_api_key = remote_browser_api_key if remote_browser_api_key is not None else current.get("remote_browser_api_key", "")
                new_remote_timeout = remote_browser_timeout if remote_browser_timeout is not None else current.get("remote_browser_timeout", 60)
                new_adspower_api_url = adspower_api_url if adspower_api_url is not None else current.get("adspower_api_url", "http://127.0.0.1:50325")
                new_adspower_api_key = adspower_api_key if adspower_api_key is not None else current.get("adspower_api_key", "")
                new_adspower_api_use_auth = adspower_api_use_auth if adspower_api_use_auth is not None else current.get("adspower_api_use_auth", False)
                new_adspower_profile_ids = adspower_profile_ids if adspower_profile_ids is not None else current.get("adspower_profile_ids", "")
                new_adspower_launch_args = adspower_launch_args if adspower_launch_args is not None else current.get("adspower_launch_args", "")
                new_adspower_headless = adspower_headless if adspower_headless is not None else current.get("adspower_headless", True)
                new_proxy_enabled = browser_proxy_enabled if browser_proxy_enabled is not None else current.get("browser_proxy_enabled", False)
                new_proxy_url = browser_proxy_url if browser_proxy_url is not None else current.get("browser_proxy_url")
                new_browser_count = browser_count if browser_count is not None else current.get("browser_count", 1)
                new_personal_project_pool_size = personal_project_pool_size if personal_project_pool_size is not None else current.get("personal_project_pool_size", 4)
                new_personal_max_tabs = personal_max_resident_tabs if personal_max_resident_tabs is not None else current.get("personal_max_resident_tabs", 5)
                new_personal_fresh_restart_every = (
                    browser_personal_fresh_restart_every_n_solves
                    if browser_personal_fresh_restart_every_n_solves is not None
                    else current.get("browser_personal_fresh_restart_every_n_solves", 10)
                )
                new_personal_idle_ttl = personal_idle_tab_ttl_seconds if personal_idle_tab_ttl_seconds is not None else current.get("personal_idle_tab_ttl_seconds", 600)
                new_native_cdp_idle_ttl = native_cdp_idle_ttl_seconds if native_cdp_idle_ttl_seconds is not None else current.get("native_cdp_idle_ttl_seconds", 600)
                new_captcha_max_retries = max(1, min(20, int(new_captcha_max_retries)))
                new_remote_timeout = max(5, int(new_remote_timeout)) if new_remote_timeout is not None else 60
                new_browser_count = max(1, min(30 if new_method == "native_cdp" else 20, int(new_browser_count)))
                new_personal_project_pool_size = max(1, min(50, int(new_personal_project_pool_size)))
                new_personal_max_tabs = max(1, min(50, int(new_personal_max_tabs)))  # 限制1-50
                new_personal_fresh_restart_every = max(0, int(new_personal_fresh_restart_every))
                new_personal_idle_ttl = max(60, int(new_personal_idle_ttl))  # 最少60秒
                new_native_cdp_idle_ttl = max(60, int(new_native_cdp_idle_ttl))

                await db.execute("""
                    UPDATE captcha_config
                    SET captcha_method = ?, captcha_max_retries = ?, yescaptcha_api_key = ?, yescaptcha_base_url = ?,
                        yescaptcha_task_type = ?,
                        capmonster_api_key = ?, capmonster_base_url = ?,
                        ezcaptcha_api_key = ?, ezcaptcha_base_url = ?,
                        capsolver_api_key = ?, capsolver_base_url = ?,
                        remote_browser_base_url = ?, remote_browser_api_key = ?, remote_browser_timeout = ?,
                        adspower_api_url = ?, adspower_api_key = ?, adspower_api_use_auth = ?,
                        adspower_profile_ids = ?, adspower_launch_args = ?, adspower_headless = ?,
                        browser_proxy_enabled = ?, browser_proxy_url = ?, browser_count = ?,
                        personal_project_pool_size = ?,
                        personal_max_resident_tabs = ?,
                        browser_personal_fresh_restart_every_n_solves = ?,
                        personal_idle_tab_ttl_seconds = ?,
                        native_cdp_idle_ttl_seconds = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """, (new_method, new_captcha_max_retries, new_yes_key, new_yes_url, new_yes_task_type,
                      new_cap_key, new_cap_url,
                      new_ez_key, new_ez_url, new_cs_key, new_cs_url,
                      (new_remote_base_url or "").strip(), (new_remote_api_key or "").strip(), new_remote_timeout,
                      (new_adspower_api_url or "").strip() or "http://127.0.0.1:50325",
                      (new_adspower_api_key or "").strip(),
                      bool(new_adspower_api_use_auth),
                      new_adspower_profile_ids or "",
                      new_adspower_launch_args or "",
                      bool(new_adspower_headless),
                      new_proxy_enabled, new_proxy_url, new_browser_count, new_personal_project_pool_size,
                      new_personal_max_tabs, new_personal_fresh_restart_every, new_personal_idle_ttl,
                      new_native_cdp_idle_ttl))
            else:
                new_method = captcha_method if captcha_method is not None else "adspower"
                new_captcha_max_retries = captcha_max_retries if captcha_max_retries is not None else 5
                new_yes_key = yescaptcha_api_key if yescaptcha_api_key is not None else ""
                new_yes_url = yescaptcha_base_url if yescaptcha_base_url is not None else "https://api.yescaptcha.com"
                new_yes_task_type = normalize_yescaptcha_task_type(yescaptcha_task_type)
                new_cap_key = capmonster_api_key if capmonster_api_key is not None else ""
                new_cap_url = capmonster_base_url if capmonster_base_url is not None else "https://api.capmonster.cloud"
                new_ez_key = ezcaptcha_api_key if ezcaptcha_api_key is not None else ""
                new_ez_url = ezcaptcha_base_url if ezcaptcha_base_url is not None else "https://api.ez-captcha.com"
                new_cs_key = capsolver_api_key if capsolver_api_key is not None else ""
                new_cs_url = capsolver_base_url if capsolver_base_url is not None else "https://api.capsolver.com"
                new_remote_base_url = remote_browser_base_url if remote_browser_base_url is not None else ""
                new_remote_api_key = remote_browser_api_key if remote_browser_api_key is not None else ""
                new_remote_timeout = remote_browser_timeout if remote_browser_timeout is not None else 60
                new_adspower_api_url = adspower_api_url if adspower_api_url is not None else "http://127.0.0.1:50325"
                new_adspower_api_key = adspower_api_key if adspower_api_key is not None else ""
                new_adspower_api_use_auth = adspower_api_use_auth if adspower_api_use_auth is not None else False
                new_adspower_profile_ids = adspower_profile_ids if adspower_profile_ids is not None else ""
                new_adspower_launch_args = adspower_launch_args if adspower_launch_args is not None else ""
                new_adspower_headless = adspower_headless if adspower_headless is not None else True
                new_proxy_enabled = browser_proxy_enabled if browser_proxy_enabled is not None else False
                new_proxy_url = browser_proxy_url
                new_browser_count = browser_count if browser_count is not None else 1
                new_personal_project_pool_size = personal_project_pool_size if personal_project_pool_size is not None else 4
                new_personal_max_tabs = personal_max_resident_tabs if personal_max_resident_tabs is not None else 5
                new_personal_fresh_restart_every = (
                    browser_personal_fresh_restart_every_n_solves
                    if browser_personal_fresh_restart_every_n_solves is not None
                    else 10
                )
                new_personal_idle_ttl = personal_idle_tab_ttl_seconds if personal_idle_tab_ttl_seconds is not None else 600
                new_native_cdp_idle_ttl = native_cdp_idle_ttl_seconds if native_cdp_idle_ttl_seconds is not None else 600
                new_captcha_max_retries = max(1, min(20, int(new_captcha_max_retries)))
                new_remote_timeout = max(5, int(new_remote_timeout))
                new_browser_count = max(1, min(30 if new_method == "native_cdp" else 20, int(new_browser_count)))
                new_personal_project_pool_size = max(1, min(50, int(new_personal_project_pool_size)))
                new_personal_max_tabs = max(1, min(50, int(new_personal_max_tabs)))
                new_personal_fresh_restart_every = max(0, int(new_personal_fresh_restart_every))
                new_personal_idle_ttl = max(60, int(new_personal_idle_ttl))
                new_native_cdp_idle_ttl = max(60, int(new_native_cdp_idle_ttl))

                await db.execute("""
                    INSERT INTO captcha_config (id, captcha_method, captcha_max_retries, yescaptcha_api_key, yescaptcha_base_url,
                        yescaptcha_task_type,
                        capmonster_api_key, capmonster_base_url, ezcaptcha_api_key, ezcaptcha_base_url,
                        capsolver_api_key, capsolver_base_url,
                        remote_browser_base_url, remote_browser_api_key, remote_browser_timeout,
                        adspower_api_url, adspower_api_key, adspower_api_use_auth,
                        adspower_profile_ids, adspower_launch_args, adspower_headless,
                        browser_proxy_enabled, browser_proxy_url, browser_count,
                        personal_project_pool_size,
                        personal_max_resident_tabs, browser_personal_fresh_restart_every_n_solves,
                        personal_idle_tab_ttl_seconds, native_cdp_idle_ttl_seconds)
                    VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (new_method, new_captcha_max_retries, new_yes_key, new_yes_url, new_yes_task_type,
                      new_cap_key, new_cap_url,
                      new_ez_key, new_ez_url, new_cs_key, new_cs_url,
                      (new_remote_base_url or "").strip(), (new_remote_api_key or "").strip(), new_remote_timeout,
                      (new_adspower_api_url or "").strip() or "http://127.0.0.1:50325",
                      (new_adspower_api_key or "").strip(),
                      bool(new_adspower_api_use_auth),
                      new_adspower_profile_ids or "",
                      new_adspower_launch_args or "",
                      bool(new_adspower_headless),
                      new_proxy_enabled, new_proxy_url, new_browser_count, new_personal_project_pool_size,
                      new_personal_max_tabs, new_personal_fresh_restart_every, new_personal_idle_ttl,
                      new_native_cdp_idle_ttl))

            await db.commit()

    # Plugin config operations
    async def get_plugin_config(self) -> PluginConfig:
        """Get plugin configuration"""
        async with self._connect() as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM plugin_config WHERE id = 1")
            row = await cursor.fetchone()
            if row:
                return PluginConfig(**dict(row))
            return PluginConfig()

    async def update_plugin_config(self, connection_token: str, auto_enable_on_update: bool = True):
        """Update plugin configuration"""
        async with self._connect(write=True) as db:
            db.row_factory = aiosqlite.Row
            cursor = await db.execute("SELECT * FROM plugin_config WHERE id = 1")
            row = await cursor.fetchone()

            if row:
                await db.execute("""
                    UPDATE plugin_config
                    SET connection_token = ?, auto_enable_on_update = ?, updated_at = CURRENT_TIMESTAMP
                    WHERE id = 1
                """, (connection_token, auto_enable_on_update))
            else:
                await db.execute("""
                    INSERT INTO plugin_config (id, connection_token, auto_enable_on_update)
                    VALUES (1, ?, ?)
                """, (connection_token, auto_enable_on_update))

            await db.commit()
