import logging

from rq import SimpleWorker

from app.config import get_settings
from app.google_calendar_sync import calendar_dispatcher
from app.notifications import outbox_dispatcher
from app.queue.client import get_queue
from app.queue.tasks import close_async_runner
from app.store.postgres import init_db

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def main() -> None:
    settings = get_settings()
    if missing := settings.business_missing_fields():
        logger.warning("atención pausada: falta configuración del negocio: %s", ", ".join(missing))
    init_db()
    queue = get_queue()
    queue.connection.ping()
    logger.info("iniciando worker cola=%s openai_model=%s", queue.name, settings.openai_model)
    # SimpleWorker avoids os.fork(), which is unavailable on Windows.
    try:
        with outbox_dispatcher(), calendar_dispatcher():
            SimpleWorker([queue], connection=queue.connection).work(with_scheduler=True)
    finally:
        close_async_runner()


if __name__ == "__main__":
    main()
