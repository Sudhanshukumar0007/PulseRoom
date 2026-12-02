from app.core.config import settings
from sqlalchemy.ext.asyncio import AsyncSession,async_sessionmaker,create_async_engine
from collections.abc import AsyncGenerator

engine = create_async_engine(
    settings.DATABASE_URL,
    echo = settings.DEBUG,
    future = True,
    pool_pre_ping = True,
    pool_size = settings.DB_POOL_SIZE,
    max_overflow = settings.DB_MAX_OVERFLOW,
)

AsyncSessionLocal = async_sessionmaker(
    bind = engine,
    class_ = AsyncSession,
    expire_on_commit = False,
    autoflush = False
)

def get_session_factory() -> async_sessionmaker[AsyncSession]:
    """Dependency for long-lived handlers (WebSockets) that open a short session per
    DB operation instead of holding one pooled connection for the whole socket."""
    return AsyncSessionLocal

async def get_db()->AsyncGenerator[AsyncSession,None]:
    async with AsyncSessionLocal() as session:
        try:
            yield session
        finally:
            await session.close()
