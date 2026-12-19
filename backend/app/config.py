import os
from pathlib import Path
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
load_dotenv(ROOT / ".env")


def database_url():
    url = os.getenv("DATABASE_URL", "").strip()
    if url:
        return url.replace("postgresql://", "postgresql+psycopg://", 1)
    path = Path(os.getenv("SESSION_DB_PATH") or ROOT / "data/sessions.db").resolve()
    path.parent.mkdir(parents=True, exist_ok=True)
    return f"sqlite:///{path.as_posix()}"


def limit(name, default):
    value = int(os.getenv(name, default))
    if value < 1:
        raise ValueError(f"{name} must be positive")
    return value


ORIGINS = [x.strip() for x in os.getenv("CORS_ORIGINS", "*").split(",") if x.strip()]
SECURE = os.getenv("COOKIE_SECURE", "false").lower() in ("true", "1")
METRICS_TOKEN = os.getenv("METRICS_TOKEN", "")
SESSION_SECONDS = 30 * 86400

REDIS_URL = os.getenv("REDIS_URL", "").strip()
RUN_TIMEOUT = limit("RUN_TIMEOUT_SECONDS", 900)
WORKER_CONCURRENCY = limit("WORKER_CONCURRENCY", 3)
LEASE_SECONDS = 45
ACTIVE = ("queued", "running")
