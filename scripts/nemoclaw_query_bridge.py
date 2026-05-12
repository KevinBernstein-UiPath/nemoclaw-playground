#!/usr/bin/env python3
"""HTTP bridge between UiPath Maestro/Flow and the Telegram-backed NemoClaw agent."""

from __future__ import annotations

import argparse
import base64
import json
import os
import shlex
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from urllib import parse as urlparse
from urllib import request as urlrequest

import uvicorn
from fastapi import FastAPI, Header, HTTPException, Request
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from python_tools.nemoclaw_store import NemoClawQueryStore
from python_tools.runtime import load_uipath_env


app = FastAPI(title="NemoClaw Maestro Query Bridge", version="0.1.0")


class QueryCreateRequest(BaseModel):
    query: str = Field(..., min_length=1)
    case_id: str | None = None
    correlation_id: str | None = None
    details: dict[str, Any] | str | None = None
    callback_url: str | None = None
    telegram_chat_id: str | None = None
    result_schema: dict[str, Any] | None = None


class QueryCloseRequest(BaseModel):
    status: str = "completed"
    summary: str | None = None
    answer: str | None = None
    resolution_data: dict[str, Any] | list[Any] | str | None = None
    structured_result: dict[str, Any] | list[Any] | str | None = None
    transcript_summary: str | None = None
    confidence: str | None = None
    error: str | None = None
    followups: list[str] = Field(default_factory=list)


class QueryEventRequest(BaseModel):
    status: str | None = None
    event_type: str = "note"
    message: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)


@app.get("/health")
async def health() -> dict[str, Any]:
    load_uipath_env()
    return {
        "ok": True,
        "port": int(os.getenv("NEMOCLAW_BRIDGE_PORT", "4116")),
        "public_url": os.getenv("NEMOCLAW_PUBLIC_BRIDGE_URL"),
        "data_fabric_entity_configured": bool(os.getenv("NEMOCLAW_QUERY_ENTITY_ID")),
        "telegram_chat_configured": bool(os.getenv("NEMOCLAW_TELEGRAM_CHAT_ID")),
        "api_key_required": bool(os.getenv("NEMOCLAW_BRIDGE_API_KEY")),
    }


@app.post("/queries")
async def create_query(payload: QueryCreateRequest, request: Request, x_nemoclaw_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_nemoclaw_key)
    data = payload.model_dump()
    if payload.result_schema:
        details = data.get("details")
        if isinstance(details, dict):
            details = {**details, "result_schema": payload.result_schema}
        else:
            details = {"details": details, "result_schema": payload.result_schema}
        data["details"] = details
    record = _store().create_query(data)
    _start_nemoclaw_handoff(record, request, data)
    return _public_record(record)


@app.get("/queries/active")
async def get_active_query(
    telegram_chat_id: str | None = None,
    case_id: str | None = None,
    correlation_id: str | None = None,
    x_nemoclaw_key: str | None = Header(default=None),
) -> dict[str, Any]:
    _authorize(x_nemoclaw_key)
    store = _store()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_candidates = _telegram_chat_candidates(telegram_chat_id or os.getenv("NEMOCLAW_TELEGRAM_CHAT_ID"), token)
    records = store.list_active_queries(
        telegram_chat_ids=chat_candidates,
        case_id=case_id,
        correlation_id=correlation_id,
    )
    if not records and (case_id or correlation_id):
        records = store.list_active_queries(case_id=case_id, correlation_id=correlation_id)
    if not records:
        raise HTTPException(status_code=404, detail="No active NemoClaw query found.")
    if _is_ambiguous_active_lookup(records, case_id=case_id, correlation_id=correlation_id):
        raise HTTPException(
            status_code=409,
            detail={
                "message": "Multiple active NemoClaw queries match. Pass query_id or a visible case_id before updating or closing a query.",
                "candidates": [_public_record_summary(record) for record in records[:10]],
            },
        )
    return _public_record(records[0])


@app.get("/queries/{query_id}")
async def get_query(query_id: str, x_nemoclaw_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_nemoclaw_key)
    record = _store().get_query(query_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"No query found for {query_id}")
    return _public_record(record)


