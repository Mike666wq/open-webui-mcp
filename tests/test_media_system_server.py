from __future__ import annotations

import base64

import httpx
from starlette.testclient import TestClient

from conftest import make_env
from openwebui_mcp.client import OpenWebUIClient
from openwebui_mcp.config import Settings
from openwebui_mcp.server import build_app


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


async def test_transcribe_from_base64_only():
    def handler(rec):
        assert rec.method == "POST" and rec.path == "/api/v1/audio/transcriptions"
        return json_resp({"text": "你好世界"})

    tools, router, _ = make_env(handler)
    b64 = base64.b64encode(b"RIFFfake").decode()
    res = await tools["transcribe"](
        content_base64=b64,
        filename="a.wav",
        language="zh",
        timeout_seconds=120,
    )
    assert res["text"] == "你好世界"
    assert "multipart/form-data" in router.calls[0].headers["content-type"]
    assert b"a.wav" in router.calls[0].content
    assert b"RIFFfake" in router.calls[0].content

    # data: URL prefix + line wrapping + missing padding are tolerated
    wrapped = "data:audio/wav;base64," + " ".join([b64[:4], b64[4:]])
    res2 = await tools["transcribe"](content_base64=wrapped)
    assert res2["filename"] == "audio.wav"

    for bad in ("", "***", "data:audio/wav;base64,"):
        try:
            await tools["transcribe"](content_base64=bad)
            raise AssertionError("expected ValueError")
        except ValueError:
            pass


async def test_recordings_tools():
    rec_obj = {
        "id": "r1",
        "title": "录音.m4a",
        "state": "completed",
        "duration": 10,
        "size_bytes": 100,
        "created_at": 1,
        "updated_at": 2,
        "note_id": "n1",
        "source_present": True,
    }

    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/recordings/":
            return json_resp([rec_obj])
        if rec.method == "GET" and rec.path == "/api/v1/recordings/r1":
            return json_resp({**rec_obj, "config": {"engine": "provider"}})
        if rec.method == "POST" and rec.path == "/api/v1/recordings/r1/cancel":
            return json_resp({**rec_obj, "state": "cancelled"})
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    listed = await tools["list_recordings"]()
    assert listed["items"][0]["url"] == "http://192.168.31.60:3000/notes/recordings?id=r1"
    got = await tools["get_recording"]("r1")
    assert got["config"] == {"engine": "provider"}
    cancelled = await tools["cancel_recording"]("r1")
    assert cancelled["state"] == "cancelled"


async def test_system_tools_redact_secrets():
    def handler(rec):
        if rec.path == "/api/v1/providers/models":
            assert rec.params["purpose"] == "embedding"
            return json_resp(
                {
                    "data": [
                        {
                            "id": "m1",
                            "name": "embed",
                            "upstream_id": "embed",
                            "connection_id": "c1",
                            "connection_name": "Win",
                            "enabled": True,
                            "uses": {"embedding": "openai-embedding"},
                        }
                    ],
                    "errors": [],
                }
            )
        if rec.path == "/api/v1/providers/connections":
            return json_resp(
                [
                    {
                        "id": "c1",
                        "name": "Win",
                        "provider_template": "custom",
                        "protocol": "openai-compatible",
                        "is_enabled": True,
                        "status": "connected",
                        "visibility": "private",
                        "auth_type": "api_key",
                        "config": {"base_url": "http://192.168.31.200:18082/v1", "api_key": "should-not-leak"},
                        "models": [{"id": "m1", "upstream_id": "embed", "name": "embed", "uses": {}}],
                    }
                ]
            )
        if rec.path == "/api/v1/services/status":
            return json_resp(
                {
                    "mcp": {"configured": True, "reachable": True},
                    "services": [{"id": "embedding", "state": "running", "token": "secret-value"}],
                }
            )
        if rec.path == "/api/v1/services/embedding/start":
            return json_resp({"id": "embedding", "state": "starting"})
        if rec.path == "/api/v1/retrieval/config":
            return json_resp(
                {
                    "status": True,
                    "RAG_OPENAI_API_KEY": "sk-leak",
                    "PADDLEOCR_VL_TOKEN": "tok",
                    "RAG_TOKENIZER_MODEL": "cl100k",
                    "RAG_TOP_K": 20,
                }
            )
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    models = await tools["list_models"](purpose="embedding")
    assert models["count"] == 1 and models["items"][0]["id"] == "m1"
    conns = await tools["list_provider_connections"]()
    conn = conns["items"][0]
    assert conn["base_url"] == "http://192.168.31.200:18082/v1"
    assert "api_key" not in conn
    assert "should-not-leak" not in str(conns)

    status = await tools["get_services_status"]()
    assert status["services"][0]["token"] == "***"
    started = await tools["service_control"]("embedding", "start")
    assert started["state"] == "starting"
    try:
        await tools["service_control"]("embedding", "destroy")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass

    cfg = await tools["get_retrieval_config"]()
    assert cfg["RAG_OPENAI_API_KEY"] == "***"
    assert cfg["PADDLEOCR_VL_TOKEN"] == "***"
    assert cfg["RAG_TOKENIZER_MODEL"] == "cl100k"
    assert cfg["RAG_TOP_K"] == 20


