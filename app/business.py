"""Explicit business configuration, shared by tools, prompts and persistence."""

from functools import wraps
from zoneinfo import ZoneInfo

from app.config import get_settings, normalized_name

SETUP_REPLY = (
    "Estamos terminando de configurar la atención de la barbería. "
    "Por ahora no puedo ofrecer precios ni registrar o cambiar citas. Intenta más tarde."
)


def ready() -> bool:
    return not get_settings().business_missing_fields()


def timezone() -> ZoneInfo:
    name = get_settings().business_timezone
    if not name:
        raise ValueError("Falta confirmar BUSINESS_TIMEZONE")
    return ZoneInfo(name)


def service_key(value: str) -> str | None:
    wanted = normalized_name(value)
    return next((name for name in get_settings().services if normalized_name(name) == wanted), None)


def price_text(service: str) -> str:
    return format(get_settings().services[service].price_mxn, "f")


def notice_period() -> str:
    minutes = get_settings().cancellation_notice_minutes
    if minutes is None:
        return "un plazo pendiente de configurar"
    if minutes and minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hora" + ("s" if hours != 1 else "")
    return f"{minutes} minuto" + ("s" if minutes != 1 else "")


def require_business(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        if not ready():
            return SETUP_REPLY
        return function(*args, **kwargs)

    return guarded
