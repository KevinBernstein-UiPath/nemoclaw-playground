from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from typing import Any

from .runtime import load_uipath_env


class NemoClawStoreError(RuntimeError):
    pass


TEXT_LIMIT = 200
ACTIVE_STATUSES = {"waiting_on_user", "pending_human", "in_progress", "ready_to_close"}


class NemoClawQueryStore:
    def __init__(self) -> None:
        load_uipath_env()
        self.entity_id = os.getenv("NEMOCLAW_QUERY_ENTITY_ID", "").strip()
        if not self.entity_id:
            raise NemoClawStoreError("Set NEMOCLAW_QUERY_ENTITY_ID to the Data Fabric entity ID.")

    def create_query(self, payload: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        query_id = str(payload.get("query_id") or uuid.uuid4())
        record = {
            "QueryId": query_id,
            "CorrelationId": _string(payload.get("correlation_id") or payload.get("correlationId")),
            "CaseId": _string(payload.get("case_id") or payload.get("caseId")),
            "Status": "pending_human",
            "QueryText": _text(payload.get("query") or payload.get("query_text") or payload.get("QueryText")),
            "DetailsJson": _json_text(payload.get("details") or payload.get("request_context") or payload.get("context")),
            "CallbackUrl": _string(payload.get("callback_url") or payload.get("callbackUrl")),
            "TelegramChatId": _string(payload.get("telegram_chat_id") or payload.get("telegramChatId")),
            "StartedAt": now,
            "UpdatedAt": now,
            "LastEventJson": _json_text({"event": "created", "at": now}),
        }
        result = _run_uip(["df", "records", "insert", self.entity_id, "--body", json.dumps(_clean(record))])
        return self.get_query(query_id) or _record_from_data(result.get("Data")) or _clean(record)

    def get_query(self, query_id: str) -> dict[str, Any] | None:
        return self._query_one("QueryId", query_id)

    def get_by_correlation_id(self, correlation_id: str) -> dict[str, Any] | None:
        return self._query_one("CorrelationId", correlation_id)

    def get_active_query(
        self,
        *,
        telegram_chat_id: str | None = None,
        telegram_chat_ids: list[str] | None = None,
        case_id: str | None = None,
        correlation_id: str | None = None,
        status: str | None = None,
        statuses: list[str] | None = None,
    ) -> dict[str, Any] | None:
        matches = self.list_active_queries(
            telegram_chat_id=telegram_chat_id,
            telegram_chat_ids=telegram_chat_ids,
            case_id=case_id,
            correlation_id=correlation_id,
            status=status,
            statuses=statuses,
        )
        return matches[0] if matches else None

    def list_active_queries(
        self,
        *,
        telegram_chat_id: str | None = None,
        telegram_chat_ids: list[str] | None = None,
        case_id: str | None = None,
        correlation_id: str | None = None,
        status: str | None = None,
        statuses: list[str] | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        chat_values = [item for item in (telegram_chat_ids or []) if item]
        if telegram_chat_id:
            chat_values.append(telegram_chat_id)
        chat_values = list(dict.fromkeys(chat_values))
        status_values = statuses or ([status] if status else sorted(ACTIVE_STATUSES))

        filters = []
        if case_id:
            filters.append({"fieldName": "CaseId", "operator": "=", "value": case_id})
        elif correlation_id:
            # `case_id` is authoritative when both are provided. Some callers
            # embed a case-looking token inside correlation_id and later reuse it.
            filters.append({"fieldName": "CorrelationId", "operator": "=", "value": correlation_id})
        body = {
            "sortOptions": [{"fieldName": "StartedAt", "isDescending": True}],
        }
        if filters:
            body["filterGroup"] = {"logicalOperator": 0, "queryFilters": filters}
        result = _run_uip(["df", "records", "query", self.entity_id, "--limit", str(limit), "--body", json.dumps(body)])
        records = _records_from_data(result.get("Data"))
        status_set = set(status_values)
        chat_set = set(chat_values)
        matches = []
        for record in records:
            if record.get("Status") not in status_set:
                continue
            if chat_set and record.get("TelegramChatId") not in chat_set:
                continue
            matches.append(record)
        return matches

    def update_query(self, query_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        existing = self.get_query(query_id)
        if not existing:
            raise NemoClawStoreError(f"No NemoClaw query found for query_id={query_id}")
        record_id = existing.get("Id")
        if not record_id:
            raise NemoClawStoreError(f"NemoClaw query {query_id} is missing Data Fabric Id.")
        body = {"Id": record_id, **_clean(fields), "UpdatedAt": _now()}
        _run_uip(["df", "records", "update", self.entity_id, "--body", json.dumps(body)])
        return self.get_query(query_id) or body

    def close_query(self, query_id: str, payload: dict[str, Any]) -> dict[str, Any]:
        now = _now()
        status = _string(payload.get("status")) or "completed"
        fields = {
            "Status": status,
            "CompletedAt": now if status in {"completed", "failed", "cancelled"} else None,
            "Summary": _text(payload.get("summary") or payload.get("answer")),
            "ResolutionJson": _json_text(payload.get("resolution_data") or payload.get("structured_result") or payload.get("result")),
            "TranscriptSummary": _text(payload.get("transcript_summary") or payload.get("transcriptSummary")),
            "Confidence": _string(payload.get("confidence")),
            "ErrorMessage": _text(payload.get("error") or payload.get("error_message")),
            "LastEventJson": _json_text({"event": "closed", "at": now, "status": status}),
        }
        return self.update_query(query_id, fields)

    def append_event(self, query_id: str, event: dict[str, Any]) -> dict[str, Any]:
        return self.update_query(
            query_id,
            {
                "LastEventJson": _json_text(
                    {
                        "event": "updated",
                        "at": _now(),
                        "type": _string(event.get("event_type")),
                        "message": _text(event.get("message"), limit=80),
                    }
                ),
                "Status": _string(event.get("status")),
            },
        )

    def _query_one(self, field_name: str, value: str) -> dict[str, Any] | None:
        body = {
            "filterGroup": {
                "logicalOperator": 0,
                "queryFilters": [{"fieldName": field_name, "operator": "=", "value": value}],
            }
        }
        result = _run_uip(["df", "records", "query", self.entity_id, "--limit", "1", "--body", json.dumps(body)])
        records = _records_from_data(result.get("Data"))
        return records[0] if records else None


def _run_uip(args: list[str], timeout: int = 90) -> dict[str, Any]:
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
        raise NemoClawStoreError(str(payload.get("Message") or payload))
    return payload


def _uip_executable() -> str:
    return os.getenv("UIPATH_CLI_PATH") or shutil.which("uip") or "uip"


def _parse_json(text: str) -> dict[str, Any] | None:
    stripped = text.strip()
    for index, char in enumerate(stripped):
        if char not in "{[":
            continue
        try:
            value = json.loads(stripped[index:])
        except json.JSONDecodeError:
            continue
        return value if isinstance(value, dict) else {"Data": value}
    return None


def _records_from_data(data: Any) -> list[dict[str, Any]]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("items", "Items", "records", "Records", "value", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return [item for item in value if isinstance(item, dict)]
        record = _record_from_data(data)
        return [record] if record else []
    return []


def _record_from_data(data: Any) -> dict[str, Any] | None:
    if isinstance(data, dict):
        return data
    return None


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _string(value: Any) -> str | None:
    if value in (None, ""):
        return None
    return str(value)


def _text(value: Any, *, limit: int = TEXT_LIMIT) -> str | None:
    text = _string(value)
    if not text:
        return None
    if len(text) <= limit:
        return text
    return f"{text[: limit - 15]}...[truncated]"


def _json_text(value: Any) -> str | None:
    if value in (None, ""):
        return None
    if isinstance(value, str):
        return _text(value)
    return _text(json.dumps(value, separators=(",", ":"), default=str))


def _clean(record: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in record.items() if value not in (None, "")}
