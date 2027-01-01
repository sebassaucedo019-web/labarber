import json
import unicodedata
from decimal import Decimal
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_PLACEHOLDER_MODELS = {"", "changeme", "your-model"}


def normalized_name(value: str) -> str:
    return " ".join(
        "".join(
            c
            for c in unicodedata.normalize("NFD", value.casefold())
            if not unicodedata.combining(c)
        ).split()
    )


class ServiceConfig(BaseModel):
    price_mxn: Decimal = Field(ge=0, max_digits=8, decimal_places=2)
    duration_minutes: int = Field(ge=30, le=720, multiple_of=30)


class BarberConfig(BaseModel):
    name: str = Field(min_length=1, max_length=80, pattern=r"^[\w ÁÉÍÓÚáéíóúÑñ-]+$")
    phone: str | None = None
    # Weekday 0=Monday, 6=Sunday; omitted days are closed when hours is provided.
    hours: dict[str, list[list[int]]] | None = None

    @model_validator(mode="after")
    def valid_roster_entry(self):
        from app.identity import normalize_phone

        self.name = self.name.strip()
        if not self.name:
            raise ValueError("El nombre del barbero no puede estar vacío")
        if self.name.casefold() in {"all", "owner", "assigned", "unspecified"}:
            raise ValueError("Nombre reservado")
        if self.phone and not normalize_phone(self.phone):
            raise ValueError("Teléfono inválido")
        for day, windows in (self.hours or {}).items():
            if day not in {str(i) for i in range(7)}:
                raise ValueError("Día de semana inválido")
            previous = -1
            for window in sorted(windows):
                if len(window) != 2:
                    raise ValueError("Horario debe tener inicio y fin en minutos")
                start, end = window
                if not (0 <= start < end <= 1440) or start % 30 or end % 30 or start < previous:
                    raise ValueError("Horario inválido: intervalos de 30 minutos sin solapamiento")
                previous = end
        return self


class CalendarSettings(BaseSettings):
    """Calendar CLI uses only explicit environment variables, never a local .env."""

    model_config = SettingsConfigDict(extra="ignore", hide_input_in_errors=True)

    barbers: list[BarberConfig] = Field(default_factory=list)
    business_name: str = Field(default="Red Level Barber", min_length=1, max_length=120)
    business_timezone: str = ""
    google_calendar_enabled: bool = False
    google_calendar_id: str = ""
    google_service_account_json: SecretStr = SecretStr("")
    google_calendar_colors: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def valid_google_calendar(self):
        self.google_calendar_id = self.google_calendar_id.strip()
        if not self.google_calendar_enabled:
            return self
        self.validate_calendar_access()
        self.validate_calendar_colors()
        return self

    def validate_calendar_colors(self) -> None:
        colors = self.google_calendar_colors
        if (
            not self.barbers
            or set(colors) != {barber.name for barber in self.barbers}
            or len(set(colors.values())) != len(colors)
            or any(value not in {str(i) for i in range(1, 12)} for value in colors.values())
        ):
            raise ValueError(
                "GOOGLE_CALENDAR_COLORS requiere un ID válido y distinto por barbero (1–11)"
            )

    def validate_calendar_access(self) -> None:
        """Validate the same destination and identity for probes and live dispatch."""
        self.validate_calendar_id()
        self.validate_service_account()

    def validate_calendar_id(self) -> None:
        if (
            not self.google_calendar_id
            or self.google_calendar_id.casefold() in {"primary", ".", ".."}
            or self.google_calendar_id.casefold().endswith(("@gmail.com", "@googlemail.com"))
            or "/" in self.google_calendar_id
            or len(self.google_calendar_id) > 1024
            or any(c.isspace() for c in self.google_calendar_id)
        ):
            raise ValueError("GOOGLE_CALENDAR_ID debe identificar un calendario dedicado")

    def validate_service_account(self) -> None:
        try:
            info = json.loads(self.google_service_account_json.get_secret_value())
            valid = (
                isinstance(info, dict)
                and info.get("type") == "service_account"
                and isinstance(info.get("client_email"), str)
                and info["client_email"].endswith(".gserviceaccount.com")
                and isinstance(info.get("private_key"), str)
                and "BEGIN PRIVATE KEY" in info["private_key"]
                and info.get("token_uri") == "https://oauth2.googleapis.com/token"
                and info.get("universe_domain", "googleapis.com") == "googleapis.com"
            )
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise ValueError(
                "GOOGLE_SERVICE_ACCOUNT_JSON no contiene una cuenta de servicio válida"
            )

    @field_validator("business_name")
    @classmethod
    def valid_business_name(cls, value):
        value = value.strip()
        if not value or any(ord(c) < 32 for c in value):
            raise ValueError("Nombre del negocio inválido")
        return value

    @field_validator("business_timezone")
    @classmethod
    def valid_timezone(cls, value):
        value = value.strip()
        if value:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("Usa una zona horaria IANA válida") from exc
        return value

    @field_validator("barbers")
    @classmethod
    def unique_barbers(cls, value):
        import unicodedata

        from app.identity import normalize_phone

        names = [
            "".join(
                c
                for c in unicodedata.normalize("NFD", b.name.casefold())
                if not unicodedata.combining(c)
            )
            for b in value
        ]
        phones = [normalize_phone(b.phone) for b in value if b.phone]
        if len(names) != len(set(names)) or len(phones) != len(set(phones)):
            raise ValueError("Barberos o teléfonos duplicados")
        return value


