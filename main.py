"""
main.py — Intellect LMS API entry point  v3
=============================================
Fixes:
- setup_exception_handlers(app) takes 1 arg, not 2
- Routers registered BEFORE middleware wraps app
- Pure ASGI middleware applied at the end without breaking FastAPI methods
"""

import logging
import os
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.staticfiles import StaticFiles

from app.core.config import get_app_config
from app.core.exceptions import setup_exception_handlers

app_config = get_app_config()
LOG_LEVEL = logging.DEBUG if app_config.general_config.development_mode else logging.INFO
LOG_DIR = os.environ.get("LOG_DIR", "/tmp/logs" if os.environ.get("VERCEL") else "logs")
os.makedirs(LOG_DIR, exist_ok=True)



def setup_logging():
    root = logging.getLogger()
    root.setLevel(LOG_LEVEL)
    if root.handlers:
        return
    
    fmt = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
        "%Y-%m-%d %H:%M:%S",
    )
    ch = logging.StreamHandler()
    ch.setFormatter(fmt)
    
    fh = RotatingFileHandler(
        os.path.join(LOG_DIR, "app.log"),
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
    )
    fh.setFormatter(fmt)
    
    root.addHandler(ch)
    root.addHandler(fh)
    logging.getLogger("watchfiles").setLevel(logging.WARNING)
    # HTTP/2 + HTTP client internals log request headers at DEBUG, including API keys. Never below WARNING.
    for noisy in ("hpack", "hpack.hpack", "httpcore", "httpcore.http2", "httpcore.connection", "httpx", "h2", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.INFO)


setup_logging()
logger = logging.getLogger(__name__)


# ── Lifespan ──────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting %s API...", app_config.general_config.site_name)

    try:
        from app.db.database import create_tables
        create_tables()
        logger.info("Database tables verified.")
    except Exception as exc:
        logger.warning("Database setup issue: %s", exc)

    # NOTE: bucket provisioning is a one-off, run via a standalone script per
    # environment (see storage_service.ensure_bucket_exists) — not here.
    # Calling it every cold start just adds latency for nothing.

    try:
        from app.core.performance.cache_config import cache
        from app.services.redis_service import RedisService
        _redis_url = app_config.redis_config.redis_connection_string
        _redis_for_cache = RedisService(_redis_url) if _redis_url else None
        cache.init(_redis_for_cache)
    except Exception as exc:
        logger.warning("Cache init failed — falling back to in-memory LRU: %s", exc)

    if not app_config.oauth_provider_config:
        logger.warning("No OAuth providers enabled.")
    else:
        logger.info("OAuth providers active: %s", list(app_config.oauth_provider_config.keys()))

    import asyncio

    async def _auto_payout_loop():
        """Ticks every 10 minutes; the admin-controlled settings decide whether and how often it pays."""
        from app.db.database import get_session_maker
        from app.services import payouts as payout_svc
        last_run = None
        while True:
            await asyncio.sleep(600)
            db = get_session_maker()()
            try:
                cfg = payout_svc.settings(db)
                due = last_run is None or (datetime.now(timezone.utc) - last_run).total_seconds() >= cfg["auto_payouts_interval_minutes"] * 60
                if cfg["auto_payouts_enabled"] and due:
                    last_run = datetime.now(timezone.utc)
                    logger.info("Auto payouts: %s", await payout_svc.run_auto_payouts(db, payout_svc.get_gateway()))
            except Exception:
                logger.exception("Auto payout run failed")
            finally:
                db.close()

    auto_task = asyncio.create_task(_auto_payout_loop())

    yield

    if auto_task:
        auto_task.cancel()

    try:
        from app.db.database import close_db
        close_db()
    except Exception as exc:
        logger.warning("DB pool close error: %s", exc)

    try:
        from app.core.performance.cache_config import cache
        cache.clear()
    except Exception:
        pass

    logger.info("Shutdown complete.")


# ═══════════════════════════════════════════════════════════════════════════════
# 1. CREATE FASTAPI APP (with lifespan)
# ═══════════════════════════════════════════════════════════════════════════════

app = FastAPI(
    title=app_config.general_config.site_name,
    description=app_config.general_config.site_description,
    version=app_config.general_config.api_version,
    lifespan=lifespan,
    docs_url="/docs",
    redoc_url="/redoc",
)


