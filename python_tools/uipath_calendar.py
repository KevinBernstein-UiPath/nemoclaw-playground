from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from dateutil import parser as date_parser

from .runtime import ToolContext, load_uipath_env


OUTLOOK_CONNECTOR = "uipath-microsoft-outlook365"
DEFAULT_TIMEZONE = "America/Los_Angeles"
DEFAULT_OUTLOOK_TIMEZONE = "Pacific Standard Time"
DEFAULT_START_TIME = time(9, 0)
DEFAULT_END_TIME = time(17, 0)
EMAIL_RE = re.compile(r"\b[A-Z0-9._%+\-]+@uipath\.com\b", re.IGNORECASE)


class UiPathCliError(RuntimeError):
    def __init__(self, payload: dict[str, Any], returncode: int) -> None:
        self.payload = payload
        self.returncode = returncode
        message = payload.get("Message") or payload.get("Instructions") or f"uip failed with code {returncode}"
        super().__init__(str(message))


def find_meeting_times(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Find common Outlook availability for required @uipath.com attendees."""
    load_uipath_env()
    try:
        attendee_emails, ignored_emails = _uipath_attendees(arguments)
        if not attendee_emails:
            return _json_result(
                {
                    "ok": False,
                    "message": "Provide at least one attendee email ending in @uipath.com.",
                    "ignored_emails": ignored_emails,
                }
            )

        tz = _resolve_timezone(_string_arg(arguments, "timezone") or os.getenv("UIPATH_CALENDAR_DEFAULT_TIMEZONE"))
        duration_minutes = _int_arg(arguments, "duration_minutes", 30, minimum=5, maximum=480)
        max_suggestions = _int_arg(arguments, "max_suggestions", 5, minimum=1, maximum=20)
        window = _resolve_window(arguments, tz=tz, duration_minutes=duration_minutes)
        minimum_percentage = _int_arg(arguments, "minimum_attendee_percentage", 100, minimum=1, maximum=100)

        body = {
            "attendees": [
                {
                    "emailAddress": {
                        "address": email,
                    },
                    "type": "required",
                }
                for email in attendee_emails
            ],
            "isOrganizerOptional": "false",
            "meetingDuration": _iso_duration(duration_minutes),
            "minimumAttendeePercentage": str(minimum_percentage),
            "returnSuggestionReasons": "true",
            "timeConstraint": {
                "activityDomain": _string_arg(arguments, "activity_domain") or "work",
                "timeSlots": [
                    {
                        "start": {
                            "dateTime": _outlook_datetime(window["start"]),
                            "timeZone": tz["outlook"],
                        },
                        "end": {
                            "dateTime": _outlook_datetime(window["end"]),
                            "timeZone": tz["outlook"],
                        },
                    }
                ],
            },
        }

        payload = _run_uip(
            [
                "is",
                "resources",
                "execute",
                "create",
                OUTLOOK_CONNECTOR,
                "findMeetingTimes",
                "--connection-id",
                _outlook_connection_id(arguments),
                "--body",
                json.dumps(body),
            ],
            timeout=90,
        )
        data = payload.get("Data") if isinstance(payload.get("Data"), dict) else {}
        suggestions = _normalize_suggestions(
            data.get("meetingTimeSuggestions") if isinstance(data, dict) else [],
            tz=tz,
            limit=max_suggestions,
        )

        return _json_result(
            {
                "ok": True,
                "source": "uipath-integration-service",
                "connector": OUTLOOK_CONNECTOR,
                "operation": "findMeetingTimes",
                "timezone": {
                    "input": tz["input"],
                    "iana": tz["iana"],
                    "outlook": tz["outlook"],
                    "label": tz["label"],
                },
                "duration_minutes": duration_minutes,
                "minimum_attendee_percentage": minimum_percentage,
                "attendees": attendee_emails,
                "ignored_emails": ignored_emails,
                "window": {
                    "start": _format_local(window["start"], tz),
                    "end": _format_local(window["end"], tz),
                    "start_utc": window["start"].astimezone(ZoneInfo("UTC")).isoformat(),
                    "end_utc": window["end"].astimezone(ZoneInfo("UTC")).isoformat(),
                    "interpretation": window["interpretation"],
                },
                "count": len(suggestions),
                "suggestions": suggestions,
                "empty_suggestions_reason": data.get("emptySuggestionsReason", "") if isinstance(data, dict) else "",
            }
        )
    except UiPathCliError as exc:
        return _error_result("UiPath Outlook calendar availability failed", exc.payload)
    except ValueError as exc:
        return _json_result({"ok": False, "message": str(exc)})


def _uipath_attendees(arguments: dict[str, Any]) -> tuple[list[str], list[str]]:
    raw_values: list[Any] = []
    for key in ("attendees", "attendee_emails", "emails", "people"):
        value = arguments.get(key)
        if value is not None:
            raw_values.append(value)
    if not raw_values and isinstance(arguments.get("text"), str):
        raw_values.append(arguments["text"])

    found: list[str] = []
    ignored: list[str] = []
    generic_email_re = re.compile(r"\b[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}\b", re.IGNORECASE)

    def visit(value: Any) -> None:
        if isinstance(value, str):
            for email in generic_email_re.findall(value):
                normalized = email.lower()
                if EMAIL_RE.fullmatch(normalized):
                    found.append(normalized)
                else:
                    ignored.append(normalized)
        elif isinstance(value, list):
            for item in value:
                visit(item)
        elif isinstance(value, dict):
            for key in ("email", "address", "mail", "userPrincipalName"):
                if key in value:
                    visit(value[key])

    for raw in raw_values:
        visit(raw)

    return _unique(found), _unique(ignored)


def _resolve_window(arguments: dict[str, Any], *, tz: dict[str, str], duration_minutes: int) -> dict[str, Any]:
    zone = ZoneInfo(tz["iana"])
    now = datetime.now(zone)
    default_date = now.date()

    start_text = _string_arg(arguments, "start") or _string_arg(arguments, "start_time")
    end_text = _string_arg(arguments, "end") or _string_arg(arguments, "end_time")
    date_text = _string_arg(arguments, "date")
    range_text = _string_arg(arguments, "range") or _string_arg(arguments, "range_text")
    time_text = _string_arg(arguments, "time") or _string_arg(arguments, "time_text")

    if start_text and end_text:
        start_dt = _parse_datetime(start_text, default_date=default_date, zone=zone)
        end_dt = _parse_datetime(end_text, default_date=start_dt.date(), zone=zone)
        if end_dt <= start_dt:
            end_dt += timedelta(days=1)
        return _validated_window(start_dt, end_dt, "explicit start/end")

    if range_text:
        lowered = range_text.lower()
        if "next week" in lowered:
            start_date = _next_week_monday(now.date())
            end_date = start_date + timedelta(days=4)
            return _validated_window(
                datetime.combine(start_date, DEFAULT_START_TIME, zone),
                datetime.combine(end_date, DEFAULT_END_TIME, zone),
                "next work week, 9 AM-5 PM",
            )
        date_range = _parse_date_range(range_text, now=now)
        if date_range:
            start_date, end_date = date_range
            start_clock, end_clock, interpretation = _time_window_from_text(time_text or range_text, duration_minutes)
            return _validated_window(
                datetime.combine(start_date, start_clock, zone),
                datetime.combine(end_date, end_clock, zone),
                f"date range, {interpretation}",
            )

    base_date = _parse_date(date_text, now=now) if date_text else _parse_date_from_text(range_text, now=now)
    start_clock, end_clock, interpretation = _time_window_from_text(time_text or range_text, duration_minutes)

    start_dt = datetime.combine(base_date, start_clock, zone)
    end_dt = datetime.combine(base_date, end_clock, zone)
    if end_dt <= start_dt:
        end_dt = start_dt + timedelta(minutes=duration_minutes)
    return _validated_window(start_dt, end_dt, interpretation)


def _parse_datetime(value: str, *, default_date: date, zone: ZoneInfo) -> datetime:
    default = datetime.combine(default_date, DEFAULT_START_TIME, zone)
    parsed = date_parser.parse(value, default=default)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=zone)
    return parsed.astimezone(zone)


def _parse_date(value: str | None, *, now: datetime) -> date:
    if not value:
        return now.date()
    lowered = value.strip().lower()
    if lowered in {"today", "now"}:
        return now.date()
    if lowered == "tomorrow":
        return now.date() + timedelta(days=1)
    if lowered.startswith("next "):
        weekday = _weekday_number(lowered.removeprefix("next ").strip())
        if weekday is not None:
            return _next_weekday(now.date(), weekday, strict=True)
    weekday = _weekday_number(lowered)
    if weekday is not None:
        return _next_weekday(now.date(), weekday, strict=False)
    return date_parser.parse(value, default=now.replace(hour=12, minute=0, second=0, microsecond=0)).date()


def _parse_date_from_text(value: str | None, *, now: datetime) -> date:
    if not value:
        return now.date()
    lowered = value.strip().lower()
    if "tomorrow" in lowered:
        return now.date() + timedelta(days=1)
    if "today" in lowered:
        return now.date()
    next_match = re.search(r"\bnext\s+([a-z]+)\b", lowered)
    if next_match:
        weekday = _weekday_number(next_match.group(1))
        if weekday is not None:
            return _next_weekday(now.date(), weekday, strict=True)
    for token in re.findall(r"\b[a-z]+\b", lowered):
        weekday = _weekday_number(token)
        if weekday is not None:
            return _next_weekday(now.date(), weekday, strict=False)

    cleaned = re.sub(r"\b(morning|afternoon|evening)\b", " ", value, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)?\s*(?:-|to)\s*\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b", " ", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\b\d{1,2}(?::\d{2})?\s*(?:am|pm)\b", " ", cleaned, flags=re.IGNORECASE).strip()
    if not cleaned:
        return now.date()
    return _parse_date(cleaned, now=now)


def _parse_date_range(value: str, *, now: datetime) -> tuple[date, date] | None:
    match = re.search(
        r"([A-Za-z]{3,9}\s+\d{1,2})(?:\s*(?:-|to|through|until)\s*)(?:(?:[A-Za-z]{3,9}\s+)?\d{1,2})(?:,\s*\d{4})?",
        value,
        re.IGNORECASE,
    )
    if not match:
        return None
    text = match.group(0)
    year = now.year
    year_match = re.search(r"\b(20\d{2})\b", text)
    if year_match:
        year = int(year_match.group(1))
    parts = re.split(r"\s*(?:-|to|through|until)\s*", re.sub(r",\s*\d{4}", "", text), maxsplit=1)
    if len(parts) != 2:
        return None
    first = date_parser.parse(f"{parts[0]} {year}").date()
    second_text = parts[1]
    if not re.search(r"[A-Za-z]", second_text):
        second_text = f"{first.strftime('%B')} {second_text}"
    second = date_parser.parse(f"{second_text} {year}").date()
    if second < first:
        second = second.replace(year=second.year + 1)
    return first, second


def _time_window_from_text(value: str | None, duration_minutes: int) -> tuple[time, time, str]:
    if not value:
        return DEFAULT_START_TIME, DEFAULT_END_TIME, "default workday, 9 AM-5 PM"
    lowered = value.lower()
    if "morning" in lowered:
        return time(9, 0), time(12, 0), "morning, 9 AM-noon"
    if "afternoon" in lowered:
        return time(12, 0), time(17, 0), "afternoon, noon-5 PM"
    if "evening" in lowered:
        return time(17, 0), time(20, 0), "evening, 5-8 PM"

    range_match = re.search(
        r"(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s*(?:-|to)\s*(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)",
        value,
        re.IGNORECASE,
    )
    if range_match:
        start = _parse_clock(range_match.group(1), hint=range_match.group(2))
        end = _parse_clock(range_match.group(2), hint=range_match.group(1))
        return start, end, f"requested time range {start.strftime('%H:%M')}-{end.strftime('%H:%M')}"

    single_match = re.search(r"\b(\d{1,2}(?::\d{2})?\s*(?:am|pm))\b", value, re.IGNORECASE)
    if single_match:
        start = _parse_clock(single_match.group(1))
        end_dt = (datetime.combine(date.today(), start) + timedelta(minutes=duration_minutes)).time()
        return start, end_dt, f"requested start time {start.strftime('%H:%M')}"

    return DEFAULT_START_TIME, DEFAULT_END_TIME, "default workday, 9 AM-5 PM"


def _parse_clock(value: str, *, hint: str | None = None) -> time:
    raw = value.strip().lower().replace(" ", "")
    if not raw.endswith(("am", "pm")) and hint:
        suffix_match = re.search(r"(am|pm)", hint, re.IGNORECASE)
        if suffix_match:
            raw += suffix_match.group(1).lower()
    parsed = date_parser.parse(raw)
    return time(parsed.hour, parsed.minute)


def _resolve_timezone(value: str | None) -> dict[str, str]:
    raw = (value or "PST").strip()
    key = raw.lower().replace("_", " ")
    aliases = {
        "pst": ("America/Los_Angeles", "Pacific Standard Time", "Pacific Time"),
        "pdt": ("America/Los_Angeles", "Pacific Standard Time", "Pacific Time"),
        "pt": ("America/Los_Angeles", "Pacific Standard Time", "Pacific Time"),
        "pacific": ("America/Los_Angeles", "Pacific Standard Time", "Pacific Time"),
        "pacific time": ("America/Los_Angeles", "Pacific Standard Time", "Pacific Time"),
        "est": ("America/New_York", "Eastern Standard Time", "Eastern Time"),
        "edt": ("America/New_York", "Eastern Standard Time", "Eastern Time"),
        "et": ("America/New_York", "Eastern Standard Time", "Eastern Time"),
        "eastern": ("America/New_York", "Eastern Standard Time", "Eastern Time"),
        "cst": ("America/Chicago", "Central Standard Time", "Central Time"),
        "cdt": ("America/Chicago", "Central Standard Time", "Central Time"),
        "ct": ("America/Chicago", "Central Standard Time", "Central Time"),
        "central": ("America/Chicago", "Central Standard Time", "Central Time"),
        "mst": ("America/Denver", "Mountain Standard Time", "Mountain Time"),
        "mdt": ("America/Denver", "Mountain Standard Time", "Mountain Time"),
        "mt": ("America/Denver", "Mountain Standard Time", "Mountain Time"),
        "utc": ("UTC", "UTC", "UTC"),
    }
    if key in aliases:
        iana, outlook, label = aliases[key]
        return {"input": raw, "iana": iana, "outlook": outlook, "label": label}
    try:
        ZoneInfo(raw)
        return {"input": raw, "iana": raw, "outlook": _outlook_timezone_for_iana(raw), "label": raw}
    except Exception as exc:
        raise ValueError(f"Unsupported timezone {raw!r}. Use PST/PT, CT, ET, UTC, or an IANA timezone.") from exc


def _outlook_timezone_for_iana(iana: str) -> str:
    return {
        "America/Los_Angeles": "Pacific Standard Time",
        "America/New_York": "Eastern Standard Time",
        "America/Chicago": "Central Standard Time",
        "America/Denver": "Mountain Standard Time",
        "America/Phoenix": "US Mountain Standard Time",
        "UTC": "UTC",
    }.get(iana, iana)


def _normalize_suggestions(raw: Any, *, tz: dict[str, str], limit: int) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    normalized = []
    zone = ZoneInfo(tz["iana"])
    for item in raw[:limit]:
        if not isinstance(item, dict):
            continue
        slot = item.get("meetingTimeSlot") if isinstance(item.get("meetingTimeSlot"), dict) else {}
        start = _parse_graph_slot(slot.get("start"), zone=zone)
        end = _parse_graph_slot(slot.get("end"), zone=zone)
        availability = []
        for attendee in item.get("attendeeAvailability") or []:
            if not isinstance(attendee, dict):
                continue
            availability.append(
                {
                    "email": _nested(attendee, "attendee.emailAddress.address"),
                    "availability": attendee.get("availability"),
                }
            )
        normalized.append(
            {
                "start": _format_local(start, tz) if start else None,
                "end": _format_local(end, tz) if end else None,
                "start_utc": start.astimezone(ZoneInfo("UTC")).isoformat() if start else None,
                "end_utc": end.astimezone(ZoneInfo("UTC")).isoformat() if end else None,
                "confidence": item.get("confidence"),
                "organizer_availability": item.get("organizerAvailability"),
                "attendee_availability": [entry for entry in availability if entry.get("email")],
                "reason": item.get("suggestionReason"),
            }
        )
    return normalized


def _parse_graph_slot(value: Any, *, zone: ZoneInfo) -> datetime | None:
    if not isinstance(value, dict):
        return None
    raw = value.get("dateTime")
    if not isinstance(raw, str):
        return None
    graph_zone = value.get("timeZone")
    parsed = date_parser.parse(raw)
    if parsed.tzinfo is None:
        source_zone = ZoneInfo("UTC") if graph_zone == "UTC" else zone
        parsed = parsed.replace(tzinfo=source_zone)
    return parsed.astimezone(zone)


def _validated_window(start: datetime, end: datetime, interpretation: str) -> dict[str, Any]:
    if end <= start:
        raise ValueError("The availability window end must be after the start.")
    if end - start > timedelta(days=31):
        raise ValueError("The availability window is too large; keep the search range to 31 days or less.")
    return {"start": start, "end": end, "interpretation": interpretation}


def _next_weekday(base: date, weekday: int, *, strict: bool) -> date:
    delta = (weekday - base.weekday()) % 7
    if strict and delta == 0:
        delta = 7
    return base + timedelta(days=delta)


def _next_week_monday(base: date) -> date:
    return _next_weekday(base, 0, strict=True)


def _weekday_number(value: str) -> int | None:
    names = {
        "monday": 0,
        "mon": 0,
        "tuesday": 1,
        "tue": 1,
        "tues": 1,
        "wednesday": 2,
        "wed": 2,
        "thursday": 3,
        "thu": 3,
        "thur": 3,
        "thurs": 3,
        "friday": 4,
        "fri": 4,
        "saturday": 5,
        "sat": 5,
        "sunday": 6,
        "sun": 6,
    }
    return names.get(value.strip().lower())


def _iso_duration(minutes: int) -> str:
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"PT{hours}H{mins}M"
    if hours:
        return f"PT{hours}H"
    return f"PT{mins}M"


def _outlook_datetime(value: datetime) -> str:
    return value.strftime("%Y-%m-%dT%H:%M:%S")


def _format_local(value: datetime, tz: dict[str, str]) -> str:
    local = value.astimezone(ZoneInfo(tz["iana"]))
    suffix = local.tzname() or tz["label"]
    return f"{local.strftime('%A, %B %-d, %Y %-I:%M %p')} {suffix}"


def _run_uip(args: list[str], *, timeout: int) -> dict[str, Any]:
    load_uipath_env()
    completed = subprocess.run(
        [_uip_executable(), *args, "--output", "json"],
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    payload = _parse_json(completed.stdout) or _parse_json(completed.stderr) or {
        "Message": (completed.stderr or completed.stdout).strip()
    }
    if completed.returncode != 0 or payload.get("Result") in {"Failure", "ValidationError"}:
        raise UiPathCliError(payload, completed.returncode)
    return payload


def _uip_executable() -> str:
    configured = os.getenv("UIPATH_CLI_PATH")
    if configured:
        return configured
    return shutil.which("uip") or "uip"


def _parse_json(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    for index, char in enumerate(stripped):
        if char not in "{[":
            continue
        try:
            value = json.loads(stripped[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
        return {"Data": value}
    return None


def _outlook_connection_id(arguments: dict[str, Any]) -> str:
    configured = _string_arg(arguments, "connection_id") or os.getenv("UIPATH_OUTLOOK_CONNECTION_ID")
    if configured:
        return configured

    payload = _run_uip(["is", "connections", "list", OUTLOOK_CONNECTOR], timeout=60)
    connections = payload.get("Data") if isinstance(payload.get("Data"), list) else []
    enabled = [item for item in connections if item.get("State") == "Enabled"]
    defaults = [item for item in enabled if item.get("IsDefault") == "Yes"]
    selected = (defaults or enabled or connections or [{}])[0]
    connection_id = selected.get("Id")
    if not connection_id:
        raise UiPathCliError({"Message": "No Outlook 365 Integration Service connection found."}, 1)
    return str(connection_id)


def _nested(value: dict[str, Any], path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _string_arg(arguments: dict[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def _int_arg(arguments: dict[str, Any], key: str, default: int, *, minimum: int, maximum: int) -> int:
    value = arguments.get(key, default)
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _unique(values: list[str]) -> list[str]:
    seen = set()
    ordered = []
    for value in values:
        if value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def _json_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, default=str)}]}


def _error_result(message: str, payload: dict[str, Any]) -> dict[str, Any]:
    if "AADSTS530003" in json.dumps(payload):
        message = (
            "UiPath reached Microsoft Outlook, but Microsoft Conditional Access rejected this token. "
            "Reauthorize the Outlook 365 Integration Service connection and retry."
        )
    return _json_result({"ok": False, "message": message, "details": payload})
