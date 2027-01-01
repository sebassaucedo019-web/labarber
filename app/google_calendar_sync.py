"""One-way appointment export. PostgreSQL remains authoritative; Google is a view."""

import argparse
import json
import logging
import random
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import escape
from threading import Event, Thread
from uuid import uuid4

from pydantic import ValidationError
from pydantic_settings import SettingsError
from sqlalchemy import exists, func, select, update
from sqlalchemy.orm import aliased

from app import business
from app.config import CalendarSettings, get_settings
from app.google_calendar_client import CalendarError, check_access, get_client
from app.store.calendar_time import to_utc
from app.store.models import Appointment, CalendarLink, CalendarOutbox

logger = logging.getLogger(__name__)
LEASE_SECONDS = 180
MAX_ATTEMPTS = 8
POLL_SECONDS = 5


def get_session():
    # Probing Google must never initialise SQLAlchemy or load the local bot .env.
    from app.store.postgres import get_session as open_session

    return open_session()


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def stage_appointment(session, appointment):
    """Stage in the caller's transaction. Never call Google from a booking tool."""
    settings = get_settings()
    link = session.get(CalendarLink, appointment.id)
    if link is None:
        if not settings.google_calendar_enabled or appointment.status == "cancelled":
            return
        link = CalendarLink(
            appointment_id=appointment.id,
            calendar_id=settings.google_calendar_id,
            event_id=uuid4().hex,
        )
        session.add(link)
    deleting = appointment.status == "cancelled"
    body = {}
    if not deleting:
        start = to_utc(appointment.starts_at).replace(tzinfo=UTC)
        end = start + timedelta(minutes=appointment.duration_minutes)
        body = {
            "summary": (
                f"{appointment.barber or 'Barbero sin asignar'} · {appointment.customer_name}"
            ),
            "description": (
                f"{escape(settings.business_name)}\n"
                f"Servicio: {escape(appointment.service)}\n"
                f"Barbero: {escape(appointment.barber or '')}\n"
                "Gestiona los cambios por WhatsApp; editar este evento no modifica la reserva."
            ),
            "start": {"dateTime": start.isoformat(), "timeZone": settings.business_timezone},
            "end": {"dateTime": end.isoformat(), "timeZone": settings.business_timezone},
            "visibility": "default",
            "transparency": "opaque",
            "reminders": {"useDefault": False},
        }
        if color := settings.google_calendar_colors.get(appointment.barber):
            body["colorId"] = color
    operation = "delete" if deleting else "upsert"
    payload = json.dumps(body, ensure_ascii=False, sort_keys=True)
    fingerprint = operation + ":" + payload
    if link.last_payload == fingerprint:
        return
    link.last_payload = fingerprint
    # Keep staging changes of already linked appointments even while export is paused.
    session.add(
        CalendarOutbox(
            appointment_id=appointment.id,
            calendar_id=link.calendar_id,
            event_id=link.event_id,
            operation=operation,
            barber=appointment.barber or "",
            payload=payload,
            available_at=_now(),
        )
    )


@dataclass(frozen=True)
class Delivery:
    id: int
    calendar_id: str
    event_id: str
    operation: str
    barber: str
    payload: str
    attempts: int
    token: str


def _ready(now):
    older = aliased(CalendarOutbox)
    return (
        CalendarOutbox.status.in_(("pending", "sending")),
        CalendarOutbox.available_at <= now,
        # Failed predecessors block later changes too: don't hide an uncertain create.
        ~exists().where(
            older.appointment_id == CalendarOutbox.appointment_id,
            older.id < CalendarOutbox.id,
            older.status != "synced",
        ),
    )


def claim_event():
    now = _now()
    with get_session() as session:
        session.execute(
            update(CalendarOutbox)
            .where(
                CalendarOutbox.status.in_(("pending", "sending")),
                CalendarOutbox.available_at <= now,
                CalendarOutbox.attempts >= MAX_ATTEMPTS,
            )
            .values(status="failed", lease_token=None, last_error="attempts_exhausted")
        )
        session.commit()
        candidates = session.scalars(
            select(CalendarOutbox.id).where(*_ready(now)).order_by(CalendarOutbox.id).limit(20)
        ).all()
        for identity in candidates:
            token = uuid4().hex
            row = session.execute(
                update(CalendarOutbox)
                .where(
                    CalendarOutbox.id == identity,
                    *_ready(now),
                    CalendarOutbox.attempts < MAX_ATTEMPTS,
                )
                .values(
                    status="sending",
                    lease_token=token,
                    available_at=now + timedelta(seconds=LEASE_SECONDS),
                    attempts=CalendarOutbox.attempts + 1,
                )
                .returning(
                    CalendarOutbox.id,
                    CalendarOutbox.calendar_id,
                    CalendarOutbox.event_id,
                    CalendarOutbox.operation,
                    CalendarOutbox.barber,
                    CalendarOutbox.payload,
                    CalendarOutbox.attempts,
                )
                .execution_options(synchronize_session=False)
            ).first()
            session.commit()
            if row is not None:
                return Delivery(*row, token)
    return None