def _call_mcp(client, headers, payload):
    return client.post("/mcp", headers=headers, json=payload)


def test_server_auth_and_tools_list():
    settings = Settings(
        openwebui_base_url="http://192.168.31.60:3000",
        openwebui_token="sk-test",
        mcp_token="m" * 32,
    )
    client = OpenWebUIClient(
        "http://192.168.31.60:3000",
        "sk-test",
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"items": [], "total": 0})),
    )
    app = build_app(settings, client)
    auth = {"Authorization": "Bearer " + "m" * 32}
    base = {
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        },
    }
    with TestClient(app) as c:
        # no bearer -> 401
        r = c.post("/mcp", headers=base, json=init)
        assert r.status_code == 401
        # wrong bearer -> 401
        r = c.post("/mcp", headers={**base, "Authorization": "Bearer wrong"}, json=init)
        assert r.status_code == 401
        # browser origin -> 401 even with bearer
        r = c.post("/mcp", headers={**base, **auth, "Origin": "http://evil"}, json=init)
        assert r.status_code == 401
        # authorized initialize
        r = c.post("/mcp", headers={**base, **auth}, json=init)
        assert r.status_code == 200
        h = {**base, **auth}
        if r.headers.get("mcp-session-id"):
            h["Mcp-Session-Id"] = r.headers["mcp-session-id"]
        r = c.post("/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        assert r.status_code == 200
        listed = r.json()["result"]["tools"]
        names = {t["name"] for t in listed}
        expected = {
            "list_knowledge_bases",
            "get_knowledge",
            "create_knowledge",
            "update_knowledge",
            "delete_knowledge",
            "reindex_knowledge",
            "get_reindex_status",
            "get_knowledge_file_index_status",
            "list_knowledge_files",
            "add_file_to_knowledge",
            "upload_file_to_knowledge",
            "add_text_to_knowledge",
            "remove_file_from_knowledge",
            "list_directories",
            "create_directory",
            "rename_directory",
            "delete_directory",
            "move_files",
            "search_knowledge",
            "read_knowledge_file_chunks",
            "grep_knowledge",
            "read_knowledge_files",
            "list_files",
            "read_file_content",
            "rename_file",
            "upload_file",
            "delete_file",
            "list_recycle_bin",
            "restore_resource",
            "purge_resource",
            "list_notes",
            "get_note",
            "create_note",
            "update_note",
            "delete_note",
            "search_notes",
            "transcribe",
            "list_recordings",
            "get_recording",
            "cancel_recording",
            "list_models",
            "list_provider_connections",
            "get_services_status",
            "service_control",
            "get_retrieval_config",
            "search_everywhere",
            "capture",
            "capture_url",
            "capture_audio",
            "list_recent",
            "get_overview",
            "edit_knowledge_file",
            "insert_knowledge_content",
            "replace_knowledge_file",
            "batch_edit_knowledge_files",
            "diff_knowledge_file",
            "restore_knowledge_file",
            "list_knowledge_file_versions",
            "get_knowledge_file_version",
            "get_knowledge_document",
            "get_document_attachments",
            "list_document_versions",
            "get_document_version",
            "restore_document_version",
            "check_documents_health",
            "upload_and_insert_image",
            "repair_document_references",
        }
        assert names == expected
        # every tool carries a description, and no public schema asks for a local filesystem path
        forbidden = {"path", "local_path", "file_path", "audio_path", "source_path"}
        for t in listed:
            assert t.get("description"), t["name"]
            props = (t.get("inputSchema") or {}).get("properties", {})
            assert not (set(props) & forbidden), (t["name"], set(props) & forbidden)
            for pname, schema in props.items():
                assert schema.get("description"), (t["name"], pname)
        by_name = {t["name"]: t for t in listed}
        new_document_tools = {
            "get_knowledge_document",
            "get_document_attachments",
            "list_document_versions",
            "get_document_version",
            "restore_document_version",
            "check_documents_health",
            "upload_and_insert_image",
            "repair_document_references",
        }
        for name in new_document_tools:
            schema = by_name[name].get("outputSchema") or {}
            assert schema.get("type") == "object" and schema.get("properties"), name
        for name in ("upload_file_to_knowledge", "transcribe", "upload_file"):
            props = by_name[name]["inputSchema"]["properties"]
            assert "content_base64" in props and props["content_base64"].get("description")
        # tools/call round-trip
        r = c.post(
            "/mcp",
            headers=h,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_knowledge_bases", "arguments": {}},
            },
        )
        assert r.status_code == 200
        body = r.json()["result"]
        assert body.get("isError") is not True
        text = body.get("structuredContent") or body["content"][0]["text"]
        assert text["total"] == 0
