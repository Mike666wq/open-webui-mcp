#!/usr/bin/env python3
"""Offline synthetic benchmark for grep_knowledge on a 76-file knowledge base.

Compares the pre-optimization request pattern (per-file metadata GET + uncached
document API GET) with the optimized MCP path. Uses httpx.AsyncBaseTransport
with a configurable simulated per-request latency; no network, no real data.

Usage:
    python scripts/benchmark_grep.py [--latency-ms 20] [--files 76]
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import io
import re
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from openwebui_mcp.client import OpenWebUIClient
from openwebui_mcp.config import Settings
from openwebui_mcp.filetext import clear_cache
from openwebui_mcp.tools import register_all


@dataclass
class Recorded:
    method: str
    path: str
    params: dict[str, Any]
    json: Any
    headers: dict[str, str]
    content: bytes = b""


class AsyncRouter:
    def __init__(self, handler: Callable[[Recorded], httpx.Response], latency: float):
        self.handler = handler
        self.latency = latency
        self.calls: list[Recorded] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if self.latency:
            await asyncio.sleep(self.latency)
        body = await request.aread()
        parsed = None
        if body and "json" in request.headers.get("content-type", ""):
            import json as _json

            try:
                parsed = _json.loads(body)
            except Exception:
                parsed = None
        rec = Recorded(
            request.method,
            request.url.path,
            dict(request.url.params),
            parsed,
            dict(request.headers),
            body,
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
    def __init__(self, total: int = 76):
        self.kb_id = "k1"
        self.files: dict[str, dict[str, Any]] = {}
        self.order: list[str] = []
        self.seq = 0
        md_count = max(1, round(total * 41 / 76))
        docx_count = max(0, round(total * 18 / 76))
        pdf_count = max(0, round(total * 2 / 76))
        bin_count = max(0, total - md_count - docx_count - pdf_count)
        for i in range(md_count):
            self._add(f"md-{i:03d}", f"note-{i:03d}.md", f"# 笔记 {i}\n第一行 target 内容 {i}\n", "text/markdown", True)
        for i in range(docx_count):
            self._add(
                f"dx-{i:03d}",
                f"doc-{i:03d}.docx",
                make_docx_bytes(f"文档 {i} target 内容"),
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
                False,
            )
        for i in range(pdf_count):
            self._add(f"pdf-{i:03d}", f"pdf-{i:03d}.pdf", make_pdf_bytes(f"PDF {i} target content"), "application/pdf", False)
        for i in range(bin_count):
            self._add(f"bin-{i:03d}", f"image-{i:03d}.png", b"\x89PNG\r\n\x1a\n" + bytes([i]) * 16, "image/png", False)
        self.expected_matches = md_count + docx_count + pdf_count

    def _add(self, fid: str, filename: str, content: str | bytes, ctype: str, editable: bool):
        self.seq += 1
        raw = content.encode("utf-8") if isinstance(content, str) else content
        self.files[fid] = {
            "id": fid,
            "filename": filename,
            "content_type": ctype,
            "content": content if isinstance(content, str) else "",
            "raw": raw,
            "editable": editable,
            "version": f"opaque-{fid}-v1",
            "updated_at": 1700000000 + self.seq,
            "hash": "h" + hashlib.sha256(raw).hexdigest()[:12],
            "attachments": [],
        }
        self.order.append(fid)

    def list_item(self, f: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": f["id"],
            "filename": f["filename"],
            "hash": f["hash"],
            "updated_at": f["updated_at"],
            "meta": {
                "name": f["filename"],
                "size": len(f["raw"]),
                "content_type": f["content_type"],
                "file_hash": f["hash"],
            },
        }

    def handler(self, rec: Recorded) -> httpx.Response:
        method, path = rec.method, rec.path
        parts = path.split("/")
        if method == "GET" and path == f"/api/v1/knowledge/{self.kb_id}/files":
            page = int(rec.params.get("page", "1"))
            limit = int(rec.params.get("limit", "30"))
            start = (page - 1) * limit
            items = [self.list_item(self.files[fid]) for fid in self.order[start:start + limit]]
            return httpx.Response(200, json={"items": items, "total": len(self.order), "directories": []})
        if method == "GET" and path.startswith("/api/v1/files/") and len(parts) == 5:
            f = self.files[parts[4]]
            return httpx.Response(
                200,
                json={
                    "id": f["id"],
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
                },
            )
        if method == "GET" and path.startswith("/api/v1/files/") and path.endswith("/content"):
            f = self.files[parts[4]]
            return httpx.Response(200, content=f["raw"], headers={"content-type": f["content_type"]})
        if method == "GET" and path.startswith("/api/v1/files/") and path.endswith("/data/content"):
            f = self.files[parts[4]]
            return httpx.Response(200, json={"content": f["content"]})
        m = re.match(r"^/api/v1/knowledge/([^/]+)/documents/([^/]+)$", path)
        if m and m.group(1) == self.kb_id:
            f = self.files[m.group(2)]
            return httpx.Response(
                200,
                json={
                    "file_id": f["id"],
                    "filename": f["filename"],
                    "content": f["content"],
                    "version": f["version"],
                    "attachments": f["attachments"],
                    "index_state": "completed",
                },
            )
        raise AssertionError((method, path))


def make_client(backend: PerfBackend, latency: float):
    router = AsyncRouter(backend.handler, latency)
    client = OpenWebUIClient("http://bench.local", "sk-test", transport=router)
    mcp = FakeMCP()
    settings = Settings(
        openwebui_base_url="http://bench.local",
        openwebui_token="sk-test",
        mcp_token="m" * 32,
        state_dir=tempfile.mkdtemp(prefix="open-webui-mcp-bench-"),
    )
    register_all(mcp, client, settings)
    return mcp.tools, client, router


async def old_pattern(client, backend: PerfBackend, *, warm: bool) -> None:
    """Faithful pre-optimization request pattern (concurrency 4, no doc cache)."""
    await client.get(f"/api/v1/knowledge/{backend.kb_id}/files", params={"page": 1, "limit": 100})
    sem = asyncio.Semaphore(4)

    async def one(fid: str):
        f = backend.files[fid]
        async with sem:
            await client.get(f"/api/v1/files/{fid}")  # metadata GET per file every call
            if f["editable"]:
                # old document-API branch returned before cache_put -> every grep refetched
                await client.get(f"/api/v1/knowledge/{backend.kb_id}/documents/{fid}")
            elif f["filename"].endswith((".docx", ".pptx", ".pdf")):
                if not warm:
                    await client.get(f"/api/v1/files/{fid}/content")
            # png/binary: old code raised after the metadata GET

    await asyncio.gather(*(one(fid) for fid in backend.order))


async def measure(client, router, coro) -> tuple[int, float]:
    router.calls.clear()
    start = time.perf_counter()
    await coro
    return len(router.calls), (time.perf_counter() - start) * 1000


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--files", type=int, default=76)
    parser.add_argument("--latency-ms", type=float, default=20.0)
    args = parser.parse_args()
    latency = args.latency_ms / 1000.0

    backend = PerfBackend(args.files)
    tools, client, router = make_client(backend, latency)

    # Baseline (old behavior)
    await old_pattern(client, backend, warm=False)
    old_cold_reqs = len(router.calls)
    # measure separately for time
    old_cold_reqs, old_cold_ms = await measure(client, router, old_pattern(client, backend, warm=False))
    old_warm_reqs, old_warm_ms = await measure(client, router, old_pattern(client, backend, warm=True))

    # Optimized behavior (real MCP tool)
    clear_cache()
    cold_reqs, cold_ms = await measure(
        client,
        router,
        tools["grep_knowledge"]("target", knowledge_id="k1", max_results=10),
    )
    warm_reqs, warm_ms = await measure(
        client,
        router,
        tools["grep_knowledge"]("target", knowledge_id="k1", max_results=10),
    )
    print(f"Simulated knowledge base: {len(backend.order)} files (matches={backend.expected_matches})")
    print(f"Simulated per-request latency: {args.latency_ms:.1f} ms")
    print()
    print(f"{'scenario':<14} {'requests':>10} {'elapsed_ms':>12}")
    print(f"{'old cold':<14} {old_cold_reqs:>10} {old_cold_ms:>12.1f}")
    print(f"{'new cold':<14} {cold_reqs:>10} {cold_ms:>12.1f}")
    print(f"{'old warm':<14} {old_warm_reqs:>10} {old_warm_ms:>12.1f}")
    print(f"{'new warm':<14} {warm_reqs:>10} {warm_ms:>12.1f}")


if __name__ == "__main__":
    asyncio.run(main())