def finish_event(delivery, error=None):
    failed = error is not None and (not error.retryable or delivery.attempts >= MAX_ATTEMPTS)
    state = "synced" if error is None else "failed" if failed else "pending"
    delay = min(3600, 15 * 2 ** (delivery.attempts - 1)) * random.uniform(1, 1.2)
    now = _now()
    with get_session() as session:
        result = session.execute(
            update(CalendarOutbox)
            .where(
                CalendarOutbox.id == delivery.id,
                CalendarOutbox.status == "sending",
                CalendarOutbox.lease_token == delivery.token,
            )
            .values(
                status=state,
                lease_token=None,
                synced_at=now if error is None else None,
                available_at=now + timedelta(seconds=delay),
                last_error=error.code if error else None,
            )
        )
        session.commit()
        changed = result.rowcount == 1
    if changed:
        logger.log(
            logging.ERROR if failed else logging.INFO,
            "calendar job=%s state=%s error=%s",
            delivery.id,
            state,
            error.code if error else "none",
        )
    else:
        logger.warning("calendar lease perdido job=%s", delivery.id)
    return changed


def dispatch_pending(stop=None, limit=10):
    settings = get_settings()
    if not settings.google_calendar_enabled or not business.ready():
        return 0
    processed = 0
    while processed < limit and not (stop and stop.is_set()):
        delivery = claim_event()
        if delivery is None:
            break
        error = None
        try:
            if delivery.calendar_id != settings.google_calendar_id:
                raise CalendarError("calendar_changed")
            body = json.loads(delivery.payload)
            if delivery.operation == "upsert" and not body.get("colorId"):
                color = settings.google_calendar_colors.get(delivery.barber)
                if not color:
                    raise CalendarError("barber_color_missing")
                body["colorId"] = color
            get_client().apply(
                calendar_id=delivery.calendar_id,
                event_id=delivery.event_id,
                revision=delivery.id,
                operation=delivery.operation,
                payload=body,
            )
        except CalendarError as caught:
            error = caught
        except Exception:
            error = CalendarError("unexpected_error", retryable=True)
        finish_event(delivery, error)
        processed += 1
    return processed


def _dispatch_loop(stop):
    while not stop.is_set():
        try:
            if dispatch_pending(stop) == 10:
                continue
        except Exception:
            logger.error("calendar dispatcher no disponible; se reintentará")
        stop.wait(POLL_SECONDS)


@contextmanager
def calendar_dispatcher():
    if not get_settings().google_calendar_enabled:
        yield
        return
    stop = Event()
    thread = Thread(target=_dispatch_loop, args=(stop,), name="google-calendar", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=5)
        if thread.is_alive():
            logger.warning("calendar: operación pendiente de recuperación al reiniciar")


def status_counts(session):
    return dict(
        session.execute(
            select(CalendarOutbox.status, func.count()).group_by(CalendarOutbox.status)
        ).all()
    )


def calendar_configuration():
    """Local checks for a disabled deployment. Never print addresses, names or keys."""
    settings = CalendarSettings()
    pending = []
    for variable, validate in (
        ("GOOGLE_CALENDAR_ID", settings.validate_calendar_id),
        ("GOOGLE_SERVICE_ACCOUNT_JSON", settings.validate_service_account),
        ("GOOGLE_CALENDAR_COLORS", settings.validate_calendar_colors),
    ):
        try:
            validate()
        except ValueError:
            pending.append(variable)
    if not settings.business_timezone:
        pending.append("BUSINESS_TIMEZONE")
    if not settings.barbers:
        pending.append("BARBERS")
    return {
        "configured": not pending,
        "enabled": settings.google_calendar_enabled,
        "pending": pending,
        "barber_count": len(settings.barbers),
        "google_access": "not_tested",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_mutually_exclusive_group(required=True)
    actions.add_argument("--status", action="store_true")
    actions.add_argument("--check-config", action="store_true")
    actions.add_argument("--check-read", action="store_true")
    actions.add_argument("--test-write", action="store_true")
    actions.add_argument("--enqueue-existing", action="store_true")
    actions.add_argument("--retry-failed", action="store_true")
    args = parser.parse_args()
    if args.check_config or args.check_read or args.test_write:
        try:
            report = (
                calendar_configuration()
                if args.check_config
                else check_access(write=args.test_write)
            )
        except CalendarError as error:
            print(json.dumps({"calendar_check": False, "error": error.code}))
            raise SystemExit(1) from None
        except (SettingsError, ValidationError):
            print(json.dumps({"calendar_check": False, "error": "calendar_configuration_invalid"}))
            raise SystemExit(1) from None
        print(json.dumps(report))
        if args.check_config and not report["configured"]:
            raise SystemExit(1)
        return
    settings = get_settings()
    with get_session() as session:
        if args.status:
            print(
                json.dumps(
                    {"enabled": settings.google_calendar_enabled, "jobs": status_counts(session)}
                )
            )
            return
        if not settings.google_calendar_enabled or not business.ready():
            parser.error("Completa y habilita la configuración del negocio y de Calendar primero")
        if args.retry_failed:
            count = session.execute(
                update(CalendarOutbox)
                .where(
                    CalendarOutbox.status == "failed",
                    CalendarOutbox.calendar_id == settings.google_calendar_id,
                )
                .values(
                    status="pending",
                    attempts=0,
                    available_at=_now(),
                    lease_token=None,
                    last_error=None,
                )
            ).rowcount
        else:
            from app.scheduling import calendar_lock, local_now

            calendar_lock(session)
            rows = session.scalars(
                select(Appointment).where(
                    Appointment.status.in_(("confirmed", "arrived", "in_service")),
                    Appointment.starts_at >= local_now(),
                )
            ).all()
            count = len(rows)
            for row in rows:
                stage_appointment(session, row)
        session.commit()
        print(json.dumps({"reviewed": count, "jobs": status_counts(session)}))


if __name__ == "__main__":
    main()
