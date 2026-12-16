from __future__ import annotations

import json
import os
import tempfile
from dataclasses import dataclass, field
from typing import Any, Callable

import httpx
import pytest

os.environ.setdefault("OPENWEBUI_TOKEN", "sk-test-token")
os.environ.setdefault("MCP_TOKEN", "m" * 32)

from openwebui_mcp.client import OpenWebUIClient  # noqa: E402
from openwebui_mcp.config import Settings  # noqa: E402
from openwebui_mcp.tools import register_all  # noqa: E402


@dataclass
class Recorded:
    method: str
    path: str
    params: dict[str, Any]
    json: Any
    headers: dict[str, str]
    content: bytes = b""

    @property
    def json_body(self) -> Any:
        if self.json is not None:
            return self.json
        if self.content:
            try:
                return json.loads(self.content)
            except Exception:
                return None
        return None


@dataclass
class Router:
    handler: Callable[[Recorded], httpx.Response]
    calls: list[Recorded] = field(default_factory=list)

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        parsed = None
        ctype = request.headers.get("content-type", "")
        if body and "json" in ctype:
            try:
                parsed = json.loads(body)
            except Exception:
                parsed = None
        rec = Recorded(
            method=request.method,
            path=request.url.path,
            params=dict(request.url.params),
            json=parsed,
            headers=dict(request.headers),
            content=body,
        )
        self.calls.append(rec)
        return self.handler(rec)


class FakeMCP:
    def __init__(self):
        self.tools: dict[str, Callable] = {}

    def tool(self, *args, **kwargs):
        def deco(fn):
            self.tools[fn.__name__] = fn
            return fn

        return deco


def make_env(handler, state_dir: str | None = None):
    router = Router(handler)
    client = OpenWebUIClient(
        "http://192.168.31.60:3000", "sk-test-token", transport=httpx.MockTransport(router)
    )
    mcp = FakeMCP()
    settings = Settings(
        openwebui_base_url="http://192.168.31.60:3000",
        openwebui_token="sk-test-token",
        mcp_token="m" * 32,
        state_dir=state_dir or tempfile.mkdtemp(prefix="open-webui-mcp-test-state-"),
    )
    register_all(mcp, client, settings)
    return mcp.tools, router, client


@pytest.fixture
def env_factory():
    return make_env


@pytest.fixture(autouse=True)
def _clear_file_text_cache():
    from openwebui_mcp.filetext import clear_cache

    clear_cache()
    yield
    clear_cache()
