"""backend/database/connection.py
SQLite database connection and async session management.
"""

from collections.abc import AsyncGenerator

from sqlalchemy import Connection, inspect, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from backend.database.models import Base, DailySubmission
from config.settings import get_settings

settings = get_settings()

_CONNECT_ARGS = {
    "check_same_thread": False,  # SQLite-specific; safe for async
    "timeout": 15,  # if another write is in progress, wait up to 15s for it
}

# Async engine – aiosqlite driver required (pip: aiosqlite)
engine = create_async_engine(
    settings.database_url,
    echo=(settings.app_env == "development"),   # log SQL in dev only
    connect_args=_CONNECT_ARGS,
)

# Session factory – expire_on_commit=False avoids lazy-load errors after commit
AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)

# Audit rows get their own single connection. Requests already hold a connection
# while they wait for an audit row, so sharing one pool could deadlock when busy.
audit_engine = create_async_engine(
    settings.database_url,
    pool_size=1,
    max_overflow=0,
    connect_args=_CONNECT_ARGS,
)
AuditSessionLocal = async_sessionmaker(bind=audit_engine, expire_on_commit=False)


def _add_one_checkin_per_day_rule(conn: Connection) -> None:
    """Upgrade a database made before the rule existed. No check-in is changed:
    old ones keep an empty work_day, which the rule ignores."""
    columns = {c["name"] for c in inspect(conn).get_columns("daily_submissions")}
    if "work_day" not in columns:
        conn.execute(text("ALTER TABLE daily_submissions ADD COLUMN work_day VARCHAR(10)"))
    for index in DailySubmission.__table__.indexes:
        index.create(conn, checkfirst=True)


async def init_db() -> None:
    """Create or upgrade the tables if needed. Called on app startup."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_add_one_checkin_per_day_rule)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """
    FastAPI dependency – yields an AsyncSession per request, then closes it.

    Usage:
        from fastapi import Depends
        from backend.database.connection import get_db

        @router.get("/example")
        async def example(db: AsyncSession = Depends(get_db)):
            ...
    """
    async with AsyncSessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise
        finally:
            await session.close()
