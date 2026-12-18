"""Offline performance/regression tests for grep_knowledge and search_knowledge.

Synthetic 76-file knowledge base exercising the realistic Open WebUI list
metadata (updated_at/hash/meta.file_hash), document API, structured raw files and
binary files. No real data or network access.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
import zipfile

import httpx
import pytest

from conftest import make_env
from openwebui_mcp.client import OpenWebUIError


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


def make_docx_bytes(text: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


def make_pdf_bytes(text: str) -> bytes:
    stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets[1:]:
        out += f"{off:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n"
    ).encode()
    return bytes(out)


class PerfBackend:
    """Realistic synthetic KB backend with list metadata and document API."""

    def __init__(self, kb_id: str = "k1"):
        self.kb_id = kb_id
        self.files: dict[str, dict] = {}
        self.order: list[str] = []
        self.directories: list[dict] = []
        self.bump_meta_on_put = True
        self.put_calls: list[dict] = []
        self.seq = 0

    def add_file(
        self,
        file_id: str,
        filename: str,
        content: str | bytes,
        *,
        content_type: str,
        directory_id: str | None = None,
        updated_at: int | None = None,
        editable: bool = False,
    ):
        self.seq += 1
        if isinstance(content, str):
            raw = content.encode("utf-8")
        else:
            raw = content
        rec = {
            "id": file_id,
            "filename": filename,
            "content_type": content_type,
            "content": content if isinstance(content, str) else "",
            "raw": raw,
            "editable": editable,
            "directory_id": directory_id,
            "updated_at": updated_at if updated_at is not None else 1700000000 + self.seq,
            "hash": "h" + hashlib.sha256(raw).hexdigest()[:12],
            "version": f"opaque-{file_id}-v1",
            "attachments": [],
        }
        self.files[file_id] = rec
        self.order.append(file_id)
        return rec

    def update_content(self, file_id: str, content: str, *, bump_meta: bool = True):
        rec = self.files[file_id]
        rec["content"] = content
        rec["raw"] = content.encode("utf-8")
        rec["version"] = rec["version"] + "-next"
        if bump_meta:
            rec["updated_at"] += 1
            rec["hash"] = "h" + hashlib.sha256(rec["raw"]).hexdigest()[:12]

    def _list_item(self, rec: dict) -> dict:
        return {
            "id": rec["id"],
            "filename": rec["filename"],
            "directory_id": rec["directory_id"],
            "hash": rec["hash"],
            "updated_at": rec["updated_at"],
            "meta": {
                "name": rec["filename"],
                "size": len(rec["raw"]),
                "content_type": rec["content_type"],
                "file_hash": rec["hash"],
            },
        }

    def _doc_payload(self, rec: dict) -> dict:
        return {
            "file_id": rec["id"],
            "filename": rec["filename"],
            "content": rec["content"],
            "version": rec["version"],
            "attachments": rec["attachments"],
            "index_state": "completed",
        }

    def handler(self, rec):
        method, path = rec.method, rec.path
        parts = path.split("/")
        if method == "GET" and path == f"/api/v1/knowledge/{self.kb_id}/files":
            page = int(rec.params.get("page", "1"))
            limit = int(rec.params.get("limit", "30"))
            ids = self.order
            start = (page - 1) * limit
            items = [self._list_item(self.files[fid]) for fid in ids[start:start + limit]]
            return json_resp(
                {
                    "items": items,
                    "total": len(ids),
                    "directories": self.directories,
                }
            )
        if method == "GET" and path.startswith("/api/v1/files/") and len(parts) == 5:
            fid = parts[4]
            f = self.files.get(fid)
            if not f:
                return json_resp({"detail": "We could not find what you're looking for :/"}, 404)
            return json_resp(
                {
                    "id": fid,
                    "filename": f["filename"],
                    "hash": f["hash"],
                    "updated_at": f["updated_at"],
                    "meta": {
                        "name": f["filename"],
                        "size": len(f["raw"]),
                        "content_type": f["content_type"],
                        "file_hash": f["hash"],
                        "collection_name": self.kb_id,
                    },
                }
            )
        if method == "GET" and path.startswith("/api/v1/files/") and path.endswith("/content"):
            fid = parts[4]
            f = self.files.get(fid)
            if not f:
                return json_resp({"detail": "not found"}, 404)
            return httpx.Response(200, content=f["raw"], headers={"content-type": f["content_type"]})
        if method == "GET" and path.startswith("/api/v1/files/") and path.endswith("/data/content"):
            fid = parts[4]
            f = self.files.get(fid)
            if not f:
                return json_resp({"detail": "not found"}, 404)
            return json_resp({"content": f["content"]})
        m = re.match(r"^/api/v1/knowledge/([^/]+)/documents/([^/]+)$", path)
        if m and m.group(1) == self.kb_id:
            fid = m.group(2)
            f = self.files.get(fid)
            if not f:
                return json_resp({"detail": "We could not find what you're looking for :/"}, 404)
            if method == "GET":
                return json_resp(self._doc_payload(f))
            if method == "PUT":
                body = rec.json or {}
                self.put_calls.append({"file_id": fid, "body": body})
                if body.get("expected_version") != f["version"]:
                    return json_resp({"detail": "version conflict"}, 409)
                if not body.get("request_id"):
                    return json_resp({"detail": "request_id required"}, 422)
                f["content"] = body.get("content", "")
                f["raw"] = f["content"].encode("utf-8")
                f["version"] = f["version"] + "-e"
                if self.bump_meta_on_put:
                    f["updated_at"] += 1
                    f["hash"] = "h" + hashlib.sha256(f["raw"]).hexdigest()[:12]
                return json_resp(self._doc_payload(f))
        raise AssertionError((method, path, rec.params))


def make_76_file_backend() -> PerfBackend:
    b = PerfBackend()
    for i in range(41):
        b.add_file(
            f"md-{i:03d}",
            f"note-{i:03d}.md",
            f"# 笔记 {i}\n第一行 中断 target 内容 {i}\n第二行 无关\n",
            content_type="text/markdown",
            editable=True,
            directory_id="d1" if i < 10 else None,
        )
    for i in range(18):
        b.add_file(
            f"dx-{i:03d}",
            f"doc-{i:03d}.docx",
            make_docx_bytes(f"文档 {i} 中断 target 内容"),
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            directory_id="d2" if i < 5 else None,
        )
    for i in range(2):
        b.add_file(
            f"pdf-{i:03d}",
            f"pdf-{i:03d}.pdf",
            make_pdf_bytes(f"PDF {i} target content"),
            content_type="application/pdf",
        )
    for i in range(15):
        b.add_file(
            f"bin-{i:03d}",
            f"image-{i:03d}.png",
            b"\x89PNG\r\n\x1a\n" + bytes([i]) * 16,
            content_type="image/png",
        )
    b.directories = [
        {"id": "d1", "name": "第一章", "parent_id": None},
        {"id": "d2", "name": "子目录", "parent_id": "d1"},
    ]
    return b


def count_requests(router):
    counts: dict[str, int] = {}
    for call in router.calls:
        path = call.path
        if path.endswith("/files") and path.startswith("/api/v1/knowledge/"):
            key = "kb_list"
        elif path.startswith("/api/v1/knowledge/") and "/documents/" in path:
            key = "document"
        elif path.endswith("/content"):
            key = "raw_content"
        elif re.match(r"^/api/v1/files/[^/]+$", path):
            key = "file_meta"
        elif path.endswith("/data/content"):
            key = "data_content"
        else:
            key = path
        counts[key] = counts.get(key, 0) + 1
    return counts


async def test_grep_76_files_request_reduction_warm_cache_and_exact_count():
    backend = make_76_file_backend()
    tools, router, _ = make_env(backend.handler)

    first = await tools["grep_knowledge"]("target", knowledge_id="k1", max_results=10)
    assert first["total_matches"] == 61  # 41 md + 18 docx + 2 pdf, one matching line each
    assert first["files_scanned"] == 61 and first["files_skipped"] == 15
    assert first["count"] == 10 and first["has_more"] is True
    assert first["next_offset"] == 10
    counts = count_requests(router)
    assert counts.get("kb_list") == 1
    assert counts.get("document") == 41  # only Markdown uses the document endpoint
    assert counts.get("raw_content") == 20  # 18 docx + 2 pdf
    assert "file_meta" not in counts  # listing metadata carries updated_at/hash/file_hash
    assert len(router.calls) == 62  # 1 list + 41 document GET + 20 raw GET

    # Warm second grep: only the KB listing request; every document comes from cache.
    router.calls.clear()
    second = await tools["grep_knowledge"]("target", knowledge_id="k1", max_results=10)
    assert len(router.calls) == 1
    assert count_requests(router).get("kb_list") == 1
    assert second["total_matches"] == 61
    assert second["matches"] == first["matches"]

    # Paged warm call stays exact and deterministic (order = listing order, line order).
    router.calls.clear()
    page2 = await tools["grep_knowledge"](
        "target", knowledge_id="k1", max_results=10, offset=10
    )
    assert len(router.calls) == 1
    assert page2["total_matches"] == 61 and page2["count"] == 10
    assert page2["next_offset"] == 20
    assert page2["matches"][0]["file_id"] == "md-010"


async def test_external_update_invalidates_by_listing_stamp_and_mcp_edit_invalidates_cache():
    backend = PerfBackend()
    backend.add_file("f1", "a.md", "# A\n旧词\n", content_type="text/markdown", editable=True)
    backend.add_file("f2", "b.md", "# B\n无关\n", content_type="text/markdown", editable=True)
    tools, router, _ = make_env(backend.handler)

    hit = await tools["grep_knowledge"]("旧词", knowledge_id="k1")
    assert [m["file_id"] for m in hit["matches"]] == ["f1"]
    # external update changes updated_at/hash -> new stamp -> fresh document read
    backend.update_content("f1", "# A\n新词\n")
    old = await tools["grep_knowledge"]("旧词", knowledge_id="k1")
    assert old["total_matches"] == 0
    new = await tools["grep_knowledge"]("新词", knowledge_id="k1")
    assert [m["file_id"] for m in new["matches"]] == ["f1"]

    # MCP edit invalidates cache even when file metadata is unchanged.
    doc = await tools["get_knowledge_document"]("k1", "f1")
    await tools["grep_knowledge"]("新词", knowledge_id="k1")  # populate cache
    backend.bump_meta_on_put = False
    edited = await tools["edit_knowledge_file"](
        "f1",
        old_string="新词",
        new_string="改后词",
        expected_version=doc["version"],
        knowledge_id="k1",
    )
    assert edited["applied"] is True
    after = await tools["grep_knowledge"]("改后词", knowledge_id="k1")
    assert [m["file_id"] for m in after["matches"]] == ["f1"]
    stale = await tools["grep_knowledge"]("新词", knowledge_id="k1")
    assert stale["total_matches"] == 0


async def test_grep_exact_count_and_pagination_order_across_files():
    backend = PerfBackend()
    counts = {"f1": 10, "f2": 5, "f3": 7}
    for fid, n in counts.items():
        body = "开头\n" + "".join(f"match line {i}\n" for i in range(1, n + 1))
        backend.add_file(fid, f"{fid}.md", body, content_type="text/markdown", editable=True)
    tools, router, _ = make_env(backend.handler)
    expected = [
        (fid, i)
        for fid, n in counts.items()
        for i in range(1, n + 1)
    ]

    for offset in (0, 4, 8, 12, 16, 20, 22):
        res = await tools["grep_knowledge"](
            "match", knowledge_id="k1", max_results=4, offset=offset
        )
        assert res["total_matches"] == 22  # exact total even when one file has > max_results
        got = [(m["file_id"], m["line_number"] - 1) for m in res["matches"]]
        assert got == expected[offset:offset + 4]
        assert res["has_more"] is (offset + 4 < 22)
        assert res["next_offset"] == (offset + 4 if offset + 4 < 22 else None)

    # Single file with more matches than the page size keeps exact total.
    one = await tools["grep_knowledge"](
        "match", file_ids=["f1"], knowledge_id="k1", max_results=3, offset=8
    )
    assert one["total_matches"] == 10 and one["count"] == 2
    assert [(m["file_id"], m["line_number"] - 1) for m in one["matches"]] == [("f1", 9), ("f1", 10)]
    assert one["has_more"] is False

    # search_knowledge(mode=keyword) delegates offset/max_results and stays exact.
    for offset in (0, 4, 8):
        sr = await tools["search_knowledge"](
            "match", knowledge_ids=["k1"], mode="keyword", top_k=4, offset=offset
        )
        assert sr["total_matches"] == 22
        got = [(m["file_id"], m["line_number"] - 1) for m in sr["results"]]
        assert got == expected[offset:offset + 4]
        assert sr["has_more"] is (offset + 4 < 22)
        assert sr["next_offset"] == (offset + 4 if offset + 4 < 22 else None)


async def test_directory_scope_reuses_listing_and_file_ids_metadata_once():
    backend = make_76_file_backend()
    tools, router, _ = make_env(backend.handler)

    res = await tools["grep_knowledge"](
        "target", knowledge_id="k1", directory_id="d1", recursive=True, max_results=3
    )
    # d1 includes 10 md (md-000..009) + 5 docx (dx-000..004) = 15 readable docs.
    assert res["files_in_scope"] == 15
    assert {m["file_id"] for m in res["matches"]} <= {
        *[f"md-{i:03d}" for i in range(10)],
        *[f"dx-{i:03d}" for i in range(5)],
    }
    counts = count_requests(router)
    assert counts.get("kb_list") == 1  # no extra limit=1 directory probe request
    assert counts.get("document") == 10
    assert counts.get("raw_content") == 5
    assert not any(
        c.path.endswith("/files") and c.params.get("limit") == "1" for c in router.calls
    )

    from openwebui_mcp.filetext import clear_cache

    clear_cache()
    router.calls.clear()
    res2 = await tools["grep_knowledge"](
        "target", file_ids=["md-000", "dx-000", "md-000"], knowledge_id="k1"
    )
    assert res2["total_matches"] == 3
    counts2 = count_requests(router)
    assert counts2.get("file_meta") == 2  # one metadata GET per unique file_id
    assert counts2.get("document") == 1  # duplicate file_id deduped within the grep call
    assert counts2.get("raw_content") == 1


async def test_permission_scoped_cache_isolation():
    state = {"deny_kb2": True}
    content = "shared body\n"
    version = "opaque-v1"

    def handler(rec):
        path = rec.path
        if path == "/api/v1/files/f1":
            return json_resp(
                {
                    "id": "f1",
                    "filename": "shared.md",
                    "hash": "h1",
                    "updated_at": 100,
                    "meta": {
                        "name": "shared.md",
                        "size": len(content),
                        "content_type": "text/markdown",
                        "file_hash": "h1",
                        "collection_name": "kb-a",
                    },
                }
            )
        if path == "/api/v1/knowledge/kb-a/documents/f1":
            return json_resp(
                {
                    "file_id": "f1",
                    "filename": "shared.md",
                    "content": content,
                    "version": version,
                    "attachments": [{"ref": "a.png", "file_id": "ia", "alt": "a", "status": "ready"}],
                    "index_state": "completed",
                }
            )
        if path == "/api/v1/knowledge/kb-b/documents/f1":
            if state["deny_kb2"]:
                return json_resp({"detail": "Access prohibited."}, 403)
            return json_resp(
                {
                    "file_id": "f1",
                    "filename": "shared.md",
                    "content": content,
                    "version": version,
                    "attachments": [{"ref": "b.png", "file_id": "ib", "alt": "b", "status": "ready"}],
                    "index_state": "completed",
                }
            )
        raise AssertionError((rec.method, path))

    tools, _router, _ = make_env(handler)
    a = await tools["read_file_content"]("f1", knowledge_id="kb-a")
    assert a["attachments"][0]["file_id"] == "ia"

    # kb-b is denied: must hit backend 403, never reuse the kb-a cached document/attachments.
    with pytest.raises(OpenWebUIError) as exc:
        await tools["read_file_content"]("f1", knowledge_id="kb-b")
    assert exc.value.status == 403

    state["deny_kb2"] = False
    b = await tools["read_file_content"]("f1", knowledge_id="kb-b")
    assert b["attachments"][0]["file_id"] == "ib"
    a_again = await tools["read_file_content"]("f1", knowledge_id="kb-a")
    assert a_again["attachments"][0]["file_id"] == "ia"


def test_scan_line_matches_matches_find_line_matches_window():
    from openwebui_mcp.filetext import scan_line_matches

    text = "a\nmatch 1\nb\nmatch 2\nmatch 3\n"
    regex = re.compile("match")
    total, selected = scan_line_matches(text, regex, collect_from=1, collect_limit=1, context_lines=1)
    assert total == 3
    assert len(selected) == 1 and selected[0]["line_number"] == 4
    assert "b" in selected[0]["context"] and "match 3" in selected[0]["context"]
    total0, none = scan_line_matches(text, regex, collect_from=5, collect_limit=3)
    assert total0 == 3 and none == []
