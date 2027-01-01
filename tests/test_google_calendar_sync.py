import json
import sys
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest
from requests.exceptions import ReadTimeout
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import google_calendar_client as transport
from app import google_calendar_sync as sync
from app.config import get_settings
from app.google_calendar_client import CalendarClient, CalendarError
from app.store.models import Appointment, Base, CalendarLink, CalendarOutbox

CALENDAR_ID = "red-level-test-calendar@example.test"
SERVICE_ACCOUNT = {
    "type": "service_account",
    "project_id": "red-level-test",
    "private_key_id": "private-key-id",
    "private_key": "-----BEGIN PRIVATE KEY-----\ntest\n-----END PRIVATE KEY-----",
    "client_email": "calendar-bot@red-level-test.iam.gserviceaccount.com",
    "token_uri": "https://oauth2.googleapis.com/token",
}


def configure_calendar(monkeypatch):
    monkeypatch.setenv("GOOGLE_CALENDAR_ENABLED", "true")
    monkeypatch.setenv("GOOGLE_CALENDAR_ID", CALENDAR_ID)
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", json.dumps(SERVICE_ACCOUNT))
    monkeypatch.setenv(
        "GOOGLE_CALENDAR_COLORS", json.dumps({"Obed": "1", "Jesús": "2", "Yadier": "3"})
    )
    get_settings.cache_clear()


@pytest.mark.parametrize("write", [False, True])
def test_cli_can_check_access_before_enabling_dispatch(monkeypatch, capsys, write):
    configure_calendar(monkeypatch)
    monkeypatch.setenv("GOOGLE_CALENDAR_ENABLED", "false")
    monkeypatch.setenv("GOOGLE_CALENDAR_COLORS", "{}")
    monkeypatch.setenv("BARBERS", "[]")
    client = MagicMock()
    client.check_read_access.return_value = {
        "accessRole": "writer",
        "summary": "Red Level Barber",
        "timeZone": "America/Chihuahua",
    }
    monkeypatch.setattr(transport, "_create_client", lambda settings: client)
    monkeypatch.setattr(sys, "argv", ["calendar", "--test-write" if write else "--check-read"])
    sync.main()
    output = json.loads(capsys.readouterr().out)
    assert output["read_access"] is True
    assert output["role"] == "writer"
    assert output["name_matches_business"] is True
    assert output["timezone_matches"] is True
    client.check_read_access.assert_called_once_with(CALENDAR_ID)
    assert client.test_write_access.call_count == int(write)
    client.session.close.assert_called_once()
    assert sync.dispatch_pending() == 0


@pytest.mark.parametrize(
    "calendar_id", ["", "primary", "PRIMARY", "..", "test@gmail.com", "https://example.test"]
)
def test_disabled_probe_still_requires_dedicated_calendar(monkeypatch, calendar_id):
    configure_calendar(monkeypatch)
    monkeypatch.setenv("GOOGLE_CALENDAR_ENABLED", "false")
    monkeypatch.setenv("GOOGLE_CALENDAR_ID", calendar_id)
    with pytest.raises(CalendarError, match="calendar_configuration_invalid"):
        transport.check_access(write=True)


def test_disabled_probe_checks_service_account_destination(monkeypatch):
    configure_calendar(monkeypatch)
    monkeypatch.setenv("GOOGLE_CALENDAR_ENABLED", "false")
    info = {**SERVICE_ACCOUNT, "token_uri": "https://example.test/token"}
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", json.dumps(info))
    with pytest.raises(CalendarError, match="calendar_configuration_invalid"):
        transport.check_access(write=True)


@pytest.fixture
def database(tmp_path, monkeypatch):
    configure_calendar(monkeypatch)
    engine = create_engine(f"sqlite:///{tmp_path / 'calendar.db'}")
    Base.metadata.create_all(engine)

    def factory():
        return Session(engine, expire_on_commit=False)

    monkeypatch.setattr(sync, "get_session", factory)
    monkeypatch.setattr(sync, "_now", lambda: datetime(2026, 11, 9, 12))
    with factory() as session:
        row = Appointment(
            wa_id="526144444444",
            customer_name="Ana",
            service="corte normal",
            barber="Obed",
            starts_at=datetime(2026, 11, 10, 13),
            duration_minutes=60,
        )
        session.add(row)
        session.commit()
        yield session, row
    engine.dispose()
    get_settings.cache_clear()


