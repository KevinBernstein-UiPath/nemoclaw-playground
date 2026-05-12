from __future__ import annotations

import json
import os
from typing import Any
from urllib import request as urlrequest
from urllib.error import HTTPError, URLError

from .runtime import ToolContext, load_uipath_env


def get_query(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Fetch a NemoClaw Maestro query by query_id, correlation_id, case_id, or active chat context."""
    load_uipath_env()
    query_id = _string_arg(arguments, "query_id")
    correlation_id = _string_arg(arguments, "correlation_id")
    case_id = _string_arg(arguments, "case_id")
    active = bool(arguments.get("active") or arguments.get("latest") or arguments.get("current"))
    if query_id:
        path = f"/queries/{query_id}"
    elif active and case_id:
        params = [f"case_id={_quote(case_id)}"]
        telegram_chat_id = _string_arg(arguments, "telegram_chat_id") or os.getenv("NEMOCLAW_TELEGRAM_CHAT_ID")
        if telegram_chat_id:
            params.append(f"telegram_chat_id={_quote(telegram_chat_id)}")
        path = f"/queries/active?{'&'.join(params)}"
    elif correlation_id:
        path = f"/queries/active?correlation_id={_quote(correlation_id)}" if active else f"/queries/by-correlation/{_quote(correlation_id)}"
    elif case_id or active:
        params = []
        if case_id:
            params.append(f"case_id={_quote(case_id)}")
        telegram_chat_id = _string_arg(arguments, "telegram_chat_id") or os.getenv("NEMOCLAW_TELEGRAM_CHAT_ID")
        if telegram_chat_id:
            params.append(f"telegram_chat_id={_quote(telegram_chat_id)}")
        path = "/queries/active" + (f"?{'&'.join(params)}" if params else "")
    else:
        return _json_result({"ok": False, "message": "Pass query_id, correlation_id, case_id, or active=true."})
    return _bridge_request("GET", path)


def update_query(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Record intermediate progress for a NemoClaw Maestro query."""
    load_uipath_env()
    query_id = _string_arg(arguments, "query_id")
    if not query_id:
        return _json_result({"ok": False, "message": "Pass query_id."})
    body = {
        "status": _string_arg(arguments, "status"),
        "event_type": _string_arg(arguments, "event_type") or "agent_update",
        "message": _string_arg(arguments, "message"),
        "payload": arguments.get("payload") if isinstance(arguments.get("payload"), dict) else {},
    }
    return _bridge_request("POST", f"/queries/{query_id}/events", body)


def close_query(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Close a NemoClaw Maestro query and callback Maestro when configured."""
    load_uipath_env()
    query_id = _string_arg(arguments, "query_id")
    if not query_id:
        return _json_result({"ok": False, "message": "Pass query_id."})
    body = {
        "status": _string_arg(arguments, "status") or "completed",
        "summary": _string_arg(arguments, "summary") or _string_arg(arguments, "answer"),
        "answer": _string_arg(arguments, "answer"),
        "resolution_data": arguments.get("resolution_data") or arguments.get("structured_result") or arguments.get("result"),
        "structured_result": arguments.get("structured_result"),
        "transcript_summary": _string_arg(arguments, "transcript_summary"),
        "confidence": _string_arg(arguments, "confidence"),
        "error": _string_arg(arguments, "error"),
        "followups": arguments.get("followups") if isinstance(arguments.get("followups"), list) else [],
    }
    return _bridge_request("POST", f"/queries/{query_id}/close", body)


def _bridge_request(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    base = (os.getenv("NEMOCLAW_BRIDGE_URL") or "http://127.0.0.1:4116").rstrip("/")
    headers = {"accept": "application/json"}
    api_key = os.getenv("NEMOCLAW_BRIDGE_API_KEY")
    if api_key:
        headers["x-nemoclaw-key"] = api_key
    data = None
    if body is not None:
        headers["content-type"] = "application/json"
        data = json.dumps(body).encode()
    req = urlrequest.Request(f"{base}{path}", data=data, headers=headers, method=method)
    try:
        with urlrequest.urlopen(req, timeout=120) as response:
            return _json_result(json.loads(response.read().decode()))
    except HTTPError as exc:
        text = exc.read().decode(errors="replace")
        payload: dict[str, Any] = {"ok": False, "status": exc.code}
        try:
            payload["error"] = json.loads(text)
        except json.JSONDecodeError:
            payload["message"] = text
        return _json_result(payload)
    except URLError as exc:
        return _json_result({"ok": False, "message": str(exc)})


def _string_arg(arguments: dict[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def _quote(value: str) -> str:
    from urllib.parse import quote

    return quote(value, safe="")


def _json_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2, default=str)}]}
