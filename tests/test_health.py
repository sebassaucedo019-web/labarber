from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from app import health


def test_readiness_checks_both_services_with_bounded_redis_timeout(monkeypatch):
    connection = MagicMock()
    factory = MagicMock(return_value=connection)
    session = MagicMock()
    monkeypatch.setattr(health.Redis, "from_url", factory)
    monkeypatch.setattr(health, "_worker_available", lambda redis: True)
    monkeypatch.setattr(health, "get_session", lambda: session)
    assert health.readiness() == {"status": "ok"}
    assert factory.call_args.kwargs["socket_timeout"] == 2
    connection.__enter__.return_value.ping.assert_called_once()
    session.__enter__.return_value.execute.assert_called_once()


@pytest.mark.parametrize(
    ("state", "age", "ready"),
    [("idle", 1, True), ("busy", 1, True), ("suspended", 1, False), ("idle", 600, False)],
)
def test_only_active_workers_for_the_configured_queue_count(monkeypatch, state, age, ready):
    worker = MagicMock(worker_ttl=420)
    worker.get_state.return_value = state
    worker.last_heartbeat = datetime.now(UTC) - timedelta(seconds=age)
    workers = MagicMock(return_value=[worker])
    monkeypatch.setattr(health.SimpleWorker, "all", workers)
    assert health._worker_available(MagicMock()) == ready
    assert workers.call_args.kwargs["queue"].name == "agente-whatsapp"


def test_no_worker_reports_unavailable_but_liveness_is_independent(monkeypatch):
    monkeypatch.setattr(health.Redis, "from_url", MagicMock())
    monkeypatch.setattr(health, "get_session", MagicMock())
    monkeypatch.setattr(health.SimpleWorker, "all", MagicMock(return_value=[]))
    response = health.readiness()
    assert response.status_code == 503
    assert b"worker_unavailable" in response.body
    assert health.health() == {"status": "ok"}


def test_readiness_reports_outage_without_exposing_details(monkeypatch):
    monkeypatch.setattr(health.Redis, "from_url", MagicMock(side_effect=RuntimeError("secret")))
    response = health.readiness()
    assert response.status_code == 503
    assert b"secret" not in response.body
    assert health.health() == {"status": "ok"}
