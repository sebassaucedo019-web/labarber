"""Comprobación interna de la imagen de producción con servicios desechables."""

import hashlib
import hmac
import os
import time
from datetime import datetime, timedelta
from unittest.mock import patch

import httpx
from sqlalchemy import text

from app import google_calendar_sync as calendar
from app.config import get_settings
from app.queue.client import get_queue
from app.scheduling import audit
from app.store.models import Appointment
from app.store.postgres import get_session


def check_calendar_jobs():
    """Real PostgreSQL outbox, simulated Google. This process has no Google credentials."""
    settings = get_settings()
    with (
        patch.object(settings, "google_calendar_enabled", True),
        patch.object(settings, "google_calendar_id", "ci@example.test"),
        patch.object(settings, "google_calendar_colors", {"Prueba": "7"}),
        patch.object(calendar, "get_client") as google,
        get_session() as db,
    ):
        appointment = Appointment(
            wa_id="12025550123",
            customer_name="Cliente de prueba",
            barber="Prueba",
            service="ensayo",
            starts_at=datetime(2030, 1, 7, 9),
            duration_minutes=30,
        )
        db.add(appointment)
        db.flush()
        audit(db, appointment.id, "ci", "book")
        db.commit()
        calendar.stage_appointment(db, appointment)
        appointment.starts_at += timedelta(hours=1)
        audit(db, appointment.id, "ci", "reschedule")
        db.commit()
        appointment.status = "cancelled"
        audit(db, appointment.id, "ci", "cancel")
        db.commit()
        assert calendar.dispatch_pending() == 3
        assert calendar.status_counts(db) == {"synced": 3}
        calls = [call.kwargs for call in google.return_value.apply.call_args_list]
        assert [call["operation"] for call in calls] == ["upsert", "upsert", "delete"]
        assert len({call["event_id"] for call in calls}) == 1
        assert calls[0]["payload"]["colorId"] == "7"
        assert calls[1]["payload"]["start"]["dateTime"] == "2030-01-07T10:00:00+00:00"
        assert calls[1]["payload"]["end"]["dateTime"] == "2030-01-07T10:30:00+00:00"
        print("Calendar simulado con PostgreSQL. Alta, cambio y cancelación sin duplicados")


def main():
    if (
        os.environ.get("DATABASE_URL") != "postgresql://postgres@postgres:5432/postgres"
        or os.environ.get("REDIS_URL") != "redis://redis:6379/0"
        or os.environ.get("META_APP_SECRET") != "smoke-test-only"
    ):
        raise SystemExit("Usar únicamente con compose.smoke.yml")
    with get_session() as db:
        assert db.scalar(text("SELECT count(*) FROM appointments")) == 0
    with httpx.Client(base_url="http://127.0.0.1:8765", trust_env=False) as client:
        for route in ("/health", "/ready"):
            result = client.get(route)
            assert result.status_code == 200 and result.json() == {"status": "ok"}
            print(route, result.status_code)
        params = {"hub.mode": "subscribe", "hub.challenge": "1234", "hub.verify_token": "wrong"}
        assert client.get("/webhook", params=params).status_code == 403
        params["hub.verify_token"] = "smoke-verify"
        challenge = client.get("/webhook", params=params)
        assert challenge.status_code == 200 and challenge.text == "1234"
        body = b'{"entry":[]}'
        digest = hmac.new(b"smoke-test-only", body, hashlib.sha256).hexdigest()
        assert client.post("/webhook", content=body).status_code == 401
        headers = {"X-Hub-Signature-256": f"sha256={digest}"}
        assert client.post("/webhook", content=body, headers=headers).status_code == 200
        print("Webhook verificado con datos de prueba")

    check_calendar_jobs()
    queue = get_queue()
    assert queue.name == "agente-whatsapp"
    # No hay mensajes pendientes para esta conversación. No invoca IA ni Meta.
    job = queue.enqueue("app.queue.tasks.process_wa_id", "12025550123", description="prueba")
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if job.is_finished:
            print("PostgreSQL y Redis operativos. Trabajo completado en", queue.name)
            return
        if job.is_failed:
            break
        time.sleep(0.5)
    raise RuntimeError(f"El worker no terminó la prueba. Estado {job.get_status()}")


if __name__ == "__main__":
    main()
