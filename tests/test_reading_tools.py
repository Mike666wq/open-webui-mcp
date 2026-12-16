"""Tests for offset/limit reading, document text extraction, chunking, grep and batch reads."""

from __future__ import annotations

import io
import zipfile

import httpx
import pytest

from conftest import make_env
from openwebui_mcp.filetext import extract_docx, extract_pdf, extract_pptx


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


def make_pptx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "ppt/presentation.xml",
            '<p:presentation xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
            '<p:sldIdLst><p:sldId id="256" r:id="rId2"/><p:sldId id="257" r:id="rId3"/></p:sldIdLst>'
            "</p:presentation>",
        )
        z.writestr(
            "ppt/_rels/presentation.xml.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide1.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/slide" Target="slides/slide2.xml"/>'
            "</Relationships>",
        )
        z.writestr(
            "ppt/slides/slide1.xml",
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody>'
            "<a:p><a:r><a:t>第一页标题</a:t></a:r></a:p>"
            "<a:p><a:r><a:t>中断系统</a:t></a:r><a:r><a:t>概念</a:t></a:r></a:p>"
            "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
        )
        z.writestr(
            "ppt/slides/slide2.xml",
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main"><p:cSld><p:spTree><p:sp><p:txBody>'
            "<a:p><a:r><a:t>第二页 定时器</a:t></a:r></a:p>"
            "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
        )
    return buf.getvalue()


def make_docx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>第一段 Hello</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>第二段</w:t></w:r><w:r><w:tab/><w:t>tab</w:t></w:r></w:p>"
            "</w:body></w:document>",
        )
    return buf.getvalue()


def make_pdf(text: str = "Hello PDF text") -> bytes:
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


# ------------------------------------------------------------------ extraction units


def test_extract_pptx_slides():
    text, spans = extract_pptx(make_pptx())
    assert "--- slide 1 ---" in text and "--- slide 2 ---" in text
    assert "第一页标题" in text and "中断系统概念" in text
    assert "第二页 定时器" in text
    assert [s.page for s in spans] == [1, 2]
    assert text[spans[0].start:spans[0].end].startswith("--- slide 1 ---")
    assert text[spans[1].start:spans[1].end].startswith("--- slide 2 ---")


def test_extract_docx_paragraphs():
    text, spans = extract_docx(make_docx())
    assert "第一段 Hello" in text
    assert "第二段\ttab" in text
    assert spans == []


def test_extract_pdf_pages():
    text, spans = extract_pdf(make_pdf())
    assert "--- page 1 ---" in text
    assert "Hello PDF text" in text
    assert len(spans) == 1 and spans[0].page == 1


def test_extract_pdf_empty_raises():
    with pytest.raises(ValueError, match="no extractable text"):
        extract_pdf(make_pdf(""))


# ---------------------------------------------------------- read_file_content paging


async def test_read_file_content_offset_limit_and_consistency():
    full = "# 标题\n\n" + "中断系统 ABC " * 120
    calls = {"content": 0}

    def handler(rec):
        if rec.path == "/api/v1/files/m1":
            return json_resp(
                {"id": "m1", "filename": "note.md", "meta": {"name": "note.md", "content_type": "text/markdown", "size": len(full), "file_hash": "h1"}}
            )
        if rec.path == "/api/v1/files/m1/data/content":
            calls["content"] += 1
            return json_resp({"content": full})
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    whole = await tools["read_file_content"]("m1", limit=100000)
    assert whole["content"] == full
    assert whole["kind"] == "markdown"
    assert whole["total_length"] == len(full)
    assert whole["has_more"] is False and whole["next_offset"] is None

    pieces = []
    offset = 0
    for _ in range(100):
        part = await tools["read_file_content"]("m1", offset=offset, limit=200)
        pieces.append(part["content"])
        if not part["has_more"]:
            break
        assert part["next_offset"] == offset + len(part["content"])
        offset = part["next_offset"]
    assert "".join(pieces) == full
    # second read was served from the in-memory cache
    assert calls["content"] == 1

    # legacy max_chars still works
    legacy = await tools["read_file_content"]("m1", max_chars=5)
    assert legacy["content"] == full[:5] and legacy["truncated"] is True


async def test_read_file_content_pptx_returns_text_not_binary():
    pptx = make_pptx()

    def handler(rec):
        if rec.path == "/api/v1/files/p1":
            return json_resp(
                {"id": "p1", "filename": "deck.pptx", "meta": {"name": "deck.pptx", "content_type": "application/vnd.openxmlformats-officedocument.presentationml.presentation", "size": len(pptx), "file_hash": "hp"}}
            )
        if rec.path == "/api/v1/files/p1/content":
            return httpx.Response(200, content=pptx, headers={"content-type": "application/octet-stream"})
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    res = await tools["read_file_content"]("p1")
    assert res["kind"] == "pptx"
    assert "--- slide 1 ---" in res["content"] and "第一页标题" in res["content"]
    assert [p["page"] for p in res["pages"]] == [1, 2]
    assert res["content"].encode("utf-8")[:2] != b"PK"


