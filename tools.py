"""Tool definitions exposed to the LLM, and the runner that executes them.

The runner translates model tool-calls into cal.com API calls and returns
compact, model-friendly JSON strings. Date/time normalization (turning a local
wall-clock time + IANA timezone into the UTC ISO string cal.com expects) happens
here so the model only has to reason about human-friendly times.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dateutil import parser as dtparser

from calcom_client import CalComClient, CalComError
from config import Config

# ---------------------------------------------------------------------------
# OpenAI-style tool schema
# ---------------------------------------------------------------------------
TOOL_SPECS = [
    {
        "type": "function",
        "function": {
            "name": "get_current_time",
            "description": (
                "Get the current date and time in the user's timezone. Call this "
                "to resolve relative dates like 'tomorrow' or 'Thursday afternoon'."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_event_types",
            "description": (
                "List the user's cal.com event types (the kinds of meetings that "
                "can be booked), including their id, title, slug and duration. Use "
                "this to pick the right eventTypeId before checking slots or booking."
            ),
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "find_available_slots",
            "description": (
                "Find available time slots for an event type within a date range. "
                "Use this before booking to confirm a time is actually free and to "
                "offer the user concrete options."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "event_type_id": {
                        "type": "integer",
                        "description": "The event type id (from list_event_types).",
                    },
                    "start_date": {
                        "type": "string",
                        "description": "Start of search range, YYYY-MM-DD (in the user's timezone).",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End of search range, YYYY-MM-DD (inclusive).",
                    },
                    "duration": {
                        "type": "integer",
                        "description": "Optional duration in minutes (only for variable-length event types).",
                    },
                },
                "required": ["event_type_id", "start_date", "end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_bookings",
            "description": (
                "List bookings made THROUGH cal.com, optionally filtered by status. "
                "These have uids and are the ones you can cancel or reschedule. "
                "Does NOT include events from connected calendars (Google/Outlook)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "status": {
                        "type": "string",
                        "enum": ["upcoming", "past", "cancelled", "unconfirmed"],
                        "description": "Optional status filter.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_calendar_events",
            "description": (
                "Get everything the user is actually busy with in a date range, "
                "including events from connected calendars (Google/Outlook) AND "
                "cal.com bookings. Use this for 'what's on my calendar', 'am I free', "
                "or to give a true picture of the day. (For cancel/reschedule you "
                "still need list_bookings, which provides the uids.)"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "start_date": {
                        "type": "string",
                        "description": "Start date, YYYY-MM-DD (in the user's timezone).",
                    },
                    "end_date": {
                        "type": "string",
                        "description": "End date, YYYY-MM-DD (inclusive).",
                    },
                },
                "required": ["start_date", "end_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_booking",
            "description": (
                "Create (book) a new event. Confirm the date/time and attendee "
                "details with the user before calling. Prefer a slot returned by "
                "find_available_slots. Always pass a clean, descriptive 'title' "
                "(the calendar event headline) generated from the user's request."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "event_type_id": {"type": "integer", "description": "Event type id to book."},
                    "start": {
                        "type": "string",
                        "description": (
                            "Local start time as ISO 8601 without timezone, e.g. "
                            "'2026-06-18T14:30:00'. Interpreted in the user's timezone "
                            "(or the attendee's, if provided)."
                        ),
                    },
                    "title": {
                        "type": "string",
                        "description": (
                            "The calendar event headline — a concise, human title you "
                            "generate from the user's request, e.g. 'Dentist', 'Intro: "
                            "Priya <> Vicky (backend role)', 'Lunch with Sam'. Keep it "
                            "short and specific; no need to include names already "
                            "obvious from context. Always provide this."
                        ),
                    },
                    "attendee_name": {
                        "type": "string",
                        "description": "Name of the guest/attendee. Defaults to the account owner if omitted.",
                    },
                    "attendee_email": {
                        "type": "string",
                        "description": "Email of the guest/attendee. Defaults to the account owner if omitted.",
                    },
                    "notes": {
                        "type": "string",
                        "description": "Optional longer agenda/notes shown in the event body.",
                    },
                    "guests": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional additional guest emails to invite.",
                    },
                },
                "required": ["event_type_id", "start", "title"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_booking",
            "description": "Cancel an existing booking by its uid.",
            "parameters": {
                "type": "object",
                "properties": {
                    "booking_uid": {"type": "string", "description": "The booking uid (from list_bookings)."},
                    "reason": {"type": "string", "description": "Optional cancellation reason."},
                },
                "required": ["booking_uid"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "reschedule_booking",
            "description": (
                "Move an existing booking to a new time. Pass a clean title if the "
                "user gives or implies one; otherwise the tool preserves the existing "
                "booking title when possible."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "booking_uid": {"type": "string", "description": "The booking uid (from list_bookings)."},
                    "new_start": {
                        "type": "string",
                        "description": "New local start time, ISO 8601 without timezone, in the user's timezone.",
                    },
                    "title": {
                        "type": "string",
                        "description": (
                            "Optional calendar headline for the rescheduled booking, "
                            "e.g. 'Basketball'. Use this when the user's request names "
                            "the event."
                        ),
                    },
                    "reason": {"type": "string", "description": "Optional reason for rescheduling."},
                },
                "required": ["booking_uid", "new_start"],
            },
        },
    },
]


_UNSET = object()  # sentinel: "no customName change was made, skip restore"


class ToolRunner:
    """Executes tool calls against cal.com and returns JSON strings for the LLM."""

    def __init__(self, client: CalComClient, config: Config):
        self.client = client
        self.config = config
        self._calendar_pairs_cache: list[dict] | None = None
        self._event_types_cache: list[dict] | None = None

    # -- public dispatch ---------------------------------------------------
    def run(self, name: str, arguments: dict) -> str:
        handler = getattr(self, f"_tool_{name}", None)
        if handler is None:
            return _err(f"Unknown tool: {name}")
        try:
            return handler(arguments or {})
        except CalComError as exc:
            return _err(str(exc))
        except Exception as exc:  # noqa: BLE001 - surface to the model, don't crash
            return _err(f"{type(exc).__name__}: {exc}")

    # -- individual tools --------------------------------------------------
    def _tool_get_current_time(self, _: dict) -> str:
        tz = ZoneInfo(self.config.user_timezone)
        now = datetime.now(tz)
        return _ok(
            {
                "now": now.isoformat(),
                "weekday": now.strftime("%A"),
                "date": now.strftime("%Y-%m-%d"),
                "time": now.strftime("%H:%M"),
                "timezone": self.config.user_timezone,
            }
        )

    def _event_types(self) -> list[dict]:
        """Compact event-type list, cached per session."""
        if self._event_types_cache is not None:
            return self._event_types_cache
        username = None
        try:
            me = self.client.get_me()
            username = me.get("username") if isinstance(me, dict) else None
        except CalComError:
            pass
        event_types = self.client.list_event_types(username=username)
        self._event_types_cache = [
            {
                "id": et.get("id"),
                "title": et.get("title"),
                "slug": et.get("slug"),
                "duration_minutes": et.get("lengthInMinutes") or et.get("length"),
                "description": et.get("description"),
                "custom_name": et.get("customName"),
            }
            for et in event_types
        ]
        return self._event_types_cache

    def _validate_event_type(self, event_type_id: int) -> str | None:
        """Return an error JSON string if the id isn't a real event type, else None."""
        types = self._event_types()
        if any(t.get("id") == event_type_id for t in types):
            return None
        return json.dumps(
            {
                "ok": False,
                "error": (
                    f"event_type_id {event_type_id} is not one of this account's event "
                    "types. Pick a valid id from event_types below (do not guess)."
                ),
                "event_types": types,
            },
            default=str,
        )

    def _tool_list_event_types(self, _: dict) -> str:
        compact = self._event_types()
        if not compact:
            return _ok({"event_types": [], "hint": "No event types found. The user may need to create one in cal.com."})
        return _ok({"event_types": compact})

    def _tool_find_available_slots(self, args: dict) -> str:
        tz = self.config.user_timezone
        start_date = args["start_date"]
        end_date = args["end_date"]
        event_type_id = int(args["event_type_id"])
        invalid = self._validate_event_type(event_type_id)
        if invalid:
            return invalid
        slots = self.client.get_slots(
            event_type_id=event_type_id,
            start=start_date,
            end=end_date,
            time_zone=tz,
            duration=args.get("duration"),
        )
        # slots is a dict keyed by date -> list of {start,...}. Convert each
        # start to a compact local HH:MM so the model sees the whole day cheaply.
        available: dict[str, list[str]] = {}
        if isinstance(slots, dict):
            for day, items in slots.items():
                times: list[str] = []
                for item in items or []:
                    raw = item.get("start") or item.get("time") if isinstance(item, dict) else item
                    if not raw:
                        continue
                    try:
                        times.append(_fmt_12h(dtparser.parse(raw).astimezone(ZoneInfo(tz))))
                    except (ValueError, TypeError):
                        times.append(str(raw))
                if times:
                    available[day] = times
        return _ok({"timezone": tz, "available": available})

    def _tool_list_bookings(self, args: dict) -> str:
        bookings = self.client.list_bookings(status=args.get("status"))
        return _ok({"bookings": [_summarize_booking(b) for b in bookings]})

    def _calendar_pairs(self) -> list[dict]:
        """Connected-calendar (credentialId, externalId) pairs, cached per session."""
        if self._calendar_pairs_cache is not None:
            return self._calendar_pairs_cache
        pairs: list[dict] = []
        try:
            data = self.client.get_calendars()
        except CalComError:
            data = {}
        connected = data.get("connectedCalendars", []) if isinstance(data, dict) else []
        for cc in connected:
            fallback_cred = cc.get("credentialId")
            for cal in cc.get("calendars", []) or []:
                ext = cal.get("externalId")
                cred = cal.get("credentialId", fallback_cred)
                if ext is None or cred is None:
                    continue
                pairs.append(
                    {
                        "credentialId": cred,
                        "externalId": ext,
                        "isSelected": cal.get("isSelected", True),
                    }
                )
        selected = [p for p in pairs if p.get("isSelected")] or pairs
        self._calendar_pairs_cache = [
            {"credentialId": p["credentialId"], "externalId": p["externalId"]} for p in selected
        ]
        return self._calendar_pairs_cache

    def _tool_get_calendar_events(self, args: dict) -> str:
        tz = self.config.user_timezone
        start_date = args["start_date"]
        end_date = args["end_date"]

        # cal.com bookings, indexed by (date, start, end) so we can enrich the
        # matching busy block with its title + uid (for cancel/reschedule).
        calcom_by_slot: dict[tuple, dict] = {}
        try:
            for b in self.client.list_bookings(status="upcoming"):
                date_str, start_hm = _local_parts(b.get("start"), tz)
                if date_str and not (start_date <= date_str <= end_date):
                    continue
                _, end_hm = _local_parts(b.get("end"), tz)
                calcom_by_slot[(date_str, start_hm, end_hm)] = {
                    "title": b.get("title"),
                    "uid": b.get("uid"),
                }
        except CalComError:
            calcom_by_slot = {}

        pairs = self._calendar_pairs()
        events: list[dict] = []

        if pairs:
            # The connected calendar (Google/Outlook) is the source of truth for
            # what is ACTUALLY on the calendar. We show its busy intervals, and
            # use cal.com bookings only to enrich matching entries with a title +
            # uid. cal.com bookings with NO matching busy block are "ghosts"
            # (e.g. the Google copy was deleted) and are intentionally dropped.
            #
            # cal.com's busy-times treats dateTo as the START of that day, so a
            # same-day query (dateFrom==dateTo) is an empty window. Query through
            # the day AFTER end_date, then filter back to the requested range.
            query_end = (date.fromisoformat(end_date) + timedelta(days=1)).isoformat()
            busy = self.client.get_busy_times(
                date_from=start_date, date_to=query_end, time_zone=tz, calendars=pairs
            )
            for item in _as_busy_list(busy):
                if not isinstance(item, dict):
                    continue
                date_str, start_hm = _local_parts(item.get("start"), tz)
                if date_str and not (start_date <= date_str <= end_date):
                    continue
                _, end_hm = _local_parts(item.get("end"), tz)
                match = calcom_by_slot.get((date_str, start_hm, end_hm))
                event = {
                    "source": "cal.com" if match else (item.get("source") or "connected_calendar"),
                    "title": (match or {}).get("title") or item.get("title"),
                    "date": date_str,
                    "start": start_hm,
                    "end": end_hm,
                }
                if match and match.get("uid"):
                    event["uid"] = match["uid"]
                events.append(event)
            note = (
                "Reflects what is actually on the connected calendar (Google/"
                "Outlook). cal.com bookings are matched in to provide uids for "
                "cancel/reschedule; stale cal.com bookings not present on the "
                "calendar are omitted. Items may have no title for privacy."
            )
        else:
            # No connected calendar: fall back to cal.com bookings directly.
            for (date_str, start_hm, end_hm), info in calcom_by_slot.items():
                events.append(
                    {
                        "source": "cal.com",
                        "title": info.get("title"),
                        "date": date_str,
                        "start": start_hm,
                        "end": end_hm,
                        "uid": info.get("uid"),
                    }
                )
            note = (
                "No connected calendar found; showing cal.com bookings only. "
                "Connect a calendar in cal.com for a complete picture."
            )

        events.sort(key=lambda e: (e.get("date") or "", e.get("start") or ""))
        return _ok({"timezone": tz, "events": events, "note": note})

    def _tool_create_booking(self, args: dict) -> str:
        tz = self.config.user_timezone
        event_type_id = int(args["event_type_id"])
        invalid = self._validate_event_type(event_type_id)
        if invalid:
            return invalid
        start_utc = _to_utc_iso(args["start"], tz)
        guests = args.get("guests")
        if isinstance(guests, str):
            guests = [guests]

        # cal.com generates the calendar headline from the event type's customName
        # template (there is no per-booking title field). To give each booking an
        # LLM-generated title we set customName to it, book (the title bakes in at
        # creation time), then restore the previous template.
        title = (args.get("title") or "").strip()
        restore_to = self._set_custom_name(event_type_id, title) if title else _UNSET
        try:
            booking = self.client.create_booking(
                event_type_id=event_type_id,
                start=start_utc,
                attendee_name=args.get("attendee_name") or self.config.user_name or "Guest",
                attendee_email=args.get("attendee_email") or self.config.user_email,
                attendee_time_zone=tz,
                notes=args.get("notes"),
                guests=guests,
            )
        finally:
            if restore_to is not _UNSET:
                self._set_custom_name(event_type_id, restore_to)
        return _ok({"booking": _summarize_booking(booking), "message": "Booking created."})

    def _set_custom_name(self, event_type_id: int, custom_name: str | None) -> str | None:
        """Set the event type's customName, returning its previous value."""
        previous = None
        for et in self._event_types():
            if et.get("id") == event_type_id:
                previous = et.get("custom_name")
                et["custom_name"] = custom_name  # keep cache in sync
                break
        self.client.update_event_type(event_type_id, {"customName": custom_name or ""})
        return previous

    def _tool_cancel_booking(self, args: dict) -> str:
        booking = self.client.cancel_booking(args["booking_uid"], reason=args.get("reason"))
        return _ok({"booking": _summarize_booking(booking), "message": "Booking cancelled."})

    def _tool_reschedule_booking(self, args: dict) -> str:
        tz = self.config.user_timezone
        start_utc = _to_utc_iso(args["new_start"], tz)
        event_type_id, existing_title = self._booking_event_type_and_title(args["booking_uid"])
        title = (args.get("title") or existing_title or "").strip()
        restore_to = (
            self._set_custom_name(event_type_id, title)
            if event_type_id is not None and title
            else _UNSET
        )
        try:
            booking = self.client.reschedule_booking(
                args["booking_uid"], start=start_utc, reason=args.get("reason")
            )
        finally:
            if event_type_id is not None and restore_to is not _UNSET:
                self._set_custom_name(event_type_id, restore_to)
        return _ok({"booking": _summarize_booking(booking), "message": "Booking rescheduled."})

    def _booking_event_type_and_title(self, booking_uid: str) -> tuple[int | None, str | None]:
        """Return the event type id and current title for a booking uid."""
        for b in self.client.list_bookings(status="upcoming"):
            if b.get("uid") != booking_uid:
                continue
            event_type = b.get("eventType") if isinstance(b.get("eventType"), dict) else {}
            event_type_id = b.get("eventTypeId") or event_type.get("id")
            return (int(event_type_id) if event_type_id is not None else None, b.get("title"))
        return None, None


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------
def _as_busy_list(busy: object) -> list:
    """The busy-times endpoint may return a list or wrap it under a key."""
    if isinstance(busy, list):
        return busy
    if isinstance(busy, dict):
        for key in ("busy", "busyTimes", "data"):
            if isinstance(busy.get(key), list):
                return busy[key]
    return []


