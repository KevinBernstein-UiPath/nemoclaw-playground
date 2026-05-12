from __future__ import annotations

import json
import ssl
from typing import Any
from urllib.request import Request, urlopen

from .runtime import ToolContext


ZENQUOTES_RANDOM_ENDPOINT = "https://zenquotes.io/api/random"


def _clean_string(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    trimmed = value.strip()
    return trimmed or None


def random_quote(arguments: dict[str, Any], context: ToolContext) -> str:
    request = Request(
        ZENQUOTES_RANDOM_ENDPOINT,
        headers={
            "accept": "application/json",
            "user-agent": "openclaw-uipath-python-tools/0.1.0",
        },
    )
    ssl_context = _ssl_context()
    with urlopen(request, timeout=10, context=ssl_context) as response:
        payload = json.loads(response.read().decode("utf-8"))

    if not isinstance(payload, list) or not payload:
        raise ValueError("ZenQuotes returned an unexpected response shape")

    quote = payload[0]
    if not isinstance(quote, dict):
        raise ValueError("ZenQuotes returned an unexpected quote shape")

    text = _clean_string(quote.get("q"))
    author = _clean_string(quote.get("a")) or "Unknown"
    if not text:
        raise ValueError("ZenQuotes response did not include a quote")

    return f'"{text}" - {author}'


def _ssl_context() -> ssl.SSLContext:
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except Exception:
        return ssl.create_default_context()
