from contextlib import AsyncExitStack

from anyio import CancelScope, CapacityLimiter, move_on_after, to_thread
from anyio.lowlevel import RunVar
from fastapi import Depends, Request
from sqlalchemy.exc import TimeoutError as PoolTimeout
from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker
from app.config import settings

db_url = settings.DATABASE_URL
if db_url and db_url.startswith("postgres://"):
    db_url = db_url.replace("postgres://", "postgresql://", 1)
# Name the driver in requirements.txt, because SQLAlchemy 2.1 looks for a different one by default.
if db_url and db_url.startswith("postgresql://"):
    db_url = db_url.replace("postgresql://", "postgresql+psycopg2://", 1)

if db_url and db_url.startswith("sqlite"):
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
else:
    engine = create_engine(
        db_url,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=settings.DB_MAX_OVERFLOW,
        pool_timeout=settings.DB_POOL_TIMEOUT,
        connect_args={"connect_timeout": 5},
        pool_pre_ping=True,
        pool_recycle=300
    )

SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

class Base(DeclarativeBase):
    pass


# Bound whole requests before their synchronous authentication and route
# dependencies compete for worker threads. RunVar isolates ASGI event loops.
_request_slots = RunVar("request_db_slots")


async def get_db(request: Request):
    slots = _request_slots.get(None)
    if slots is None:
        # Keep overflow available for jobs. Leave at least one read slot when
        # slow POSTs (model inference, file parsing, etc.) run concurrently.
        size = settings.DB_POOL_SIZE
        slots = (CapacityLimiter(size), CapacityLimiter(max(1, size - 1)))
        _request_slots.set(slots)

    total, mutations = slots
    async with AsyncExitStack() as stack:
        with move_on_after(settings.DB_POOL_TIMEOUT) as wait:
            if request.method not in ("GET", "HEAD"):
                await stack.enter_async_context(mutations)
            await stack.enter_async_context(total)
        if wait.cancelled_caught:
            raise PoolTimeout("Database request queue full")
        db = SessionLocal()
        try:
            yield db
        finally:
            # A cancelled request still needs to roll back. Never queue cleanup
            # behind workers waiting to check out a connection.
            with CancelScope(shield=True):
                await to_thread.run_sync(db.close, limiter=CapacityLimiter(1))


# Release before streaming the response, including long-lived chat event streams.
request_db = Depends(get_db, scope="function")