def _fmt_12h(dt: datetime) -> str:
    """Format a datetime as a friendly 12-hour clock time, e.g. '1:00 PM'."""
    return dt.strftime("%I:%M %p").lstrip("0")


def _local_parts(value: str | None, time_zone: str) -> tuple[str | None, str | None]:
    """Return (YYYY-MM-DD, HH:MM) for an ISO datetime in the given timezone."""
    if not value:
        return None, None
    try:
        dt = dtparser.parse(value).astimezone(ZoneInfo(time_zone))
    except (ValueError, TypeError):
        return None, None
    return dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M")


def _to_utc_iso(value: str, time_zone: str) -> str:
    """Convert a local/naive ISO datetime into a UTC ISO 8601 'Z' string."""
    dt = dtparser.parse(value)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ZoneInfo(time_zone))
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _summarize_booking(b: dict) -> dict:
    if not isinstance(b, dict):
        return {"raw": b}
    attendees = b.get("attendees") or []
    attendee_names = [a.get("name") for a in attendees if isinstance(a, dict)]
    return {
        "uid": b.get("uid"),
        "title": b.get("title"),
        "status": b.get("status"),
        "start": b.get("start"),
        "end": b.get("end"),
        "attendees": attendee_names,
        "meeting_url": b.get("location") or b.get("meetingUrl"),
    }


def _ok(data: dict) -> str:
    return json.dumps({"ok": True, **data}, default=str)


def _err(message: str) -> str:
    return json.dumps({"ok": False, "error": message})
