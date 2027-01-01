"""Google Calendar transport; fixed hosts, bounded requests and conditional writes."""

import json
from functools import lru_cache
from urllib.parse import quote

from app.config import CalendarSettings, get_settings, normalized_name

API = "https://www.googleapis.com/calendar/v3/calendars/"
SCOPE = "https://www.googleapis.com/auth/calendar.events"


class CalendarError(Exception):
    """Only a fixed error code is safe for logs; never retain response bodies/keys."""

    def __init__(self, code: str, retryable: bool = False):
        super().__init__(code)
        self.code = code
        self.retryable = retryable


class CalendarClient:
    def __init__(self, session):
        self.session = session

    def _request(self, method, url, *, allowed=(), **kwargs):
        from google.auth.exceptions import GoogleAuthError, TransportError
        from requests.exceptions import RequestException

        try:
            response = self.session.request(
                method,
                url,
                timeout=(5, 10),
                max_allowed_time=30,
                allow_redirects=False,
                **kwargs,
            )
        except (RequestException, TransportError):
            raise CalendarError("transport_error", retryable=True) from None
        except GoogleAuthError as error:
            raise CalendarError(
                "authentication_error", getattr(error, "retryable", False)
            ) from None
        status = response.status_code
        if 200 <= status < 300 or status in allowed:
            return response
        rate_limit = False
        if status == 403:
            try:
                rate_limit = any(
                    item.get("reason")
                    in {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded"}
                    for item in response.json().get("error", {}).get("errors", [])
                )
            except (ValueError, TypeError, AttributeError):
                pass
        raise CalendarError(
            f"http_{status}", rate_limit or status in {408, 409, 412, 429} or status >= 500
        )

    @staticmethod
    def _data(response):
        try:
            value = response.json()
            if isinstance(value, dict):
                return value
        except ValueError:
            pass
        raise CalendarError("invalid_response", retryable=True)

    def check_read_access(self, calendar_id):
        # Request collection metadata only, never read a customer's event for a probe.
        response = self._request(
            "GET",
            API + quote(calendar_id, safe="") + "/events",
            params={"maxResults": 1, "fields": "accessRole,timeZone,summary"},
        )
        data = self._data(response)
        if data.get("accessRole") not in (
            "reader",
            "writer",
            "writerWithoutPrivateAccess",
            "owner",
        ):
            raise CalendarError("calendar_read_permission_missing")
        return data

    def test_write_access(self, calendar_id):
        """Create and immediately delete a private event; only use on the dedicated calendar."""
        from datetime import UTC, datetime, timedelta
        from uuid import uuid4

        event_id = uuid4().hex
        today = datetime.now(UTC).date()
        body = {
            "id": event_id,
            "summary": "Prueba de conexión Red Level Barber",
            "description": "Evento temporal de comprobación del bot. No es una cita.",
            "start": {"date": today.isoformat()},
            "end": {"date": (today + timedelta(days=1)).isoformat()},
            "visibility": "private",
            "transparency": "transparent",
            "reminders": {"useDefault": False},
        }
        url = API + quote(calendar_id, safe="") + "/events"
        event_url = url + "/" + event_id
        params = {"sendUpdates": "none"}
        body["extendedProperties"] = {"private": {"red_level_probe": event_id}}
        created = False
        try:
            result = self._data(self._request("POST", url, json=body, params=params))
            if result.get("id") != event_id:
                raise CalendarError("test_event_identity_mismatch")
            created = True
            body = {**body, "summary": "Prueba de actualización Red Level Barber"}
            body.pop("id")
            updated = self._data(self._request("PUT", event_url, json=body, params=params))
            if updated.get("id") != event_id or updated.get("summary") != body["summary"]:
                raise CalendarError("test_event_update_failed")
        except CalendarError as error:
            # A timeout can follow a successful insert. Only clean up our own marker.
            if not created and error.retryable:
                probe = self._request("GET", event_url, allowed=(404, 410))
                if probe.status_code == 200:
                    remote = self._data(probe)
                    marker = remote.get("extendedProperties", {}).get("private", {})
                    created = (
                        remote.get("id") == event_id and marker.get("red_level_probe") == event_id
                    )
            raise
        finally:
            if created:
                try:
                    self._request("DELETE", event_url, params=params, allowed=(410,))
                except CalendarError:
                    raise CalendarError("test_event_cleanup_failed") from None
        return event_id

    def apply(self, *, calendar_id, event_id, revision, operation, payload):
        collection = API + quote(calendar_id, safe="") + "/events"
        url = collection + "/" + quote(event_id, safe="")
        response = self._request("GET", url, allowed=(404, 410))
        deleting = operation == "delete"
        if response.status_code in (404, 410):
            if deleting:
                # An inaccessible calendar can also return 404; don't report success then.
                self.check_read_access(calendar_id)
                return
            if response.status_code == 410:
                raise CalendarError("remote_event_deleted")
            body = dict(payload)
            body["id"] = event_id
            body["extendedProperties"] = {
                "private": {"bot_event": event_id, "bot_revision": str(revision)}
            }
            # A conflict/timeout is retried with this same persisted ID.
            self._request("POST", collection, json=body, params={"sendUpdates": "none"})
            return
        current = self._data(response)
        if current.get("status") == "cancelled":
            if deleting:
                return
            raise CalendarError("remote_event_deleted")
        private = current.get("extendedProperties", {}).get("private", {})
        if private.get("bot_event") != event_id:
            raise CalendarError("remote_identity_mismatch")
        version = private.get("bot_revision", "")
        if (
            not isinstance(version, str)
            or not version.isascii()
            or not version.isdecimal()
            or len(version) > 19
        ):
            raise CalendarError("remote_revision_invalid")
        if int(version) > revision or (int(version) == revision and not deleting):
            return  # An earlier lease must not overwrite a later change.
        etag = current.get("etag")
        if not isinstance(etag, str) or not etag:
            raise CalendarError("missing_etag")
        if deleting:
            response = self._request(
                "DELETE",
                url,
                headers={"If-Match": etag},
                params={"sendUpdates": "none"},
                allowed=(404, 410),
            )
            if response.status_code == 404:
                self.check_read_access(calendar_id)
            return
        body = dict(payload)
        body["extendedProperties"] = {
            "private": {"bot_event": event_id, "bot_revision": str(revision)}
        }
        self._request(
            "PUT", url, json=body, headers={"If-Match": etag}, params={"sendUpdates": "none"}
        )


def _create_client(settings: CalendarSettings) -> CalendarClient:
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2.service_account import Credentials

    try:
        settings.validate_calendar_access()
    except ValueError:
        raise CalendarError("calendar_configuration_invalid") from None
    try:
        credentials = Credentials.from_service_account_info(
            json.loads(settings.google_service_account_json.get_secret_value()), scopes=[SCOPE]
        )
        session = AuthorizedSession(credentials, max_refresh_attempts=1, refresh_timeout=10)
    except Exception:
        raise CalendarError("credentials_invalid") from None
    return CalendarClient(session)


def _inspect_destination(client, settings, *, writing):
    metadata = client.check_read_access(settings.google_calendar_id)
    role = metadata["accessRole"]
    zone = settings.business_timezone
    title = normalized_name(metadata.get("summary") or "")
    matches = normalized_name(settings.business_name) == title
    if writing and role not in ("writer", "owner"):
        raise CalendarError("calendar_private_write_permission_missing")
    if writing and not matches:
        raise CalendarError("calendar_name_mismatch")
    return {
        "read_access": True,
        "write_access": "not_tested",
        "role": role,
        "name_matches_business": matches,
        "timezone_matches": metadata.get("timeZone") == zone if zone else None,
    }


@lru_cache
def get_client() -> CalendarClient:
    settings = get_settings()
    if not settings.google_calendar_enabled:
        raise CalendarError("disabled")
    client = _create_client(settings)
    try:
        # Check the target before the first export, not on every idle poll.
        _inspect_destination(client, settings, writing=True)
    except Exception:
        client.session.close()
        raise
    return client


def check_access(*, write: bool) -> dict:
    """Probe Calendar independently of the bot, database and local .env."""
    settings = CalendarSettings()
    calendar_id = settings.google_calendar_id
    client = _create_client(settings)
    try:
        result = _inspect_destination(client, settings, writing=write)
        if write:
            client.test_write_access(calendar_id)
            result.update(write_access=True, update_access=True, test_event_deleted=True)
        return result
    finally:
        client.session.close()