def test_calendar_setup_does_not_use_other_secrets_or_dotenv(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("GOOGLE_CALENDAR_ID=legacy@example.test")
    for key in ("DATABASE_URL", "META_APP_SECRET", "OPENAI_API_KEY", "GOOGLE_CALENDAR_ID"):
        monkeypatch.delenv(key)
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "private-placeholder")
    monkeypatch.setenv("BARBERS", "[]")
    monkeypatch.setattr(sys, "argv", ["calendar", "--check-config"])
    with pytest.raises(SystemExit) as failure:
        sync.main()
    assert failure.value.code == 1
    printed = capsys.readouterr().out
    report = json.loads(printed)
    assert "GOOGLE_CALENDAR_ID" in report["pending"]
    assert "GOOGLE_SERVICE_ACCOUNT_JSON" in report["pending"]
    assert report["google_access"] == "not_tested"
    assert "private-placeholder" not in printed
    assert "legacy" not in printed


def test_preflight_offline_checks_distinct_colors(monkeypatch):
    configure_calendar(monkeypatch)
    monkeypatch.setenv("GOOGLE_CALENDAR_ENABLED", "false")
    assert sync.calendar_configuration()["configured"]
    monkeypatch.setenv("GOOGLE_CALENDAR_COLORS", '{"Obed":"1","Jesús":"1","Yadier":"2"}')
    assert sync.calendar_configuration()["pending"] == ["GOOGLE_CALENDAR_COLORS"]


@pytest.mark.parametrize(
    ("role", "title", "code"),
    [
        ("reader", "Red Level Barber", "calendar_private_write_permission_missing"),
        ("writer", "Otro negocio", "calendar_name_mismatch"),
    ],
)
def test_wrong_calendar_or_permissions_never_write(monkeypatch, role, title, code):
    configure_calendar(monkeypatch)
    client = MagicMock()
    client.check_read_access.return_value = {
        "accessRole": role,
        "summary": title,
        "timeZone": "Etc/UTC",
    }
    monkeypatch.setattr(transport, "_create_client", lambda settings: client)
    assert transport.check_access(write=False)["timezone_matches"] is False
    with pytest.raises(CalendarError, match=code):
        transport.check_access(write=True)
    transport.get_client.cache_clear()
    with pytest.raises(CalendarError, match=code):
        transport.get_client()
    client.test_write_access.assert_not_called()
    client.apply.assert_not_called()


def test_calendar_read_requests_metadata_only():
    session = FakeSession([Response(200, {"accessRole": "reader"})])
    assert CalendarClient(session).check_read_access(CALENDAR_ID)["accessRole"] == "reader"
    assert session.calls[0][2]["params"]["fields"] == "accessRole,timeZone,summary"


def test_probe_cleans_up_after_update_error():
    class UpdateFailure(FakeSession):
        def request(self, method, url, **kwargs):
            if method == "POST":
                self.responses.append(Response(201, {"id": kwargs["json"]["id"]}))
            else:
                self.responses.append(Response(403 if method == "PUT" else 204))
            return super().request(method, url, **kwargs)

    session = UpdateFailure([])
    with pytest.raises(CalendarError, match="http_403"):
        CalendarClient(session).test_write_access(CALENDAR_ID)
    assert [call[0] for call in session.calls] == ["POST", "PUT", "DELETE"]


