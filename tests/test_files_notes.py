from __future__ import annotations

import base64

import httpx

from conftest import make_env


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


async def test_rename_file_and_upload_file():
    def handler(rec):
        if rec.method == "POST" and rec.path == "/api/v1/files/f1/rename":
            return json_resp(
                {"id": "f1", "filename": rec.json["filename"], "meta": {"name": rec.json["filename"], "size": 5}}
            )
        if rec.method == "POST" and rec.path == "/api/v1/files/":
            assert rec.params["process"] == "true"
            return json_resp(
                {"id": "f9", "filename": "up.md", "meta": {"name": "up.md", "size": 5, "content_type": "text/markdown"}}
            )
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    renamed = await tools["rename_file"]("f1", "renamed.md")
    assert router.calls[0].json == {"filename": "renamed.md"}
    assert renamed["renamed"] is True and renamed["filename"] == "renamed.md"
    assert renamed["content_url"].endswith("/api/v1/files/f1/content")

    up = await tools["upload_file"](
        filename="up.md", content_base64=base64.b64encode(b"# note").decode()
    )
    assert up["id"] == "f9" and up["uploaded"] is True and up["bytes"] == 6
    assert b"up.md" in router.calls[1].content
    try:
        await tools["upload_file"](filename="x.md", content_base64="")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass


async def test_list_and_read_files():
    def handler(rec):
        if rec.path == "/api/v1/files/" and rec.method == "GET":
            assert rec.params == {"page": "2", "content": "false"}
            return json_resp(
                {
                    "items": [
                        {
                            "id": "f1",
                            "filename": "a.txt",
                            "meta": {"name": "a.txt", "size": 5, "content_type": "text/plain"},
                            "created_at": 1,
                        }
                    ],
                    "total": 51,
                }
            )
        if rec.path == "/api/v1/files/f1/data/content":
            return json_resp({"content": "hello world"})
        if rec.path == "/api/v1/files/f1":
            return json_resp({"id": "f1", "filename": "a.txt"})
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["list_files"](page=2)
    assert res["total"] == 51 and res["items"][0]["id"] == "f1"
    rd = await tools["read_file_content"]("f1", max_chars=5)
    assert rd["content"] == "hello" and rd["truncated"] is True
    assert rd["filename"] == "a.txt"


async def test_delete_file_and_recycle_actions():
    def handler(rec):
        if rec.method == "DELETE" and rec.path == "/api/v1/files/f1":
            return json_resp({"message": "File moved to recycle bin"})
        if rec.method == "POST" and rec.path == "/api/v1/resources/delete":
            return json_resp({"deleted": 1, "permanent": True})
        if rec.method == "GET" and rec.path == "/api/v1/resources/recycle-bin":
            return json_resp(
                [
                    {
                        "id": "entry1",
                        "original_id": "f3",
                        "type": "file",
                        "title": "x",
                        "size_bytes": 10,
                        "deleted_at": 1,
                        "expires_at": 2,
                        "state": "recycled",
                        "restorable": True,
                    }
                ]
            )
        if rec.method == "POST" and rec.path == "/api/v1/resources/restore":
            return json_resp({"restored": 1})
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    res = await tools["delete_file"]("f1")
    assert res["deleted"] and res["recycle_bin"] is True
    res2 = await tools["delete_file"]("f1", permanent=True)
    assert res2["permanent"] is True
    assert router.calls[2].json["type"] == "file"
    rb = await tools["list_recycle_bin"]()
    assert rb["count"] == 1 and rb["items"][0]["original_id"] == "f3"
    r = await tools["restore_resource"]("file", "f3")
    assert r["resource_id"] == "f3"
    assert router.calls[-1].json == {"ids": ["f3"], "type": "file"}
    p = await tools["purge_resource"]("knowledge", "k1", confirm_shared=True)
    assert router.calls[-1].json == {
        "ids": ["k1"],
        "type": "knowledge",
        "permanent": True,
        "confirm_shared": True,
    }


async def test_notes_crud_and_search():
    def handler(rec):
        if rec.method == "GET" and rec.path == "/api/v1/notes/":
            return json_resp(
                [
                    {
                        "id": "n1",
                        "title": "笔记",
                        "data": {"content": {"md": "# 内容\n" + "x" * 500}},
                        "is_pinned": False,
                        "created_at": 1,
                        "updated_at": 2,
                    }
                ]
            )
        if rec.method == "GET" and rec.path == "/api/v1/notes/n1":
            return json_resp(
                {
                    "id": "n1",
                    "title": "笔记",
                    "data": {"content": {"md": "# 内容"}},
                    "created_at": 1,
                    "updated_at": 2,
                }
            )
        if rec.method == "POST" and rec.path == "/api/v1/notes/create":
            return json_resp({"id": "n2", **rec.json, "created_at": 1, "updated_at": 1})
        if rec.method == "POST" and rec.path == "/api/v1/notes/n2/update":
            return json_resp(
                {
                    "id": "n2",
                    "title": rec.json.get("title", "t"),
                    "data": rec.json.get("data", {"content": {"md": ""}}),
                }
            )
        if rec.method == "DELETE" and rec.path == "/api/v1/notes/n2/delete":
            return json_resp(True)
        if rec.method == "GET" and rec.path == "/api/v1/notes/search":
            assert rec.params["query"] == "握手"
            return json_resp({"items": [{"id": "n3", "title": "握手笔记"}], "total": 1})
        raise AssertionError((rec.method, rec.path))

    tools, router, _ = make_env(handler)
    listed = await tools["list_notes"](limit=10)
    assert listed["count"] == 1
    assert len(listed["items"][0]["preview"]) == 300
    assert listed["items"][0]["url"] == "http://192.168.31.60:3000/notes/n1"
    note = await tools["get_note"]("n1")
    assert note["content_md"] == "# 内容"
    created = await tools["create_note"]("新笔记", "正文")
    assert created["id"] == "n2"
    assert router.calls[-1].json == {"title": "新笔记", "data": {"content": {"md": "正文"}}}
    updated = await tools["update_note"]("n2", content="改后")
    assert updated["content_md"] == "改后"
    assert router.calls[-1].json == {"data": {"content": {"md": "改后"}}}
    d = await tools["delete_note"]("n2")
    assert d["deleted"] is True
    found = await tools["search_notes"]("握手")
    assert found["total"] == 1 and found["items"][0]["id"] == "n3"
    try:
        await tools["update_note"]("n2")
        raise AssertionError("expected ValueError")
    except ValueError:
        pass
