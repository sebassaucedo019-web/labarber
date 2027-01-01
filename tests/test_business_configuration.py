import json
import os
from datetime import datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from pydantic import ValidationError
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app import business, health, notifications, scheduling, staff
from app.agent import tools
from app.agent.agent import _build_system_prompt
from app.agent.deps import BotDeps
from app.config import Settings, get_settings
from app.queue import tasks
from app.store.calendar_time import to_utc
from app.store.models import Appointment, Base, PendingAction

NOW = datetime(2026, 11, 8, 9)
CLIENT = "526145555555"


@pytest.fixture
def database(monkeypatch):
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(tools, "_now", lambda: NOW)
    with Session(engine, expire_on_commit=False) as session:
        yield session
    engine.dispose()


def env(monkeypatch, **values):
    for name, value in values.items():
        monkeypatch.setenv(name, value if isinstance(value, str) else json.dumps(value))
    get_settings.cache_clear()


def ctx(session, message="Quiero reservar"):
    return SimpleNamespace(deps=BotDeps(wa_id=CLIENT, db=session, user_message=message))


def test_empty_roster_never_activates_legacy_contacts(monkeypatch):
    env(monkeypatch, BARBERS=[], BARBER_OBED_WA_ID="6142222222")
    assert staff.roster() == []
    assert staff.scope("6142222222") is None
    assert not business.ready()


@pytest.mark.parametrize(
    "values",
    [
        {"BUSINESS_CONFIG_CONFIRMED": "false"},
        {"BARBERS": []},
        {"SERVICES": {}},
        {"BUSINESS_TIMEZONE": ""},
        {"BARBERS": [{"name": "Nuevo"}]},
        {"BARBERS": [{"name": "Nuevo", "hours": {}}]},
        {"BARBERS": [{"name": "Nuevo", "hours": {"0": []}}]},
    ],
)
def test_incomplete_business_cannot_offer_or_mutate(database, monkeypatch, values):
    env(monkeypatch, **values)
    context = ctx(database)
    assert (
        tools.agendar(context, "2026-11-09 17:00", "corte normal", "Ana", "Obed")
        == business.SETUP_REPLY
    )
    assert tools.consultar_disponibilidad(context, "2026-11-09", "Obed") == business.SETUP_REPLY
    assert tools.cancelar_cita(context, "2026-11-09 17:00") == business.SETUP_REPLY
    assert database.scalar(select(Appointment)) is None
    assert database.scalar(select(PendingAction)) is None
    model = Mock(side_effect=AssertionError("Must not call AI"))
    monkeypatch.setattr(tasks, "classify_message", model)
    assert tasks._run_agent(database, CLIENT, "Hola") == business.SETUP_REPLY
    model.assert_not_called()


def test_paused_business_does_not_replay_cached_booking_or_send_notices(monkeypatch, fake_redis):
    env(monkeypatch, BUSINESS_CONFIG_CONFIRMED="false")
    fake_redis.rpush(f"batch:{CLIENT}", "Confirmo")
    fake_redis.set(f"reply:{CLIENT}", "Cita confirmada a precio anterior")
    monkeypatch.setattr(tasks.time, "sleep", lambda _: None)
    monkeypatch.setattr(tasks, "get_session", MagicMock())
    monkeypatch.setattr(tasks, "_log_message_safely", Mock())
    sent = Mock(return_value=True)
    monkeypatch.setattr(tasks, "send_text", sent)
    tasks.process_wa_id(CLIENT)
    sent.assert_called_once_with(CLIENT, business.SETUP_REPLY)
    claim = Mock(side_effect=AssertionError("Must not drain old notifications"))
    monkeypatch.setattr(notifications, "claim_notification", claim)
    assert notifications.dispatch_pending() == 0
    claim.assert_not_called()


def test_empty_business_readiness_is_distinct_from_liveness(monkeypatch):
    env(monkeypatch, SERVICES={})
    monkeypatch.setattr(health.Redis, "from_url", MagicMock())
    monkeypatch.setattr(health, "get_session", MagicMock())
    response = health.readiness()
    assert response.status_code == 503
    assert json.loads(response.body) == {"status": "configuration_pending"}
    assert health.health() == {"status": "ok"}


@pytest.mark.parametrize(
    "values",
    [
        {"BUSINESS_TIMEZONE": "Not/A_Zone"},
        {"SERVICES": {"fade": {"price_mxn": -1, "duration_minutes": 30}}},
        {"SERVICES": {"fade": {"price_mxn": "NaN", "duration_minutes": 30}}},
        {"SERVICES": {"fade": {"price_mxn": 10, "duration_minutes": 0}}},
        {"SERVICES": {"fade": {"price_mxn": 10, "duration_minutes": 15}}},
        {
            "SERVICES": {
                "corte": {"price_mxn": 10, "duration_minutes": 30},
                "Córte": {"price_mxn": 20, "duration_minutes": 30},
            }
        },
        {"BUSINESS_NAME": "   "},
    ],
)
def test_invalid_business_values_rejected(monkeypatch, values):
    env(monkeypatch, **values)
    with pytest.raises(ValidationError):
        get_settings()