class Settings(CalendarSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore",
        hide_input_in_errors=True,
    )

    meta_app_secret: str
    meta_webhook_verify_token: str
    whatsapp_phone_number_id: str
    whatsapp_access_token: str

    openai_api_key: str
    openai_model: str = Field(min_length=1)

    redis_url: str = "redis://localhost:6379/0"
    database_url: str

    debounce_seconds: float = Field(default=2.5, ge=0, le=10)
    rate_limit_per_minute: int = Field(default=20, ge=1, le=300)
    inbound_limit_per_minute: int = Field(default=20, ge=1, le=300)
    max_pending_messages: int = Field(default=40, ge=2, le=300)
    global_ai_turns_per_minute: int = Field(default=60, ge=1, le=10000)
    booking_min_notice_minutes: int = Field(default=0, ge=0, le=43200)
    booking_max_advance_days: int | None = Field(default=None, ge=1, le=730)
    service_durations: dict[str, int] = Field(default_factory=dict)
    calendar_utc_migration_enabled: bool = False

    groq_api_key: str | None = None
    crm_webhook_url: str | None = None
    escalation_webhook_url: str | None = None
    owner_wa_id: str | None = None
    business_config_confirmed: bool = False
    services: dict[str, ServiceConfig] = Field(default_factory=dict)
    cancellation_notice_minutes: int | None = Field(default=None, ge=0, le=43200)
    automatic_notices_enabled: bool = False
    reminder_template_name: str = ""
    turn_template_name: str = ""
    appointment_template_name: str = ""
    support_template_name: str = ""
    notification_template_language: str = "es_MX"

    @model_validator(mode="after")
    def valid_booking_policy(self):
        for service, minutes in self.service_durations.items():
            if service not in self.services or minutes < 30 or minutes > 720 or minutes % 30:
                raise ValueError(
                    "Duraciones: servicio válido y múltiplos de 30, entre 30 y 720 minutos"
                )
        if (
            self.booking_max_advance_days is not None
            and self.booking_min_notice_minutes >= self.booking_max_advance_days * 1440
        ):
            raise ValueError("La anticipación mínima debe ser menor que la máxima")
        return self

    @field_validator("services")
    @classmethod
    def valid_services(cls, value):
        cleaned = {}
        seen = set()
        for name, service in value.items():
            name = " ".join(name.strip().split()).lower()
            key = normalized_name(name)
            if not key or len(name) > 80 or key in seen:
                raise ValueError("Servicios vacíos, duplicados o demasiado largos")
            seen.add(key)
            cleaned[name] = service
        return cleaned

    def business_missing_fields(self) -> list[str]:
        missing = []
        if not self.business_config_confirmed:
            missing.append("BUSINESS_CONFIG_CONFIRMED")
        if not self.barbers:
            missing.append("BARBERS")
        elif any(barber.hours is None for barber in self.barbers) or not any(
            windows for barber in self.barbers for windows in (barber.hours or {}).values()
        ):
            missing.append("BARBERS.hours")
        if not self.services:
            missing.append("SERVICES")
        if not self.business_timezone:
            missing.append("BUSINESS_TIMEZONE")
        if self.cancellation_notice_minutes is None:
            missing.append("CANCELLATION_NOTICE_MINUTES")
        return missing

    @field_validator(
        "meta_app_secret",
        "meta_webhook_verify_token",
        "whatsapp_phone_number_id",
        "whatsapp_access_token",
        "openai_api_key",
        "database_url",
        "redis_url",
    )
    @classmethod
    def required_values_not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("La variable requerida no puede estar vacía.")
        return value

    @field_validator("database_url")
    @classmethod
    def use_installed_postgres_driver(cls, value: str) -> str:
        for prefix in ("postgres://", "postgresql://"):
            if value.startswith(prefix):
                return "postgresql+psycopg://" + value[len(prefix) :]
        return value

    @field_validator("owner_wa_id")
    @classmethod
    def validate_staff_phone(cls, value: str | None) -> str | None:
        from app.identity import normalize_phone

        if value is None or not value.strip():
            return None
        if normalize_phone(value) is None:
            raise ValueError("Usa un número local de 10 dígitos o un número internacional válido.")
        return value.strip()

    @field_validator("openai_model")
    @classmethod
    def openai_model_must_be_real(cls, value: str) -> str:
        model = value.strip()
        if model.lower() in _PLACEHOLDER_MODELS:
            raise ValueError(
                "OPENAI_MODEL está vacío o es un placeholder. "
                "Configura un modelo real de OpenAI en OPENAI_MODEL."
            )
        return model


@lru_cache
def get_settings() -> Settings:
    return Settings()
