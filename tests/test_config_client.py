from __future__ import annotations

import httpx
import pytest

from openwebui_mcp.client import OpenWebUIClient, OpenWebUIError
from openwebui_mcp.config import Settings


def test_settings_from_env_minimal():
    s = Settings.from_env(
        {
            "OPENWEBUI_BASE_URL": "http://example:3000/",
            "OPENWEBUI_TOKEN": "sk-abc",
            "MCP_TOKEN": "x" * 20,
        }
    )
    assert s.openwebui_base_url == "http://example:3000"
    assert s.port == 18766
    assert s.host == "0.0.0.0"
    hosts = s.allowed_hosts()
    assert "172.24.0.1:18766" in hosts
    assert "192.168.31.60:18766" in hosts


@pytest.mark.parametrize(
    "env",
    [
        {"OPENWEBUI_BASE_URL": "", "OPENWEBUI_TOKEN": "sk", "MCP_TOKEN": "x" * 20},
        {"OPENWEBUI_BASE_URL": "http://x", "MCP_TOKEN": "x" * 20},
        {"OPENWEBUI_BASE_URL": "http://x", "OPENWEBUI_TOKEN": "sk"},
        {"OPENWEBUI_BASE_URL": "http://x", "OPENWEBUI_TOKEN": "sk", "MCP_TOKEN": "short"},
        {"OPENWEBUI_BASE_URL": "http://x", "OPENWEBUI_TOKEN": "sk", "MCP_TOKEN": "x" * 20, "PORT": "abc"},
    ],
)
def test_settings_reject_bad_env(env):
    with pytest.raises(ValueError):
        Settings.from_env(env)


async def test_client_sends_bearer_and_parses_json():
    seen = {}

    def handler(request: httpx.Request):
        seen["auth"] = request.headers.get("authorization")
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"ok": True})

    c = OpenWebUIClient("http://ow.test", "sk-secret", transport=httpx.MockTransport(handler))
    res = await c.get("/api/v1/x", params={"a": 1, "b": None})
    assert res == {"ok": True}
    assert seen["auth"] == "Bearer sk-secret"
    assert seen["params"] == {"a": "1"}
    assert c.ui_url("/workspace/knowledge/abc") == "http://ow.test/workspace/knowledge/abc"
    await c.aclose()


async def test_client_error_carries_detail():
    def handler(request: httpx.Request):
        return httpx.Response(400, json={"detail": "nope"})

    c = OpenWebUIClient("http://ow.test", "sk", transport=httpx.MockTransport(handler))
    with pytest.raises(OpenWebUIError) as exc:
        await c.post("/api/v1/x", json={})
    assert exc.value.status == 400
    assert "nope" in str(exc.value)
    await c.aclose()


async def test_client_timeout_maps_to_408():
    def handler(request: httpx.Request):
        raise httpx.ReadTimeout("slow", request=request)

    c = OpenWebUIClient("http://ow.test", "sk", transport=httpx.MockTransport(handler))
    with pytest.raises(OpenWebUIError) as exc:
        await c.get("/api/v1/x", timeout=1)
    assert exc.value.status == 408
    await c.aclose()


def test_settings_state_dir_from_env():
    base = {
        "OPENWEBUI_BASE_URL": "http://x",
        "OPENWEBUI_TOKEN": "sk",
        "MCP_TOKEN": "x" * 20,
    }
    assert Settings.from_env({**base, "OPENWEBUI_MCP_STATE_DIR": "/tmp/owui-state"}).state_dir == "/tmp/owui-state"
    fallback = Settings.from_env({**base, "XDG_STATE_HOME": "/tmp/xdg"}).state_dir
    assert fallback == "/tmp/xdg/open-webui-mcp"
