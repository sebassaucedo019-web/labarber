from datetime import UTC, datetime, timedelta

from fastapi import APIRouter
from fastapi.responses import JSONResponse
from redis import Redis
from rq import Queue, SimpleWorker
from sqlalchemy import text

from app import business
from app.config import get_settings
from app.queue.client import QUEUE_NAME
from app.store.postgres import get_session

router = APIRouter()


def _worker_available(redis: Redis) -> bool:
    queue = Queue(QUEUE_NAME, connection=redis)
    now = datetime.now(UTC)
    return any(
        worker.get_state() in {"busy", "idle"}
        and worker.last_heartbeat is not None
        and now - worker.last_heartbeat <= timedelta(seconds=worker.worker_ttl)
        for worker in SimpleWorker.all(queue=queue)
    )


@router.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/ready")
def readiness():
    try:
        # RQ's blocking connection cannot be reused with a short read timeout.
        with Redis.from_url(
            get_settings().redis_url,
            socket_connect_timeout=2,
            socket_timeout=2,
        ) as redis:
            redis.ping()
            worker_available = _worker_available(redis) if business.ready() else False
        with get_session() as session:
            session.execute(text("SELECT 1"))
    except Exception:
        return JSONResponse({"status": "unavailable"}, status_code=503)
    if not business.ready():
        return JSONResponse({"status": "configuration_pending"}, status_code=503)
    if not worker_available:
        return JSONResponse({"status": "worker_unavailable"}, status_code=503)
    return {"status": "ok"}
