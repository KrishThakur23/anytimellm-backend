from contextlib import asynccontextmanager
import asyncio
import logging
from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy.exc import TimeoutError as PoolTimeout
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from app.rate_limits import limiter
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app.config import settings
from app.database import engine, Base
from app.routers import meta, auth, ingest, chat, users, integrations, onboarding, billing, calendar, leads, customers, order_alerts

# Setup logger
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

logging.getLogger("httpx").setLevel(logging.WARNING)


class HideVerificationToken(logging.Filter):
    def filter(self, record):
        args = record.args
        if isinstance(args, tuple) and len(args) == 5 and str(args[2]).startswith("/api/webhooks/meta?"):
            record.args = (*args[:2], "/api/webhooks/meta", *args[3:])
        return True


logging.getLogger("uvicorn.access").addFilter(HideVerificationToken())

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Validate JWT secret key on startup in production configurations
    is_production = (
        settings.APP_ENV == "production" or
        ("postgresql" in settings.DATABASE_URL and "localhost" not in settings.DATABASE_URL and "127.0.0.1" not in settings.DATABASE_URL)
    )
    if is_production:
        if not settings.JWT_SECRET_KEY.strip() or settings.JWT_SECRET_KEY == "anytimellm_secret_key_change_me_in_production":
            raise RuntimeError("Set a private JWT_SECRET_KEY before starting production.")

    # Initialize DB tables on startup (in production, use Alembic migrations, but for developer-first build we create all tables automatically)
    try:
        logger.info("Initializing relational database tables...")
        with engine.begin() as conn:
            Base.metadata.create_all(bind=conn)
            if engine.dialect.name == "postgresql":
                # Supabase exposes public tables through its Data API. Only the owner needs access.
                for table in ("meta_connections", "meta_inbox", "whatsapp_trials", "cycle_customers", "payu_orders", "promotion_consents", "campaigns", "order_alerts", "alert_devices"):
                    conn.exec_driver_sql(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        logger.info("Database tables initialized successfully.")
        
        # Safe migration: add column is_ai_paused if it does not exist and create indexes
        from sqlalchemy import inspect, text
        with engine.connect() as conn:
            inspector = inspect(conn)
            if engine.dialect.name == "postgresql":
                conn.execute(text("SET LOCAL lock_timeout = '5s'"))

            # PostgreSQL still takes table locks for redundant IF NOT EXISTS DDL.
            def ensure_index(table, column):
                name = f"ix_{table}_{column}"
                if not any(i["name"] == name for i in inspector.get_indexes(table)):
                    conn.execute(text(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({column})"))

            ensure_index("users", "email")
            ensure_index("users", "business_id")

            def safe_add_column(table, column, definition):
                if any(c["name"] == column for c in inspector.get_columns(table)):
                    return
                if engine.dialect.name == "sqlite":
                    # SQLite cannot add a UNIQUE column directly.
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {definition.removesuffix(' UNIQUE')};"))
                    if definition.endswith(" UNIQUE"):
                        conn.execute(text(f"CREATE UNIQUE INDEX ix_{table}_{column} ON {table} ({column});"))
                else:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column} {definition};"))

            safe_add_column("subscriptions", "payment_failed_at", "TIMESTAMP WITH TIME ZONE")
            safe_add_column("conversations", "pending_action", "JSON")
            safe_add_column("conversations", "is_ai_paused", "BOOLEAN DEFAULT FALSE")
            safe_add_column("conversations", "ai_pause_reason", "VARCHAR(100)")
            safe_add_column("conversations", "ai_paused_at", "TIMESTAMP WITH TIME ZONE")
            safe_add_column("messages", "delivery_failed", "BOOLEAN")
            safe_add_column("messages", "meta_message_id", "VARCHAR(255) UNIQUE")
            safe_add_column("businesses", "business_type", "VARCHAR(50)")
            safe_add_column("businesses", "onboarding_status", "VARCHAR(50) DEFAULT 'pending'")
            safe_add_column("leads", "follow_up_on", "DATE")
            safe_add_column("leads", "auto_follow_up", "BOOLEAN NOT NULL DEFAULT FALSE")
            safe_add_column("leads", "notes", "TEXT")
            safe_add_column("users", "role", "VARCHAR(50) DEFAULT 'owner'")
            safe_add_column("businesses", "timezone", "VARCHAR(64)")
            safe_add_column("documents", "file_size", "INTEGER")
            safe_add_column("documents", "is_shared", "BOOLEAN NOT NULL DEFAULT FALSE")
            
            # Create missing indexes for critical foreign keys and filter fields
            ensure_index("documents", "business_id")
            ensure_index("catalogs", "business_id")
            ensure_index("customers", "business_id")
            ensure_index("customers", "phone_number")
            ensure_index("conversations", "business_id")
            ensure_index("conversations", "customer_id")
            ensure_index("messages", "conversation_id")
            if not any(i["name"] == "ix_messages_recent" for i in inspector.get_indexes("messages")):
                conn.execute(text("CREATE INDEX IF NOT EXISTS ix_messages_recent "
                                  "ON messages (conversation_id, created_at DESC, id DESC)"))
            ensure_index("orders", "business_id")
            ensure_index("orders", "customer_id")
            
            conn.commit()
            
            # Seed Plan Entitlements
            conn.execute(text("""
                INSERT INTO plan_entitlements (plan_type, max_documents, max_conversations, max_agents, max_products, max_integrations, max_users, created_at, updated_at)
                VALUES 
                    ('STARTER', 20, 500, 1, 50, 2, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
                    ('GROWTH', 100, 3000, 3, 500, 5, 5, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP),
                    ('ENTERPRISE', -1, -1, -1, -1, -1, -1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)
                ON CONFLICT (plan_type) DO NOTHING;
            """))
            conn.commit()
            
        logger.info("Database migration check and indexing completed successfully.")
        
    except Exception:
        logger.exception("Database initialization failed")
        raise

    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from app.services.billing_jobs import sweep_expired_subscriptions, generate_daily_usage_snapshots

    from app.services.class_schedule import sync_all
    from app.services.leads import send_alerts

    def scheduled_alerts():
        asyncio.run(send_alerts())

    scheduler = AsyncIOScheduler()
    scheduler.add_job(order_alerts.dispatch, "interval", seconds=10, coalesce=True, max_instances=1, misfire_grace_time=None)
    scheduler.add_job(sweep_expired_subscriptions, 'interval', hours=1)
    scheduler.add_job(generate_daily_usage_snapshots, 'cron', hour=0, minute=5)
    scheduler.add_job(sync_all, 'interval', minutes=15)
    scheduler.add_job(scheduled_alerts, 'interval', minutes=1)
    if settings.META_COEXISTENCE_ENABLED:
        scheduler.add_job(meta.recover_inbox, "interval", seconds=10, coalesce=True, misfire_grace_time=10)
    if settings.PAYU_ENABLED:
        from app.services.billing.payu import reconcile_due, validate_config
        validate_config()
        scheduler.add_job(reconcile_due, "interval", minutes=1, coalesce=True, max_instances=1)
    scheduler.start()
    logger.info("Background jobs started successfully.")
    try:
        yield
    finally:
        scheduler.shutdown(wait=False)

app = FastAPI(
    title="AnytimeLLM AI API Backend",
    description="Multi-tenant backend parsing uploads, running LangGraph agents, and servicing web widget and WhatsApp chats.",
    version="1.0.0",
    lifespan=lifespan
)

@app.exception_handler(PoolTimeout)
async def busy_database(request: Request, exc: PoolTimeout):
    logger.warning("Database pool checkout timed out")
    return JSONResponse(status_code=503, headers={"Retry-After": "3"},
                        content={"detail": "Server busy. Check the current status before retrying."})


app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

# CORS configuration
allowed_origins_raw = settings.ALLOWED_ORIGINS.split(",")
allowed_origins = [origin.strip() for origin in allowed_origins_raw if origin.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

MAX_BODY_SIZE = 25 * 1024 * 1024 # 25MB max to accommodate large file uploads, strict file limit enforced in ingest.py

@app.middleware("http")
async def security_and_logging_middleware(request: Request, call_next):
    import time
    start_time = time.time()
    path = request.url.path
    method = request.method
    
    # Enforce global payload size limit via header
    content_length = request.headers.get('content-length')
    max_bytes = MAX_BODY_SIZE
    if path.startswith(("/api/webhooks/meta", "/api/integrations/whatsapp/meta", "/api/auth/", "/api/chat/", "/api/billing/")):
        max_bytes = 1024 * 1024
    if content_length and (not content_length.isascii() or not content_length.isdigit() or len(content_length) > 12):
        return JSONResponse(status_code=400, content={"detail": "Invalid content length."})
    if content_length and int(content_length) > max_bytes:
        logger.warning(f"Rejected oversized payload: {content_length} bytes from {request.client.host}")
        return JSONResponse(status_code=413, content={"detail": "Payload too large."})

    # Wrap receive to enforce payload limit on streamed chunks
    receive_ = request.receive
    bytes_received = 0
    async def receive_with_limit():
        nonlocal bytes_received
        message = await receive_()
        if message.get("type") == "http.request":
            bytes_received += len(message.get("body", b""))
            if bytes_received > max_bytes:
                raise HTTPException(status_code=413, detail="Payload too large.")
        return message
    request._receive = receive_with_limit


    try:
        response = await call_next(request)
        process_time = (time.time() - start_time) * 1000
        if process_time > 2000:
            route = request.scope.get("route")
            logger.warning("Slow %s %s (%d ms)", method, getattr(route, "path", "unmatched"), process_time)
    except Exception as e:
        process_time = (time.time() - start_time) * 1000
        logger.error(f"<<< [REQUEST ERROR] {method} {path} -> {e} ({process_time:.2f}ms)\n", exc_info=True)
        response = JSONResponse(
            status_code=500,
            content={"detail": "An internal server error occurred. Please try again later."}
        )
    
    if response.status_code >= 500:
        logger.warning("ANYTIMELLM_HTTP_5XX")

    # Apply Security Headers
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"
    return response

# Include routers
app.include_router(users.router)
app.include_router(auth.router)
app.include_router(ingest.router)
app.include_router(chat.router)
app.include_router(meta.router)
app.include_router(integrations.router)
app.include_router(onboarding.router)
app.include_router(billing.router)
app.include_router(calendar.router)
app.include_router(leads.router)
app.include_router(customers.router)
app.include_router(order_alerts.router)

limiter.exempt(meta.incoming)

@app.api_route("/", methods=["GET", "HEAD"])
def health_check():
    return {
        "status": "healthy",
        "service": "AnytimeLLM Backend",
        "version": "1.0.0"
    }

@app.post("/")
def root_post_fallback():
    return {
        "status": "ignored",
        "message": "Root POST requests are ignored."
    }

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host=settings.HOST, port=settings.PORT, reload=True)