@app.get("/queries/by-correlation/{correlation_id}")
async def get_query_by_correlation(correlation_id: str, x_nemoclaw_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_nemoclaw_key)
    record = _store().get_by_correlation_id(correlation_id)
    if not record:
        raise HTTPException(status_code=404, detail=f"No query found for correlation_id={correlation_id}")
    return _public_record(record)


@app.post("/queries/{query_id}/events")
async def add_event(query_id: str, event: QueryEventRequest, x_nemoclaw_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_nemoclaw_key)
    record = _store().append_event(query_id, event.model_dump())
    return _public_record(record)


@app.post("/queries/{query_id}/close")
async def close_query(query_id: str, payload: QueryCloseRequest, x_nemoclaw_key: str | None = Header(default=None)) -> dict[str, Any]:
    _authorize(x_nemoclaw_key)
    store = _store()
    record = store.close_query(query_id, payload.model_dump())
    close_payload = payload.model_dump()
    callback_payload = _callback_payload(record, close_payload)
    callback_result = _send_callback(record, callback_payload)
    if callback_result:
        record = store.append_event(query_id, {"event_type": "callback", "status": record.get("Status"), "payload": callback_result})
    return {"query": _public_record(record), "result": close_payload, "callback": callback_result}


def _store() -> NemoClawQueryStore:
    return NemoClawQueryStore()


def _authorize(header_value: str | None) -> None:
    load_uipath_env()
    expected = os.getenv("NEMOCLAW_BRIDGE_API_KEY")
    if expected and header_value != expected:
        raise HTTPException(status_code=401, detail="Missing or invalid x-nemoclaw-key header.")


def _start_nemoclaw_handoff(record: dict[str, Any], inbound_request: Request, source_payload: dict[str, Any] | None = None) -> None:
    public_url = os.getenv("NEMOCLAW_PUBLIC_BRIDGE_URL") or str(inbound_request.base_url).rstrip("/")
    payload = source_payload or {}
    thread = threading.Thread(
        target=_handoff_to_nemoclaw,
        args=(record, public_url, payload),
        daemon=True,
    )
    thread.start()


def _handoff_to_nemoclaw(record: dict[str, Any], public_url: str, source_payload: dict[str, Any]) -> None:
    load_uipath_env()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = _resolve_telegram_chat_id(record.get("TelegramChatId") or os.getenv("NEMOCLAW_TELEGRAM_CHAT_ID"), token)
    if not chat_id:
        print(
            f"NemoClaw handoff skipped for query_id={record.get('QueryId')}: no Telegram chat configured",
            file=sys.stderr,
            flush=True,
        )
        return

    prompt = _build_nemoclaw_prompt(record, public_url, source_payload)
    result = _run_openclaw_agent(chat_id, prompt)
    if result.get("ok"):
        print(
            f"NemoClaw handoff submitted query_id={record.get('QueryId')} chat_id={chat_id}",
            file=sys.stderr,
            flush=True,
        )
        return

    print(
        "NemoClaw handoff failed "
        f"query_id={record.get('QueryId')} chat_id={chat_id}: {result.get('error') or result}",
        file=sys.stderr,
        flush=True,
    )
    _notify_telegram_fallback(record, public_url, source_payload, str(result.get("error") or "OpenClaw handoff failed"))


