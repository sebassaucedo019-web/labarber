"""UTC persistence, with the configured business civil time at the booking boundary."""

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from sqlalchemy import DateTime
from sqlalchemy.types import TypeDecorator

from app import business


def to_utc(value: datetime, *, zone: ZoneInfo | None = None) -> datetime:
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    zone = zone or business.timezone()
    candidates = {
        value.replace(tzinfo=zone, fold=fold).astimezone(UTC)
        for fold in (0, 1)
        if value.replace(tzinfo=zone, fold=fold)
        .astimezone(UTC)
        .astimezone(zone)
        .replace(tzinfo=None)
        == value
    }
    if len(candidates) != 1:
        raise ValueError(f"Hora local ambigua o inexistente en {zone.key}")
    return candidates.pop().replace(tzinfo=None)


class CalendarDateTime(TypeDecorator):
    """DB values are naive UTC; domain code receives configured local wall time.

    Naive domain values mean BUSINESS_TIMEZONE, never the server timezone.
    Timezone-aware inputs are accepted and converted using their actual offset.
    """

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value, dialect):
        return to_utc(value) if value is not None else None

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        return value.replace(tzinfo=UTC).astimezone(business.timezone()).replace(tzinfo=None)
