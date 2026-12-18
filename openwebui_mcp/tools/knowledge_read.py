"""Server-side reading, paging, chunking and keyword search over knowledge-base files.

Design rule: the caller gets snippets with positions and a resumable cursor — never a
whole multi-megabyte deck. Extraction happens on the server (see ../filetext.py).
"""

from __future__ import annotations

import asyncio
import re
from typing import Annotated, Any

from pydantic import Field

from ..filetext import (
    MAX_READ_LIMIT,
    chunk_spans,
    extract_document,
    find_line_matches,
    get_file_meta,
    normalize_prefetched_meta,
    scan_line_matches,
)

GREP_CONCURRENCY = 8
META_CONCURRENCY = 8


def _target_from_kb_item(knowledge_id: str, item: dict[str, Any]) -> dict[str, Any]:
    meta = item.get("meta") or {}
    file_id = item.get("id") or item.get("file_id")
    filename = item.get("filename") or meta.get("name")
    prefetched = dict(item)
    prefetched["id"] = file_id
    prefetched["filename"] = filename
    prefetched["knowledge_id"] = item.get("knowledge_id") or knowledge_id
    return {
        "file_id": file_id,
        "filename": filename,
        "knowledge_id": knowledge_id,
        "directory_id": item.get("directory_id") or None,
        "size": meta.get("size"),
        "file_meta": prefetched,
    }


def _directory_scope_from_dirs(
    directories: list[dict[str, Any]], directory_id: str | None, recursive: bool
) -> set[str | None] | None:
    if directory_id is None:
        return None
    if directory_id == "":
        return {None}
    allowed: set[str | None] = {directory_id}
    if not recursive:
        return allowed
    children: dict[str | None, list[str]] = {}
    for d in directories:
        did = d.get("id")
        if did:
            children.setdefault(d.get("parent_id") or None, []).append(did)
    stack = [directory_id]
    while stack:
        cur = stack.pop()
        for child in children.get(cur, []):
            if child not in allowed:
                allowed.add(child)
                stack.append(child)
    return allowed


async def _directory_scope(
    client, knowledge_id: str, directory_id: str | None, recursive: bool
) -> set[str | None] | None:
    """Return the set of allowed directory ids (None = root), or None for 'all'."""
    if directory_id is None:
        return None
    if directory_id == "":
        return {None}
    allowed: set[str | None] = {directory_id}
    if not recursive:
        return allowed
    try:
        res = await client.get(
            f"/api/v1/knowledge/{knowledge_id}/files",
            params={"page": 1, "limit": 1},
        )
        dirs = res.get("directories") or []
    except Exception:
        dirs = []
    return _directory_scope_from_dirs(dirs, directory_id, recursive)


async def kb_targets(
    client,
    knowledge_id: str,
    directory_id: str | None = None,
    *,
    recursive: bool = True,
) -> list[dict[str, Any]]:
    """All files of a knowledge base, optionally limited to one directory (incl. children)."""
    from .knowledge import _kb_files_all_with_dirs

    items, directories, has_dirs = await _kb_files_all_with_dirs(client, knowledge_id)
    if directory_id is None:
        allowed = None
    elif directory_id == "":
        allowed = {None}
    elif has_dirs:
        # Reuse the directory tree from the same listing call (no extra probe request).
        allowed = _directory_scope_from_dirs(directories, directory_id, recursive)
    else:
        allowed = await _directory_scope(client, knowledge_id, directory_id, recursive)
    out: list[dict[str, Any]] = []
    for it in items:
        if not it.get("id"):
            continue
        if allowed is not None and (it.get("directory_id") or None) not in allowed:
            continue
        out.append(_target_from_kb_item(knowledge_id, it))
    return out


