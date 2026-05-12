from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse


@dataclass(frozen=True)
class ToolContext:
    tool_name: str
    metadata: dict[str, Any]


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


def load_uipath_env() -> None:
    load_env_file(Path.cwd() / ".env")
    load_env_file(Path.home() / ".uipath" / ".auth", override=True)
    url = os.getenv("UIPATH_URL")
    org = os.getenv("UIPATH_ORGANIZATION_NAME")
    tenant = os.getenv("UIPATH_TENANT_NAME")
    if url and org and tenant and not urlparse(url).path.strip("/"):
        os.environ["UIPATH_URL"] = f"{url.rstrip('/')}/{org}/{tenant}"


def uipath_client():
    load_uipath_env()
    from uipath.platform import UiPath

    return UiPath()
