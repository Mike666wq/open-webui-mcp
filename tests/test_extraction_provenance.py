"""Targeted tests for structured-format provenance and page-span bounds."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile

import httpx
import pytest
from pypdf import PdfWriter

from conftest import make_env
from openwebui_mcp.filetext import (
    _join_blocks,
    clear_cache,
    content_version,
    extract_pdf,
    extract_pptx,
)


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


def make_docx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(
            "word/document.xml",
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>第一段 Hello</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>第二段</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


def make_pptx_bytes() -> bytes:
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
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>第一页标题</a:t></a:r></a:p>"
            "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
        )
        z.writestr(
            "ppt/slides/slide2.xml",
            '<p:sld xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main" '
            'xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main">'
            "<p:cSld><p:spTree><p:sp><p:txBody><a:p><a:r><a:t>第二页 定时器</a:t></a:r></a:p>"
            "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>",
        )
    return buf.getvalue()


def make_pdf_bytes(text: str = "Native PDF text") -> bytes:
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


def make_file_handler(files: dict[str, tuple[str, str, bytes]]):
    """files: file_id -> (filename, content_type, raw bytes)."""

    def handler(rec):
        path = rec.path
        parts = path.split("/")
        if rec.method == "GET" and path.startswith("/api/v1/files/") and len(parts) == 5:
            fid = parts[4]
            if fid not in files:
                return json_resp({"detail": "not found"}, 404)
            filename, ctype, raw = files[fid]
            return json_resp(
                {
                    "id": fid,
                    "filename": filename,
                    "hash": hashlib.sha256(raw).hexdigest(),
                    "updated_at": 1700000000,
                    "meta": {
                        "name": filename,
                        "size": len(raw),
                        "content_type": ctype,
                        "file_hash": hashlib.sha256(raw).hexdigest(),
                    },
                }
            )
        if rec.method == "GET" and path.startswith("/api/v1/files/") and path.endswith("/content"):
            fid = parts[4]
            _, _, raw = files[fid]
            return httpx.Response(
                200, content=raw, headers={"content-type": "application/octet-stream"}
            )
        raise AssertionError((rec.method, path))

    return handler


def test_join_blocks_last_span_end_matches_text_length_without_text_changes():
    text, spans = _join_blocks(
        "pdf", "page", [(1, "第一页 text"), (2, "第二页"), (3, "   ")]
    )
    assert text == "--- page 1 ---\n第一页 text\n\n--- page 2 ---\n第二页\n"
    assert [s.page for s in spans] == [1, 2]  # page numbers unchanged
    assert [s.chars for s in spans] == [len("第一页 text"), len("第二页")]
    assert spans[0].end == text.index("--- page 2 ---")
    assert spans[-1].end == len(text)
    assert all(0 <= s.start < s.end <= len(text) for s in spans)


def test_extract_pdf_and_pptx_last_span_end_equals_total_length():
    pdf_text, pdf_spans = extract_pdf(make_pdf_bytes())
    assert pdf_spans[-1].page == 1
    assert pdf_spans[-1].end == len(pdf_text)
    assert pdf_text[pdf_spans[-1].start:pdf_spans[-1].end].startswith("--- page 1 ---")

    pptx_text, pptx_spans = extract_pptx(make_pptx_bytes())
    assert [s.page for s in pptx_spans] == [1, 2]
    assert pptx_spans[-1].end == len(pptx_text)
    assert pptx_spans[0].end == pptx_text.index("--- slide 2 ---")


async def test_read_tools_expose_native_source_for_pdf_pptx_docx():
    files = {
        "p1": ("note.pdf", "application/pdf", make_pdf_bytes()),
        "x1": ("deck.pptx", "application/vnd.openxmlformats-officedocument.presentationml.presentation", make_pptx_bytes()),
        "d1": ("doc.docx", "application/vnd.openxmlformats-officedocument.wordprocessingml.document", make_docx_bytes()),
    }
    tools, _, _ = make_env(make_file_handler(files))

    for fid, expected_kind, expected_pages in [
        ("p1", "pdf", [1]),
        ("x1", "pptx", [1, 2]),
        ("d1", "docx", []),
    ]:
        res = await tools["read_file_content"](fid, limit=200000)
        assert res["kind"] == expected_kind
        assert res["source"] == "native"
        assert res["source"] in {"native", "ocr"}
        assert "/" not in res["source"] and "\\" not in res["source"]
        assert res["total_length"] == len(res["content"])
        assert res["version"] == content_version(res["content"])
        assert [p["page"] for p in res["pages"]] == expected_pages
        if res["pages"]:
            assert res["pages"][-1]["end"] == res["total_length"]

        chunks = await tools["read_knowledge_file_chunks"](
            fid, limit_chunk=50, chunk_size=4000, overlap=0
        )
        assert chunks["kind"] == expected_kind
        assert chunks["source"] == "native"
        assert chunks["version"] == res["version"]
        assert [p["page"] for p in chunks["pages"]] == expected_pages
        if chunks["pages"]:
            assert chunks["pages"][-1]["end"] == chunks["total_length"]


async def test_ocr_and_native_pdf_are_distinguished_without_leaking_paths(
    tmp_path, monkeypatch
):
    raw = make_pdf_bytes("Native marker")
    digest = hashlib.sha256(raw).hexdigest()
    ocr_dir = tmp_path / "ocr"
    ocr_dir.mkdir()
    sidecar = ocr_dir / f"{digest}.json"
    sidecar.write_text(
        json.dumps(
            {
                "sha256": digest,
                "format": 1,
                "pages": ["OCR marker"],
            }
        )
    )
    monkeypatch.setenv("OPENWEBUI_MCP_STATE_DIR", str(tmp_path))
    clear_cache()
    files = {"p1": ("scan.pdf", "application/pdf", raw)}
    tools, _, _ = make_env(make_file_handler(files))

    ocr_read = await tools["read_file_content"]("p1", limit=200000)
    assert ocr_read["kind"] == "pdf"
    assert ocr_read["source"] == "ocr"
    assert "OCR marker" in ocr_read["content"]
    assert ocr_read["pages"][-1]["end"] == ocr_read["total_length"]
    assert ocr_read["version"] == content_version(ocr_read["content"])
    # Public provenance must be a safe label only: no state path, digest, or raw source prose.
    assert ocr_read["source"] in {"ocr", "native"}
    blob = json.dumps(ocr_read, ensure_ascii=False)
    assert str(tmp_path) not in blob
    assert digest not in ocr_read["source"]
    assert "offline OCR" not in blob

    ocr_chunks = await tools["read_knowledge_file_chunks"](
        "p1", chunk_size=4000, limit_chunk=50, overlap=0
    )
    assert ocr_chunks["source"] == "ocr"
    assert "OCR marker" in ocr_chunks["chunks"][0]["text"]
    assert ocr_chunks["pages"][-1]["end"] == ocr_chunks["total_length"]

    # Without the offline OCR sidecar the same PDF falls back to native extraction.
    sidecar.unlink()
    clear_cache()
    native_read = await tools["read_file_content"]("p1", limit=200000)
    assert native_read["source"] == "native"
    assert "Native marker" in native_read["content"]
    assert "OCR marker" not in native_read["content"]
    native_chunks = await tools["read_knowledge_file_chunks"](
        "p1", chunk_size=4000, limit_chunk=50, overlap=0
    )
    assert native_chunks["source"] == "native"
    assert native_read["version"] == content_version(native_read["content"])
