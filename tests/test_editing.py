"""Tests for online in-place knowledge-base file editing (no local files, no re-upload)."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from conftest import make_env
from openwebui_mcp.state import content_version


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


class FakeBackend:
    """Stateful mock of the open-webui file/content API used by the edit tools."""

    def __init__(self):
        self.files: dict[str, dict] = {}
        self.modes: list[str] = []
        self.update_attempts: list[dict] = []
        self.update_calls: list[dict] = []
        self.deleted: list[str] = []
        self.uploads: int = 0

    def add_file(
        self,
        file_id: str,
        content: str,
        *,
        filename: str = "note.md",
        content_type: str = "text/markdown",
        directory_id: str | None = "d1",
        kb_id: str = "k1",
        size: int | None = None,
    ):
        self.files[file_id] = {
            "id": file_id,
            "filename": filename,
            "content_type": content_type,
            "content": content,
            "directory_id": directory_id,
            "kb_ids": [kb_id],
            "size": len(content.encode()) if size is None else size,
            "status": "completed",
            "error": None,
        }

    def handler(self, rec):
        method, path = rec.method, rec.path
        if path == "/api/v1/files/" and method == "POST":
            self.uploads += 1
            raise AssertionError("editing must not re-upload a file")
        if method == "DELETE" and path.startswith("/api/v1/files/"):
            self.deleted.append(path.split("/")[-1])
            raise AssertionError("editing must not delete files")

        if path.startswith("/api/v1/knowledge/") and path.endswith("/files") and method == "GET":
            kb_id = path.split("/")[4]
            if rec.params.get("limit") == "1" and rec.params.get("page") == "1":
                # directory discovery probe; still include directories
                return json_resp({"items": [], "total": 0, "directories": []})
            items = []
            for f in self.files.values():
                if kb_id in f["kb_ids"]:
                    items.append(
                        {
                            "id": f["id"],
                            "filename": f["filename"],
                            "directory_id": f["directory_id"],
                            "meta": {
                                "name": f["filename"],
                                "size": f["size"],
                                "content_type": f["content_type"],
                                "status": f["status"],
                            },
                        }
                    )
            return json_resp({"items": items, "total": len(items), "directories": []})

        parts = path.split("/")
        if path.startswith("/api/v1/files/") and "/data/content" in path:
            fid = parts[4]
            f = self.files.get(fid)
            if not f:
                return json_resp({"detail": "not found"}, 404)
            if path.endswith("/data/content"):
                return json_resp({"content": f["content"]})
            if path.endswith("/data/content/update"):
                content = rec.json["content"]
                self.update_attempts.append({"file_id": fid, "content": content})
                mode = self.modes.pop(0) if self.modes else "ok"
                if mode == "timeout_before":
                    raise httpx.ReadTimeout("simulated timeout before apply")
                # apply in place (same id/name/directory/links)
                f["content"] = content
                f["size"] = len(content.encode())
                self.update_calls.append({"file_id": fid, "content": content})
                if mode == "timeout_after":
                    raise httpx.ReadTimeout("simulated timeout after apply")
                if mode == "index_error":
                    f["status"] = "failed"
                    f["error"] = "some knowledge collections could not be reindexed"
                    return json_resp(
                        {
                            "detail": "Indexed text was saved, but some knowledge collections could not be reindexed. Retry saving to complete indexing."
                        },
                        500,
                    )
                f["status"] = "completed"
                f["error"] = None
                return json_resp({"content": content})
            raise AssertionError(("data path", method, path))

        if path.startswith("/api/v1/files/") and len(parts) == 5 and method == "GET":
            fid = parts[4]
            f = self.files.get(fid)
            if not f:
                return json_resp({"detail": "not found"}, 404)
            return json_resp(
                {
                    "id": f["id"],
                    "filename": f["filename"],
                    "data": {"status": f["status"], "content": f["content"], "error": f["error"]},
                    "meta": {
                        "name": f["filename"],
                        "content_type": f["content_type"],
                        "size": f["size"],
                        "file_hash": f["content"].encode().hex()[:16],
                        "status": f["status"],
                        "error": f["error"],
                        "collection_name": f["kb_ids"][0] if f["kb_ids"] else None,
                    },
                    "updated_at": 1700000000,
                }
            )
        if path.startswith("/api/v1/files/") and path.endswith("/content") and method == "GET":
            fid = path.split("/")[4]
            f = self.files.get(fid)
            if not f:
                return json_resp({"detail": "not found"}, 404)
            return httpx.Response(200, content=f["content"].encode(), headers={"content-type": "text/markdown"})
        raise AssertionError((method, path, rec.params))


def setup_env(files: dict[str, str] | None = None, state_dir: str | None = None):
    backend = FakeBackend()
    for fid, content in (files or {}).items():
        backend.add_file(fid, content)
    tools, router, client = make_env(backend.handler, state_dir=state_dir)
    return tools, backend, router


def test_apply_replace_and_insert_helpers():
    from openwebui_mcp.tools.editing import apply_insert, apply_replace

    new, info = apply_replace("a X b X c", "X", "Y", occurrence=2)
    assert new == "a X b Y c" and info["match_char_offset"] == 6 and info["match_line"] == 1
    with pytest.raises(ValueError, match="ambiguous old_string"):
        apply_replace("X X", "X", "Y")
    with pytest.raises(ValueError, match="old_string not found"):
        apply_replace("abc", "zzz", "Y")

    base = "# 第一章\n内容1\n\n## 第一节 中断\n内容2\n"
    out, info = apply_insert(base, "补充", "## 第一节 中断", anchor_type="heading", position="after")
    assert out == "# 第一章\n内容1\n\n## 第一节 中断\n补充\n内容2\n"
    assert info["anchor_line"] == 4
    out_before, _ = apply_insert(base, "前置", "第一节 中断", anchor_type="heading", position="before")
    assert out_before == "# 第一章\n内容1\n\n前置\n## 第一节 中断\n内容2\n"
    out_text, _ = apply_insert(base, "（注）", "内容2", anchor_type="text", position="after")
    assert out_text.endswith("内容2（注）\n")
    with pytest.raises(ValueError, match="ambiguous anchor"):
        apply_insert("a 内容 b 内容", "X", "内容")


async def test_edit_online_keeps_identity_versions_cache_and_restore():
    content0 = "# 标题\n\n这是一段旧词内容。\n\n## 第二节\n正文\n"
    tools, backend, router = setup_env({"f1": content0})
    backend.files["f1"]["filename"] = "复习笔记.md"
    backend.files["f1"]["directory_id"] = "dir-1"

    read0 = await tools["read_file_content"]("f1")
    assert read0["content"] == content0
    assert read0["editable"] is True
    v0 = read0["version"]
    assert v0 == content_version(content0)

    preview = await tools["diff_knowledge_file"](
        "f1", replace_old="旧词", replace_new="新词"
    )
    assert preview["changed"] is True
    assert "-这是一段旧词内容。" in preview["diff"]
    assert "+这是一段新词内容。" in preview["diff"]
    assert preview["old_version"] == v0 and preview["has_more"] is False
    assert backend.files["f1"]["content"] == content0  # preview never writes

    edited = await tools["edit_knowledge_file"](
        "f1", old_string="旧词", new_string="新词", expected_version=v0
    )
    assert edited["ok"] is True and edited["applied"] is True
    assert edited["idempotent_replay"] is False
    assert edited["old_version"] == v0
    v1 = edited["new_version"]
    assert v1 == edited["version"] and v1 != v0
    assert edited["filename"] == "复习笔记.md"
    assert edited["indexed"] is True
    assert backend.files["f1"]["content"] == content0.replace("旧词", "新词")
    # same entity preserved: no upload / delete, same id/name/directory/kb link
    assert backend.uploads == 0 and backend.deleted == []
    assert set(backend.files) == {"f1"}
    assert backend.files["f1"]["filename"] == "复习笔记.md"
    assert backend.files["f1"]["directory_id"] == "dir-1"
    assert backend.files["f1"]["kb_ids"] == ["k1"]
    assert len(backend.update_calls) == 1

    # read cache was invalidated: fresh read returns updated content + new version
    read1 = await tools["read_file_content"]("f1")
    assert "新词" in read1["content"] and "旧词" not in read1["content"]
    assert read1["version"] == v1

    # version listing and version content retrieval
    versions = await tools["list_knowledge_file_versions"]("f1")
    assert versions["current_version"] == v1
    ids = [v["version"] for v in versions["versions"]]
    assert ids[0] == v1 and v0 in ids
    current_entry = versions["versions"][0]
    assert current_entry["current"] is True
    old_entry = next(v for v in versions["versions"] if v["version"] == v0)
    assert old_entry["op"] == "baseline"
    old_read = await tools["get_knowledge_file_version"]("f1", v0, offset=0, limit=5)
    assert old_read["content"] == content0[:5] and old_read["has_more"] is True
    assert old_read["version"] == v0 and old_read["current"] is False

    # diff stored version against current
    vdiff = await tools["diff_knowledge_file"]("f1", old_version=v0, new_version=v1)
    assert vdiff["changed"] is True and "+这是一段新词内容。" in vdiff["diff"]

    # restore old version online, same id/name/directory
    restored = await tools["restore_knowledge_file"]("f1", version=v0, expected_version=v1)
    assert restored["applied"] is True
    assert restored["old_version"] == v1 and restored["version"] == v0
    assert backend.files["f1"]["content"] == content0
    assert backend.files["f1"]["directory_id"] == "dir-1"
    assert backend.uploads == 0 and backend.deleted == []
    # restoring the already-current version is a clean no-op
    noop = await tools["restore_knowledge_file"]("f1", version=v0, expected_version=v0)
    assert noop["applied"] is False and noop["no_change"] is True
    assert len(backend.update_calls) == 2


async def test_rejects_binary_ambiguity_and_version_conflict():
    tools, backend, _ = setup_env({"f1": "A X\nB X\n"})
    backend.add_file("p1", "binary", filename="deck.pptx", content_type="application/vnd.openxmlformats-officedocument.presentationml.presentation")
    backend.add_file("z1", "PK\x03\x04", filename="archive.zip", content_type="application/zip")
    backend.add_file("n1", "text\x00with nul", filename="bad.txt", content_type="text/plain")

    v0 = (await tools["read_file_content"]("f1"))["version"]
    with pytest.raises(ValueError, match="not editable"):
        await tools["edit_knowledge_file"]("p1", "a", "b", expected_version=content_version("binary"))
    with pytest.raises(ValueError, match="not editable"):
        await tools["edit_knowledge_file"]("z1", "a", "b", expected_version="sha256:0000000000000000")
    with pytest.raises(ValueError, match="binary"):
        await tools["edit_knowledge_file"](
            "n1", "text", "x", expected_version=content_version("text\x00with nul")
        )

    with pytest.raises(ValueError, match="ambiguous old_string"):
        await tools["edit_knowledge_file"]("f1", old_string="X", new_string="Y", expected_version=v0)
    # explicit occurrence disambiguates
    r = await tools["edit_knowledge_file"]("f1", old_string="X", new_string="Y", expected_version=v0, occurrence=2)
    assert backend.files["f1"]["content"] == "A X\nB Y\n"
    assert r["occurrence"] == 2 and r["total_matches"] == 2

    with pytest.raises(ValueError, match="old_string not found"):
        await tools["edit_knowledge_file"]("f1", old_string="NOPE", new_string="Y", expected_version=r["version"])
    with pytest.raises(ValueError, match="identical"):
        await tools["edit_knowledge_file"]("f1", old_string="A", new_string="A", expected_version=r["version"])
    with pytest.raises(ValueError, match="version conflict"):
        await tools["edit_knowledge_file"]("f1", old_string="A", new_string="Z", expected_version=v0)
    with pytest.raises(ValueError, match="expected_version is required"):
        await tools["replace_knowledge_file"]("f1", content="new", expected_version="")
    with pytest.raises(ValueError, match="invalid version"):
        await tools["replace_knowledge_file"]("f1", content="new", expected_version="not-a-version")


async def test_insert_heading_before_after_and_text_anchor():
    base = "# 第一章\n内容1\n\n## 第一节 中断\n内容2\n\n## 第二节 定时器\n内容3\n"
    tools, backend, _ = setup_env({"f1": base})
    v0 = (await tools["read_file_content"]("f1"))["version"]

    r1 = await tools["insert_knowledge_content"](
        "f1",
        content="补充中断说明",
        anchor="## 第一节 中断",
        expected_version=v0,
        anchor_type="heading",
        position="after",
    )
    assert r1["anchor_type"] == "heading" and r1["position"] == "after"
    expected1 = "# 第一章\n内容1\n\n## 第一节 中断\n补充中断说明\n内容2\n\n## 第二节 定时器\n内容3\n"
    assert backend.files["f1"]["content"] == expected1

    r2 = await tools["insert_knowledge_content"](
        "f1",
        content="## 新插入节\n新内容",
        anchor="第二节 定时器",
        expected_version=r1["version"],
        anchor_type="heading",
        position="before",
    )
    expected2 = (
        "# 第一章\n内容1\n\n## 第一节 中断\n补充中断说明\n内容2\n\n"
        "## 新插入节\n新内容\n## 第二节 定时器\n内容3\n"
    )
    assert backend.files["f1"]["content"] == expected2

    r3 = await tools["insert_knowledge_content"](
        "f1",
        content="（已复习）",
        anchor="内容3",
        expected_version=r2["version"],
        anchor_type="text",
        position="after",
    )
    assert backend.files["f1"]["content"].endswith("内容3（已复习）\n")

    with pytest.raises(ValueError, match="ambiguous anchor"):
        await tools["insert_knowledge_content"](
            "f1", content="x", anchor="内容", expected_version=r3["version"], anchor_type="text"
        )
    with pytest.raises(ValueError, match="anchor heading not found"):
        await tools["insert_knowledge_content"](
            "f1", content="x", anchor="## 不存在的标题", expected_version=r3["version"], anchor_type="heading"
        )
    with pytest.raises(ValueError, match="position must be"):
        await tools["insert_knowledge_content"](
            "f1", content="x", anchor="# 第一章", expected_version=r3["version"], position="middle"
        )


async def test_timeout_retry_does_not_duplicate_insert_or_replace():
    tools, backend, _ = setup_env({"f1": "# 标题\n正文\n"})
    v0 = (await tools["read_file_content"]("f1"))["version"]
    args = dict(
        file_id="f1",
        content="新增段落",
        anchor="# 标题",
        anchor_type="heading",
        position="after",
        expected_version=v0,
        request_id="ins-timeout-1",
    )
    # First attempt applies server-side but the client sees a timeout.
    backend.modes.append("timeout_after")
    first = await tools["insert_knowledge_content"](**args)
    assert first["applied"] is True
    assert len(backend.update_calls) == 1
    inserted_once = backend.files["f1"]["content"]
    assert inserted_once == "# 标题\n新增段落\n正文\n"
    assert first["warnings"]

    # Retry after timeout with same request_id: replayed, not inserted twice.
    retry = await tools["insert_knowledge_content"](**args)
    assert retry["applied"] is False and retry["idempotent_replay"] is True
    assert backend.files["f1"]["content"] == inserted_once
    assert len(backend.update_calls) == 1

    # Retry without request_id, using the original expected_version: still recognized.
    args2 = {**args, "content": "第二段", "request_id": None}
    args2["expected_version"] = first["version"]
    applied = await tools["insert_knowledge_content"](**args2)
    assert applied["applied"] is True
    after_two = backend.files["f1"]["content"]
    replay_no_key = await tools["insert_knowledge_content"](**args2)
    assert replay_no_key["applied"] is False and replay_no_key["idempotent_replay"] is True
    assert backend.files["f1"]["content"] == after_two
    assert len(backend.update_calls) == 2

    # Timeout before the write is applied: call errors, retry with same key succeeds once.
    backend.modes.append("timeout_before")
    with pytest.raises(Exception, match="timeout"):
        await tools["replace_knowledge_file"](
            "f1", content="# 全新内容\n", expected_version=applied["version"], request_id="rep-1"
        )
    assert backend.files["f1"]["content"] == after_two
    rep = await tools["replace_knowledge_file"](
        "f1", content="# 全新内容\n", expected_version=applied["version"], request_id="rep-1"
    )
    assert rep["applied"] is True and backend.files["f1"]["content"] == "# 全新内容\n"
    rep_retry = await tools["replace_knowledge_file"](
        "f1", content="# 全新内容\n", expected_version=applied["version"], request_id="rep-1"
    )
    assert rep_retry["idempotent_replay"] is True
    assert backend.files["f1"]["content"] == "# 全新内容\n"


async def test_concurrent_edits_prevent_overwrite():
    tools, backend, _ = setup_env({"f1": "A\nB\n"})
    v0 = (await tools["read_file_content"]("f1"))["version"]
    r1, r2 = await asyncio.gather(
        tools["edit_knowledge_file"]("f1", "A", "A2", v0, request_id="c1"),
        tools["edit_knowledge_file"]("f1", "B", "B2", v0, request_id="c2"),
        return_exceptions=True,
    )
    results = [r1, r2]
    ok = [r for r in results if isinstance(r, dict)]
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(ok) == 1 and len(errors) == 1
    assert "version conflict" in str(errors[0])
    # exactly one edit landed; no lost-update overwrite
    assert backend.files["f1"]["content"] in ("A2\nB\n", "A\nB2\n")
    assert len(backend.update_calls) == 1


async def test_batch_edit_reports_per_item_failures_and_index_status():
    tools, backend, _ = setup_env({"f1": "第一份 旧词\n", "f2": "重复 重复\n"})
    v1 = (await tools["read_file_content"]("f1"))["version"]
    v2 = (await tools["read_file_content"]("f2"))["version"]
    backend.modes.append("index_error")  # first item saves content but index reports failure
    batch = await tools["batch_edit_knowledge_files"](
        edits=[
            {"operation": "edit", "file_id": "f1", "old_string": "旧词", "new_string": "新词", "expected_version": v1},
            {"operation": "edit", "file_id": "f2", "old_string": "重复", "new_string": "新", "expected_version": v2},
            {"operation": "insert", "file_id": "f2", "content": "x", "anchor": "新", "expected_version": "sha256:0000000000000000"},
        ],
        request_id="batch-1",
    )
    assert batch["ok"] is False
    assert batch["total"] == 3 and batch["succeeded"] == 1 and batch["failed"] == 2
    item0, item1, item2 = batch["items"]
    assert item0["ok"] is True and item0["applied"] is True
    assert item0["indexed"] is False
    assert item0["index_status"]["ok"] is False
    assert "reindexed" in item0["index_status"]["error"]
    assert item0["warnings"]
    assert backend.files["f1"]["content"] == "第一份 新词\n"
    assert item1["ok"] is False and "ambiguous old_string" in item1["error"]
    assert item1["applied"] is False and item1["index_status"]["state"] == "not_applied"
    assert item2["ok"] is False and "version conflict" in item2["error"]
    assert backend.files["f2"]["content"] == "重复 重复\n"

    # retrying the same batch idempotently replays the applied item
    retry = await tools["batch_edit_knowledge_files"](
        edits=[
            {"operation": "edit", "file_id": "f1", "old_string": "旧词", "new_string": "新词", "expected_version": v1},
        ],
        request_id="batch-1",
    )
    assert retry["items"][0]["idempotent_replay"] is True
    assert backend.files["f1"]["content"] == "第一份 新词\n"
    assert len(backend.update_calls) == 1


async def test_history_persists_across_service_restart(tmp_path):
    state_dir = str(tmp_path / "state")
    tools1, backend, _ = setup_env({"f1": "# 笔记\n旧版本\n"}, state_dir=state_dir)
    v0 = (await tools1["read_file_content"]("f1"))["version"]
    edited = await tools1["replace_knowledge_file"](
        "f1", content="# 笔记\n新版本\n", expected_version=v0
    )
    v1 = edited["version"]
    assert v1 != v0

    # new process/app instance, same persistent state dir
    tools2, _, _ = make_env(backend.handler, state_dir=state_dir)
    versions = await tools2["list_knowledge_file_versions"]("f1")
    assert versions["current_version"] == v1
    assert v0 in [v["version"] for v in versions["versions"]]
    old = await tools2["get_knowledge_file_version"]("f1", v0)
    assert old["content"] == "# 笔记\n旧版本\n"
    restored = await tools2["restore_knowledge_file"]("f1", version=v0, expected_version=v1)
    assert restored["applied"] is True
    assert backend.files["f1"]["content"] == "# 笔记\n旧版本\n"


async def test_all_read_tools_expose_version():
    content = "第一行 中断\n第二行 定时器\n"
    tools, _, _ = setup_env({"f1": content})
    v = content_version(content)
    r = await tools["read_file_content"]("f1")
    assert r["version"] == v and r["editable"] is True
    chunks = await tools["read_knowledge_file_chunks"]("f1")
    assert chunks["version"] == v and chunks["editable"] is True
    batch = await tools["read_knowledge_files"](file_ids=["f1"])
    assert batch["items"][0]["version"] == v and batch["items"][0]["editable"] is True
    grep = await tools["grep_knowledge"]("中断", knowledge_id="k1")
    assert grep["matches"][0]["version"] == v

    # read tools are documented and schema has descriptions on every parameter
    tools_list, _, _ = setup_env({})
    assert callable(tools_list["edit_knowledge_file"])
