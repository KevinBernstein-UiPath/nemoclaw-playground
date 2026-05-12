#!/usr/bin/env python3
"""OpenAI-compatible proxy for UiPath LLM Gateway.

OpenClaw can speak to OpenAI-compatible model providers. UiPath's Python SDK
exposes the LLM Gateway as SDK services, so this process bridges the two:

OpenClaw -> /v1/chat/completions -> UiPath().llm normalized gateway
"""

from __future__ import annotations

import argparse
import json
import os
import time
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, StreamingResponse
from uipath.platform import UiPath
from uipath.platform.chat._llm_gateway_service import (  # type: ignore
    DEFAULT_LLM_HEADERS,
    NORMALIZED_API_VERSION,
)
from uipath.utils import EndpointManager


DEFAULT_MODEL = "anthropic.claude-sonnet-4-5-20250929-v1:0"
DEFAULT_MAX_TOKENS = 4096
REPO_ROOT = Path(__file__).resolve().parents[1]

app = FastAPI(title="NemoClaw UiPath LLM Proxy", version="0.1.0")


def load_env_file(path: Path, *, override: bool = False) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text().splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if override or key not in os.environ:
            os.environ[key] = value


def load_runtime_env() -> None:
    load_env_file(Path.cwd() / ".env")
    load_env_file(REPO_ROOT / ".env")
    load_env_file(Path.home() / ".uipath" / ".auth", override=True)
    normalize_uipath_url()
    os.environ.setdefault("UIPATH_LLM_SERVICE", "agenthub")


def normalize_uipath_url() -> None:
    url = os.getenv("UIPATH_URL")
    org = os.getenv("UIPATH_ORGANIZATION_NAME")
    tenant = os.getenv("UIPATH_TENANT_NAME")
    if not url or not org or not tenant:
        return
    parsed = urlparse(url)
    if parsed.path.strip("/"):
        return
    os.environ["UIPATH_URL"] = f"{url.rstrip('/')}/{org}/{tenant}"


def selected_model(requested_model: str | None = None) -> str:
    return requested_model or os.getenv("UIPATH_LLM_MODEL") or DEFAULT_MODEL


def normalize_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for message in messages:
        item = dict(message)
        if item.get("role") == "tool":
            content = item.get("content", "")
            if isinstance(content, list):
                content = "\n".join(
                    part.get("text", "") if isinstance(part, dict) else str(part)
                    for part in content
                )
            if not isinstance(content, dict) or "call_id" not in content:
                item["content"] = {
                    "result": content,
                    "call_id": item.get("tool_call_id"),
                }
        tool_calls = item.get("tool_calls")
        if isinstance(tool_calls, list):
            converted = []
            for call in tool_calls:
                converted.append(normalize_tool_call_for_uipath(call))
            item["tool_calls"] = converted
        normalized.append(item)
    return normalized


def normalize_tool_call_for_uipath(call: dict[str, Any]) -> dict[str, Any]:
    if "function" not in call:
        return call
    function = call.get("function") or {}
    arguments = function.get("arguments")
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            arguments = {"raw": arguments}
    return {
        "id": call.get("id") or f"call_{uuid.uuid4().hex[:12]}",
        "name": function.get("name") or call.get("name"),
        "arguments": arguments or {},
    }


def normalize_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if not tools:
        return None
    normalized = []
    for tool in tools:
        if tool.get("type") == "function" and isinstance(tool.get("function"), dict):
            function = tool["function"]
            normalized.append(
                {
                    "name": function.get("name"),
                    "description": function.get("description"),
                    "parameters": function.get("parameters") or {"type": "object", "properties": {}},
                }
            )
        else:
            normalized.append(tool)
    return normalized


def normalize_tool_choice(choice: Any) -> Any:
    if choice is None:
        return choice
    if choice in ("auto", "none", "required"):
        return {"type": choice}
    if isinstance(choice, dict):
        if choice.get("type") == "function":
            name = (choice.get("function") or {}).get("name")
            return {"type": "tool", "name": name} if name else "auto"
        if choice.get("type") == "tool":
            return choice
        if choice.get("type") in ("auto", "none", "required"):
            return choice
    return choice


