#!/usr/bin/env python3
"""End-to-end smoke test from a *pure remote agent* point of view.

Only two things are needed: the MCP URL and a Bearer token. Nothing about the deployment
lands on the caller's disk — every upload (markdown text, a file, an audio clip) is sent
inline as base64 inside the JSON-RPC request; no tool argument is a filesystem path.

Usage:
    MCP_URL=http://192.168.31.60:18766/mcp MCP_TOKEN=... python3 scripts/remote_smoke.py
    python3 scripts/remote_smoke.py --url ... --token-env MCP_TOKEN --wav /path/to/zh.wav --skip-transcribe

Only the Python standard library is used (urllib + json). Exit code 0 = every check passed.
The temporary knowledge base it creates is prefixed ``alma_mcp_test_`` and is purged at the end.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.request
import uuid
from typing import Any

FORBIDDEN_PATH_PARAMS = {"path", "local_path", "file_path", "audio_path", "source_path"}


class McpError(RuntimeError):
    pass


class RemoteMcp:
    def __init__(self, url: str, token: str, timeout: float = 300.0):
        self.url = url
        self.token = token
        self.timeout = timeout
        self._id = 0
        self.protocol_version: str | None = None
        self.server_info: dict[str, Any] = {}

    def rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        self._id += 1
        payload = {"jsonrpc": "2.0", "id": self._id, "method": method, "params": params or {}}
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.protocol_version:
            headers["MCP-Protocol-Version"] = self.protocol_version
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                ctype = resp.headers.get("content-type", "")
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", "replace")[:400]
            raise McpError(f"HTTP {exc.code} on {method}: {body}") from None
        if "text/event-stream" in ctype:  # tolerate SSE-framed responses
            data = [line[5:].strip() for line in raw.splitlines() if line.startswith("data:")]
            raw = data[-1] if data else "{}"
        msg = json.loads(raw)
        if "error" in msg:
            raise McpError(f"{method} error: {msg['error']}")
        return msg["result"]

    def initialize(self) -> dict[str, Any]:
        result = self.rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "remote-smoke", "version": "1.0"},
            },
        )
        self.protocol_version = result.get("protocolVersion")
        self.server_info = result.get("serverInfo", {})
        return result

    def list_tools(self) -> list[dict[str, Any]]:
        return self.rpc("tools/list", {}).get("tools", [])

    def call(self, tool_name: str, /, **arguments: Any) -> Any:
        result = self.rpc("tools/call", {"name": tool_name, "arguments": arguments})
        if result.get("isError"):
            text = "".join(c.get("text", "") for c in result.get("content", []))
            raise McpError(f"{tool_name} failed: {text[:600]}")
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        content = result.get("content") or []
        if content and isinstance(content[0], dict) and "text" in content[0]:
            return json.loads(content[0]["text"])
        return result


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", default=os.environ.get("MCP_URL", ""))
    ap.add_argument("--token-env", default="MCP_TOKEN")
    ap.add_argument("--wav", default="", help="Optional local audio clip the client encodes to base64")
    ap.add_argument("--skip-transcribe", action="store_true")
    ap.add_argument("--expect-kbs", type=int, default=0, help="Fail unless this many knowledge bases exist")
    args = ap.parse_args()

    url = args.url
    token = os.environ.get(args.token_env, "")
    if not url or not token:
        print("MCP_URL (or --url) and MCP_TOKEN (--token-env) are required", file=sys.stderr)
        return 2

    mcp = RemoteMcp(url, token)
    checks: list[tuple[str, bool, str]] = []

    def check(label: str, ok: bool, detail: str = "") -> bool:
        checks.append((label, bool(ok), detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {label}" + (f" — {detail}" if detail else ""))
        return bool(ok)

    t0 = time.time()
    init = mcp.initialize()
    check(
        "initialize",
        bool(init.get("protocolVersion")),
        f"protocol={init.get('protocolVersion')} server={mcp.server_info}",
    )

    tools = mcp.list_tools()
    names = sorted(t["name"] for t in tools)
    check("tools/list", len(tools) >= 40, f"{len(tools)} tools")
    bad_path = {
        t["name"]: sorted(FORBIDDEN_PATH_PARAMS & set((t.get("inputSchema") or {}).get("properties", {})))
        for t in tools
    }
    bad_path = {k: v for k, v in bad_path.items() if v}
    check("no tool schema asks for a local path", not bad_path, str(bad_path or "0 tools with path-like params"))
    missing_desc = [
        f"{t['name']}.{p}"
        for t in tools
        for p, spec in ((t.get("inputSchema") or {}).get("properties") or {}).items()
        if not spec.get("description")
    ]
    check("every tool + parameter has a description", not missing_desc, f"{len(missing_desc)} missing")
    for required in (
        "upload_file_to_knowledge",
        "transcribe",
        "rename_file",
        "upload_file",
        "move_files",
        "grep_knowledge",
        "read_knowledge_file_chunks",
        "read_knowledge_files",
        "search_knowledge",
    ):
        if required not in names:
            check(f"tool present: {required}", False)
    check(
        "base64-only upload/transcribe schemas",
        all(
            "content_base64" in t["inputSchema"]["properties"]
            and "content_base64" in t["inputSchema"].get("required", [])
            for n in ("upload_file_to_knowledge", "transcribe", "upload_file")
            for t in tools
            if t["name"] == n
        ),
        "",
    )

    kbs = mcp.call("list_knowledge_bases")
    kb_items = kbs.get("items") or []
    detail = f"total={kbs.get('total')} names={[k['name'] for k in kb_items]}"
    check("list_knowledge_bases", len(kb_items) > 0, detail)
    if args.expect_kbs:
        check("knowledge base count", len(kb_items) == args.expect_kbs, f"expected {args.expect_kbs}")

    target = next((k for k in kb_items if "单片机" in (k.get("name") or "")), None)
    if not target and kb_items:
        target = kb_items[0]
    if not check("found a target knowledge base", target is not None):
        return finish(checks, t0)
    kid = target["id"]

    listing = mcp.call("list_knowledge_files", knowledge_id=kid, limit=200)
    items = listing.get("items") or []
    pptx = next((it for it in items if (it.get("filename") or "").lower().endswith(".pptx")), None)
    check(
        "list_knowledge_files",
        len(items) > 0,
        f"kb={target['name']} files={listing.get('total')} pptx={0 if pptx is None else sum(1 for i in items if (i.get('filename') or '').lower().endswith('.pptx'))}",
    )

    if pptx:
        fid = pptx["file_id"]
        p1 = mcp.call("read_file_content", file_id=fid, offset=0, limit=400)
        check(
            "read_file_content(pptx) returns extracted text, not binary",
            p1["kind"] == "pptx" and isinstance(p1["content"], str) and "--- slide 1 ---" in p1["content"],
            f"{pptx['filename']} total_length={p1['total_length']} pages={len(p1.get('pages') or [])}",
        )
        check(
            "read_file_content page 1 respects limit + has next_offset",
            len(p1["content"]) == 400 and p1["has_more"] is True and p1["next_offset"] == 400,
            f"len={len(p1['content'])} has_more={p1['has_more']} next_offset={p1['next_offset']}",
        )
        p2 = mcp.call("read_file_content", file_id=fid, offset=p1["next_offset"], limit=400)
        full = mcp.call("read_file_content", file_id=fid, offset=0, limit=800)
        check(
            "read_file_content continuation matches one-shot read",
            p1["content"] + p2["content"] == full["content"],
            f"len(p1+p2)={len(p1['content']) + len(p2['content'])} len(0..800)={len(full['content'])}",
        )
        chunks1 = mcp.call("read_knowledge_file_chunks", file_id=fid, offset_chunk=0, limit_chunk=2, chunk_size=300, overlap=50)
        c2 = mcp.call(
            "read_knowledge_file_chunks",
            file_id=fid,
            offset_chunk=chunks1["next_offset_chunk"],
            limit_chunk=1,
            chunk_size=300,
            overlap=50,
        )
        check(
            "read_knowledge_file_chunks cursor",
            chunks1["has_more"] and c2["chunks"][0]["index"] == chunks1["next_offset_chunk"],
            f"total_chunks={chunks1['total_chunks']} next_offset_chunk={chunks1['next_offset_chunk']}",
        )

    grep = mcp.call("grep_knowledge", pattern="中断", knowledge_id=kid, max_results=3)
    m0 = (grep.get("matches") or [{}])[0]
    check(
        "grep_knowledge returns file/line/offset",
        grep.get("count", 0) > 0
        and all(k in m0 for k in ("file_id", "filename", "line_number", "char_offset", "line", "match")),
        f"files_scanned={grep.get('files_scanned')} total_matches={grep.get('total_matches')} "
        f"first={m0.get('filename')}:{m0.get('line_number')}@{m0.get('char_offset')}",
    )
    if grep.get("has_more"):
        grep2 = mcp.call("grep_knowledge", pattern="中断", knowledge_id=kid, max_results=3, offset=grep["next_offset"])
        check(
            "grep_knowledge paging",
            grep2.get("count", 0) > 0 and grep2["matches"][0]["char_offset"] != m0.get("char_offset"),
            f"offset={grep['next_offset']} → {grep2['matches'][0].get('filename')}:{grep2['matches'][0].get('line_number')}",
        )

    sem = mcp.call("search_knowledge", query="三次握手为什么三次", top_k=3)
    top = (sem.get("results") or [{}])[0]
    check(
        "search_knowledge semantic",
        sem.get("count", 0) > 0 and top.get("filename") and top.get("score") is not None,
        f"top={top.get('filename')} score={top.get('score')}",
    )

    # ---- write path on a throw-away knowledge base, everything inline ------------
    prefix = f"alma_mcp_test_remote_{uuid.uuid4().hex[:8]}"
    marker = f"ZXQ-{uuid.uuid4().hex[:6].upper()}"
    kb = None
    created_files: list[str] = []
    try:
        kb = mcp.call("create_knowledge", name=prefix, description="remote smoke test (temporary)")
        kb_id = kb["id"]
        check("create_knowledge", bool(kb_id), f"{prefix} → {kb.get('url')}")

        md = (
            f"# 远程冒烟测试\n\n标记 {marker}。\n\n"
            "本章介绍中断系统：中断请求、中断响应、中断优先级与中断嵌套。\n" * 3
        )
        up = mcp.call(
            "upload_file_to_knowledge",
            knowledge_id=kb_id,
            filename="remote-smoke.md",
            # exercise data: URL prefix + wrapped lines, exactly what agents tend to send
            content_base64="data:text/markdown;base64," + "\n".join([b64(md.encode())[:60], b64(md.encode())[60:]]),
            wait_seconds=90,
        )
        created_files.append(up["file_id"])
        check(
            "upload_file_to_knowledge (inline base64)",
            up.get("indexed") is True and up.get("size") == len(md.encode()),
            f"file_id={up['file_id']} indexed={up.get('indexed')} state={up.get('state')}",
        )

        txt = f"第二篇文档，关键词 {marker} 出现在这里。中断 与 定时器 的配合。"
        added = mcp.call(
            "add_text_to_knowledge", knowledge_id=kb_id, text=txt, filename="second.md", wait_seconds=90
        )
        created_files.append(added["file_id"])
        check("add_text_to_knowledge", added.get("indexed") is True, f"file_id={added['file_id']}")

        stored = mcp.call(
            "upload_file",
            filename="store-only.md",
            content_base64=b64(f"只存在于文件库的文档 {marker}\n".encode()),
        )
        created_files.append(stored["id"])
        check("upload_file (inline base64, file store)", bool(stored.get("id")), f"id={stored['id']}")
        attached = mcp.call(
            "add_file_to_knowledge", knowledge_id=kb_id, file_id=stored["id"], wait_seconds=90
        )
        check("add_file_to_knowledge", attached.get("indexed") is True, f"indexed={attached.get('indexed')}")

        d = mcp.call("create_directory", knowledge_id=kb_id, name="子目录")
        dir_id = d["directory"]["id"]
        mv = mcp.call("move_files", knowledge_id=kb_id, file_ids=[stored["id"]], directory_id=dir_id)
        check("move_files into directory", mv.get("moved") == [stored["id"]], f"moved={mv.get('moved')} failed={mv.get('failed')}")
        sub = mcp.call("list_knowledge_files", knowledge_id=kb_id, directory_id=dir_id)
        check(
            "list_knowledge_files(directory_id) scopes to the directory",
            [it["file_id"] for it in sub.get("items") or []] == [stored["id"]],
            f"items={[it['filename'] for it in sub.get('items') or []]}",
        )

        renamed = mcp.call("rename_file", file_id=stored["id"], filename="renamed-store-only.md")
        sub2 = mcp.call("list_knowledge_files", knowledge_id=kb_id, directory_id=dir_id)
        check(
            "rename_file shows up in knowledge listing",
            renamed.get("filename") == "renamed-store-only.md"
            and sub2["items"][0]["filename"] == "renamed-store-only.md",
            f"filename={sub2['items'][0]['filename']}",
        )

        mv2 = mcp.call("move_files", knowledge_id=kb_id, file_ids=[stored["id"]], directory_id=None)
        check("move_files back to root", mv2.get("moved") == [stored["id"]], "")

        kw = mcp.call("search_knowledge", query=marker, knowledge_ids=[kb_id], mode="keyword", top_k=5)
        check(
            "search_knowledge(mode=keyword) hit",
            kw.get("count", 0) > 0 and kw["results"][0].get("line_number") is not None,
            f"count={kw.get('count')} mode={kw.get('mode')}",
        )
        se = mcp.call("search_knowledge", query="远程冒烟测试 中断", knowledge_ids=[kb_id], top_k=3)
        check("search_knowledge(semantic) hit on new KB", se.get("count", 0) > 0, f"top={((se.get('results') or [{}])[0]).get('filename')}")
        g2 = mcp.call("grep_knowledge", pattern=marker, knowledge_id=kb_id, max_results=5)
        check("grep_knowledge on new KB", g2.get("count", 0) > 0, f"matches={g2.get('count')}")
        batch = mcp.call("read_knowledge_files", knowledge_id=kb_id, max_files=1, limit=120, max_total_chars=120)
        check(
            "read_knowledge_files budget + cursor",
            batch.get("count") == 1 and batch.get("has_more") is True and batch.get("total_chars", 0) <= 120,
            f"cursor={batch.get('cursor')} next_cursor={batch.get('next_cursor')} total_chars={batch.get('total_chars')}",
        )
        nxt = mcp.call(
            "read_knowledge_files",
            knowledge_id=kb_id,
            cursor=batch["next_cursor"],
            max_files=5,
            limit=4000,
            max_total_chars=20000,
        )
        check("read_knowledge_files resumes from cursor", nxt.get("count", 0) > 0, f"next_cursor={nxt.get('next_cursor')}")

        rd = mcp.call("read_file_content", file_id=up["file_id"], offset=0, limit=80)
        check(
            "read_file_content on new upload",
            rd["kind"] in ("markdown", "text") and rd["content"] == md[:80] and rd["has_more"] is True,
            f"kind={rd['kind']} len={len(rd['content'])} total_length={rd['total_length']}",
        )

        dd = mcp.call("delete_directory", knowledge_id=kb_id, directory_id=dir_id, move_files=True)
        check("delete_directory", dd.get("deleted") is True, "")
    except McpError as exc:
        check("write-path step", False, str(exc))
    finally:
        if kb:
            try:
                deleted = mcp.call("delete_knowledge", knowledge_id=kb["id"], permanent=True)
                ok = deleted.get("deleted") is True
                for fid in created_files:
                    try:
                        mcp.call("purge_resource", resource_type="file", resource_id=fid)
                    except McpError as exc:
                        ok = False
                        print(f"  cleanup purge_resource({fid}): {exc}")
                check("cleanup: temporary knowledge base + files purged", ok, f"kb={prefix}")
            except McpError as exc:
                check("cleanup: temporary knowledge base", False, str(exc))

    after = mcp.call("list_knowledge_bases")
    check(
        "no alma_mcp_test_ residue in knowledge bases",
        not any((k.get("name") or "").startswith("alma_mcp_test_") for k in after.get("items") or []),
        f"total={after.get('total')}",
    )
    rb = mcp.call("list_recycle_bin")
    residue = [r for r in rb.get("items") or [] if "alma_mcp_test" in str(r.get("title") or "") or r.get("id") in created_files]
    check("no alma_mcp_test_ residue in recycle bin", not residue, f"recycle_bin={rb.get('count')}")

    # ---- transcribe a Chinese wav, inline base64 only ----------------------------
    if not args.skip_transcribe:
        wav_path = args.wav
        if wav_path and os.path.isfile(wav_path):
            with open(wav_path, "rb") as fh:
                payload = b64(fh.read())
            t = time.time()
            try:
                tr = mcp.call(
                    "transcribe",
                    content_base64="data:audio/wav;base64," + payload,
                    filename=os.path.basename(wav_path),
                    language="zh",
                    timeout_seconds=240,
                )
                check(
                    "transcribe (inline base64 audio, data: URL prefix)",
                    bool((tr.get("text") or "").strip()),
                    f"{time.time() - t:.1f}s text={tr.get('text', '')[:60]!r}",
                )
            except McpError as exc:
                check("transcribe (inline base64 audio)", False, str(exc))
        else:
            print("[SKIP] transcribe — no --wav file supplied to encode")

    return finish(checks, t0)


def finish(checks: list[tuple[str, bool, str]], t0: float) -> int:
    failed = [c for c in checks if not c[1]]
    print(f"\n{len(checks) - len(failed)}/{len(checks)} checks passed in {time.time() - t0:.1f}s")
    if failed:
        for label, _, detail in failed:
            print(f"  FAILED: {label} — {detail}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