def _build_nemoclaw_prompt(record: dict[str, Any], public_url: str, source_payload: dict[str, Any]) -> str:
    query_text = source_payload.get("query") or record.get("QueryText") or ""
    details = source_payload.get("details")
    if isinstance(details, str):
        details_for_prompt = _maybe_json(details)
    else:
        details_for_prompt = details or {}
    prompt_payload = {
        "query_id": record.get("QueryId"),
        "correlation_id": record.get("CorrelationId"),
        "case_id": record.get("CaseId"),
        "query": query_text,
        "details": details_for_prompt,
        "callback_url_configured": bool(record.get("CallbackUrl")),
        "bridge": public_url,
    }
    return (
        "A UiPath Maestro workflow opened a NemoClaw handoff for Kevin over Telegram.\n\n"
        "Do not paste the raw payload to Kevin. Start a friendly, professional, concise conversation as NemoClaw. "
        "Help Kevin work through the case, ask only the targeted questions needed to satisfy the request, "
        "and make it clear what information you need next. Do not use emojis.\n\n"
        "Use the NemoClaw query tools during the conversation:\n"
        "- Treat this as an active Maestro handoff until you close it. The active Query ID is "
        f"{record.get('QueryId')} and the Case ID is {record.get('CaseId') or '-'}.\n"
        "- The Query ID is the canonical handle for tool updates. If case_id and correlation_id disagree, case_id is authoritative. "
        "Do not infer the current case from a case-looking token inside correlation_id or from memory.\n"
        "- Multiple Maestro handoffs can be open in parallel for the same Telegram user. If you are not certain which case a reply belongs to, "
        "ask Kevin to confirm the case id instead of choosing the latest active query.\n"
        "- If a later Telegram reply does not include a query_id, do not tell Kevin the query_id is missing. "
        "Recover it with nemoclaw_get_query using active=true and the visible case_id. Do not use chat-only lookup when more than one case may be open.\n"
        "- Call nemoclaw_update_query when you ask clarifying questions or record useful guidance.\n"
        "- Call nemoclaw_close_query only when you have enough information to complete the handoff and return the final structured result to Maestro.\n\n"
        "Current handoff payload:\n"
        f"{json.dumps(prompt_payload, indent=2, default=str)}"
    )


def _run_openclaw_agent(chat_id: str, prompt: str) -> dict[str, Any]:
    sandbox_name = os.getenv("SANDBOX_NAME", "").strip()
    if not sandbox_name:
        return {"ok": False, "error": "SANDBOX_NAME is not set."}

    ssh_conf = Path(os.getenv("NEMOCLAW_OPENCLAW_SSH_CONFIG") or f"/tmp/os-ssh-{sandbox_name}.conf")
    try:
        with ssh_conf.open("w", encoding="utf-8") as handle:
            subprocess.run(
                ["openshell", "sandbox", "ssh-config", sandbox_name],
                check=True,
                stdout=handle,
                stderr=subprocess.PIPE,
                text=True,
                timeout=30,
            )
    except Exception as exc:
        return {"ok": False, "error": f"Could not write OpenShell SSH config: {exc}"}

    session_id = _find_openclaw_telegram_session(ssh_conf, sandbox_name, chat_id)
    prompt_b64 = base64.b64encode(prompt.encode()).decode()
    timeout = os.getenv("NEMOCLAW_OPENCLAW_AGENT_TIMEOUT", "600")
    remote_script = (
        f"PROMPT_B64={shlex.quote(prompt_b64)} "
        f"CHAT_ID={shlex.quote(chat_id)} "
        f"SESSION_ID={shlex.quote(session_id or '')} "
        f"AGENT_TIMEOUT={shlex.quote(timeout)} "
        "bash -lc '"
        "prompt=$(printf %s \"$PROMPT_B64\" | base64 -d); "
        "if [ -n \"$SESSION_ID\" ]; then "
        "openclaw agent --session-id \"$SESSION_ID\" "
        "--reply-channel telegram --reply-to \"$CHAT_ID\" "
        "--message \"$prompt\" --deliver --json --timeout \"$AGENT_TIMEOUT\"; "
        "else "
        "openclaw agent --channel telegram --to \"$CHAT_ID\" "
        "--reply-channel telegram --reply-to \"$CHAT_ID\" "
        "--message \"$prompt\" --deliver --json --timeout \"$AGENT_TIMEOUT\"; "
        "fi"
        "'"
    )
    try:
        completed = subprocess.run(
            ["ssh", "-F", str(ssh_conf), f"openshell-{sandbox_name}", remote_script],
            check=False,
            capture_output=True,
            text=True,
            timeout=int(os.getenv("NEMOCLAW_OPENCLAW_TIMEOUT", "600")),
        )
    except Exception as exc:
        return {"ok": False, "error": f"OpenClaw agent command failed: {exc}"}

    if completed.returncode != 0:
        return {
            "ok": False,
            "error": (completed.stderr or completed.stdout or f"OpenClaw exited {completed.returncode}").strip()[-2000:],
        }
    return {"ok": True, "stdout": completed.stdout.strip()[-2000:]}