# ═══════════════════════════════════════════════════════════════════════════════
# 2. STATIC FILES (mount before middleware so middleware can intercept)
# ═══════════════════════════════════════════════════════════════════════════════
# ═══════════════════════════════════════════════════════════════════════════════
# 2. STATIC FILES
# ═══════════════════════════════════════════════════════════════════════════════
# /uploads is only mounted on hosts with a writable, persistent filesystem
# (cPanel/VPS/Docker). Serverless hosts (Vercel, etc.) skip this — their
# filesystem is read-only outside /tmp and non-persistent even there, so
# uploads on those hosts must go through the configured cloud provider
# (app/services/storage.py) and are served directly from the provider's URL,
# never through this app.
_uploads_dir = os.path.abspath(app_config.storage_config.filesystem_base_path)
if not os.environ.get("VERCEL"):
    os.makedirs(_uploads_dir, exist_ok=True)
    from starlette.exceptions import HTTPException as _StarletteHTTPException
    from starlette.responses import RedirectResponse
    from urllib.parse import urlparse

    class _UploadsFiles(StaticFiles):
        """Serve local uploads; if a file isn't on this machine, send the browser to the host that has it.

        Set MEDIA_FALLBACK_URL (e.g. https://intellect-api.salesnet.ng) on dev/staging machines that share a
        database with production but not its upload folder. Never redirects to itself, so it is inert in production.
        """
        async def get_response(self, path, scope):
            try:
                return await super().get_response(path, scope)
            except _StarletteHTTPException as exc:
                fallback = (os.environ.get("MEDIA_FALLBACK_URL") or "").rstrip("/")
                if exc.status_code == 404 and fallback:
                    host = dict(scope.get("headers") or []).get(b"host", b"").decode()
                    if urlparse(fallback).netloc and urlparse(fallback).netloc != host:
                        return RedirectResponse(f"{fallback}/uploads/{path}", status_code=307)
                raise

    app.mount("/uploads", _UploadsFiles(directory=_uploads_dir), name="uploads")
    _n_files = sum(len(f) for _, _, f in os.walk(_uploads_dir))
    logger.info("Serving uploads from %s at /uploads (%d files)", _uploads_dir, _n_files)
    if _n_files == 0:
        logger.warning("Uploads folder %s is empty: media stored in the database will 404 here. "
                       "Point APP_FILESYSTEM_BASE_PATH at the folder that holds your files, or set MEDIA_FALLBACK_URL.", _uploads_dir)

# Single source of truth for packaged static assets: server/app/static
# (resolved from this file, so it no longer depends on the process cwd).
_static_dir = Path(__file__).resolve().parent / "app" / "static"
_static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(_static_dir)), name="static")

# ═══════════════════════════════════════════════════════════════════════════════
# 3. EXCEPTION HANDLERS (register early)
# ═══════════════════════════════════════════════════════════════════════════════

setup_exception_handlers(app)  # ← Only 1 argument: app


# ═══════════════════════════════════════════════════════════════════════════════
# 4. FASTAPI-NATIVE MIDDLEWARE (CORS, Gzip — safe to use add_middleware)
# ═══════════════════════════════════════════════════════════════════════════════

# Performance middleware (pure ASGI). add_middleware makes the LAST one added the
# OUTERMOST, so these are added first => they sit INSIDE CORS and GZip. That keeps
# cached bodies uncompressed and free of per-origin CORS headers.
from app.core.performance.middleware import (
    ResponseCacheMiddleware, StaticCacheMiddleware, TimingMiddleware,
)
from app.core.media import MediaUrlMiddleware
app.add_middleware(MediaUrlMiddleware)   # innermost: cached bodies already carry full media URLs
app.add_middleware(StaticCacheMiddleware)
app.add_middleware(
    ResponseCacheMiddleware,
    ttl=60,
    paths=["/api/v1/courses", "/api/v1/categories", "/api/v1/paths", "/api/v1/users/instructors"],
    exclude_paths=["/api/v1/auth", "/api/v1/enroll", "/api/v1/payments",
                   "/api/v1/progress", "/api/v1/admin"],
)
app.add_middleware(TimingMiddleware)

_cors_origins = app_config.security_config.cors_allowed_origins
if isinstance(_cors_origins, str):
    _cors_origins = [o.strip() for o in _cors_origins.split(",") if o.strip()]
elif not isinstance(_cors_origins, list):
    _cors_origins = ["http://localhost:5173"]
if app_config.general_config.development_mode and not _cors_origins:
    # "*" is invalid together with credentials, so use the dev server origins.
    _cors_origins = ["http://localhost:5173", "http://127.0.0.1:5173"]

logger.info("CORS allowed origins: %s", _cors_origins)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

app.add_middleware(GZipMiddleware, minimum_size=1000)


# ═══════════════════════════════════════════════════════════════════════════════
# 5. ROUTERS
# ═══════════════════════════════════════════════════════════════════════════════

from app.api.root_router import root_router, health_router
app.include_router(root_router)
app.include_router(health_router)

from app.api.seo import seo_router
app.include_router(seo_router)
from app.api.seo_render import router as seo_render_router
app.include_router(seo_render_router)

from app.api.v1_router import v1_router
app.include_router(v1_router)


# ═══════════════════════════════════════════════════════════════════════════════
# 7. ENTRYPOINT
# ═══════════════════════════════════════════════════════════════════════════════

if __name__ == "__main__":
    port = int(os.getenv("APP_PORT", app_config.hosting_config.port))
    host = "0.0.0.0" if os.getenv("DOCKER_CONTAINER") else "localhost"
    
    uvicorn.run(
        "main:app",
        host=host,
        port=port,
        reload=app_config.general_config.development_mode,
        log_level="debug" if app_config.general_config.development_mode else "info",
    )

