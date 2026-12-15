"""FastAPI application initialization"""
from fastapi import FastAPI
from fastapi.responses import HTMLResponse, FileResponse, Response
from .core.media_static import MediaStaticFiles
from fastapi.middleware.cors import CORSMiddleware
from contextlib import asynccontextmanager
from pathlib import Path

from .core.config import config
from .core.database import Database
from .core.monitoring import CONTENT_TYPE_LATEST, render_main_metrics
from .services.flow_client import FlowClient
from .services.proxy_manager import ProxyManager
from .services.token_manager import TokenManager
from .services.load_balancer import LoadBalancer
from .services.concurrency_manager import ConcurrencyManager
from .services.generation_handler import GenerationHandler
from .api import routes, admin
from .api.account_login import register_account_login
from .services.account_login import AccountLoginManager


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager"""
    # Startup
    print("=" * 60)
    print("Flow2API Starting...")
    print("=" * 60)

    # Get config from setting.toml
    config_dict = config.get_raw_config()

    # Check if database exists (determine if first startup)
    is_first_startup = not db.db_exists()

    # Initialize database tables structure
    await db.init_db()

    # Handle database initialization based on startup type
    if is_first_startup:
        print("🎉 First startup detected. Initializing database and configuration from setting.toml...")
        await db.init_config_from_toml(config_dict, is_first_startup=True)
        print("✓ Database and configuration initialized successfully.")
    else:
        print("🔄 Existing database detected. Checking for missing tables and columns...")
        await db.check_and_migrate_db(config_dict)
        print("✓ Database migration check completed.")

    generation_config = await db.get_generation_config()
    stale_task_timeout = max(7200, int(generation_config.video_timeout or 1500) * 3)
    failed_stale_tasks = await db.fail_stale_processing_tasks(stale_task_timeout)
    if failed_stale_tasks:
        print(f"Closed {failed_stale_tasks} stale processing task(s)")
    failed_stale_image_logs = await db.fail_stale_processing_image_logs(stale_task_timeout)
    if failed_stale_image_logs:
        print(f"Closed {failed_stale_image_logs} stale processing image log(s)")

    backfilled_async_logs = await db.backfill_async_video_result_logs()
    if backfilled_async_logs:
        print(f"Backfilled {backfilled_async_logs} async video result log(s)")
    normalized_finished_tasks = await db.normalize_finished_task_progress()
    if normalized_finished_tasks:
        print(f"Normalized {normalized_finished_tasks} finished task progress value(s)")

    # 启动时统一把数据库配置同步到内存，避免 personal/brower 相关运行时配置遗漏。
    await db.reload_config_to_memory()
    generation_handler.file_cache.set_timeout(config.cache_timeout)
    cache_cleanup_enabled = await generation_handler.file_cache.refresh_cleanup_task()
    captcha_config = await db.get_captcha_config()

    # 尽量在浏览器服务启动前就拿到 token 快照，后续并发管理和预热共用。
    tokens = await token_manager.get_all_tokens()

    # Initialize browser captcha service if needed
    browser_service = None
    if captcha_config.captcha_method == "personal":
        from .services.browser_captcha_personal import (
            BrowserCaptchaService,
            PERSONAL_POOL_MAX_TOTAL_RESIDENT_TABS,
            resolve_effective_browser_count,
            resolve_effective_personal_max_resident_tabs,
        )
        browser_service = await BrowserCaptchaService.get_instance(db)
        print("✓ Browser captcha service initialized (nodriver mode)")

        warmup_limit = max(1, min(
            PERSONAL_POOL_MAX_TOTAL_RESIDENT_TABS,
            resolve_effective_browser_count(config.browser_count)
            * resolve_effective_personal_max_resident_tabs(config.personal_max_resident_tabs),
        ))
        warmup_project_ids = await token_manager.get_personal_warmup_project_ids(
            tokens=tokens,
            limit=warmup_limit,
        )

        warmed_slots = []
        warmup_error = None
        try:
            warmed_slots = await browser_service.warmup_resident_tabs(
                warmup_project_ids,
                limit=warmup_limit,
            )
        except Exception as e:
            warmup_error = e
            print(
                "⚠ Browser captcha resident warmup failed: "
                f"{type(e).__name__}: {e}"
            )
        if warmed_slots:
            print(
                f"✓ Browser captcha shared resident tabs warmed "
                f"({len(warmed_slots)} slot(s), limit={warmup_limit})"
            )
        elif warmup_error is not None:
            print("⚠ Browser captcha resident warmup skipped for this startup")
        elif tokens:
            print("⚠ Browser captcha resident warmup skipped: no tab warmed successfully")
        else:
            # 没有任何可用 token 时，打开登录窗口供用户手动操作
            await browser_service.open_login_window()
            print("⚠ No active token found, opened login window for manual setup")
    elif captcha_config.captcha_method == "native_cdp":
        from .services.browser_captcha_native_cdp import BrowserCaptchaService

        browser_service = await BrowserCaptchaService.get_instance(db)
        warmup_results = await browser_service.warmup_active_tokens()
        warmed = sum(1 for result in warmup_results if result.get("success"))
        print(
            "Native CDP captcha service initialized "
            f"(warmed={warmed}/{len(warmup_results)}, browser_limit={config.browser_count})"
        )
        for result in warmup_results:
            if not result.get("success"):
                print(
                    "Native CDP warmup failed: "
                    f"token_id={result.get('token_id')}, error={result.get('error')}"
                )
    elif captcha_config.captcha_method in {"browser", "adspower"}:
        from .services.browser_captcha import BrowserCaptchaService
        browser_service = await BrowserCaptchaService.get_instance(db)
        warmup_results = await browser_service.warmup_browser_slots()
        warmup_successes = [result for result in warmup_results if result and result.get("success")]
        warmup_failures = [result for result in warmup_results if not result or not result.get("success")]
        print(
            "Browser captcha service initialized "
            f"(mode={captcha_config.captcha_method}, warmed={len(warmup_successes)}/{len(warmup_results)})"
        )
        for result in warmup_failures:
            if not result:
                print("Browser captcha warmup failed: empty result")
                continue
            slot = result.get("browser_id")
            profile_id = result.get("profile_id") or "-"
            error = result.get("error") or "unknown error"
            print(f"Browser captcha warmup failed: slot={slot}, profile_id={profile_id}, error={error}")
        if captcha_config.captcha_method == "adspower" and warmup_failures:
            await browser_service.ensure_warmup_retry_loop()
            print("Browser captcha AdsPower warmup retry loop enabled")

    # Initialize concurrency manager
    await concurrency_manager.initialize(tokens)

    if config.captcha_method == "remote_browser":
        try:
            warmed_projects = await flow_client.prefill_remote_browser_for_tokens(tokens, action="IMAGE_GENERATION")
            print(f"✓ Remote browser pool prefill started for {warmed_projects} project(s)")
        except Exception as e:
            print(f"⚠ Remote browser pool prefill failed: {e}")

    # Start 429 auto-unban task
    import asyncio
    async def auto_unban_task():
        """定时任务：每小时检查并解禁429被禁用的token"""
        while True:
            try:
                await asyncio.sleep(3600)  # 每小时执行一次
                await token_manager.auto_unban_429_tokens()
            except Exception as e:
                print(f"❌ Auto-unban task error: {e}")

    auto_unban_task_handle = asyncio.create_task(auto_unban_task())
    credits_refresh_started = token_manager.start_periodic_credits_refresh()
    # Start persisted submissions only after all account/browser services are ready.
    await routes.start_async_task_queue()

    print(f"✓ Database initialized")
    print(f"✓ Total tokens: {len(tokens)}")
    print(f"✓ Cache: {'Enabled' if config.cache_enabled else 'Disabled'} (timeout: {config.cache_timeout}s)")
    if cache_cleanup_enabled:
        print("✓ File cache cleanup task started")
    else:
        print("✓ File cache cleanup task disabled (timeout <= 0)")
    print(f"✓ 429 auto-unban task started (runs every hour)")
    if credits_refresh_started:
        print(
            "✓ Periodic credits refresh started "
            f"(interval={config.credits_refresh_interval_seconds}s, "
            f"concurrency={config.credits_refresh_concurrency})"
        )
    else:
        print("✓ Periodic credits refresh disabled")
    print(f"✓ Server running on http://{config.server_host}:{config.server_port}")
    print("=" * 60)

    account_login_manager.start_maintenance()
    yield

    # Shutdown
    print("Flow2API Shutting down...")
    await routes.stop_async_task_queue()
    # Stop file cache cleanup task
    await generation_handler.file_cache.stop_cleanup_task()
    # Stop auto-unban task
    auto_unban_task_handle.cancel()
    try:
        await auto_unban_task_handle
    except asyncio.CancelledError:
        pass
    # Stop balance refresh before browser services because AT/ST recovery may use them.
    await token_manager.stop_periodic_credits_refresh()
    await account_login_manager.close()
    # Close browser if initialized
    if browser_service:
        await browser_service.close()
        print("✓ Browser captcha service closed")
    print("✓ File cache cleanup task stopped")
    print("✓ Async task queue stopped")
    print("✓ 429 auto-unban task stopped")
    print("✓ Periodic credits refresh task stopped")


# Initialize components
db = Database()
proxy_manager = ProxyManager(db)
flow_client = FlowClient(proxy_manager, db)
token_manager = TokenManager(db, flow_client)
concurrency_manager = ConcurrencyManager()
load_balancer = LoadBalancer(token_manager, concurrency_manager)
generation_handler = GenerationHandler(
    flow_client,
    token_manager,
    load_balancer,
    db,
    concurrency_manager,
    proxy_manager  # 添加 proxy_manager 参数
)

# Set dependencies
routes.set_generation_handler(generation_handler)
admin.set_dependencies(token_manager, proxy_manager, db, concurrency_manager)
account_login_manager = AccountLoginManager(db, token_manager, concurrency_manager,
                                           lambda token: token in admin.active_admin_tokens, load_balancer)
admin.account_login_manager = account_login_manager

# Create FastAPI app
from src.iapi import IAPIResolution

app = FastAPI(
    title="Flow2API",
    description="OpenAI-compatible API for Google VideoFX (Veo)",
    version="1.0.0",
    lifespan=lifespan
)
app.add_middleware(IAPIResolution)
from .services.maintenance import MaintenanceMiddleware
app.add_middleware(MaintenanceMiddleware)

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(routes.router)
app.include_router(admin.router)
register_account_login(app, account_login_manager)

# Static files - serve tmp directory for cached files
tmp_dir = Path(__file__).parent.parent / "tmp"
tmp_dir.mkdir(exist_ok=True)
app.mount("/tmp", MediaStaticFiles(directory=str(tmp_dir), result_storage=generation_handler.result_storage), name="tmp")

# HTML routes for frontend
static_path = Path(__file__).parent.parent / "static"


@app.get("/", response_class=HTMLResponse)
async def index():
    """Redirect to login page"""
    login_file = static_path / "login.html"
    if login_file.exists():
        return FileResponse(str(login_file))
    return HTMLResponse(content="<h1>Flow2API</h1><p>Frontend not found</p>", status_code=404)


@app.get("/login", response_class=HTMLResponse)
async def login_page():
    """Login page"""
    login_file = static_path / "login.html"
    if login_file.exists():
        return FileResponse(str(login_file))
    return HTMLResponse(content="<h1>Login Page Not Found</h1>", status_code=404)


@app.get("/manage", response_class=HTMLResponse)
async def manage_page():
    """Management console page"""
    manage_file = static_path / "manage.html"
    if manage_file.exists():
        return FileResponse(str(manage_file))
    return HTMLResponse(content="<h1>Management Page Not Found</h1>", status_code=404)


@app.get("/test", response_class=HTMLResponse)
async def test_page():
    """Model testing page"""
    test_file = static_path / "test.html"
    if test_file.exists():
        return FileResponse(str(test_file))
    return HTMLResponse(content="<h1>Test Page Not Found</h1>", status_code=404)


@app.get("/healthz")
async def healthz_check():
    """Basic liveness endpoint for container health checks."""
    return {"status": "ok"}


@app.get("/metrics")
async def metrics():
    """Prometheus metrics endpoint for the main Flow2API service."""
    payload = await render_main_metrics(db, concurrency_manager=concurrency_manager,
                                        account_login_manager=account_login_manager)
    return Response(content=payload, media_type=CONTENT_TYPE_LATEST)
