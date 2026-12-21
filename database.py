
import os

from dotenv import load_dotenv
from sqlalchemy import URL, create_engine
from sqlalchemy.orm import declarative_base, sessionmaker

load_dotenv()

POSTGRES_USER = os.getenv("POSTGRES_USER")
POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD")

if POSTGRES_USER is None or POSTGRES_PASSWORD is None:
    raise RuntimeError(
        "Set POSTGRES_USER and POSTGRES_PASSWORD environment variables before starting the application."
    )

DATABASE_URL = URL.create(
    drivername="postgresql+psycopg",
    username=POSTGRES_USER,
    password=POSTGRES_PASSWORD,
    host=os.getenv("POSTGRES_HOST", "localhost"),
    port=int(os.getenv("POSTGRES_PORT", "5432")),
    database=os.getenv("POSTGRES_DB", "socialmedia"),
)



def _positive_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise RuntimeError(f"{name} must be a positive integer.") from None
    if value < 1:
        raise RuntimeError(f"{name} must be a positive integer.")
    return value


def database_pool_options() -> dict[str, object]:
    """Per-process pool settings; budget these across every service process."""
    raw_overflow = os.getenv("DB_MAX_OVERFLOW", "5")
    try:
        max_overflow = int(raw_overflow)
    except ValueError:
        raise RuntimeError("DB_MAX_OVERFLOW must be zero or a positive integer.") from None
    if max_overflow < 0:
        raise RuntimeError("DB_MAX_OVERFLOW must be zero or a positive integer.")
    raw_pre_ping = os.getenv("DB_POOL_PRE_PING", "1").strip().casefold()
    if raw_pre_ping not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
        raise RuntimeError("DB_POOL_PRE_PING must be a boolean value.")
    return {
        "pool_size": _positive_int("DB_POOL_SIZE", 10),
        "max_overflow": max_overflow,
        "pool_timeout": _positive_int("DB_POOL_TIMEOUT_SECONDS", 30),
        "pool_recycle": _positive_int("DB_POOL_RECYCLE_SECONDS", 1800),
        "pool_pre_ping": raw_pre_ping in {"1", "true", "yes", "on"},
    }


_pool_options = database_pool_options()
engine = create_engine(DATABASE_URL, **_pool_options)

SessionLocal = sessionmaker(
    autocommit=False,
    autoflush=False,
    bind=engine,
)

Base = declarative_base()
