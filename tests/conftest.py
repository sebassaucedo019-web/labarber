import json
import os

import fakeredis
import pytest

_TEST_ENV = {
    "META_APP_SECRET": "test-secret",
    "META_WEBHOOK_VERIFY_TOKEN": "test-verify-token",
    "WHATSAPP_PHONE_NUMBER_ID": "123456789",
    "WHATSAPP_ACCESS_TOKEN": "test-token",
    "OPENAI_API_KEY": "sk-test",
    "OPENAI_MODEL": "gpt-4o-mini",
    "DATABASE_URL": "sqlite:///:memory:",
    "OWNER_WA_ID": "",
    "BARBER_OBED_WA_ID": "",
    "BARBER_JESUS_WA_ID": "",
    "BARBER_YADIER_WA_ID": "",
    "ESCALATION_WEBHOOK_URL": "",
    "BARBERS": json.dumps(
        [
            {"name": name, "phone": "", "hours": {str(i): [[540, 1200]] for i in range(7)}}
            for name in ("Obed", "Jesús", "Yadier")
        ]
    ),
    "BUSINESS_CONFIG_CONFIRMED": "true",
    "BUSINESS_TIMEZONE": "America/Chihuahua",
    "CANCELLATION_NOTICE_MINUTES": "180",
    "SERVICES": json.dumps(
        {
            name: {"price_mxn": price, "duration_minutes": 30}
            for name, price in {
                "corte normal": 120,
                "corte clásico": 150,
                "barba y corte": 200,
                "servicio completo": 300,
            }.items()
        }
    ),
    "AUTOMATIC_NOTICES_ENABLED": "false",
    "REMINDER_TEMPLATE_NAME": "",
    "TURN_TEMPLATE_NAME": "",
    "APPOINTMENT_TEMPLATE_NAME": "",
    "SUPPORT_TEMPLATE_NAME": "",
    "SERVICE_DURATIONS": "{}",
    "BOOKING_MIN_NOTICE_MINUTES": "0",
    "INBOUND_LIMIT_PER_MINUTE": "20",
    "MAX_PENDING_MESSAGES": "40",
    "GLOBAL_AI_TURNS_PER_MINUTE": "60",
    "CALENDAR_UTC_MIGRATION_ENABLED": "false",
    "GOOGLE_CALENDAR_ENABLED": "false",
    "GOOGLE_CALENDAR_ID": "",
    "GOOGLE_SERVICE_ACCOUNT_JSON": "",
    "GOOGLE_CALENDAR_COLORS": "{}",
}


def set_test_env(monkeypatch, name, value):
    """Migrate historical test identities to the explicit BARBERS configuration."""
    names = {
        "BARBER_OBED_WA_ID": "Obed",
        "BARBER_JESUS_WA_ID": "Jesús",
        "BARBER_YADIER_WA_ID": "Yadier",
    }
    if name not in names:
        monkeypatch.setenv(name, value)
        return
    roster = json.loads(os.environ["BARBERS"])
    for entry in roster:
        if entry["name"] == names[name]:
            entry["phone"] = value
    monkeypatch.setenv("BARBERS", json.dumps(roster))


def pytest_configure(config: pytest.Config) -> None:
    """Fija env de prueba antes de importar el agente (evita leer un placeholder local)."""
    for key, value in _TEST_ENV.items():
        os.environ[key] = value

    from app.config import Settings

    # Do not mix local business credentials or integrations into any test run.
    Settings.model_config["env_file"] = None


@pytest.fixture(scope="session", autouse=True)
def _close_worker_loop():
    yield
    from app.queue.tasks import close_async_runner

    close_async_runner()


@pytest.fixture(autouse=True)
def _required_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in _TEST_ENV.items():
        monkeypatch.setenv(key, value)

    from app.config import get_settings

    get_settings.cache_clear()


@pytest.fixture(autouse=True)
def _no_live_http(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx
    import requests
    from pydantic_ai import models

    def blocked(*args, **kwargs):
        raise AssertionError("Las pruebas no deben hacer llamadas HTTP reales")

    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", blocked)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", blocked)
    monkeypatch.setattr(requests.sessions.Session, "request", blocked)
    monkeypatch.setattr(models, "ALLOW_MODEL_REQUESTS", False)


@pytest.fixture
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> fakeredis.FakeStrictRedis:
    client = fakeredis.FakeStrictRedis(decode_responses=True)
    monkeypatch.setattr("app.store.redis_store._client", client)
    return client
