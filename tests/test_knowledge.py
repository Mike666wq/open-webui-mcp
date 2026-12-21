from __future__ import annotations

import base64
import json

import httpx
import pytest

from conftest import make_env


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


async def test_list_knowledge_bases_and_search_variant():
    def handler(rec):
        if rec.path == "/api/v1/knowledge/search":
            return json_resp({"items": [{"id": "k1", "name": "网络", "file_count": 35}], "total": 1})
        if rec.path == "/api/v1/knowledge/":
            return json_resp({"items": [{"id": "k1", "name": "网络", "description": "d"}], "total": 9})
        raise AssertionError(rec.path)

    tools, router, _ = make_env(handler)
    res = await tools["list_knowledge_bases"]()
    assert res["total"] == 9
    assert res["items"][0]["url"] == "http://192.168.31.60:3000/workspace/knowledge/k1"
    res2 = await tools["list_knowledge_bases"](query="网络", page=2)
    assert res2["total"] == 1
    assert router.calls[1].params["query"] == "网络"
    assert router.calls[1].params["page"] == "2"


async def test_get_knowledge_trims_files():
    def handler(rec):
        return json_resp(
            {
                "id": "k1",
                "name": "KB",
                "description": "desc",
                "files": [
                    {
                        "id": "f1",
                        "meta": {"name": "a.md", "size": 12, "content_type": "text/markdown", "status": "completed"},
                        "created_at": 1,
                    }
                ],
            }
        )

    tools, _, _ = make_env(handler)
    res = await tools["get_knowledge"]("k1")
    assert res["id"] == "k1"
    assert res["url"].endswith("/workspace/knowledge/k1")
    assert res["files"][0]["file_id"] == "f1"
    assert res["files"][0]["filename"] == "a.md"


async def test_create_and_update_knowledge():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/create":
            assert rec.json == {"name": "新库", "description": "说明"}
            return json_resp({"id": "k2", "name": "新库", "description": "说明", "user_id": "u1"})
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/k2":
            return json_resp({"id": "k2", "name": "新库", "description": "说明"})
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k2/update":
            return json_resp({**rec.json, "id": "k2"})
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    created = await tools["create_knowledge"](name="新库", description="说明")
    assert created["id"] == "k2"
    updated = await tools["update_knowledge"]("k2", name="改名")
    assert updated["name"] == "改名"
    assert updated["description"] == "说明"  # preserved from GET
    assert router.calls[-1].json == {"name": "改名", "description": "说明"}


async def test_delete_knowledge_permanent_calls_purge():
    def handler(rec):
        if rec.method == "DELETE" and rec.path == "/api/v1/knowledge/k1/delete":
            return json_resp(True)
        if rec.method == "POST" and rec.path == "/api/v1/resources/delete":
            return json_resp({"deleted": 1, "permanent": True})
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    res = await tools["delete_knowledge"]("k1", permanent=True)
    assert res["permanent"] is True
    assert router.calls[0].params["confirm_shared"] == "false"
    assert router.calls[1].json == {
        "ids": ["k1"],
        "type": "knowledge",
        "permanent": True,
        "confirm_shared": False,
    }


async def test_add_text_to_knowledge_uploads_then_indexes_and_waits():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/files/":
            assert rec.params.get("process") == "true"
            assert rec.params.get("process_in_background") == "false"
            return json_resp({"status": True, "id": "f9", "filename": "note.md"})
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/file/add":
            assert rec.json == {"file_id": "f9", "directory_id": None, "process": True}
            return json_resp({"id": "k1", "name": "KB"})
        if rec.method == "GET" and rec.path == "/api/v1/files/f9":
            return json_resp(
                {
                    "id": "f9",
                    "meta": {"index_state": {"k1": {"state": "completed", "error": None}}},
                }
            )
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    res = await tools["add_text_to_knowledge"]("k1", "三次握手的内容", filename="note.md")
    assert res["file_id"] == "f9"
    assert res["indexed"] is True
    assert res["url" if "url" in res else "knowledge_url"].endswith("/workspace/knowledge/k1")
    assert "filename=\"note.md\"" in router.calls[0].headers.get("content-type", "") or b"note.md" in router.calls[0].content