def test_explicit_new_catalog_and_evening_hours_replace_old_defaults(database, monkeypatch):
    env(
        monkeypatch,
        SERVICES={"Fade premium": {"price_mxn": "245.50", "duration_minutes": 60}},
        BARBERS=[{"name": "Leo", "hours": {"0": [[1200, 1380]]}}],
    )
    assert tools._service_key(" FÁDE  PREMIUM ") == "fade premium"
    assert tools._service_key("corte normal") is None
    assert not staff.working_slot("Leo", datetime(2026, 11, 9, 10))
    assert staff.working_slot("Leo", datetime(2026, 11, 9, 21), 60)
    reply = tools.agendar(ctx(database), "2026-11-09 21:00", "fade premium", "Ana", "Leo")
    assert "$245.50" in reply and "¿Confirmas?" in reply
    reply = tools.agendar(ctx(database, "sí"), "2026-11-09 21:00", "fade premium", "Ana", "Leo")
    assert "Cita confirmada" in reply
    row = database.scalar(select(Appointment))
    assert row.duration_minutes == 60 and row.price_mxn == Decimal("245.50")
    assert "21:30" not in tools.consultar_disponibilidad(
        ctx(database), "2026-11-09", "Leo", "fade premium"
    )
    prompt = _build_system_prompt()
    assert "fade premium: $245.50" in prompt
    assert "Catálogo confirmado" in prompt


def test_price_change_requires_new_confirmation_and_preserves_agreed_price(database, monkeypatch):
    request = ("2026-11-09 17:00", "corte normal", "Ana", "Obed")
    assert "¿Confirmas?" in tools.agendar(ctx(database), *request)
    catalog = json.loads(os.environ["SERVICES"])
    catalog["corte normal"]["price_mxn"] = 180
    env(monkeypatch, SERVICES=catalog)
    reply = tools.agendar(ctx(database, "sí"), *request)
    assert "$180" in reply and "¿Confirmas?" in reply
    assert database.scalar(select(Appointment)) is None
    assert "Cita confirmada" in tools.agendar(ctx(database, "sí"), *request)
    row = database.scalar(select(Appointment))
    catalog["corte normal"]["price_mxn"] = 300
    env(monkeypatch, SERVICES=catalog)
    assert "$180" in tools._format_appointment(row) and "$300" not in tools._format_appointment(row)


def test_configured_cancellation_policy_replaces_three_hours(database, monkeypatch):
    env(monkeypatch, CANCELLATION_NOTICE_MINUTES="60")
    row = Appointment(
        wa_id=CLIENT,
        customer_name="Ana",
        service="corte normal",
        barber="Obed",
        starts_at=datetime(2026, 11, 8, 11),
        duration_minutes=30,
    )
    database.add(row)
    database.commit()
    assert "¿Confirmas?" in tools.cancelar_cita(ctx(database), "2026-11-08 11:00")
    assert "cancelada correctamente" in tools.cancelar_cita(ctx(database, "sí"), "2026-11-08 11:00")
    assert row.status == "cancelled"


def test_configured_timezone_roundtrip_stores_utc(database, monkeypatch):
    env(monkeypatch, BUSINESS_TIMEZONE="Asia/Tokyo")
    local = datetime(2026, 11, 9, 17)
    database.add(
        Appointment(
            wa_id=CLIENT,
            customer_name="Ana",
            service="corte normal",
            barber="Obed",
            starts_at=local,
        )
    )
    database.commit()
    raw = database.execute(text("SELECT starts_at FROM appointments")).scalar_one()
    assert datetime.fromisoformat(raw) == datetime(2026, 11, 9, 8)
    database.expire_all()
    assert database.scalar(select(Appointment)).starts_at == local
    assert to_utc(local) == datetime(2026, 11, 9, 8)


@pytest.mark.parametrize("at", [datetime(2026, 3, 8, 2, 30), datetime(2026, 11, 1, 1, 30)])
def test_dst_nonexistent_and_ambiguous_slots_are_not_offered(monkeypatch, at):
    env(monkeypatch, BUSINESS_TIMEZONE="America/New_York")
    assert "ambigua" in scheduling.booking_time_error(at, datetime(2026, 1, 1))


@pytest.mark.parametrize("duration", [60, 120])
def test_dst_transition_checks_whole_appointment(database, monkeypatch, duration):
    env(
        monkeypatch,
        BUSINESS_TIMEZONE="America/New_York",
        SERVICES={"corte nocturno": {"price_mxn": 100, "duration_minutes": duration}},
        BARBERS=[{"name": "Leo", "hours": {"6": [[0, 240]]}}],
    )
    now = datetime(2026, 3, 7, 12)
    monkeypatch.setattr(tools, "_now", lambda: now)
    # 01:30 exists, but a 60-minute interval ends in the missing hour;
    # a 120-minute interval crosses it and changes the elapsed duration.
    slots = scheduling.available_times(database, "Leo", datetime(2026, 3, 8).date(), now, duration)
    assert datetime(2026, 3, 8, 1, 30) not in slots
    reply = tools.agendar(ctx(database), "2026-03-08 01:30", "corte nocturno", "Ana", "Leo")
    assert "cambio de horario" in reply
    assert database.scalar(select(PendingAction)) is None
    assert database.scalar(select(Appointment)) is None


@pytest.mark.parametrize("day", [datetime(2026, 3, 8), datetime(2026, 11, 1)])
def test_midnight_dst_does_not_break_whole_day_availability(database, monkeypatch, day):
    env(
        monkeypatch,
        BUSINESS_TIMEZONE="America/Havana",
        BARBERS=[{"name": "Leo", "hours": {"6": [[540, 660]]}}],
    )
    slots = scheduling.available_times(database, "Leo", day.date(), datetime(2026, 1, 1))
    assert slots == [day.replace(hour=h, minute=m) for h in (9, 10) for m in (0, 30)]


def test_defaults_do_not_claim_business_is_configured(monkeypatch):
    for field in (
        "BUSINESS_CONFIG_CONFIRMED",
        "BARBERS",
        "SERVICES",
        "BUSINESS_TIMEZONE",
        "CANCELLATION_NOTICE_MINUTES",
    ):
        monkeypatch.delenv(field, raising=False)
    settings = Settings(_env_file=None)
    assert not settings.business_config_confirmed
    assert settings.barbers == [] and settings.services == {}
    assert len(settings.business_missing_fields()) == 5
