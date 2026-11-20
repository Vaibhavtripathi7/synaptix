from collections.abc import AsyncIterator

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.settings import get_settings

_settings = get_settings()

# Pool settings, each measured with bench/run.py (see docs/capacity.md):
#
# * prepared_statement_cache_size=0. asyncpg caches prepared statements per connection, and a
#   migration applied while the app runs invalidates them, so every pooled connection raises
#   InvalidCachedStatementError until it is recycled. pgbouncer in transaction mode needs it off
#   as well. It costs about 12% of read throughput per process.
# * No pool_pre_ping. It adds a round trip to every checkout to catch a rare dead connection.
#   Without it, a dead connection fails one request, SQLAlchemy invalidates the pool, and
#   connections are recycled by age.
# * The pool is sized for the concurrency one replica runs. Total connections are
#   replicas x (pool + overflow); beyond Postgres's limit, put pgbouncer in front.
engine = create_async_engine(
    _settings.database_url,
    pool_size=_settings.db_pool_size,
    max_overflow=_settings.db_max_overflow,
    pool_recycle=1800,
    connect_args={"prepared_statement_cache_size": 0},
)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def end_read(session: AsyncSession) -> None:
    """Ends the current transaction before slow work that doesn't touch the database, such as a
    model call. An open transaction holds its locks, and a migration waiting on them queues every
    later query behind it, stalling the app for as long as the model takes. Loaded objects stay
    usable because the session doesn't expire them on commit."""
    await session.commit()


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency: one session per request, committed on success."""
    async with SessionLocal() as session:
        yield session
        await session.commit()
