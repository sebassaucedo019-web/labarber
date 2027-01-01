"""Reservation rules, staff schedules and persistent appointment state."""

from datetime import UTC, datetime, timedelta
from functools import wraps

from sqlalchemy import select, text, update
from sqlalchemy.orm import Session

from app import business
from app.config import get_settings
from app.staff import working_slot
from app.store.models import Appointment, AppointmentEvent, NotificationOutbox, ScheduleBlock

ACTIVE = ("confirmed", "arrived", "in_service")
LABELS = {
    "confirmed": "Confirmada",
    "arrived": "Cliente llegó",
    "in_service": "En atención",
    "completed": "Atendido",
    "cancelled": "Cancelada",
    "no_show": "No asistió",
}


def local_now() -> datetime:
    return datetime.now(business.timezone()).replace(tzinfo=None)


def calendar_lock(session: Session) -> None:
    # Booking and blocks must share a lock; a row lock cannot lock a missing slot.
    if session.bind.dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(7419303)"))
    elif session.bind.dialect.name == "sqlite":
        session.execute(update(Appointment).where(Appointment.id == -1).values(status="confirmed"))


def close_calendar_transaction(operation):
    """Tool commits are explicit; release read/lock transactions on every early return."""

    @wraps(operation)
    def wrapped(ctx, *args, **kwargs):
        try:
            return operation(ctx, *args, **kwargs)
        finally:
            # A rejected proposal must not hold the shared calendar lock while
            # the model generates its answer or calls another tool.
            ctx.deps.db.rollback()

    return wrapped


def service_duration(service: str) -> int:
    settings = get_settings()
    return settings.service_durations.get(service, settings.services[service].duration_minutes)


def booking_time_error(at: datetime, now: datetime, duration_minutes: int = 30) -> str | None:
    settings = get_settings()
    from app.store.calendar_time import to_utc

    try:
        elapsed = timedelta(minutes=duration_minutes)
        actual_elapsed = to_utc(at + elapsed) - to_utc(at)
    except (ValueError, OverflowError):
        return "Esa hora local es ambigua o no existe por el cambio de horario. Elige otra hora."
    if actual_elapsed != elapsed:
        return (
            "Ese servicio cruza un cambio de horario. Elige otra hora para conservar su duración."
        )
    if at <= now:
        return "Esa fecha y hora ya pasó."
    if at - now < timedelta(minutes=settings.booking_min_notice_minutes):
        return (
            f"Se requiere al menos {settings.booking_min_notice_minutes} minutos de anticipación."
        )
    if settings.booking_max_advance_days is not None and at - now > timedelta(
        days=settings.booking_max_advance_days
    ):
        return f"Solo se puede reservar hasta {settings.booking_max_advance_days} días antes."
    return None


def blocked(session: Session, barber: str, at: datetime, duration_minutes: int = 30) -> bool:
    return (
        session.scalar(
            select(ScheduleBlock.id)
            .where(
                ScheduleBlock.barber == barber,
                ScheduleBlock.active.is_(True),
                ScheduleBlock.starts_at < at + timedelta(minutes=duration_minutes),
                ScheduleBlock.ends_at > at,
            )
            .limit(1)
        )
        is not None
    )


def available(
    session: Session,
    barber: str,
    at: datetime,
    exclude: int | None = None,
    duration_minutes: int = 30,
) -> bool:
    if not working_slot(barber, at, duration_minutes) or blocked(
        session, barber, at, duration_minutes
    ):
        return False
    rows = session.scalars(
        select(Appointment).where(
            Appointment.barber == barber,
            Appointment.status != "cancelled",
            Appointment.starts_at < at + timedelta(minutes=duration_minutes),
            Appointment.starts_at >= at - timedelta(days=1),
            Appointment.id != (exclude or -1),
        )
    )
    return not any(row.starts_at + timedelta(minutes=row.duration_minutes) > at for row in rows)


def available_times(session, barber, day, now, duration_minutes=30):
    start = datetime.combine(day, datetime.min.time())
    end = start + timedelta(days=1)
    # A civil-day boundary may itself be ambiguous/nonexistent (e.g. Havana).
    # Use aware instants for broad DB bounds; individual slots are validated below.
    zone = business.timezone()
    start_utc = start.replace(tzinfo=zone, fold=0).astimezone(UTC)
    end_utc = end.replace(tzinfo=zone, fold=0).astimezone(UTC)
    occupied = list(
        session.scalars(
            select(Appointment).where(
                Appointment.barber == barber,
                Appointment.status != "cancelled",
                Appointment.starts_at >= start_utc - timedelta(days=1),
                Appointment.starts_at < end_utc,
            )
        ).all()
    )
    blocks = session.scalars(
        select(ScheduleBlock).where(
            ScheduleBlock.barber == barber,
            ScheduleBlock.active.is_(True),
            ScheduleBlock.starts_at < end_utc,
            ScheduleBlock.ends_at > start_utc,
        )
    ).all()
    return [
        at
        for half in range(48)
        for at in (start + timedelta(minutes=half * 30),)
        if booking_time_error(at, now, duration_minutes) is None
        and working_slot(barber, at, duration_minutes)
        and not any(
            row.starts_at < at + timedelta(minutes=duration_minutes)
            and row.starts_at + timedelta(minutes=row.duration_minutes) > at
            for row in occupied
        )
        and not any(
            b.starts_at < at + timedelta(minutes=duration_minutes) and b.ends_at > at
            for b in blocks
        )
    ]