async def test_read_file_content_pdf_and_docx():
    pdf = make_pdf()
    docx = make_docx()

    def handler(rec):
        if rec.path == "/api/v1/files/pdf1":
            return json_resp({"id": "pdf1", "filename": "a.pdf", "meta": {"name": "a.pdf", "content_type": "application/pdf", "size": len(pdf), "file_hash": "hpdf"}})
        if rec.path == "/api/v1/files/pdf1/content":
            return httpx.Response(200, content=pdf)
        if rec.path == "/api/v1/files/dx1":
            return json_resp({"id": "dx1", "filename": "b.docx", "meta": {"name": "b.docx", "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document", "size": len(docx), "file_hash": "hdx"}})
        if rec.path == "/api/v1/files/dx1/content":
            return httpx.Response(200, content=docx)
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    p = await tools["read_file_content"]("pdf1")
    assert p["kind"] == "pdf" and "--- page 1 ---" in p["content"] and "Hello PDF text" in p["content"]
    d = await tools["read_file_content"]("dx1")
    assert d["kind"] == "docx" and "第一段 Hello" in d["content"]


async def test_read_file_content_rejects_binary():
    def handler(rec):
        if rec.path == "/api/v1/files/z1":
            return json_resp({"id": "z1", "filename": "archive.zip", "meta": {"name": "archive.zip", "content_type": "application/zip", "size": 10}})
        raise AssertionError((rec.method, rec.path))

    tools, _, _ = make_env(handler)
    with pytest.raises(ValueError, match="binary file not readable"):
        await tools["read_file_content"]("z1")


# -------------------------------------------------------------- chunks / grep / batch


def kb_handler(files: dict[str, str], kb_id="k1", dirs=None, dir_map=None):
    """files: file_id -> markdown/text content. dir_map: file_id -> directory_id."""

    def handler(rec):
        if rec.path == f"/api/v1/knowledge/{kb_id}/files":
            if rec.params.get("limit") == "1":
                return json_resp({"items": [], "total": len(files), "directories": dirs or []})
            page = int(rec.params.get("page", "1"))
            if page > 1:
                return json_resp({"items": [], "total": len(files), "directories": dirs or []})
            items = [
                {
                    "id": fid,
                    "filename": f"{fid}.md",
                    "meta": {"name": f"{fid}.md", "size": len(text), "content_type": "text/markdown"},
                    "directory_id": (dir_map or {}).get(fid),
                }
                for fid, text in files.items()
            ]
            return json_resp({"items": items, "total": len(files), "directories": dirs or []})
        if rec.path.startswith("/api/v1/files/") and rec.path.endswith("/data/content"):
            fid = rec.path.split("/")[4]
            return json_resp({"content": files[fid]})
        if rec.path.startswith("/api/v1/files/"):
            fid = rec.path.split("/")[4]
            return json_resp({"id": fid, "filename": f"{fid}.md", "meta": {"name": f"{fid}.md", "content_type": "text/markdown", "file_hash": "h" + fid}})
        raise AssertionError((rec.method, rec.path))

    return handler


async def test_read_knowledge_file_chunks_pagination():
    body = "".join(f"第{i}行 中断 内容\n" for i in range(200))
    tools, _, _ = make_env(kb_handler({"f1": body}))
    first = await tools["read_knowledge_file_chunks"]("f1", offset_chunk=0, limit_chunk=3, chunk_size=200, overlap=20)
    assert first["kind"] == "markdown"
    assert len(first["chunks"]) == 3
    assert first["chunks"][0]["index"] == 0 and first["chunks"][0]["char_start"] == 0
    assert first["has_more"] is True
    assert first["next_offset_chunk"] == 3
    second = await tools["read_knowledge_file_chunks"]("f1", offset_chunk=first["next_offset_chunk"], limit_chunk=3, chunk_size=200, overlap=20)
    assert second["chunks"][0]["index"] == 3
    # last chunk covers the end of the document
    last = await tools["read_knowledge_file_chunks"]("f1", offset_chunk=first["total_chunks"] - 1, limit_chunk=1, chunk_size=200, overlap=20)
    assert last["chunks"][0]["char_end"] == len(body)
    assert last["has_more"] is False and last["next_offset_chunk"] is None


async def test_grep_knowledge_returns_positions_and_context():
    files = {
        "f1": "开头\n中断系统是指…\n下一行\n无关内容\n",
        "f2": "没有关键词\n",
        "f3": "定时器中断\n和外部中断\n",
    }
    tools, _, _ = make_env(kb_handler(files, dirs=[{"id": "d1", "name": "PPT"}, {"id": "d2", "name": "子", "parent_id": "d1"}], dir_map={"f3": "d2"}))
    res = await tools["grep_knowledge"]("中断", knowledge_id="k1", context_lines=1)
    assert res["count"] == 3
    fids = [m["file_id"] for m in res["matches"]]
    assert fids == ["f1", "f3", "f3"]
    m = res["matches"][0]
    assert m["filename"] == "f1.md"
    assert m["line_number"] == 2
    assert m["char_offset"] == len("开头\n")
    assert "中断系统" in m["line"]
    assert "开头" in m["context"] and "下一行" in m["context"]

    # directory filter includes child directories (recursive default)
    only_d = await tools["grep_knowledge"]("中断", knowledge_id="k1", directory_id="d1")
    assert [m["file_id"] for m in only_d["matches"]] == ["f3", "f3"]
    non_rec = await tools["grep_knowledge"]("中断", knowledge_id="k1", directory_id="d1", recursive=False)
    assert non_rec["count"] == 0

    # regex + paging
    rx = await tools["grep_knowledge"]("(定时器|外部)中断", knowledge_id="k1", is_regex=True, max_results=1, offset=0)
    assert rx["count"] == 1 and rx["has_more"] is True and rx["next_offset"] == 1
    rx2 = await tools["grep_knowledge"]("(定时器|外部)中断", knowledge_id="k1", is_regex=True, max_results=1, offset=1)
    assert rx2["count"] == 1 and rx2["matches"][0]["match"] == "外部中断"