async def test_upload_file_to_knowledge_base64_only():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/files/":
            return json_resp({"id": "f10", "filename": "x.md"})
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/file/add":
            return json_resp({"id": "k1"})
        if rec.method == "GET" and rec.path == "/api/v1/files/f10":
            return json_resp({"id": "f10", "meta": {"index_state": {"k1": {"state": "completed"}}}})
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["upload_file_to_knowledge"](
        knowledge_id="k1", filename="x.md", content_base64=base64.b64encode(b"# hi").decode()
    )
    assert res["file_id"] == "f10" and res["indexed"] is True and res["size"] == 4

    # data: URL prefix + wrapped lines + missing padding are accepted
    raw = base64.b64encode(b"hello world!!").decode().rstrip("=")
    res2 = await tools["upload_file_to_knowledge"](
        knowledge_id="k1",
        filename="y.txt",
        content_base64="data:text/plain;base64," + raw[:6] + "\n" + raw[6:],
        wait_seconds=0,
    )
    assert res2["state"] == "unchecked"


async def test_upload_validation_errors():
    tools, _, _ = make_env(lambda rec: json_resp({}))
    for kwargs in [
        dict(knowledge_id="k", filename="a", content_base64=""),  # empty
        dict(knowledge_id="k", filename="a", content_base64="***"),
    ]:
        try:
            await tools["upload_file_to_knowledge"](**kwargs)
            raise AssertionError("expected ValueError")
        except ValueError:
            pass
    # content_base64 is required and `path` no longer exists as a tool parameter
    for kwargs in (
        dict(knowledge_id="k", filename="a"),
        dict(knowledge_id="k", filename="a", content_base64="aGk=", path="/x"),
    ):
        try:
            await tools["upload_file_to_knowledge"](**kwargs)
            raise AssertionError("expected TypeError")
        except TypeError:
            pass


async def test_index_failure_raises():
    def handler(rec):
        if rec.path == "/api/v1/files/":
            return json_resp({"id": "f1"})
        if rec.path.endswith("/file/add"):
            return json_resp({})
        if rec.path == "/api/v1/files/f1":
            return json_resp({"id": "f1", "meta": {"index_state": {"k1": {"state": "failed", "error": "bad"}}}})
        raise AssertionError(rec.path)

    tools, _, _ = make_env(handler)
    try:
        await tools["add_text_to_knowledge"]("k1", "hi")
        raise AssertionError("expected ValueError")
    except ValueError as exc:
        assert "bad" in str(exc)


async def test_directories_and_move_files():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/dirs/create":
            assert rec.json == {"name": "子目录", "parent_id": "d0"}
            return json_resp({"id": "d1", "name": "子目录", "parent_id": "d0"})
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/dirs/d1/update":
            return json_resp({"id": "d1", "name": rec.json.get("name"), "parent_id": None})
        if rec.method == "DELETE" and rec.path == "/api/v1/knowledge/k1/dirs/d1/delete":
            return json_resp({"status": True, "file_ids": []})
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/file/move":
            return json_resp({"status": True})
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/k1/files":
            return json_resp(
                {
                    "items": [],
                    "total": 0,
                    "directories": [
                        {"id": "d0", "name": "rootdir", "parent_id": None},
                        {"id": "d1", "name": "sub", "parent_id": "d0"},
                    ],
                }
            )
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    d = await tools["create_directory"]("k1", "子目录", parent_id="d0")
    assert d["directory"]["id"] == "d1"
    r = await tools["rename_directory"]("k1", "d1", name="新名")
    assert r["directory"]["name"] == "新名"
    assert router.calls[1].json == {"name": "新名", "parent_id": "__unset__"}
    r = await tools["rename_directory"]("k1", "d1", new_parent_id="")
    assert router.calls[2].json == {"parent_id": None}
    d2 = await tools["delete_directory"]("k1", "d1", move_files=False)
    assert d2["deleted"] is True and router.calls[3].params == {"move_files": "false", "confirm_shared": "false"}
    mv = await tools["move_files"]("k1", ["f1", "f2"], directory_id="d1")
    assert mv["moved"] == ["f1", "f2"] and not mv["failed"]
    dirs = await tools["list_directories"]("k1")
    paths = {d["id"]: d["path"] for d in dirs["directories"]}
    assert paths == {"d0": "rootdir", "d1": "rootdir/sub"}