@pytest.mark.parametrize("ours", [True, False])
def test_probe_does_not_delete_another_event_after_timeout(ours):
    class Timeout(FakeSession):
        def request(self, method, url, **kwargs):
            if method == "POST":
                self.event = kwargs["json"]
                self.responses.append(ReadTimeout())
            elif method == "GET":
                self.responses.append(Response(200, self.event if ours else {"id": "other"}))
            else:
                self.responses.append(Response(204))
            return super().request(method, url, **kwargs)

    session = Timeout([])
    with pytest.raises(CalendarError, match="transport_error"):
        CalendarClient(session).test_write_access(CALENDAR_ID)
    assert ("DELETE" in [call[0] for call in session.calls]) is ours


def test_appointment_snapshots_and_stable_event_id(database):
    session, row = database
    sync.stage_appointment(session, row)
    session.commit()
    link = session.get(CalendarLink, row.id)
    jobs = session.scalars(select(CalendarOutbox).order_by(CalendarOutbox.id)).all()
    assert link.calendar_id == CALENDAR_ID
    assert len(link.event_id) == 32
    assert jobs[0].operation == "upsert"
    assert jobs[0].event_id == link.event_id
    assert json.loads(jobs[0].payload)["colorId"] == "1"
    assert "526144444444" not in jobs[0].payload

    sync.stage_appointment(session, row)
    session.commit()
    assert session.query(CalendarOutbox).count() == 1

    row.starts_at += timedelta(hours=1)
    row.barber = "Jesús"
    sync.stage_appointment(session, row)
    session.commit()
    row.status = "cancelled"
    sync.stage_appointment(session, row)
    session.commit()
    jobs = session.scalars(select(CalendarOutbox).order_by(CalendarOutbox.id)).all()
    assert [job.operation for job in jobs] == ["upsert", "upsert", "delete"]
    assert {job.event_id for job in jobs} == {link.event_id}
    assert json.loads(jobs[1].payload)["colorId"] == "2"
    assert json.loads(jobs[2].payload) == {}


def test_outbox_orders_changes_and_releases_next_after_sync(database):
    session, row = database
    sync.stage_appointment(session, row)
    session.commit()
    first = session.scalar(select(CalendarOutbox))
    row.starts_at += timedelta(hours=1)
    sync.stage_appointment(session, row)
    session.commit()
    first_delivery = sync.claim_event()
    assert first_delivery.id == first.id
    assert sync.claim_event() is None
    assert sync.finish_event(first_delivery)
    second_delivery = sync.claim_event()
    assert second_delivery.id != first_delivery.id
    assert sync.finish_event(second_delivery)
    assert session.scalars(select(CalendarOutbox.status).order_by(CalendarOutbox.id)).all() == [
        "synced",
        "synced",
    ]


def test_permanent_failure_blocks_newer_change_until_operator_retry(database):
    session, row = database
    sync.stage_appointment(session, row)
    session.commit()
    row.starts_at += timedelta(hours=1)
    sync.stage_appointment(session, row)
    session.commit()

    delivery = sync.claim_event()
    assert delivery is not None
    assert sync.finish_event(delivery, CalendarError("permission_denied"))
    assert (
        session.scalar(select(CalendarOutbox.status).where(CalendarOutbox.id == delivery.id))
        == "failed"
    )
    assert sync.claim_event() is None


def test_rollback_keeps_calendar_outbox_atomic_with_appointment_change(database):
    session, row = database
    sync.stage_appointment(session, row)
    session.rollback()
    assert session.scalar(select(CalendarLink.appointment_id)) is None
    assert session.scalar(select(CalendarOutbox.id)) is None


class Response:
    def __init__(self, status, body=None):
        self.status_code = status
        self._body = body or {}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def test_insert_timeout_retry_uses_same_id_without_duplicate():
    event_id = "a" * 32
    payload = {"summary": "Ana", "start": {}, "end": {}}
    fake = FakeSession(
        [
            Response(404),
            ReadTimeout("request timed out"),
            Response(
                200,
                {
                    "id": event_id,
                    "status": "confirmed",
                    "etag": '"v1"',
                    "extendedProperties": {"private": {"bot_event": event_id, "bot_revision": "7"}},
                },
            ),
        ]
    )
    client = CalendarClient(fake)
    args = dict(
        calendar_id=CALENDAR_ID,
        event_id=event_id,
        revision=7,
        operation="upsert",
        payload=payload,
    )
    with pytest.raises(CalendarError) as failure:
        client.apply(**args)
    assert failure.value.retryable
    client.apply(**args)
    assert [call[0] for call in fake.calls] == ["GET", "POST", "GET"]
    inserted = fake.calls[1][2]["json"]
    assert inserted["id"] == event_id
    assert inserted["extendedProperties"]["private"]["bot_revision"] == "7"
    assert fake.calls[1][2]["params"] == {"sendUpdates": "none"}


