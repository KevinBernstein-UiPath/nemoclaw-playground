#!/usr/bin/env python3
"""Host-side Python tool server for the generic OpenClaw TypeScript wrapper."""

from __future__ import annotations

import argparse
import importlib
import inspect
import json
import os
import sys
from pathlib import Path
from typing import Any, Callable

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from python_tools.runtime import ToolContext, load_uipath_env


DEFAULT_MANIFEST = REPO_ROOT / "plugins" / "uipath-python-tools" / "tools.json"

app = FastAPI(title="NemoClaw UiPath Python Tools", version="0.1.0")


class InvokeRequest(BaseModel):
    arguments: dict[str, Any] = Field(default_factory=dict)
    metadata: dict[str, Any] = Field(default_factory=dict)


def manifest_path() -> Path:
    return Path(os.getenv("UIPATH_PYTHON_TOOLS_MANIFEST", str(DEFAULT_MANIFEST)))


def load_manifest() -> dict[str, Any]:
    with manifest_path().open() as f:
        manifest = json.load(f)
    tools = manifest.get("tools")
    if not isinstance(tools, list):
        raise ValueError("Tool manifest must include a tools array")
    return manifest


def find_tool(tool_name: str) -> dict[str, Any]:
    for tool in load_manifest()["tools"]:
        if tool.get("name") == tool_name:
            return tool
    raise KeyError(tool_name)


def import_handler(reference: str) -> Callable[..., Any]:
    if ":" not in reference:
        raise ValueError(f"Handler reference must be module:function, got {reference!r}")
    module_name, function_name = reference.split(":", 1)
    module = importlib.import_module(module_name)
    handler = getattr(module, function_name)
    if not callable(handler):
        raise TypeError(f"Handler {reference!r} is not callable")
    return handler


def normalize_tool_result(result: Any) -> dict[str, Any]:
    if isinstance(result, dict) and isinstance(result.get("content"), list):
        return result
    if isinstance(result, str):
        text = result
    else:
        text = json.dumps(result, indent=2, default=str)
    return {"content": [{"type": "text", "text": text}]}


async def call_handler(handler: Callable[..., Any], arguments: dict[str, Any], context: ToolContext) -> Any:
    value = handler(arguments, context)
    if inspect.isawaitable(value):
        return await value
    return value


@app.get("/health")
async def health() -> dict[str, Any]:
    load_uipath_env()
    manifest = load_manifest()
    return {
        "ok": True,
        "tools": [tool.get("name") for tool in manifest["tools"]],
        "uipath_url_configured": bool(os.getenv("UIPATH_URL")),
        "uipath_token_configured": bool(os.getenv("UIPATH_ACCESS_TOKEN")),
    }


@app.get("/tools")
async def tools() -> dict[str, Any]:
    manifest = load_manifest()
    public_tools = []
    for tool in manifest["tools"]:
        public_tools.append(
            {
                "name": tool.get("name"),
                "description": tool.get("description"),
                "parameters": tool.get("parameters") or {"type": "object", "properties": {}},
            }
        )
    return {"tools": public_tools}


@app.post("/invoke/{tool_name}")
async def invoke(tool_name: str, request: InvokeRequest) -> dict[str, Any]:
    try:
        tool = find_tool(tool_name)
        handler = import_handler(tool["handler"])
        context = ToolContext(tool_name=tool_name, metadata=request.metadata)
        result = await call_handler(handler, request.arguments, context)
        return normalize_tool_result(result)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=f"Unknown Python tool: {tool_name}") from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default=os.getenv("UIPATH_PYTHON_TOOLS_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.getenv("UIPATH_PYTHON_TOOLS_PORT", "4115")))
    args = parser.parse_args()
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