async def test_reindex_knowledge_posts_explicit_job_without_scanning():
    def handler(rec):
        assert rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/reindex-jobs"
        assert rec.json == {"file_ids": ["f2"]}
        return json_resp({"job_id": "j1", "knowledge_id": "k1", "status": "queued", "total": 1, "completed": 0, "failed": 0}, status=202)

    tools, router, _ = make_env(handler)
    res = await tools["reindex_knowledge"]("k1", file_ids=["f2"])
    assert res == {"job_id": "j1", "knowledge_id": "k1", "status": "queued", "total": 1, "completed": 0, "failed": 0}
    assert len(router.calls) == 1


@pytest.mark.parametrize("ids", [[""], [" "], ["\t\n"], ["f1", "\u3000", "f2"], ["", "f2"]])
async def test_reindex_rejects_blank_ids_before_request(ids):
    tools, router, _ = make_env(lambda rec: json_resp({}))
    with pytest.raises(ValueError, match="file_ids must not contain empty or whitespace-only ids"):
        await tools["reindex_knowledge"]("k1", file_ids=ids)
    assert not router.calls


async def test_reindex_strips_each_id():
    tools, router, _ = make_env(lambda rec: json_resp({"job_id": "j1", "status": "queued"}, status=202))
    await tools["reindex_knowledge"]("k1", file_ids=[" f1\t", "\u3000f2\n"])
    assert [rec.json for rec in router.calls] == [{"file_ids": ["f1", "f2"]}]


async def test_reindex_rejects_empty_and_requires_explicit_all_files():
    tools, router, _ = make_env(lambda rec: json_resp({}))
    for kwargs in ({"file_ids": []}, {}, {"file_ids": ["f1"], "all_files": True},
                   {"file_ids": [], "all_files": True}, {"file_ids": [" "], "all_files": True}):
        with pytest.raises(ValueError, match="file_ids|all_files"):
            await tools["reindex_knowledge"]("k1", **kwargs)
    assert not router.calls

    def handler(rec):
        assert rec.json == {"all_files": True}
        return json_resp({"job_id": "j2", "status": "queued"}, status=202)
    tools, router, _ = make_env(handler)
    await tools["reindex_knowledge"]("k1", all_files=True)
    assert len(router.calls) == 1


async def test_reindex_status_and_lightweight_file_status():
    def handler(rec):
        if rec.path.endswith("/reindex-jobs/j1"):
            return json_resp({"job_id": "j1", "status": "running", "total": 2, "completed": 1, "failed": 0})
        assert rec.path.endswith("/files/f1/index-status")
        return json_resp({"index_state": "pending", "content": "must not be read"})
    tools, _, _ = make_env(handler)
    status = await tools["get_reindex_status"]("k1", "j1")
    assert status["status"] == "running" and status["completed"] == 1
    index = await tools["get_knowledge_file_index_status"]("k1", "f1")
    assert index == {"knowledge_id": "k1", "file_id": "f1", "status": None, "index_state": "pending"}


@pytest.mark.parametrize("payload", [{}, {"status": None}, {"status": "pending"}, {"status": "unknown"}])
@pytest.mark.parametrize("submit", [False, True])
async def test_unsupported_job_status_stops_after_one_request(payload, submit):
    tools, router, _ = make_env(lambda rec: json_resp({"job_id": "j1", **payload}))
    with pytest.raises(ValueError, match="^UNSUPPORTED_JOB_STATUS"):
        if submit:
            await tools["reindex_knowledge"]("k1", file_ids=["f1"])
        else:
            await tools["get_reindex_status"]("k1", "j1")
    assert len(router.calls) == 1


