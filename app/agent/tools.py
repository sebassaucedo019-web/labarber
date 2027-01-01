import logging
from datetime import datetime, timedelta
from uuid import uuid4

from pydantic_ai import RunContext
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import business, staff
from app.agent.confirmation import confirm_action
from app.agent.deps import BotDeps
from app.config import get_settings
from app.escalation import notify_human
from app.identity import normalize_phone, phone_aliases
from app.safety import OUT_OF_SCOPE_REPLY, STAFF_HELP_REPLY, STAFF_OUT_OF_SCOPE_REPLY
from app.scheduling import (
    ACTIVE,
    audit,
    available,
    available_times,
    booking_time_error,
    calendar_lock,
    close_calendar_transaction,
    invalidate_notices,
    service_duration,
)
from app.staff import scope as staff_scope
from app.store.models import Appointment

MENU_SENTINEL = "__WHATSAPP_MENU__"
logger = logging.getLogger(__name__)


def _now() -> datetime:
    """Hora civil del negocio; la persistencia convierte a UTC."""
    return datetime.now(business.timezone()).replace(tzinfo=None)


def _parse_datetime(value: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%d-%m-%Y %H:%M"):
        try:
            return datetime.strptime(value.strip(), fmt)
        except ValueError:
            pass
    return None


def _service_key(service: str) -> str | None:
    return business.service_key(service)


def _barber_key(barber: str) -> str | None:
    return staff.key(barber)


def buscar_pedido(ctx: RunContext[BotDeps], numero_pedido: str) -> str:
    """Compatibilidad con la plantilla original; la barbería no usa pedidos."""
    return f"Pedido {numero_pedido}: función no disponible en {get_settings().business_name}."


@business.require_business
def consultar_disponibilidad(
    ctx: RunContext[BotDeps], fecha: str, barbero: str, servicio: str | None = None
) -> str:
    """Consulta los horarios disponibles para un servicio y fecha YYYY-MM-DD."""
    try:
        day = datetime.strptime(fecha.strip(), "%Y-%m-%d").date()
    except ValueError:
        return "Necesito la fecha en formato AAAA-MM-DD."
    if day < _now().date():
        return "Esa fecha ya pasó. Dime otra fecha y reviso los horarios."
    barber = _barber_key(barbero)
    if barber is None:
        return "Elige uno de estos barberos: " + ", ".join(staff.names()) + "."
    service = _service_key(servicio) if servicio else None
    if servicio and service is None:
        return "Necesito un servicio válido para consultar su disponibilidad."
    durations = {service_duration(name) for name in get_settings().services}
    if not servicio and len(durations) != 1:
        return "¿Qué servicio quieres? Necesito su duración para revisar espacios completos."
    free_times = [
        at.strftime("%H:%M")
        for at in available_times(
            ctx.deps.db,
            barber,
            day,
            _now(),
            service_duration(service) if service else next(iter(durations)),
        )
    ]
    return f"Horarios disponibles para {fecha}: {', '.join(free_times) or 'no hay espacios'}."


def _staff_recipient(barber: str) -> str | None:
    return next(
        (b.phone for b in staff.roster() if b.name == barber and normalize_phone(b.phone)), None
    )


def _staff_recipients(appointment: Appointment) -> list[str]:
    settings = get_settings()
    recipients = [
        recipient
        for recipient in (
            settings.owner_wa_id,
            _staff_recipient(appointment.barber or ""),
        )
        if recipient
    ]
    seen: set[str] = set()
    unique: list[str] = []
    for recipient in recipients:
        key = normalize_phone(recipient)
        if key and key not in seen:
            seen.add(key)
            unique.append(recipient)
    return unique


def _notify_staff(
    appointment: Appointment,
    message: str,
    *,
    session: Session,
    event_id: str,
    exclude_recipient: str | None = None,
) -> None:
    for recipient in _staff_recipients(appointment):
        if normalize_phone(recipient) == normalize_phone(exclude_recipient):
            continue
        _send_notification(
            recipient, message, session=session, appointment_id=appointment.id, event_id=event_id
        )


def _send_notification(
    recipient: str, message: str, *, session: Session, appointment_id: int, event_id: str
) -> None:
    from app.notifications import notify

    notify(recipient, message, session=session, appointment_id=appointment_id, event_id=event_id)


def _notify_staff_of_appointment(
    appointment: Appointment,
    *,
    session: Session,
    event_id: str,
    exclude_recipient: str | None = None,
) -> None:
    _notify_staff(
        appointment,
        f"Confirmación de cita en {get_settings().business_name} 💈\n"
        f"{_format_appointment(appointment)}\n"
        f"Cliente: {appointment.customer_name}\n"
        "La cita quedó confirmada.",
        session=session,
        event_id=event_id,
        exclude_recipient=exclude_recipient,
    )


def _staff_access(wa_id: str) -> tuple[bool, str | None]:
    """Dueño ve toda la agenda; cada barbero solo la suya. Clientes no acceden."""
    scope = staff_scope(wa_id)
    return scope == "all", scope if scope != "all" else None


def _format_appointment(appointment: Appointment) -> str:
    # Old reservations have no stored price. Never invent $0 or replace
    # their agreed tariff with today's catalog price.
    price = f" (${appointment.price_mxn:f} MXN)" if appointment.price_mxn is not None else ""
    return (
        f"{appointment.starts_at:%d/%m/%Y} {appointment.starts_at:%H:%M} — "
        f"{appointment.customer_name}, {appointment.service}{price}, "
        f"con {appointment.barber or 'barbero por asignar'}"
    )


@business.require_business
def ver_siguiente_cita(ctx: RunContext[BotDeps]) -> str:
    """Muestra la siguiente cita al dueño o al barbero que consulta."""
    is_admin, barber_filter = _staff_access(ctx.deps.wa_id)
    if not is_admin and barber_filter is None:
        return "Esta consulta está disponible únicamente para el dueño o los barberos del negocio."
    conditions = [Appointment.starts_at >= _now(), Appointment.status.in_(ACTIVE)]
    if barber_filter:
        conditions.append(Appointment.barber == barber_filter)
    appointment = ctx.deps.db.scalar(
        select(Appointment).where(*conditions).order_by(Appointment.starts_at)
    )
    if appointment is None:
        return "No hay citas próximas confirmadas."
    return f"La siguiente cita es el {_format_appointment(appointment)}."


@business.require_business
def ver_agenda(ctx: RunContext[BotDeps]) -> str:
    """Lista citas próximas: el dueño ve todas; cada barbero ve las suyas."""
    is_admin, barber_filter = _staff_access(ctx.deps.wa_id)
    if not is_admin and barber_filter is None:
        return "Esta consulta está disponible únicamente para el dueño o los barberos del negocio."
    conditions = [Appointment.starts_at >= _now(), Appointment.status.in_(ACTIVE)]
    if barber_filter:
        conditions.append(Appointment.barber == barber_filter)
    rows = ctx.deps.db.scalars(
        select(Appointment).where(*conditions).order_by(Appointment.starts_at).limit(15)
    ).all()
    if not rows:
        return "No hay citas próximas confirmadas."
    header = "Próximas citas:" if is_admin else f"Tus próximas citas ({barber_filter}):"
    return header + "\n" + "\n".join(_format_appointment(row) for row in rows)


@business.require_business
def mostrar_menu_principal(ctx: RunContext[BotDeps]) -> str:
    """Muestra botones cuando la IA identifica un saludo o bienvenida."""
    ctx.deps.menu_sent = True
    return MENU_SENTINEL


@business.require_business
def consultar_mi_cita(ctx: RunContext[BotDeps]) -> str:
    """Muestra al cliente sus próximas citas sin exponer la agenda de otros."""
    if staff_scope(ctx.deps.wa_id) is not None:
        return ver_siguiente_cita(ctx)
    rows = ctx.deps.db.scalars(
        select(Appointment)
        .where(
            Appointment.wa_id.in_(phone_aliases(ctx.deps.wa_id)),
            Appointment.starts_at >= _now(),
            Appointment.status.in_(ACTIVE),
        )
        .order_by(Appointment.starts_at)
        .limit(5)
    ).all()
    if not rows:
        return "No encontré citas próximas a tu nombre o número."
    return "Tus próximas citas son:\n" + "\n".join(f"• {_format_appointment(row)}" for row in rows)


@business.require_business
def agendar(
    ctx: RunContext[BotDeps], fecha_hora: str, servicio: str, nombre: str, barbero: str
) -> str:
    """Guarda una cita tras validar servicio, horario y disponibilidad."""
    if staff_scope(ctx.deps.wa_id) is not None:
        return STAFF_HELP_REPLY
    return _book_appointment(ctx, fecha_hora, servicio, nombre, barbero, ctx.deps.wa_id)


@business.require_business
def agendar_para_cliente(
    ctx: RunContext[BotDeps],
    fecha_hora: str,
    servicio: str,
    nombre: str,
    telefono: str,
    barbero: str | None = None,
) -> str:
    """El equipo registra una cita para un cliente, con su teléfono y confirmación.

    Un barbero solo reserva en su agenda; el dueño debe elegir el barbero.
    Usa el nombre y teléfono facilitados por el equipo, nunca inventes esos datos.
    """
    scope = staff_scope(ctx.deps.wa_id)
    if scope is None:
        return "Solo el equipo autorizado puede registrar citas para clientes desde este flujo."
    target = _barber_key(barbero) if barbero is not None else scope if scope != "all" else None
    if target is None:
        return "Elige el barbero de la cita: " + ", ".join(staff.names()) + "."
    if scope != "all" and target != scope:
        return f"Solo puedes registrar citas en tu propia agenda ({scope})."
    # Bare numbers are Mexican; international numbers must include an explicit +.
    customer = normalize_phone(telefono)
    digits = "".join(char for char in telefono if char in "0123456789")
    mexican = (
        len(digits) == 10
        or (len(digits) == 12 and digits.startswith("52"))
        or (len(digits) == 13 and digits.startswith("521"))
    )
    if customer is None or (not mexican and not telefono.strip().startswith("+")):
        return "Necesito el teléfono del cliente: 10 dígitos en México o + y código de país."
    if staff_scope(customer) is not None:
        return "Ese teléfono pertenece al equipo. Necesito el teléfono del cliente de esta cita."
    return _book_appointment(
        ctx, fecha_hora, servicio, nombre, target, customer, staff_booking=True
    )


@close_calendar_transaction
@business.require_business
def _book_appointment(
    ctx: RunContext[BotDeps],
    fecha_hora: str,
    servicio: str,
    nombre: str,
    barbero: str,
    customer: str,
    *,
    staff_booking: bool = False,
) -> str:
    starts_at = _parse_datetime(fecha_hora)
    service = _service_key(servicio)
    barber = _barber_key(barbero)
    if starts_at is None:
        return "Necesito fecha y hora como AAAA-MM-DD HH:MM."
    if service is None:
        return "Ese servicio no existe. Servicios disponibles: " + ", ".join(
            get_settings().services
        )
    if barber is None:
        return "Elige uno de estos barberos: " + ", ".join(staff.names()) + "."
    duration = service_duration(service)
    if not staff.working_slot(barber, starts_at, duration):
        return (
            "Ese horario está fuera de la jornada del barbero; "
            "consulta disponibilidad en intervalos de 30 minutos."
        )
    if not nombre.strip():
        return (
            "Necesito el nombre del cliente para registrar la cita."
            if staff_booking
            else ("También necesito tu nombre para reservar la cita.")
        )
    if error := booking_time_error(starts_at, _now(), duration):
        return error
    calendar_lock(ctx.deps.db)
    conflict = ctx.deps.db.scalar(
        select(Appointment).where(
            Appointment.starts_at == starts_at,
            Appointment.barber == barber,
            Appointment.status != "cancelled",
        )
    )
    if conflict:
        if (
            conflict.wa_id in phone_aliases(customer)
            and conflict.customer_name.casefold() == nombre.strip().casefold()
            and _service_key(conflict.service) == service
        ):
            return f"La cita ya estaba confirmada: {_format_appointment(conflict)}."
        return "Ese horario ya está ocupado. Consulta disponibilidad para elegir otro."
    if not available(ctx.deps.db, barber, starts_at, duration_minutes=duration):
        return "Ese horario está ocupado, bloqueado o no tiene espacio para el servicio completo."
    if not confirm_action(
        ctx.deps,
        "staff_book" if staff_booking else "book",
        {
            "starts_at": starts_at.isoformat(),
            "service": service,
            "name": nombre.strip()[:120],
            "barber": barber,
            "duration_minutes": duration,
            "price_mxn": business.price_text(service),
            **({"customer_phone": customer} if staff_booking else {}),
        },
        f"Reservar para {nombre.strip()[:120]}: {service} (${business.price_text(service)} MXN), "
        f"{starts_at:%d/%m/%Y %H:%M} con {barber}."
        + (f"\nTeléfono del cliente: +{customer}." if staff_booking else ""),
    ):
        return ctx.deps.pending_action_reply
    appointment = Appointment(
        wa_id=customer,
        customer_name=nombre.strip()[:120],
        service=service,
        price_mxn=get_settings().services[service].price_mxn,
        barber=barber,
        starts_at=starts_at,
        duration_minutes=duration,
        schedule_updated_at=_now(),
    )
    try:
        ctx.deps.db.add(appointment)
        ctx.deps.db.flush()
        audit(ctx.deps.db, appointment.id, ctx.deps.wa_id, "book")
        event_id = uuid4().hex
        _notify_staff_of_appointment(
            appointment,
            session=ctx.deps.db,
            event_id=event_id,
            exclude_recipient=ctx.deps.wa_id if staff_booking else None,
        )
        if staff_booking:
            _send_notification(
                customer,
                f"El equipo de {get_settings().business_name} registró tu cita:\n"
                + _format_appointment(appointment)
                + ".\nPuedes escribirnos para consultar o gestionar tu cita.",
                session=ctx.deps.db,
                appointment_id=appointment.id,
                event_id=event_id,
            )
        ctx.deps.db.commit()
    except IntegrityError:
        ctx.deps.db.rollback()
        return "Ese horario acaba de ocuparse. Consulta disponibilidad para elegir otro."
    except Exception:
        ctx.deps.db.rollback()
        raise
    confirmation = (
        f"Cita confirmada para {nombre.strip()}, {service} "
        f"(${business.price_text(service)} MXN), el {starts_at:%d/%m/%Y} "
        f"a las {starts_at:%H:%M}, con {barber}."
    )
    ctx.deps.completed_actions.append(confirmation)
    return confirmation


@close_calendar_transaction
@business.require_business
def cancelar_cita(
    ctx: RunContext[BotDeps],
    fecha_hora: str,
    cliente: str | None = None,
    cita_id: int | None = None,
) -> str:
    """Cancela una cita propia o una cita del equipo con permiso de staff."""
    starts_at = _parse_datetime(fecha_hora)
    if starts_at is None:
        return "Necesito fecha y hora como AAAA-MM-DD HH:MM."
    calendar_lock(ctx.deps.db)
    is_admin, barber_filter = _staff_access(ctx.deps.wa_id)
    conditions = [
        Appointment.starts_at == starts_at,
        Appointment.status.in_(("confirmed", "arrived"))
        if (is_admin or barber_filter)
        else Appointment.status == "confirmed",
    ]
    if is_admin:
        pass
    elif barber_filter:
        conditions.append(Appointment.barber == barber_filter)
    else:
        conditions.append(Appointment.wa_id.in_(phone_aliases(ctx.deps.wa_id)))
    if cita_id is not None:
        conditions.append(Appointment.id == cita_id)
    appointments = ctx.deps.db.scalars(
        select(Appointment).where(*conditions).with_for_update()
    ).all()
    if cliente:
        wanted = " ".join(cliente.split()).casefold()
        appointments = [
            row for row in appointments if " ".join(row.customer_name.split()).casefold() == wanted
        ]
    appointment = appointments[0] if len(appointments) == 1 else None
    if len(appointments) > 1:
        return _ambiguous_appointments(appointments)
    if appointment is None:
        if barber_filter:
            return "No encontré una cita de ese barbero en ese horario."
        return "No encontré una cita confirmada en ese horario."
    if (
        not is_admin
        and barber_filter is None
        and starts_at - _now() < timedelta(minutes=get_settings().cancellation_notice_minutes)
    ):
        return f"No se puede cancelar con menos de {business.notice_period()} de anticipación."
    if not confirm_action(
        ctx.deps,
        "cancel",
        {
            "appointment_id": appointment.id,
            "starts_at": starts_at.isoformat(),
            "barber": appointment.barber,
        },
        "Cancelar: " + _format_appointment(appointment) + ".",
    ):
        return ctx.deps.pending_action_reply
    appointment.status = "cancelled"
    invalidate_notices(ctx.deps.db, appointment.id)
    audit(ctx.deps.db, appointment.id, ctx.deps.wa_id, "cancel")
    event_id = uuid4().hex
    try:
        _notify_staff(
            appointment,
            f"Cita cancelada en {get_settings().business_name} 💈\n"
            f"{_format_appointment(appointment)}\n"
            f"Cliente: {appointment.customer_name}",
            session=ctx.deps.db,
            event_id=event_id,
        )
        if (is_admin or barber_filter) and normalize_phone(appointment.wa_id) != normalize_phone(
            ctx.deps.wa_id
        ):
            _send_notification(
                appointment.wa_id,
                f"{get_settings().business_name} canceló tu cita: "
                + _format_appointment(appointment)
                + ". Escríbenos para elegir otro horario.",
                session=ctx.deps.db,
                appointment_id=appointment.id,
                event_id=event_id,
            )
        ctx.deps.db.commit()
    except Exception:
        ctx.deps.db.rollback()
        raise
    confirmation = f"Cita cancelada correctamente: {_format_appointment(appointment)}."
    ctx.deps.completed_actions.append(confirmation)
    return confirmation


def _ambiguous_appointments(appointments: list[Appointment]) -> str:
    options = "\n".join(f"Referencia {row.id}: {_format_appointment(row)}" for row in appointments)
    return "Hay varias citas en ese horario. Confirma cuál quieres modificar:\n" + options


@close_calendar_transaction
@business.require_business
def reagendar_cita(
    ctx: RunContext[BotDeps],
    fecha_actual: str,
    fecha_nueva: str,
    nuevo_barbero: str | None = None,
    cliente: str | None = None,
    cita_id: int | None = None,
) -> str:
    """Mueve una cita propia, incluso a otro barbero, si el horario está libre."""
    if staff_scope(ctx.deps.wa_id) is not None:
        return STAFF_HELP_REPLY
    return _reschedule(ctx, fecha_actual, fecha_nueva, nuevo_barbero, cliente, cita_id)


@business.require_business
def reagendar_para_cliente(
    ctx: RunContext[BotDeps],
    fecha_actual: str,
    fecha_nueva: str,
    cliente: str | None = None,
    cita_id: int | None = None,
    nuevo_barbero: str | None = None,
) -> str:
    """El equipo autoriza y realiza un cambio, incluso fuera del plazo del cliente.

    El barbero solo cambia sus citas dentro de su agenda; el dueño puede reasignar.
    Siempre requiere confirmar los datos en un mensaje posterior.
    """
    if staff_scope(ctx.deps.wa_id) is None:
        return "Esta operación requiere el número verificado del equipo."
    return _reschedule(ctx, fecha_actual, fecha_nueva, nuevo_barbero, cliente, cita_id)


@close_calendar_transaction
@business.require_business
def _reschedule(ctx, fecha_actual, fecha_nueva, nuevo_barbero, cliente, cita_id):
    actor_scope = staff_scope(ctx.deps.wa_id)
    old = _parse_datetime(fecha_actual)
    new = _parse_datetime(fecha_nueva)
    if old is None or new is None:
        return "Necesito ambas fechas como AAAA-MM-DD HH:MM."
    calendar_lock(ctx.deps.db)
    conditions = [
        Appointment.starts_at == old,
        Appointment.status == "confirmed",
    ]
    if actor_scope is None:
        conditions.append(Appointment.wa_id.in_(phone_aliases(ctx.deps.wa_id)))
    elif actor_scope != "all":
        conditions.append(Appointment.barber == actor_scope)
    if cita_id is not None:
        conditions.append(Appointment.id == cita_id)
    appointments = ctx.deps.db.scalars(
        select(Appointment).where(*conditions).with_for_update()
    ).all()
    if cliente:
        wanted = " ".join(cliente.split()).casefold()
        appointments = [
            row for row in appointments if " ".join(row.customer_name.split()).casefold() == wanted
        ]
    if len(appointments) > 1:
        return _ambiguous_appointments(appointments)
    appointment = appointments[0] if appointments else None
    if appointment is None:
        return "No encontré una cita confirmada en el horario actual."
    if old <= _now():
        return "Esa cita ya pasó. Podemos agendar una nueva."
    target_barber = appointment.barber
    if nuevo_barbero:
        target_barber = _barber_key(nuevo_barbero)
        if target_barber is None:
            return "Elige uno de estos barberos: " + ", ".join(staff.names()) + "."
    if (
        not target_barber
        or not staff.working_slot(target_barber, new, appointment.duration_minutes)
        or new <= _now()
    ):
        return (
            "El nuevo horario debe ser futuro y estar dentro de la jornada del barbero, "
            "en intervalos de 30 minutos."
        )
    if target_barber is None:
        return "Elige uno de estos barberos: " + ", ".join(staff.names()) + "."
    if new == old and target_barber == appointment.barber:
        return f"La cita ya tiene ese horario y barbero: {_format_appointment(appointment)}."
    if error := booking_time_error(new, _now(), appointment.duration_minutes):
        return error
    if actor_scope is None and old - _now() < timedelta(
        minutes=get_settings().cancellation_notice_minutes
    ):
        return (
            f"Faltan menos de {business.notice_period()}: "
            "el cambio requiere autorización del equipo. "
            "Tu cita sigue igual. ¿Quieres que solicitemos ayuda a tu barbero?"
        )
    if actor_scope not in (None, "all", target_barber):
        return "Solo puedes cambiar citas dentro de tu propia agenda; el dueño puede reasignarlas."
    if ctx.deps.db.scalar(
        select(Appointment).where(
            Appointment.id != appointment.id,
            Appointment.starts_at == new,
            Appointment.barber == target_barber,
            Appointment.status != "cancelled",
        )
    ):
        return "El nuevo horario ya está ocupado."
    if not available(ctx.deps.db, target_barber, new, appointment.id, appointment.duration_minutes):
        return (
            "El nuevo horario está ocupado, bloqueado o no tiene espacio para el servicio completo."
        )
    if not confirm_action(
        ctx.deps,
        "staff_reschedule" if actor_scope else "reschedule",
        {
            "appointment_id": appointment.id,
            "old": old.isoformat(),
            "new": new.isoformat(),
            "old_barber": appointment.barber,
            "new_barber": target_barber,
            "duration_minutes": appointment.duration_minutes,
        },
        f"Cambiar la cita de {appointment.customer_name} del {old:%d/%m/%Y %H:%M} "
        f"al {new:%d/%m/%Y %H:%M} con {target_barber}.",
    ):
        return ctx.deps.pending_action_reply
    old_starts_at = appointment.starts_at
    old_barber = appointment.barber
    appointment.starts_at = new
    appointment.barber = target_barber
    appointment.schedule_updated_at = _now()
    invalidate_notices(ctx.deps.db, appointment.id)
    audit(ctx.deps.db, appointment.id, ctx.deps.wa_id, "reschedule", f"{old} -> {new}")
    if old_starts_at == new and old_barber != target_barber:
        staff_message = (
            f"Cambio de barbero en {get_settings().business_name} 💈\n"
            f"Cliente: {appointment.customer_name}\n"
            f"Horario: {new:%d/%m/%Y %H:%M}\n"
            f"Barbero anterior: {old_barber}\n"
            f"Barbero nuevo: {target_barber}"
        )
    elif old_starts_at != new and old_barber == target_barber:
        staff_message = (
            f"Cita reagendada en {get_settings().business_name} 💈\n"
            f"Cliente: {appointment.customer_name}\n"
            f"Antes: {old_starts_at:%d/%m/%Y %H:%M}\n"
            f"Ahora: {new:%d/%m/%Y %H:%M}\n"
            f"Barbero: {target_barber}"
        )
    else:
        staff_message = (
            f"Cambio de barbero y horario en {get_settings().business_name} 💈\n"
            f"Cliente: {appointment.customer_name}\n"
            f"Antes: {old_starts_at:%d/%m/%Y %H:%M} con {old_barber}\n"
            f"Ahora: {new:%d/%m/%Y %H:%M} con {target_barber}"
        )
    event_id = uuid4().hex
    try:
        _notify_staff(appointment, staff_message, session=ctx.deps.db, event_id=event_id)
        if actor_scope and normalize_phone(appointment.wa_id) != normalize_phone(ctx.deps.wa_id):
            _send_notification(
                appointment.wa_id,
                f"El equipo de {get_settings().business_name} cambió tu cita:\n"
                + _format_appointment(appointment),
                session=ctx.deps.db,
                appointment_id=appointment.id,
                event_id=event_id,
            )
        if old_barber and old_barber != target_barber:
            old_recipient = _staff_recipient(old_barber)
            new_recipients = {
                normalize_phone(recipient) for recipient in _staff_recipients(appointment)
            }
            if old_recipient and normalize_phone(old_recipient) not in new_recipients:
                _send_notification(
                    old_recipient,
                    f"Cambio de cita en {get_settings().business_name} 💈\n"
                    f"La cita de {appointment.customer_name} pasó "
                    f"de {old_barber} a {target_barber}.\n"
                    f"Nueva fecha: {new:%d/%m/%Y %H:%M}.",
                    session=ctx.deps.db,
                    appointment_id=appointment.id,
                    event_id=event_id,
                )
        ctx.deps.db.commit()
    except IntegrityError:
        ctx.deps.db.rollback()
        return "El nuevo horario acaba de ocuparse. Consulta disponibilidad para elegir otro."
    except Exception:
        ctx.deps.db.rollback()
        raise
    confirmation = f"Cita reagendada para el {new:%d/%m/%Y} a las {new:%H:%M} con {target_barber}."
    ctx.deps.completed_actions.append(confirmation)
    return confirmation


@business.require_business
def escalar_humano(ctx: RunContext[BotDeps], motivo: str) -> str:
    """Solicita atención humana cuando no es una duda resoluble por el bot.

    Una revisión independiente del mensaje y contexto valida la necesidad y el
    destinatario. El motivo sugerido no autoriza avisos ni elige un teléfono.
    """
    if ctx.deps.support_reply is not None:
        return ctx.deps.support_reply
    if staff_scope(ctx.deps.wa_id) == "all":
        return "Este número es del dueño. Puedes consultar la agenda general o cancelar citas."
    decision = ctx.deps.support_decision
    if not ctx.deps.support_reviewed or decision is None:
        reply = "No pude evaluar tu solicitud de atención. Intenta de nuevo en un momento."
    elif decision.category == "off_topic":
        reply = STAFF_OUT_OF_SCOPE_REPLY if staff_scope(ctx.deps.wa_id) else OUT_OF_SCOPE_REPLY
    elif decision.category == "self_service":
        reply = "Puedo ayudarte aquí con servicios, precios y citas. ¿Qué necesitas revisar?"
    elif decision.category == "clarify":
        reply = "Cuéntame qué necesitas de la barbería para ver cómo ayudarte."
    elif (
        not decision.evidence.strip()
        or decision.evidence.casefold() not in ctx.deps.user_message.casefold()
    ):
        reply = "¿Necesitas hablar con alguien de la barbería o que revisemos tu cita aquí?"
    else:
        target = decision.target
        if target == "assigned":
            barbers = ctx.deps.db.scalars(
                select(Appointment.barber)
                .where(
                    Appointment.wa_id.in_(phone_aliases(ctx.deps.wa_id)),
                    Appointment.status == "confirmed",
                    Appointment.starts_at >= _now(),
                )
                .distinct()
            ).all()
            target = (
                barbers[0] if len(barbers) == 1 and barbers[0] in staff.names() else "unspecified"
            )
        if target == "unspecified":
            reply = "¿Con quién quieres hablar: " + ", ".join(staff.names()) + " o el dueño?"
        else:
            label = "el equipo de la barbería" if target == "owner" else target
            try:
                status = notify_human(ctx.deps.wa_id, ctx.deps.user_message[:1000], target=target)
            except Exception:
                logger.warning("falló el aviso de atención humana", exc_info=False)
                status = "failed"
            if status == "sent":
                reply = f"Ya pasé tu solicitud a {label}. Podrán contactarte por este número."
            elif status == "recent":
                reply = f"Ya hay un aviso reciente para {label}; no hace falta repetirlo."
            elif status == "pending":
                reply = "El aviso todavía está en proceso; aún no puedo confirmar el envío."
            elif status == "self":
                reply = (
                    "Ese contacto corresponde a tu propio número de equipo. "
                    "¿Con quién más necesitas hablar?"
                )
            elif status == "unavailable":
                reply = f"No tengo disponible el contacto de {label}. No se envió ningún aviso."
                if target != "owner" and normalize_phone(get_settings().owner_wa_id):
                    reply += " ¿Quieres que le avise al dueño?"
            else:
                reply = "No pude entregar el aviso. Puedes pedirme que lo intente de nuevo."
    ctx.deps.support_reply = reply
    return reply