def audit(session, appointment_id, actor, action, detail=""):
    session.add(
        AppointmentEvent(appointment_id=appointment_id, actor=actor, action=action, detail=detail)
    )
    if appointment_id is not None and action in {"book", "reschedule", "cancel"}:
        from app.google_calendar_sync import stage_appointment

        stage_appointment(session, session.get(Appointment, appointment_id))


def invalidate_notices(session, appointment_id):
    session.execute(
        update(NotificationOutbox)
        .where(
            NotificationOutbox.appointment_id == appointment_id,
            NotificationOutbox.kind != "appointment",
            NotificationOutbox.status.in_(("pending", "sending")),
        )
        .values(status="cancelled", lease_token=None, last_error="appointment_changed")
    )


def transition(
    session, appointment_id: int, scope: str, actor: str, target: str, now: datetime | None = None
) -> Appointment:
    now = now or local_now()
    # Acquire before reading to serialize SQLite as well as PostgreSQL operations.
    calendar_lock(session)
    row = session.scalar(
        select(Appointment).where(Appointment.id == appointment_id).with_for_update()
    )
    if row is None or (scope != "all" and row.barber != scope):
        raise PermissionError("Cita no disponible")
    if row.status == target:
        return row
    allowed = {
        "confirmed": {"arrived", "in_service", "completed", "no_show"},
        "arrived": {"confirmed", "in_service", "completed"},
        "in_service": {"completed"},
    }
    if target not in allowed.get(row.status, set()):
        raise ValueError("Ese cambio de estado no es válido")
    if target == "arrived" and (
        now.date() != row.starts_at.date() or now < row.starts_at - timedelta(hours=2)
    ):
        raise ValueError("La llegada se registra el día de la cita, hasta dos horas antes")
    if target in {"in_service", "completed", "no_show"} and now < row.starts_at:
        raise ValueError("Todavía no inicia el horario reservado")
    if target == "no_show" and now < row.starts_at + timedelta(minutes=15):
        raise ValueError("Espera al menos 15 minutos para registrar la inasistencia")
    previous = row.status
    row.status = target
    if target == "arrived":
        row.arrived_at = now
    elif target == "confirmed":
        row.arrived_at = None
    elif target == "in_service":
        row.started_at = now
    elif target == "completed":
        row.completed_at = now
    audit(session, row.id, actor, target, f"{previous} -> {target}")
    invalidate_notices(session, row.id)
    session.flush()
    if target == "completed":
        from app.reminders import stage_notice

        # Include arrived/in_service: do not skip a present next customer to notify another.
        following = session.scalar(
            select(Appointment)
            .where(
                Appointment.barber == row.barber,
                Appointment.status.in_(ACTIVE),
                Appointment.starts_at > row.starts_at,
            )
            .order_by(Appointment.starts_at, Appointment.id)
            .limit(1)
            .with_for_update()
        )
        if following is not None and timedelta(0) <= following.starts_at - now <= timedelta(
            minutes=30
        ):
            stage_notice(session, following, "next_turn", now)
    return row


def create_block(session, scope, actor, barber, start, end, reason):
    if scope != "all":
        raise PermissionError("Solo el administrador puede bloquear horarios")
    if (
        start >= end
        or end - start > timedelta(days=1)
        or start.date() != (end - timedelta(seconds=1)).date()
    ):
        raise ValueError("Elige un intervalo dentro del mismo día")
    if any(d.minute % 30 or d.second or d.microsecond for d in (start, end)):
        raise ValueError("Los bloques usan intervalos de 30 minutos")
    if start < local_now():
        raise ValueError("No se bloquean horarios pasados")
    calendar_lock(session)
    candidates = session.scalars(
        select(Appointment).where(
            Appointment.barber == barber,
            Appointment.status != "cancelled",
            Appointment.starts_at >= start - timedelta(days=1),
            Appointment.starts_at < end,
        )
    )
    conflict = any(
        row.starts_at + timedelta(minutes=row.duration_minutes) > start for row in candidates
    )
    overlap = session.scalar(
        select(ScheduleBlock.id)
        .where(
            ScheduleBlock.barber == barber,
            ScheduleBlock.active.is_(True),
            ScheduleBlock.starts_at < end,
            ScheduleBlock.ends_at > start,
        )
        .limit(1)
    )
    if conflict or overlap:
        raise ValueError("El intervalo ya tiene citas o bloqueos; no se modificó ninguna cita")
    row = ScheduleBlock(barber=barber, starts_at=start, ends_at=end, reason=reason, actor=actor)
    session.add(row)
    session.flush()
    audit(
        session, None, actor, "block", f"{row.id}: {barber} {start.isoformat()} / {end.isoformat()}"
    )
    return row
