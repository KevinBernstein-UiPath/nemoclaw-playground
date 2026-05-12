from __future__ import annotations

import json
import os
import shutil
import subprocess
from typing import Any

from .runtime import ToolContext, load_uipath_env


OUTLOOK_CONNECTOR = "uipath-microsoft-outlook365"
DEFAULT_FOLDER_ID = "inbox"
DEFAULT_FOLDER_KEY = "b2eb736d-50f9-4994-b401-1b1ad6083fae"


class UiPathCliError(RuntimeError):
    def __init__(self, payload: dict[str, Any], returncode: int) -> None:
        self.payload = payload
        self.returncode = returncode
        message = payload.get("Message") or payload.get("Instructions") or f"uip failed with code {returncode}"
        super().__init__(str(message))


def search_emails(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Return read-only Outlook email summaries through UiPath Integration Service."""
    load_uipath_env()
    try:
        connection_id = _string_arg(arguments, "connection_id") or _outlook_connection_id()
        limit = _int_arg(arguments, "limit", 10, minimum=1, maximum=50)
        query_text = _string_arg(arguments, "query")
        raw_filter = _string_arg(arguments, "filter")
        max_fetch = _int_arg(
            arguments,
            "max_fetch",
            max(limit, 25) if query_text else limit,
            minimum=limit,
            maximum=100,
        )
        include_body = _bool_arg(arguments, "include_body", False)

        query_parameters: dict[str, Any] = {
            "parentFolderId": _string_arg(arguments, "folder_id")
            or os.getenv("UIPATH_OUTLOOK_FOLDER_ID")
            or DEFAULT_FOLDER_ID,
            "limit": str(max_fetch),
            "unReadOnly": _bool_arg(arguments, "unread_only", False),
            "withAttachmentsOnly": _bool_arg(arguments, "with_attachments_only", False),
            "includeSubfolders": _bool_arg(arguments, "include_subfolders", False),
            "markAsRead": _bool_arg(arguments, "mark_as_read", False),
            "importance": _string_arg(arguments, "importance") or "any",
        }
        if raw_filter:
            query_parameters["filter"] = raw_filter

        payload = _run_uip(
            [
                "is",
                "resources",
                "execute",
                "list",
                OUTLOOK_CONNECTOR,
                "ListEmails",
                "--connection-id",
                connection_id,
                "--query",
                json.dumps(query_parameters),
            ],
            timeout=90,
        )
        items = _extract_items(payload)
        emails = [_summarize_email(item, include_body=include_body) for item in items if isinstance(item, dict)]
        if query_text:
            needle = query_text.casefold()
            emails = [email for email in emails if needle in _search_blob(email)]
        emails = emails[:limit]

        return _json_result(
            {
                "source": "uipath-integration-service",
                "connector": OUTLOOK_CONNECTOR,
                "connection_id": connection_id,
                "folder_id": query_parameters["parentFolderId"],
                "count": len(emails),
                "emails": emails,
            }
        )
    except UiPathCliError as exc:
        return _error_result("UiPath Outlook email search failed", exc.payload)


def invoke_email_flow(arguments: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    """Invoke a deployed UiPath Flow process when a release key is configured."""
    load_uipath_env()
    process_key = _string_arg(arguments, "process_key") or os.getenv("UIPATH_EMAIL_FLOW_PROCESS_KEY")
    release_key = _string_arg(arguments, "release_key") or os.getenv("UIPATH_EMAIL_FLOW_RELEASE_KEY")
    folder_key = _string_arg(arguments, "folder_key") or os.getenv("UIPATH_EMAIL_FLOW_FOLDER_KEY") or DEFAULT_FOLDER_KEY
    inputs = arguments.get("inputs") if isinstance(arguments.get("inputs"), dict) else {}

    if not process_key:
        return _json_result(
            {
                "ok": False,
                "message": "Set UIPATH_EMAIL_FLOW_PROCESS_KEY or pass process_key after the Flow is deployed as a runnable process.",
                "published_package": "NemoEmailAccessSolution@1.0.1",
                "studio_web_solution_id": "768cb223-4ea9-4ac9-b0de-08deaf5d898b",
            }
        )

    command = [
        "flow",
        "process",
        "run",
        process_key,
        folder_key,
        "--inputs",
        json.dumps(inputs),
    ]
    if release_key:
        command.extend(["--release-key", release_key])

    try:
        payload = _run_uip(command, timeout=90)
        return _json_result(payload.get("Data", payload))
    except UiPathCliError as exc:
        return _error_result("UiPath Flow invocation failed", exc.payload)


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


def _outlook_connection_id() -> str:
    configured = os.getenv("UIPATH_OUTLOOK_CONNECTION_ID")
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


def _extract_items(payload: dict[str, Any]) -> list[Any]:
    data = payload.get("Data")
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("items", "value", "results", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return value
    return []


def _summarize_email(item: dict[str, Any], *, include_body: bool) -> dict[str, Any]:
    from_contact = _email_contact(_nested(item, "from.emailAddress"))
    sender_contact = _email_contact(_nested(item, "sender.emailAddress"))
    to_recipients = _email_contacts(item.get("toRecipients"))
    cc_recipients = _email_contacts(item.get("ccRecipients"))
    bcc_recipients = _email_contacts(item.get("bccRecipients"))
    reply_to = _email_contacts(item.get("replyTo"))
    summary = {
        "id": _nested(item, "id"),
        "subject": _nested(item, "subject"),
        "from": from_contact or sender_contact,
        "sender": sender_contact,
        "from_name": (from_contact or sender_contact or {}).get("name"),
        "from_email": (from_contact or sender_contact or {}).get("email"),
        "to_recipients": to_recipients,
        "cc_recipients": cc_recipients,
        "bcc_recipients": bcc_recipients,
        "reply_to": reply_to,
        "recipients": {
            "to": to_recipients,
            "cc": cc_recipients,
            "bcc": bcc_recipients,
            "reply_to": reply_to,
        },
        "receivedDateTime": _nested(item, "receivedDateTime"),
        "sentDateTime": _nested(item, "sentDateTime"),
        "createdDateTime": _nested(item, "createdDateTime"),
        "lastModifiedDateTime": _nested(item, "lastModifiedDateTime"),
        "bodyPreview": _nested(item, "bodyPreview"),
        "bodyContentType": _nested(item, "body.contentType"),
        "webLink": _nested(item, "webLink"),
        "isRead": _nested(item, "isRead"),
        "isDraft": _nested(item, "isDraft"),
        "hasAttachments": _nested(item, "hasAttachments"),
        "importance": _nested(item, "importance"),
        "categories": item.get("categories") or [],
        "flag": item.get("flag") or {},
        "inferenceClassification": _nested(item, "inferenceClassification"),
        "isReadReceiptRequested": _nested(item, "isReadReceiptRequested"),
        "isDeliveryReceiptRequested": _nested(item, "isDeliveryReceiptRequested"),
        "parentFolderId": _nested(item, "parentFolderId"),
        "message_ids": {
            "internetMessageId": _nested(item, "internetMessageId"),
            "conversationId": _nested(item, "conversationId"),
            "conversationIndex": _nested(item, "conversationIndex"),
            "changeKey": _nested(item, "changeKey"),
            "odataEtag": item.get("@odata.etag"),
        },
        "internetMessageId": _nested(item, "internetMessageId"),
        "conversationId": _nested(item, "conversationId"),
        "conversationIndex": _nested(item, "conversationIndex"),
        "changeKey": _nested(item, "changeKey"),
        "odataEtag": item.get("@odata.etag"),
    }
    headers = _message_headers(item.get("internetMessageHeaders"))
    if headers:
        summary["internetMessageHeaders"] = headers
    if include_body:
        body = _nested(item, "body.content")
        if isinstance(body, str):
            summary["body"] = body[:4000]
    return {key: value for key, value in summary.items() if value not in (None, "")}


def _email_contact(value: Any) -> dict[str, str] | None:
    if not isinstance(value, dict):
        return None
    address = value.get("address")
    name = value.get("name")
    contact = {
        "name": str(name) if name not in (None, "") else "",
        "email": str(address).lower() if address not in (None, "") else "",
    }
    if not contact["name"] and contact["email"]:
        contact["name"] = contact["email"]
    if not contact["email"] and not contact["name"]:
        return None
    return contact


def _email_contacts(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    contacts = []
    for item in value:
        if not isinstance(item, dict):
            continue
        contact = _email_contact(item.get("emailAddress"))
        if contact:
            contacts.append(contact)
    return contacts


def _message_headers(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    headers = []
    for item in value:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        header_value = item.get("value")
        if name in (None, "") or header_value in (None, ""):
            continue
        headers.append({"name": str(name), "value": str(header_value)})
    return headers


def _nested(value: dict[str, Any], path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _search_blob(email: dict[str, Any]) -> str:
    values = [
        email.get("subject"),
        email.get("from_name"),
        email.get("from_email"),
        email.get("bodyPreview"),
        email.get("body"),
    ]
    for key in ("to_recipients", "cc_recipients", "bcc_recipients", "reply_to"):
        for contact in email.get(key) or []:
            if isinstance(contact, dict):
                values.extend([contact.get("name"), contact.get("email")])
    return "\n".join(str(value).casefold() for value in values if value)


def _string_arg(arguments: dict[str, Any], key: str) -> str | None:
    value = arguments.get(key)
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def _bool_arg(arguments: dict[str, Any], key: str, default: bool) -> bool:
    value = arguments.get(key, default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "y", "on"}
    return bool(value)


def _int_arg(arguments: dict[str, Any], key: str, default: int, *, minimum: int, maximum: int) -> int:
    value = arguments.get(key, default)
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, min(maximum, parsed))


def _json_result(payload: dict[str, Any]) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, indent=2)}]}


def _error_result(title: str, payload: dict[str, Any]) -> dict[str, Any]:
    message = str(payload.get("Message") or "Unknown error")
    instructions = str(payload.get("Instructions") or "")
    if "AADSTS530003" in instructions or "AADSTS530003" in message:
        text = (
            f"{title}: Microsoft Conditional Access blocked the Outlook token refresh "
            "(AADSTS530003: managed device required). Re-authenticate the Outlook "
            "Integration Service connection from an enrolled/compliant device, then retry."
        )
        return {"content": [{"type": "text", "text": text}]}
    text = f"{title}: {message[:1200]}"
    if instructions:
        text += f"\n\nDetails: {instructions[:1200]}"
    return {"content": [{"type": "text", "text": text}]}