def _find_openclaw_telegram_session(ssh_conf: Path, sandbox_name: str, chat_id: str) -> str | None:
    try:
        completed = subprocess.run(
            ["ssh", "-F", str(ssh_conf), f"openshell-{sandbox_name}", "openclaw sessions --json"],
            check=False,
            capture_output=True,
            text=True,
            timeout=45,
        )
    except Exception as exc:
        print(
            f"OpenClaw session lookup failed for chat_id={chat_id}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return None

    if completed.returncode != 0:
        print(
            f"OpenClaw session lookup failed for chat_id={chat_id}: {(completed.stderr or completed.stdout).strip()[-500:]}",
            file=sys.stderr,
            flush=True,
        )
        return None

    payload = _first_json_object(completed.stdout)
    sessions = payload.get("sessions") if isinstance(payload, dict) else None
    if not isinstance(sessions, list):
        return None

    session_key_suffix = f":telegram:slash:{chat_id}"
    for session in sessions:
        if not isinstance(session, dict):
            continue
        key = str(session.get("key") or "")
        if key.endswith(session_key_suffix) and session.get("sessionId"):
            return str(session["sessionId"])
    return None


def _first_json_object(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    for index, char in enumerate(stripped):
        if char != "{":
            continue
        try:
            value = json.loads(stripped[index:])
        except json.JSONDecodeError:
            continue
        return value if isinstance(value, dict) else None
    return None


def _notify_telegram_fallback(
    record: dict[str, Any],
    public_url: str,
    source_payload: dict[str, Any] | None = None,
    error: str | None = None,
) -> None:
    load_uipath_env()
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat_id = _resolve_telegram_chat_id(record.get("TelegramChatId") or os.getenv("NEMOCLAW_TELEGRAM_CHAT_ID"), token)
    if not token or not chat_id:
        return
    source_payload = source_payload or {}
    query_text = source_payload.get("query") or record.get("QueryText") or ""
    text = (
        "NemoClaw handoff opened, but I could not start the agent turn automatically.\n\n"
        f"Query ID: {record.get('QueryId')}\n"
        f"Correlation ID: {record.get('CorrelationId') or '-'}\n"
        f"Case ID: {record.get('CaseId') or '-'}\n\n"
        f"Request:\n{_limit_text(str(query_text), 1500)}\n\n"
        "Reply here and ask NemoClaw to fetch the query ID above. "
        "NemoClaw can then use nemoclaw_get_query and nemoclaw_close_query to complete the handoff.\n\n"
        f"Bridge: {public_url}"
    )
    if error:
        text += f"\n\nBridge diagnostic: {_limit_text(error, 500)}"
    body = json.dumps({"chat_id": chat_id, "text": text}).encode()
    req = urlrequest.Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=body,
        headers={"content-type": "application/json"},
        method="POST",
    )
    try:
        with urlrequest.urlopen(req, timeout=15, context=_callback_ssl_context()) as response:
            result = json.loads(response.read().decode(errors="replace") or "{}")
            message = result.get("result", {}) if isinstance(result, dict) else {}
            chat = message.get("chat", {}) if isinstance(message, dict) else {}
            print(
                "Telegram notification sent "
                f"query_id={record.get('QueryId')} "
                f"message_id={message.get('message_id')} "
                f"chat_id={chat.get('id') or chat_id} "
                f"chat_type={chat.get('type') or 'unknown'}",
                file=sys.stderr,
                flush=True,
            )
    except Exception as exc:
        print(
            f"Telegram notification failed for query_id={record.get('QueryId')}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return


def _resolve_telegram_chat_id(chat_id: Any, token: str | None) -> str | None:
    if chat_id in (None, ""):
        return None
    target = str(chat_id).strip()
    if not target.startswith("@") or not token:
        return target

    default_chat_id = os.getenv("NEMOCLAW_TELEGRAM_CHAT_ID")
    if not default_chat_id or default_chat_id == target:
        return target

    default_username = _get_telegram_chat_username(token, default_chat_id)
    if default_username and default_username.lower() == target.lstrip("@").lower():
        return default_chat_id
    return target


def _telegram_chat_candidates(chat_id: Any, token: str | None) -> list[str]:
    target = str(chat_id).strip() if chat_id not in (None, "") else ""
    candidates = []
    if target:
        candidates.append(target)
    resolved = _resolve_telegram_chat_id(target, token) if target else None
    if resolved:
        candidates.append(resolved)
    if token and resolved and not str(resolved).startswith("@"):
        username = _get_telegram_chat_username(token, str(resolved))
        if username:
            candidates.append(f"@{username}")
    return list(dict.fromkeys(candidates))


def _get_telegram_chat_username(token: str, chat_id: str) -> str | None:
    params = urlparse.urlencode({"chat_id": chat_id})
    req = urlrequest.Request(f"https://api.telegram.org/bot{token}/getChat?{params}")
    try:
        with urlrequest.urlopen(req, timeout=15, context=_callback_ssl_context()) as response:
            payload = json.loads(response.read().decode(errors="replace") or "{}")
    except Exception as exc:
        print(
            f"Telegram username lookup failed for chat_id={chat_id}: {exc}",
            file=sys.stderr,
            flush=True,
        )
        return None

    result = payload.get("result", {}) if isinstance(payload, dict) else {}
    username = result.get("username") if isinstance(result, dict) else None
    return str(username) if username else None


def _send_callback(record: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any] | None:
    callback_url = record.get("CallbackUrl")
    if not callback_url:
        return None
    data = json.dumps(payload).encode()
    req = urlrequest.Request(
        callback_url,
        data=data,
        headers={
            "content-type": "application/json",
            "accept": "application/json",
            "user-agent": "NemoClawBridge/0.1",
            "x-correlation-id": str(record.get("CorrelationId") or ""),
        },
        method="POST",
    )
    try:
        with urlrequest.urlopen(req, timeout=30, context=_callback_ssl_context()) as response:
            return {"ok": True, "status": response.status, "body": response.read().decode(errors="replace")[:2000]}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def _callback_ssl_context() -> ssl.SSLContext | None:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return None


def _callback_payload(record: dict[str, Any], close_payload: dict[str, Any]) -> dict[str, Any]:
    payload = _public_record(record)
    if close_payload.get("summary") or close_payload.get("answer"):
        payload["summary"] = close_payload.get("summary") or close_payload.get("answer")
    for target, source in (
        ("resolution_data", "resolution_data"),
        ("structured_result", "structured_result"),
        ("transcript_summary", "transcript_summary"),
        ("confidence", "confidence"),
        ("error", "error"),
        ("followups", "followups"),
    ):
        if source in close_payload and close_payload[source] not in (None, ""):
            payload[target] = close_payload[source]
    payload["close_payload"] = close_payload
    return payload


def _public_record(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": record.get("Id"),
        "query_id": record.get("QueryId"),
        "correlation_id": record.get("CorrelationId"),
        "case_id": record.get("CaseId"),
        "status": record.get("Status"),
        "query": record.get("QueryText"),
        "details": _maybe_json(record.get("DetailsJson")),
        "callback_url": record.get("CallbackUrl"),
        "telegram_chat_id": record.get("TelegramChatId"),
        "started_at": record.get("StartedAt"),
        "updated_at": record.get("UpdatedAt"),
        "completed_at": record.get("CompletedAt"),
        "summary": record.get("Summary"),
        "resolution_data": _maybe_json(record.get("ResolutionJson")),
        "transcript_summary": record.get("TranscriptSummary"),
        "confidence": record.get("Confidence"),
        "error": record.get("ErrorMessage"),
        "last_event": _maybe_json(record.get("LastEventJson")),
    }


def _public_record_summary(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "query_id": record.get("QueryId"),
        "case_id": record.get("CaseId"),
        "correlation_id": record.get("CorrelationId"),
        "status": record.get("Status"),
        "query": record.get("QueryText"),
        "started_at": record.get("StartedAt"),
        "updated_at": record.get("UpdatedAt"),
    }


def _is_ambiguous_active_lookup(
    records: list[dict[str, Any]],
    *,
    case_id: str | None,
    correlation_id: str | None,
) -> bool:
    if len(records) <= 1:
        return False
    if case_id:
        return False
    if not correlation_id:
        return True
    case_ids = {record.get("CaseId") for record in records if record.get("CaseId")}
    return len(case_ids) > 1


def _maybe_json(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return value


def _limit_text(value: str, limit: int) -> str:
    if len(value) <= limit:
        return value
    return f"{value[: limit - 15]}...[truncated]"


def main() -> None:
    load_uipath_env()
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("NEMOCLAW_BRIDGE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("NEMOCLAW_BRIDGE_PORT", "4116")))
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