@pytest.mark.parametrize(("status", "state"), [
    ("queued", "completed"), ("running", "failed"), ("completed", "completed"),
    ("failed", "failed"), (None, "unknown"), (None, "pending"),
])
async def test_file_status_preserves_backend_contract(status, state):
    payload = {"knowledge_id": "k1", "file_id": "f1", "status": status, "index_state": state}
    tools, _, _ = make_env(lambda rec: json_resp(payload))
    assert await tools["get_knowledge_file_index_status"]("k1", "f1") == payload


@pytest.mark.parametrize(("payload", "expected"), [
    ({"index_state": value}, value) for value in ("pending", "completed", "failed", "unknown")
] + [
    ({"index_state": "queued"}, "pending"),
    ({"status": "running"}, "pending"),
    ({"state": "failed"}, "failed"),
    ({"index_state": {"state": "completed"}}, "completed"),
    ({"index_state": "unexpected", "status": "completed"}, "unknown"),
    ({"index_state": []}, "unknown"),
    ({}, "unknown"),
])
async def test_file_index_status_contract(payload, expected):
    tools, router, _ = make_env(lambda rec: json_resp(payload))
    result = await tools["get_knowledge_file_index_status"]("k1", "f1")
    assert result == {"knowledge_id": "k1", "file_id": "f1", "status": payload.get("status"), "index_state": expected}
    assert [(rec.method, rec.path) for rec in router.calls] == [
        ("GET", "/api/v1/knowledge/k1/files/f1/index-status")
    ]


async def test_search_knowledge_maps_chunks():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/retrieval/query/collection":
            assert rec.json == {"collection_names": ["k1"], "query": "三次握手为什么三次", "k": 2}
            return json_resp(
                {
                    "documents": [["chunk A", "chunk B"]],
                    "metadatas": [
                        [
                            {"source": "网络.md", "file_id": "f1", "collection_name": "k1"},
                            {"source": "复习.md", "file_id": "f2", "collection_name": "k1"},
                        ]
                    ],
                    "distances": [[0.2, 0.35]],
                }
            )
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["search_knowledge"]("三次握手为什么三次", knowledge_ids=["k1"], top_k=2)
    assert res["count"] == 2
    first = res["results"][0]
    assert first["text"] == "chunk A"
    assert first["filename"] == "网络.md"
    assert first["score"] == 0.8
    assert first["file_id"] == "f1"
    assert first["url"] == "http://192.168.31.60:3000/workspace/knowledge/k1"


async def test_search_knowledge_defaults_to_all_kbs():
    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/knowledge/":
            page = int(rec.params.get("page", "1"))
            if page == 1:
                return json_resp({"items": [{"id": "k1"}, {"id": "k2"}], "total": 2})
            return json_resp({"items": [], "total": 2})
        if rec.path == "/api/v1/retrieval/query/collection":
            assert rec.json["collection_names"] == ["k1", "k2"]
            return json_resp({"documents": [[]], "metadatas": [[]], "distances": [[]]})
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["search_knowledge"]("q")
    assert res["collections"] == ["k1", "k2"] and res["count"] == 0


async def test_add_file_and_remove_file():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/file/add":
            return json_resp({"id": "k1", "name": "KB"})
        if rec.method == "GET" and rec.path == "/api/v1/files/f1":
            return json_resp({"id": "f1", "meta": {"index_state": {"k1": {"state": "completed"}}}})
        if rec.method == "POST" and rec.path == "/api/v1/knowledge/k1/file/remove":
            return json_resp({"id": "k1"})
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    res = await tools["add_file_to_knowledge"]("k1", "f1", directory_id="d1")
    assert res["indexed"] is True
    assert router.calls[0].json == {"file_id": "f1", "directory_id": "d1", "process": True}
    rem = await tools["remove_file_from_knowledge"]("k1", "f1")
    assert rem["removed"] is True
    assert router.calls[-1].json == {"file_id": "f1", "confirm_shared": False}