def test_update_and_cancel_use_etag_and_suppress_guest_emails():
    event_id = "b" * 32
    current = {
        "id": event_id,
        "status": "confirmed",
        "etag": '"v9"',
        "extendedProperties": {"private": {"bot_event": event_id, "bot_revision": "8"}},
    }
    fake = FakeSession(
        [Response(200, current), Response(200), Response(200, current), Response(204)]
    )
    client = CalendarClient(fake)
    client.apply(
        calendar_id=CALENDAR_ID,
        event_id=event_id,
        revision=9,
        operation="upsert",
        payload={"summary": "updated", "start": {}, "end": {}},
    )
    client.apply(
        calendar_id=CALENDAR_ID, event_id=event_id, revision=10, operation="delete", payload={}
    )
    assert [call[0] for call in fake.calls] == ["GET", "PUT", "GET", "DELETE"]
    assert fake.calls[1][2]["headers"] == {"If-Match": '"v9"'}
    assert fake.calls[3][2]["headers"] == {"If-Match": '"v9"'}
    assert all(
        call[2]["params"] == {"sendUpdates": "none"} for call in (fake.calls[1], fake.calls[3])
    )


def test_old_lease_cannot_overwrite_newer_calendar_revision():
    event_id = "c" * 32
    fake = FakeSession(
        [
            Response(
                200,
                {
                    "id": event_id,
                    "etag": '"newer"',
                    "extendedProperties": {
                        "private": {"bot_event": event_id, "bot_revision": "20"}
                    },
                },
            )
        ]
    )
    CalendarClient(fake).apply(
        calendar_id=CALENDAR_ID,
        event_id=event_id,
        revision=19,
        operation="upsert",
        payload={"summary": "stale"},
    )
    assert len(fake.calls) == 1


def test_unrecognized_event_identity_fails_closed():
    fake = FakeSession(
        [
            Response(
                200,
                {
                    "id": "not-the-bot-event",
                    "etag": '"v1"',
                    "extendedProperties": {"private": {"bot_event": "someone-else"}},
                },
            )
        ]
    )
    with pytest.raises(CalendarError, match="remote_identity_mismatch"):
        CalendarClient(fake).apply(
            calendar_id=CALENDAR_ID,
            event_id="d" * 32,
            revision=1,
            operation="delete",
            payload={},
        )
    assert len(fake.calls) == 1


def test_temporary_write_check_creates_private_event_and_deletes_it(monkeypatch):
    configure_calendar(monkeypatch)

    class WriteCheckSession(FakeSession):
        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            if method == "POST":
                return Response(201, {"id": kwargs["json"]["id"]})
            if method == "PUT":
                return Response(200, {"id": url.rsplit("/", 1)[1], **kwargs["json"]})
            return Response(204)

    created = WriteCheckSession([])
    event_id = CalendarClient(created).test_write_access(CALENDAR_ID)
    assert len(event_id) == 32
    assert [call[0] for call in created.calls] == ["POST", "PUT", "DELETE"]
    event = created.calls[0][2]["json"]
    assert event["id"] == event_id
    assert event["visibility"] == "private"
    assert event["transparency"] == "transparent"
    assert created.calls[1][1].endswith(event_id)
    assert created.calls[2][1].endswith(event_id)
    assert all(call[2]["params"]["sendUpdates"] == "none" for call in created.calls)
    get_settings.cache_clear()
