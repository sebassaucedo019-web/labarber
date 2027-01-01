import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from starlette.concurrency import run_in_threadpool

from app.config import get_settings
from app.health import router as health_router
from app.observability import RedactAccessQuery
from app.privacy import router as privacy_router
from app.store.postgres import init_db
from app.webhook.router import router as webhook_router

logging.basicConfig(level=logging.INFO)
logging.getLogger("uvicorn.access").addFilter(RedactAccessQuery())


@asynccontextmanager
async def lifespan(app: FastAPI):
    await run_in_threadpool(init_db)
    if missing := get_settings().business_missing_fields():
        logging.getLogger(__name__).warning(
            "atención pausada: falta configuración del negocio: %s", ", ".join(missing)
        )
    yield


app = FastAPI(title="Agente WhatsApp (AIPaths)", lifespan=lifespan)
app.include_router(health_router)
app.include_router(privacy_router)
app.include_router(webhook_router)
