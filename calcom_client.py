"""Thin wrapper around the cal.com v2 REST API.

Only the endpoints needed by the scheduling assistant are implemented:
  - whoami / event types        (discover what can be booked)
  - slots                       (find available times)
  - bookings list/create/cancel/reschedule

Each cal.com v2 endpoint is pinned to a specific ``cal-api-version``; omitting
or using the wrong value silently routes to an older endpoint, so the versions
are set explicitly per call.
"""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import quote

import requests
from dotenv import load_dotenv

load_dotenv()  # ensure CALCOM_DEBUG from .env is visible regardless of import order

logger = logging.getLogger("calcom")
if os.getenv("CALCOM_DEBUG", "").lower() in {"1", "true", "yes"}:
    logging.basicConfig(level=logging.INFO)
    logger.setLevel(logging.INFO)

# Per-endpoint API versions (see cal.com v2 docs).
V_BOOKINGS = "2024-08-13"
V_SLOTS = "2024-09-04"
V_EVENT_TYPES = "2024-06-14"
V_ME = "2024-08-13"
V_CALENDARS = "2024-08-13"


class CalComError(RuntimeError):
    """Raised when the cal.com API returns an error."""

    def __init__(self, message: str, status_code: int | None = None, payload: Any = None):
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


class CalComClient:
    def __init__(self, api_key: str, base_url: str = "https://api.cal.com/v2", timeout: int = 30):
        if not api_key:
            raise ValueError("A cal.com API key is required.")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            }
        )

    # -- low level ---------------------------------------------------------
    def _request(
        self,
        method: str,
        path: str,
        api_version: str,
        *,
        params: dict | list | None = None,
        json: dict | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = {"cal-api-version": api_version}
        logger.info("→ %s %s params=%s", method, url, params)
        try:
            resp = self._session.request(
                method,
                url,
                params=params,
                json=json,
                headers=headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:  # network-level failure
            raise CalComError(f"Network error talking to cal.com: {exc}") from exc
        return self._handle(resp)

    def _get_literal(self, path: str, api_version: str) -> Any:
        """GET a path whose query MUST keep literal brackets.

        cal.com's busy-times endpoint expects ``calendarsToLoad[0][credentialId]``
        with un-encoded brackets; ``requests`` would percent-encode them to
        ``%5B``, which makes the endpoint return nothing. Building a prepared
        request and overriding ``url`` bypasses that re-encoding.
        """
        url = f"{self.base_url}{path}"
        req = requests.Request("GET", url, headers={"cal-api-version": api_version})
        prepped = self._session.prepare_request(req)
        prepped.url = url  # keep brackets literal
        logger.info("→ GET %s", url)
        try:
            resp = self._session.send(prepped, timeout=self.timeout)
        except requests.RequestException as exc:
            raise CalComError(f"Network error talking to cal.com: {exc}") from exc
        return self._handle(resp)

    def _handle(self, resp: requests.Response) -> Any:
        body: Any
        try:
            body = resp.json()
        except ValueError:
            body = {"raw": resp.text}

        logger.info("← %s [%s] %s", resp.url, resp.status_code, str(body)[:600])

        if not resp.ok:
            raise CalComError(
                _extract_error_message(body, resp.status_code),
                status_code=resp.status_code,
                payload=body,
            )

        # v2 responses wrap useful content under "data".
        if isinstance(body, dict) and "data" in body:
            return body["data"]
        return body

    # -- account / discovery ----------------------------------------------
    def get_me(self) -> dict:
        return self._request("GET", "/me", V_ME)

    def list_event_types(self, username: str | None = None) -> list[dict]:
        params = {"username": username} if username else None
        data = self._request("GET", "/event-types", V_EVENT_TYPES, params=params)
        if isinstance(data, list):
            return data
        # Some shapes nest under eventTypeGroups; flatten defensively.
        if isinstance(data, dict):
            if isinstance(data.get("eventTypes"), list):
                return data["eventTypes"]
        return []

    def update_event_type(self, event_type_id: int, body: dict) -> dict:
        """PATCH an event type (used to set the customName title template)."""
        return self._request(
            "PATCH", f"/event-types/{event_type_id}", V_EVENT_TYPES, json=body
        )

    # -- connected calendars (Google/Outlook/etc.) ------------------------
    def get_calendars(self) -> dict:
        """Return connected calendars (with credentialId/externalId) + destination."""
        return self._request("GET", "/calendars", V_CALENDARS)

    def get_busy_times(
        self,
        *,
        date_from: str,
        date_to: str,
        time_zone: str,
        calendars: list[dict],
    ) -> Any:
        """Real busy intervals across connected calendars.

        ``calendars`` is a list of {"credentialId": int, "externalId": str}.
        cal.com requires the quirky nested array query format
        ``calendarsToLoad[i][credentialId]`` / ``[externalId]`` with LITERAL
        brackets — if requests percent-encodes them the endpoint silently returns
        nothing — so the query string is built by hand here.
        """
        parts = [
            f"dateFrom={quote(date_from)}",
            f"dateTo={quote(date_to)}",
            f"timeZone={quote(time_zone)}",
        ]
        for i, cal in enumerate(calendars):
            parts.append(f"calendarsToLoad[{i}][credentialId]={quote(str(cal['credentialId']))}")
            parts.append(f"calendarsToLoad[{i}][externalId]={quote(str(cal['externalId']))}")
        path = "/calendars/busy-times?" + "&".join(parts)
        return self._get_literal(path, V_CALENDARS)

    # -- availability ------------------------------------------------------
    def get_slots(
        self,
        *,
        event_type_id: int,
        start: str,
        end: str,
        time_zone: str | None = None,
        duration: int | None = None,
    ) -> dict:
        params: dict[str, Any] = {
            "eventTypeId": event_type_id,
            "start": start,
            "end": end,
        }
        if time_zone:
            params["timeZone"] = time_zone
        if duration:
            params["duration"] = duration
        return self._request("GET", "/slots", V_SLOTS, params=params)

    # -- bookings ----------------------------------------------------------
    def list_bookings(
        self,
        *,
        status: str | None = None,
        attendee_email: str | None = None,
        take: int = 50,
    ) -> list[dict]:
        params: dict[str, Any] = {"take": take, "sortStart": "asc"}
        if status:
            params["status"] = status
        if attendee_email:
            params["attendeeEmail"] = attendee_email
        data = self._request("GET", "/bookings", V_BOOKINGS, params=params)
        if isinstance(data, list):
            return data
        if isinstance(data, dict) and isinstance(data.get("bookings"), list):
            return data["bookings"]
        return []

    def create_booking(
        self,
        *,
        event_type_id: int,
        start: str,
        attendee_name: str,
        attendee_email: str,
        attendee_time_zone: str,
        attendee_language: str = "en",
        notes: str | None = None,
        guests: list[str] | None = None,
    ) -> dict:
        payload: dict[str, Any] = {
            "eventTypeId": event_type_id,
            "start": start,
            "attendee": {
                "name": attendee_name,
                "email": attendee_email,
                "timeZone": attendee_time_zone,
                "language": attendee_language,
            },
        }
        if notes:
            payload["bookingFieldsResponses"] = {"notes": notes}
        if guests:
            payload["guests"] = guests
        return self._request("POST", "/bookings", V_BOOKINGS, json=payload)

    def cancel_booking(self, uid: str, reason: str | None = None) -> dict:
        payload = {"cancellationReason": reason} if reason else {}
        return self._request("POST", f"/bookings/{uid}/cancel", V_BOOKINGS, json=payload)

    def reschedule_booking(self, uid: str, *, start: str, reason: str | None = None) -> dict:
        payload: dict[str, Any] = {"start": start}
        if reason:
            payload["reschedulingReason"] = reason
        return self._request("POST", f"/bookings/{uid}/reschedule", V_BOOKINGS, json=payload)


def _extract_error_message(body: Any, status_code: int) -> str:
    """Pull the most useful message out of a cal.com error payload."""
    if isinstance(body, dict):
        err = body.get("error")
        if isinstance(err, dict):
            msg = err.get("message") or err.get("code")
            if msg:
                return f"cal.com API error ({status_code}): {msg}"
        if body.get("message"):
            return f"cal.com API error ({status_code}): {body['message']}"
    return f"cal.com API error ({status_code})."