async def test_read_knowledge_files_batch_and_cursor():
    files = {f"f{i}": ("A" * 300) for i in range(1, 5)}
    tools, _, _ = make_env(kb_handler(files))
    res = await tools["read_knowledge_files"](file_ids=["f1", "f2", "f3"], max_files=2, limit=100)
    assert res["count"] == 2
    assert [it["file_id"] for it in res["items"]] == ["f1", "f2"]
    assert res["items"][0]["total_length"] == 300
    assert res["items"][0]["has_more"] is True and res["items"][0]["next_offset"] == 100
    assert res["has_more"] is True and res["next_cursor"] == "2"

    # budget guard stops mid-file and returns a cursor that points into it
    small = await tools["read_knowledge_files"](file_ids=["f1", "f2"], max_total_chars=150, limit=1000)
    assert small["total_chars"] <= 150
    assert small["has_more"] is True
    assert small["next_cursor"] == "0:150"
    # resume the same file from its char offset
    res2 = await tools["read_knowledge_files"](file_ids=["f1", "f2"], cursor=small["next_cursor"], max_files=1, limit=500)
    assert res2["items"][0]["file_id"] == "f1"
    assert res2["items"][0]["offset"] == 150
    assert res2["items"][0]["content"] == "A" * 150
    assert res2["next_cursor"] == "1"


async def test_read_knowledge_files_directory_mode():
    files = {"a1": "alpha", "a2": "beta", "b1": "gamma"}
    dirs = [{"id": "dA", "name": "A"}, {"id": "dB", "name": "B"}]
    tools, _, _ = make_env(kb_handler(files, dirs=dirs, dir_map={"a1": "dA", "a2": "dA", "b1": "dB"}))
    res = await tools["read_knowledge_files"](knowledge_id="k1", directory_id="dA", max_files=10)
    assert [it["file_id"] for it in res["items"]] == ["a1", "a2"]
    assert res["files_in_scope"] == 2 and res["has_more"] is False


# ------------------------------------------------------------------ search_knowledge


async def test_search_knowledge_keyword_mode_and_filters():
    files = {"f1": "网络 三次握手\n", "f2": "三次握手 复习\n"}
    base = kb_handler(files)

    def handler(rec):
        if rec.path == "/api/v1/retrieval/query/collection":
            return json_resp(
                {
                    "documents": [["chunk A", "chunk B"]],
                    "metadatas": [[{"source": "f1.md", "file_id": "f1", "start_index": 12}, {"source": "f2.md", "file_id": "f2", "start_index": 0}]],
                    "distances": [[0.1, 0.2]],
                }
            )
        return base(rec)

    tools, _, _ = make_env(handler)
    kw = await tools["search_knowledge"]("三次握手", knowledge_ids=["k1"], mode="keyword", top_k=10)
    assert kw["mode"] == "keyword" and kw["count"] == 2
    assert all(r["via"] == "keyword" for r in kw["results"])
    assert kw["results"][0]["file_id"] == "f1" and kw["results"][0]["line_number"] == 1

    kw_f = await tools["search_knowledge"]("三次握手", knowledge_ids=["k1"], mode="keyword", file_ids=["f2"])
    assert [r["file_id"] for r in kw_f["results"]] == ["f2"]

    sem = await tools["search_knowledge"]("三次握手", knowledge_ids=["k1"], top_k=5)
    assert sem["mode"] == "semantic"
    assert sem["results"][0]["chunk_start_index"] == 12
    assert sem["results"][0]["chunk_char_length"] == len("chunk A")
    assert sem["results"][0]["knowledge_id"] == "k1"

    filt = await tools["search_knowledge"]("三次握手", knowledge_ids=["k1"], top_k=5, file_ids=["f2"])
    assert [r["file_id"] for r in filt["results"]] == ["f2"]

    by_name = await tools["search_knowledge"]("三次握手", knowledge_ids=["k1"], top_k=5, filename_contains="f1")
    assert [r["file_id"] for r in by_name["results"]] == ["f1"]

    hyb = await tools["search_knowledge"]("三次握手", knowledge_ids=["k1"], mode="hybrid", top_k=5)
    vias = [r["via"] for r in hyb["results"]]
    assert "semantic" in vias and "keyword" in vias
