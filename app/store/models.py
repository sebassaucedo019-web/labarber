from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.store.calendar_time import CalendarDateTime


class Base(DeclarativeBase):
    pass


class Conversation(Base):
    """Estado del hilo por wa_id: el historial que le pasamos al agente en cada turno."""

    __tablename__ = "conversations"

    wa_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    history_json: Mapped[str] = mapped_column(Text, default="")
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class MessageLog(Base):
    """Auditoría de mensajes. wa_id va hasheado acá — no es el hilo operativo."""

    __tablename__ = "message_logs"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    wa_id_hash: Mapped[str] = mapped_column(String(64), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    content: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PendingAction(Base):
    __tablename__ = "pending_actions"

    wa_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    action: Mapped[str] = mapped_column(String(20))
    payload: Mapped[str] = mapped_column(Text)
    turn_id: Mapped[str] = mapped_column(String(64))
    expires_at: Mapped[datetime] = mapped_column(CalendarDateTime)


class Appointment(Base):
    """Citas confirmadas de la barberia."""

    __tablename__ = "appointments"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    wa_id: Mapped[str] = mapped_column(String(32), index=True)
    customer_name: Mapped[str] = mapped_column(String(120))
    service: Mapped[str] = mapped_column(String(80))
    price_mxn: Mapped[Decimal | None] = mapped_column(Numeric(10, 2))
    duration_minutes: Mapped[int] = mapped_column(default=30, server_default=text("30"))
    barber: Mapped[str | None] = mapped_column(String(80), nullable=True, index=True)
    starts_at: Mapped[datetime] = mapped_column(CalendarDateTime, index=True)
    status: Mapped[str] = mapped_column(String(16), default="confirmed", index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    arrived_at: Mapped[datetime | None] = mapped_column(CalendarDateTime)
    started_at: Mapped[datetime | None] = mapped_column(CalendarDateTime)
    completed_at: Mapped[datetime | None] = mapped_column(CalendarDateTime)
    reminder_consent: Mapped[bool] = mapped_column(default=False, server_default=text("false"))
    consent_source: Mapped[str | None] = mapped_column(String(300))
    schedule_updated_at: Mapped[datetime | None] = mapped_column(CalendarDateTime)

    __table_args__ = (
        # Prevent two workers from confirming the same barber and time under load.
        Index(
            "uq_reserved_barber_slot",
            "starts_at",
            "barber",
            unique=True,
            postgresql_where=text("status != 'cancelled'"),
            sqlite_where=text("status != 'cancelled'"),
        ),
    )


class NotificationOutbox(Base):
    """Immutable notification payload committed with its appointment change."""

    __tablename__ = "notification_outbox"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    appointment_id: Mapped[int] = mapped_column(ForeignKey("appointments.id"))
    event_id: Mapped[str] = mapped_column(String(32))
    recipient: Mapped[str] = mapped_column(String(32))
    message: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime)
    lease_token: Mapped[str | None] = mapped_column(String(32))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime)
    last_error: Mapped[str | None] = mapped_column(String(80))
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    kind: Mapped[str] = mapped_column(
        String(24), default="appointment", server_default="appointment"
    )
    scheduled_start: Mapped[datetime | None] = mapped_column(CalendarDateTime)
    scheduled_barber: Mapped[str | None] = mapped_column(String(80))
    provider_message_id: Mapped[str | None] = mapped_column(String(256))
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime)
    read_at: Mapped[datetime | None] = mapped_column(DateTime)

    __table_args__ = (
        UniqueConstraint("event_id", "recipient", name="uq_notification_event_recipient"),
        Index("ix_notification_ready", "status", "available_at"),
        Index("ix_notification_order", "appointment_id", "recipient", "id"),
    )


class AppointmentEvent(Base):
    __tablename__ = "appointment_events"
    id: Mapped[int] = mapped_column(primary_key=True)
    appointment_id: Mapped[int | None] = mapped_column(ForeignKey("appointments.id"))
    actor: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(32))
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())


class CalendarLink(Base):
    """Stable remote identity; changing configuration must never redirect old events."""

    __tablename__ = "calendar_links"
    appointment_id: Mapped[int] = mapped_column(ForeignKey("appointments.id"), primary_key=True)
    calendar_id: Mapped[str] = mapped_column(String(1024))
    event_id: Mapped[str] = mapped_column(String(64), unique=True)
    last_payload: Mapped[str] = mapped_column(Text, default="")


class CalendarOutbox(Base):
    """Immutable snapshots, ordered per appointment, committed with the booking."""

    __tablename__ = "calendar_outbox"
    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    appointment_id: Mapped[int] = mapped_column(ForeignKey("appointments.id"), index=True)
    calendar_id: Mapped[str] = mapped_column(String(1024))
    event_id: Mapped[str] = mapped_column(String(64))
    operation: Mapped[str] = mapped_column(String(16))
    barber: Mapped[str] = mapped_column(String(80))
    payload: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    attempts: Mapped[int] = mapped_column(default=0)
    available_at: Mapped[datetime] = mapped_column(DateTime)
    lease_token: Mapped[str | None] = mapped_column(String(32))
    last_error: Mapped[str | None] = mapped_column(String(80))
    synced_at: Mapped[datetime | None] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("ix_calendar_ready", "status", "available_at"),
        Index("ix_calendar_order", "appointment_id", "id"),
    )


class ScheduleBlock(Base):
    __tablename__ = "schedule_blocks"
    id: Mapped[int] = mapped_column(primary_key=True)
    barber: Mapped[str] = mapped_column(String(80), index=True)
    starts_at: Mapped[datetime] = mapped_column(CalendarDateTime, index=True)
    ends_at: Mapped[datetime] = mapped_column(CalendarDateTime)
    reason: Mapped[str] = mapped_column(String(200))
    actor: Mapped[str] = mapped_column(String(80))
    active: Mapped[bool] = mapped_column(default=True)


class MessagingPreference(Base):
    __tablename__ = "messaging_preferences"
    wa_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # UTC timestamp of the last applied reminder preference command.
    last_inbound_at: Mapped[datetime | None] = mapped_column(DateTime)
    opted_out: Mapped[bool] = mapped_column(default=False)


class CustomerWindow(Base):
    __tablename__ = "customer_windows"
    wa_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    # Separate from opt-out commands. Always UTC, derived from signed Meta input.
    last_message_at: Mapped[datetime] = mapped_column(DateTime)


class SchemaMigration(Base):
    __tablename__ = "schema_migrations"
    name: Mapped[str] = mapped_column(String(80), primary_key=True)