def build_uipath_request(body: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    model = selected_model(body.get("model"))
    request_body: dict[str, Any] = {
        "messages": normalize_messages(body.get("messages") or []),
        "max_tokens": body.get("max_tokens")
        or body.get("max_completion_tokens")
        or int(os.getenv("UIPATH_LLM_MAX_TOKENS", str(DEFAULT_MAX_TOKENS))),
        "temperature": body.get("temperature", float(os.getenv("UIPATH_LLM_TEMPERATURE", "0"))),
        "n": body.get("n", 1),
        "frequency_penalty": body.get("frequency_penalty", 0),
        "presence_penalty": body.get("presence_penalty", 0),
    }
    if body.get("top_p") is not None:
        request_body["top_p"] = body["top_p"]
    if body.get("top_k") is not None:
        request_body["top_k"] = body["top_k"]
    if body.get("response_format") is not None:
        request_body["response_format"] = body["response_format"]
    tools = normalize_tools(body.get("tools"))
    if tools:
        request_body["tools"] = tools
    tool_choice = normalize_tool_choice(body.get("tool_choice"))
    if tool_choice is not None:
        request_body["tool_choice"] = tool_choice
    return model, request_body


async def call_uipath_gateway(body: dict[str, Any]) -> dict[str, Any]:
    load_runtime_env()
    model, request_body = build_uipath_request(body)
    sdk = UiPath()
    endpoint = "/" + EndpointManager.get_normalized_endpoint()
    headers = {
        **DEFAULT_LLM_HEADERS,
        "X-UiPath-LlmGateway-NormalizedApi-ModelName": model,
    }
    response = await sdk.llm.request_async(
        "POST",
        endpoint,
        json=request_body,
        params={"api-version": NORMALIZED_API_VERSION},
        headers=headers,
    )
    data = response.json()
    data["model"] = data.get("model") or model
    return to_openai_response(data, model=model)


def to_openai_response(data: dict[str, Any], *, model: str) -> dict[str, Any]:
    choices = []
    for index, choice in enumerate(data.get("choices") or []):
        message = dict(choice.get("message") or {})
        if message.get("tool_calls"):
            message["tool_calls"] = [
                to_openai_tool_call(call, i) for i, call in enumerate(message["tool_calls"])
            ]
        finish_reason = choice.get("finish_reason")
        if finish_reason in {"tool_use", "tool"}:
            finish_reason = "tool_calls"
        elif finish_reason in {"end_turn", "stop_sequence"}:
            finish_reason = "stop"
        choices.append(
            {
                "index": choice.get("index", index),
                "message": message,
                "finish_reason": finish_reason or "stop",
            }
        )
    return {
        "id": data.get("id") or f"chatcmpl-{uuid.uuid4().hex}",
        "object": data.get("object") or "chat.completion",
        "created": data.get("created") or int(time.time()),
        "model": data.get("model") or model,
        "choices": choices,
        "usage": data.get("usage")
        or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    }


def to_openai_tool_call(call: dict[str, Any], index: int) -> dict[str, Any]:
    if call.get("type") == "function" and "function" in call:
        converted = dict(call)
        converted.setdefault("id", f"call_{uuid.uuid4().hex[:12]}")
        converted.setdefault("index", index)
        return converted
    arguments = call.get("arguments") or {}
    if not isinstance(arguments, str):
        arguments = json.dumps(arguments, separators=(",", ":"))
    return {
        "id": call.get("id") or f"call_{uuid.uuid4().hex[:12]}",
        "index": index,
        "type": "function",
        "function": {
            "name": call.get("name"),
            "arguments": arguments,
        },
    }


def stream_openai_response(response: dict[str, Any]):
    completion_id = response["id"]
    model = response["model"]
    created = response["created"]
    for choice in response.get("choices") or []:
        message = choice.get("message") or {}
        delta: dict[str, Any] = {"role": message.get("role", "assistant")}
        if message.get("content") is not None:
            delta["content"] = message["content"]
        if message.get("tool_calls"):
            delta["tool_calls"] = message["tool_calls"]
        chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": choice.get("index", 0), "delta": delta, "finish_reason": None}],
        }
        yield f"data: {json.dumps(chunk, separators=(',', ':'))}\n\n"
        done = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": choice.get("index", 0),
                    "delta": {},
                    "finish_reason": choice.get("finish_reason") or "stop",
                }
            ],
        }
        yield f"data: {json.dumps(done, separators=(',', ':'))}\n\n"
    yield "data: [DONE]\n\n"


@app.get("/health")
async def health() -> dict[str, Any]:
    load_runtime_env()
    return {
        "ok": True,
        "model": selected_model(),
        "uipath_url_configured": bool(os.getenv("UIPATH_URL")),
        "uipath_token_configured": bool(os.getenv("UIPATH_ACCESS_TOKEN")),
    }


@app.get("/v1/models")
@app.get("/models")
async def models() -> dict[str, Any]:
    model = selected_model()
    return {
        "object": "list",
        "data": [
            {
                "id": model,
                "object": "model",
                "created": int(time.time()),
                "owned_by": "uipath",
            }
        ],
    }


@app.post("/v1/chat/completions")
@app.post("/chat/completions")
async def chat_completions(request: Request):
    body = await request.json()
    try:
        response = await call_uipath_gateway(body)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if body.get("stream"):
        return StreamingResponse(stream_openai_response(response), media_type="text/event-stream")
    return JSONResponse(response)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("UIPATH_LLM_PROXY_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("UIPATH_LLM_PROXY_PORT", "4114")))
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