async def targets_for_file_ids(
    client, file_ids: list[str], knowledge_id: str | None = None
) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(META_CONCURRENCY)

    async def fetch(fid: str):
        async with sem:
            meta = await get_file_meta(client, fid)
        m = meta.get("meta") if isinstance(meta.get("meta"), dict) else {}
        prefetched = dict(meta) if isinstance(meta, dict) else {}
        prefetched["id"] = fid
        prefetched["filename"] = meta.get("filename") or m.get("name")
        if knowledge_id:
            prefetched["knowledge_id"] = knowledge_id
        return {
            "file_id": fid,
            "filename": meta.get("filename") or m.get("name"),
            "knowledge_id": knowledge_id,
            "directory_id": None,
            "size": m.get("size"),
            "file_meta": prefetched,
        }

    unique_ids = list(dict.fromkeys(file_ids))
    fetched = await asyncio.gather(*(fetch(fid) for fid in unique_ids))
    by_id = dict(zip(unique_ids, fetched))
    # Preserve caller order and duplicates, while only fetching each file's metadata once.
    return [{**by_id[fid]} for fid in file_ids]


async def all_kb_ids(client) -> list[str]:
    names: list[str] = []
    page = 1
    while True:
        res = await client.get("/api/v1/knowledge/", params={"page": page})
        batch = res.get("items") or []
        names.extend(kb["id"] for kb in batch if kb.get("id"))
        if not batch or len(names) >= int(res.get("total") or 0) or page >= 50:
            break
        page += 1
    return names


def compile_pattern(pattern: str, *, is_regex: bool, case_sensitive: bool) -> re.Pattern[str]:
    flags = 0 if case_sensitive else re.IGNORECASE
    if is_regex:
        try:
            return re.compile(pattern, flags)
        except re.error as exc:
            raise ValueError(f"invalid regular expression: {exc}") from exc
    return re.compile(re.escape(pattern), flags)


async def grep_targets(
    client,
    targets: list[dict[str, Any]],
    pattern: str,
    *,
    is_regex: bool = False,
    case_sensitive: bool = False,
    context_lines: int = 1,
    max_results: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Grep extracted text of the given targets (server-side)."""
    if not pattern:
        raise ValueError("pattern must not be empty")
    max_results = max(1, min(int(max_results), 500))
    offset = max(0, int(offset))
    context_lines = max(0, min(int(context_lines), 5))
    regex = compile_pattern(pattern, is_regex=is_regex, case_sensitive=case_sensitive)

    sem = asyncio.Semaphore(GREP_CONCURRENCY)
    fetch_cache: dict[tuple[str, str], asyncio.Task] = {}

    async def load_doc(t: dict[str, Any]):
        async with sem:
            try:
                doc = await extract_document(
                    client,
                    t["file_id"],
                    filename=t.get("filename"),
                    size=t.get("size"),
                    knowledge_id=t.get("knowledge_id"),
                    file_meta=t.get("file_meta"),
                )
                return doc, None
            except Exception as exc:  # keep going; report per-file failure
                return None, str(exc)

    async def scan_unique(t: dict[str, Any]):
        # Deduplicate identical extraction work inside one grep call (e.g. duplicate file_ids).
        key = (t.get("knowledge_id") or "", t.get("file_id") or "")
        task = fetch_cache.get(key)
        if task is None:
            task = asyncio.create_task(load_doc(t))
            fetch_cache[key] = task
        doc, err = await task
        return t, doc, err

    scanned = await asyncio.gather(*(scan_unique(t) for t in targets))

    matches: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    scanned_ok = 0
    total_matches = 0
    page_start = offset
    page_end = offset + max_results
    for t, doc, err in scanned:
        if doc is None:
            if len(skipped) < 20:
                skipped.append(
                    {"file_id": t.get("file_id"), "filename": t.get("filename"), "error": err}
                )
            continue
        scanned_ok += 1
        seen_before = total_matches
        local_from = max(0, page_start - seen_before)
        local_to = max(local_from, page_end - seen_before)
        local_limit = max(0, local_to - local_from)
        file_total, found = scan_line_matches(
            doc.text,
            regex,
            collect_from=local_from,
            collect_limit=local_limit,
            context_lines=context_lines,
        )
        total_matches += file_total
        for f in found:
            matches.append(
                {
                    "file_id": t.get("file_id"),
                    "filename": t.get("filename") or doc.filename,
                    "knowledge_id": t.get("knowledge_id"),
                    "directory_id": t.get("directory_id"),
                    "kind": doc.kind,
                    "version": doc.version,
                    "page": doc.page_at(f["char_offset"]),
                    **f,
                }
            )
    page_matches = matches
    has_more = total_matches > offset + max_results
    return {
        "pattern": pattern,
        "is_regex": is_regex,
        "case_sensitive": case_sensitive,
        "files_scanned": scanned_ok,
        "files_skipped": len(targets) - scanned_ok,
        "skipped": skipped,
        "total_matches": total_matches,
        "offset": offset,
        "count": len(page_matches),
        "max_results": max_results,
        "has_more": has_more,
        "next_offset": offset + max_results if has_more else None,
        "matches": page_matches,
    }


def register(mcp, client) -> None:
    @mcp.tool()
    async def read_knowledge_file_chunks(
        file_id: Annotated[
            str, Field(description="File id (a knowledge-base file or a file-store file, from list_knowledge_files / list_files).")
        ],
        offset_chunk: Annotated[
            int, Field(description="First chunk index to return (0-based); use next_offset_chunk to continue.")
        ] = 0,
        limit_chunk: Annotated[
            int, Field(description="Chunks per call, 1..50 (default 10).")
        ] = 10,
        chunk_size: Annotated[
            int, Field(description="Characters per chunk, 200..4000 (default 1000).")
        ] = 1000,
        overlap: Annotated[
            int, Field(description="Character overlap between consecutive chunks (default 100).")
        ] = 100,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id. When present (or inferable from file metadata), Markdown is read from the authoritative document API (original text + opaque version)."),
        ] = None,
    ) -> dict[str, Any]:
        """Read a file (knowledge base or file store) as sequential text chunks with positions.

        Use this instead of pulling a whole file: it returns chunks [offset_chunk,
        offset_chunk+limit_chunk) with index, char_start/char_end and a next_offset_chunk
        cursor. Works for markdown/text and for pptx/docx/pdf (text extracted server-side,
        with slide/page numbers). open-webui does not expose stored vector chunks, so
        chunks here are a fixed-size segmentation of the extracted text. Returns `version`
        for the content (use it as expected_version when editing a text/Markdown file
        online with edit_knowledge_file / insert_knowledge_content / replace_knowledge_file).
        For pdf / pptx / docx, `source` is "ocr" (OCR-extracted PDF) or "native"
        (native parser extraction); it never exposes local paths or private data.
        """
        offset_chunk = max(0, int(offset_chunk))
        limit_chunk = max(1, min(int(limit_chunk), 50))
        chunk_size = max(200, min(int(chunk_size), 4000))
        overlap = max(0, min(int(overlap), chunk_size - 1))
        doc = await extract_document(client, file_id, knowledge_id=knowledge_id)
        spans = chunk_spans(doc.total_length, chunk_size, overlap)
        selected = spans[offset_chunk:offset_chunk + limit_chunk]
        items = [
            {
                "index": i,
                "char_start": start,
                "char_end": end,
                "page": doc.page_at(start),
                "text": doc.text[start:end],
            }
            for i, (start, end) in enumerate(selected, start=offset_chunk)
        ]
        next_offset = offset_chunk + len(selected)
        has_more = next_offset < len(spans)
        out: dict[str, Any] = {
            "file_id": file_id,
            "filename": doc.filename,
            "kind": doc.kind,
            "version": doc.version,
            "editable": doc.kind in ("markdown", "text"),
            "total_length": doc.total_length,
            "chunk_size": chunk_size,
            "overlap": overlap,
            "total_chunks": len(spans),
            "offset_chunk": offset_chunk,
            "count": len(items),
            "has_more": has_more,
            "next_offset_chunk": next_offset if has_more else None,
            "pages": doc.page_spans_json(),
            "chunks": items,
        }
        if doc.public_source is not None:
            out["source"] = doc.public_source
        return out

    @mcp.tool()
    async def grep_knowledge(
        pattern: Annotated[
            str, Field(description="Text to find (literal substring by default; a regular expression when is_regex=true).")
        ],
        knowledge_id: Annotated[
            str | None, Field(description="Limit the search to this knowledge base. Omit with file_ids to search all knowledge bases.")
        ] = None,
        directory_id: Annotated[
            str | None, Field(description="Directory filter: '' = root only, a directory id = that directory; omit = whole knowledge base.")
        ] = None,
        file_ids: Annotated[list[str] | None, Field(description="Explicit list of file ids to search.")] = None,
        file_id: Annotated[str | None, Field(description="Single file id (alias for file_ids=[id]).")] = None,
        is_regex: Annotated[bool, Field(description="Treat pattern as a Python regular expression (default false = literal).")] = False,
        case_sensitive: Annotated[bool, Field(description="Case-sensitive match (default false).")] = False,
        context_lines: Annotated[int, Field(description="Lines of context before/after each match, 0..5 (default 1).")] = 1,
        max_results: Annotated[int, Field(description="Matches per page, 1..500 (default 50); page with offset + has_more/next_offset.")] = 50,
        offset: Annotated[int, Field(description="Match offset for paging (default 0).")] = 0,
        recursive: Annotated[bool, Field(description="When directory_id is set, include subdirectories (default true).")] = True,
    ) -> dict[str, Any]:
        """Keyword or regex grep inside knowledge base files (server-side), returning
        file_id / filename / line_number / char_offset / match / line / context.

        Use this to find where a term appears across many files without downloading them.
        Scope: file_ids (explicit list), or knowledge_id (optionally narrowed by
        directory_id; "" = root, recursive=true includes subdirectories), or all
        knowledge bases when both are omitted. Paginate with offset + max_results
        (has_more / next_offset). pptx/docx/pdf are text-extracted server-side and cached.
        Matches include `version` (use as expected_version for online in-place edits).
        """
        if not pattern:
            raise ValueError("pattern must not be empty")
        if file_id and not file_ids:
            file_ids = [file_id]
        elif file_id and file_ids and file_id not in file_ids:
            file_ids = list(file_ids) + [file_id]
        targets: list[dict[str, Any]] = []
        if file_ids:
            targets = await targets_for_file_ids(client, file_ids, knowledge_id)
        elif knowledge_id:
            targets = await kb_targets(
                client, knowledge_id, directory_id, recursive=recursive
            )
        else:
            kb_ids = await all_kb_ids(client)
            groups = await asyncio.gather(
                *(
                    kb_targets(client, kb_id, directory_id, recursive=recursive)
                    for kb_id in kb_ids
                )
            )
            for group in groups:
                targets.extend(group)
        out = await grep_targets(
            client,
            targets,
            pattern,
            is_regex=is_regex,
            case_sensitive=case_sensitive,
            context_lines=context_lines,
            max_results=max_results,
            offset=offset,
        )
        out.update(
            {
                "knowledge_id": knowledge_id,
                "directory_id": directory_id,
                "files_in_scope": len(targets),
            }
        )
        return out

    @mcp.tool()
    async def read_knowledge_files(
        file_ids: Annotated[list[str] | None, Field(description="Explicit file ids to read, in order.")] = None,
        knowledge_id: Annotated[str | None, Field(description="Read files of this knowledge base (files sorted by filename); alternative to file_ids.")] = None,
        directory_id: Annotated[str | None, Field(description="With knowledge_id: '' = root, a directory id = that directory; omit = whole knowledge base.")] = None,
        recursive: Annotated[bool, Field(description="Include subdirectories when directory_id is set (default true).")] = True,
        cursor: Annotated[str | int, Field(description="Opaque resume cursor from the previous call's next_cursor ('N' or 'N:char_offset'); start with 0.")] = 0,
        max_files: Annotated[int, Field(description="Max files to return in this call, 1..50 (default 10).")] = 10,
        offset: Annotated[int, Field(description="Character offset inside the first file (default 0).")] = 0,
        limit: Annotated[int, Field(description="Max characters returned per file, 1..200000 (default 8000).")] = 8000,
        max_total_chars: Annotated[int, Field(description="Total character budget for the whole call, 1..500000 (default 50000).")] = 50000,
    ) -> dict[str, Any]:
        """Batch-read several files (or a knowledge directory) in one call with budget
        protection and a resumable cursor.

        Choose a scope: file_ids=[...] (explicit, in order) OR knowledge_id
        (+ optional directory_id: "" = root; recursive=true includes subdirectories).
        Reads up to max_files files starting at `cursor`, each returning up to `limit`
        chars from `offset`, stopping when max_total_chars is reached. Returns items with
        content/kind/version/total_length/has_more/next_offset and `next_cursor` for the next
        call (may be "<file>:<char offset>" when a file was cut mid-way — pass it back as-is).
        Use each item's `version` as expected_version for online in-place edits.
        """
        max_files = max(1, min(int(max_files), 50))
        limit = max(1, min(int(limit), MAX_READ_LIMIT))
        max_total_chars = max(1, min(int(max_total_chars), 500000))
        offset = max(0, int(offset))

        if file_ids:
            targets = await targets_for_file_ids(client, file_ids, knowledge_id)
            scope = "file_ids"
        elif knowledge_id:
            targets = await kb_targets(
                client, knowledge_id, directory_id, recursive=recursive
            )
            targets.sort(key=lambda t: (t.get("filename") or "", t.get("file_id") or ""))
            scope = "knowledge"
        else:
            raise ValueError("provide file_ids or knowledge_id")

        # cursor: "<int>" (file index) or "<int>:<char offset>"
        cur = str(cursor).strip() if not isinstance(cursor, int) else str(cursor)
        if ":" in cur:
            idx_s, off_s = cur.split(":", 1)
            try:
                idx, char_off = int(idx_s), int(off_s)
            except ValueError:
                raise ValueError("invalid cursor (expected N or N:offset)") from None
        else:
            try:
                idx, char_off = int(cur), 0
            except ValueError:
                raise ValueError("invalid cursor (expected N or N:offset)") from None
        if idx < 0 or char_off < 0:
            raise ValueError("cursor must not be negative")

        items: list[dict[str, Any]] = []
        used = 0
        errors: list[dict[str, Any]] = []
        next_cursor: str | None = None
        total = len(targets)
        i = idx
        while len(items) < max_files:
            if i >= total:
                break
            remaining_budget = max_total_chars - used
            if remaining_budget <= 0:
                next_cursor = f"{i}:{char_off}" if char_off else str(i)
                break
            t = targets[i]
            try:
                doc = await extract_document(
                    client, t["file_id"], filename=t.get("filename"), size=t.get("size"), knowledge_id=t.get("knowledge_id") or knowledge_id, file_meta=t.get("file_meta")
                )
            except Exception as exc:
                errors.append(
                    {"file_id": t.get("file_id"), "filename": t.get("filename"), "error": str(exc)}
                )
                i += 1
                char_off = 0
                continue
            start = char_off if i == idx else 0
            take = min(limit, remaining_budget)
            content = doc.text[start:start + take]
            end = start + len(content)
            file_has_more = end < doc.total_length
            items.append(
                {
                    "file_id": t.get("file_id"),
                    "filename": t.get("filename") or doc.filename,
                    "knowledge_id": t.get("knowledge_id"),
                    "directory_id": t.get("directory_id"),
                    "kind": doc.kind,
                    "version": doc.version,
                    "editable": doc.kind in ("markdown", "text"),
                    "content": content,
                    "offset": start,
                    "length": len(content),
                    "total_length": doc.total_length,
                    "has_more": file_has_more,
                    "next_offset": end if file_has_more else None,
                }
            )
            used += len(content)
            if file_has_more and (len(content) >= remaining_budget or take < limit):
                # the global char budget cut this file: resume from its next_offset
                next_cursor = f"{i}:{end}" if end > 0 else str(i + 1)
                break
            i += 1
            char_off = 0

        if next_cursor is None and i < total:
            next_cursor = str(i)

        return {
            "scope": scope,
            "knowledge_id": knowledge_id,
            "directory_id": directory_id,
            "files_in_scope": total,
            "cursor": cur,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
            "count": len(items),
            "max_files": max_files,
            "max_total_chars": max_total_chars,
            "total_chars": used,
            "errors": errors,
            "items": items,
        }
