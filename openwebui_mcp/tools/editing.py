"""In-place editing of text / Markdown knowledge-base files.

Every tool works purely over MCP + the open-webui HTTP API: no caller-side file
download, local script or delete-and-reupload. Files keep their id, name,
directory and knowledge-base links. Content versions are content hashes; edits
are guarded by ``expected_version``, serialized per file and recorded in a
persistent SQLite history store for version queries, idempotent retries and
restore.
"""

from __future__ import annotations

import asyncio
import difflib
import json
import os
import re
import time
import uuid
from typing import Annotated, Any, Callable

from pydantic import Field

from ..client import OpenWebUIError
from ..documents import (
    DocumentEndpointUnavailable,
    DocumentVersionConflict,
    attachments_from_payload,
    get_document,
    get_document_version,
    index_status_from_index_state,
    knowledge_id_from_meta,
    list_document_versions,
    put_document,
    restore_document_version,
)
from ..filetext import (
    BINARY_EXTS,
    STRUCTURED_EXTS,
    TEXT_EXTS,
    _ext_of,
    _fetch_data_content,
    _fetch_raw,
    _is_text_content_type,
    invalidate_cache,
    looks_binary,
)
from ..state import EditStore, content_sha256, content_version, normalize_version

MAX_EDIT_CHARS = 2_000_000
MAX_EDIT_BYTES = 8_000_000
EDITABLE_EXTS = TEXT_EXTS | {".md", ".markdown", ""}
HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t]*$")
CLOSING_HASH_RE = re.compile(r"[ \t]+#+[ \t]*$")

FileId = Annotated[str, Field(description="File id of the knowledge-base file (from list_knowledge_files / read_file_content).")]
ExpectedVersion = Annotated[
    str,
    Field(
        description="Content version returned by read_file_content / read_knowledge_file_chunks / "
        "list_knowledge_file_versions (e.g. sha256:0123456789abcdef). Rejects the edit if the file changed "
        "concurrently; re-read and retry on conflict."
    ),
]
RequestId = Annotated[
    str | None,
    Field(
        description="Optional idempotency key (e.g. a UUID). Send the SAME value when retrying after a timeout: "
        "if the earlier call already applied the edit, the retry returns that result instead of applying twice."
    ),
]
Occurrence = Annotated[
    int | None,
    Field(
        description="Optional 1-based occurrence when the text matches more than once. Omit to require an "
        "unambiguous unique match (ambiguous matches are rejected with offsets/line numbers)."
    ),
]


# ------------------------------------------------------------------ helpers


def _line_of(text: str, offset: int) -> int:
    return text.count("\n", 0, max(0, offset)) + 1


def _match_context(text: str, offsets: list[int]) -> str:
    shown = [
        {"char_offset": off, "line_number": _line_of(text, off)} for off in offsets[:10]
    ]
    more = f" (+{len(offsets) - 10} more)" if len(offsets) > 10 else ""
    return json.dumps(shown, ensure_ascii=False) + more


def _validate_target(content: str, *, what: str = "content") -> None:
    if not isinstance(content, str):
        raise ValueError(f"{what} must be a string")
    if "\x00" in content or looks_binary(content.encode("utf-8", "replace")):
        raise ValueError(f"{what} looks like binary data (NUL/control bytes); only text/Markdown is supported")
    if len(content) > MAX_EDIT_CHARS:
        raise ValueError(f"{what} is too large to edit online ({len(content)} chars > {MAX_EDIT_CHARS})")
    size = len(content.encode("utf-8"))
    if size > MAX_EDIT_BYTES:
        raise ValueError(f"{what} is too large to edit online ({size} bytes > {MAX_EDIT_BYTES})")


def apply_replace(
    content: str, old_string: str, new_string: str, occurrence: int | None = None
) -> tuple[str, dict[str, Any]]:
    if not isinstance(old_string, str) or old_string == "":
        raise ValueError("old_string must be a non-empty string")
    if not isinstance(new_string, str):
        raise ValueError("new_string must be a string (use \"\" to delete the matched text)")
    if old_string == new_string:
        raise ValueError("new_string is identical to old_string; nothing to change")
    positions: list[int] = []
    cursor = 0
    while True:
        found = content.find(old_string, cursor)
        if found < 0:
            break
        positions.append(found)
        cursor = found + 1
    if not positions:
        raise ValueError(
            "old_string not found in file content; use grep_knowledge / read_file_content to locate the exact text"
        )
    if occurrence is None:
        if len(positions) > 1:
            raise ValueError(
                f"ambiguous old_string: found {len(positions)} occurrences at {_match_context(content, positions)}; "
                "pass occurrence (1-based) or use a longer unique old_string"
            )
        index = 0
    else:
        if not isinstance(occurrence, int) or isinstance(occurrence, bool) or occurrence < 1 or occurrence > len(positions):
            raise ValueError(
                f"occurrence must be an integer between 1 and {len(positions)} (found {len(positions)} occurrences)"
            )
        index = occurrence - 1
    pos = positions[index]
    updated = content[:pos] + new_string + content[pos + len(old_string):]
    return updated, {
        "replaced_occurrences": 1,
        "total_matches": len(positions),
        "occurrence": index + 1,
        "match_char_offset": pos,
        "match_line": _line_of(content, pos),
    }


def _line_entries(content: str) -> list[tuple[int, int, str, int]]:
    entries: list[tuple[int, int, str, int]] = []
    pos = 0
    for line_no, line in enumerate(content.splitlines(keepends=True), 1):
        entries.append((pos, pos + len(line), line, line_no))
        pos += len(line)
    if not entries and content:
        entries.append((0, len(content), content, 1))
    return entries


def _heading_parts(line: str) -> tuple[str, str] | None:
    raw = line.rstrip("\r\n")
    match = HEADING_RE.match(raw)
    if not match:
        return None
    text = CLOSING_HASH_RE.sub("", match.group(2)).strip()
    return raw.strip(), text


def apply_insert(
    content: str,
    insert_content: str,
    anchor: str,
    *,
    anchor_type: str = "auto",
    position: str = "after",
    occurrence: int | None = None,
) -> tuple[str, dict[str, Any]]:
    if not isinstance(insert_content, str) or insert_content == "":
        raise ValueError("content to insert must be a non-empty string")
    if not isinstance(anchor, str) or not anchor.strip():
        raise ValueError("anchor must be a non-empty string")
    pos_mode = (position or "after").lower()
    if pos_mode not in ("before", "after"):
        raise ValueError("position must be 'before' or 'after'")
    a_type = (anchor_type or "auto").lower()
    if a_type == "auto":
        a_type = "heading" if anchor.lstrip().startswith("#") else "text"
    if a_type not in ("heading", "text", "line"):
        raise ValueError("anchor_type must be 'auto', 'heading', 'text' or 'line'")

    if a_type in ("heading", "line"):
        anchor_norm = anchor.strip()
        heading_target = re.sub(r"^#{1,6}[ \t]+", "", anchor_norm).strip()
        heading_target = CLOSING_HASH_RE.sub("", heading_target).strip()
        matches: list[tuple[int, int, str, int]] = []
        for start, end, line, line_no in _line_entries(content):
            raw = line.rstrip("\r\n")
            if a_type == "line":
                if raw.strip() == anchor_norm:
                    matches.append((start, end, line, line_no))
                continue
            parts = _heading_parts(line)
            if not parts:
                continue
            full_heading, heading_text = parts
            if raw.strip() == anchor_norm or full_heading == anchor_norm or heading_text == heading_target:
                matches.append((start, end, line, line_no))
        if not matches:
            kind = "heading" if a_type == "heading" else "line"
            raise ValueError(f"anchor {kind} not found: {anchor!r}; check the exact heading/line with grep_knowledge")
        if occurrence is None:
            if len(matches) > 1:
                offsets = [m[0] for m in matches]
                raise ValueError(
                    f"ambiguous anchor: {len(matches)} matching lines at {_match_context(content, offsets)}; "
                    "pass occurrence (1-based) or a more specific anchor"
                )
            idx = 0
        else:
            if not isinstance(occurrence, int) or isinstance(occurrence, bool) or occurrence < 1 or occurrence > len(matches):
                raise ValueError(
                    f"occurrence must be an integer between 1 and {len(matches)} (found {len(matches)} matching lines)"
                )
            idx = occurrence - 1
        start, end, line, line_no = matches[idx]
        block = insert_content if insert_content.endswith("\n") else insert_content + "\n"
        if pos_mode == "before":
            insert_at = start
            insertion = block
        else:
            insert_at = end
            insertion = block if line.endswith("\n") else "\n" + block
        updated = content[:insert_at] + insertion + content[insert_at:]
        return updated, {
            "anchor_type": a_type,
            "position": pos_mode,
            "occurrence": idx + 1,
            "total_matches": len(matches),
            "anchor_line": line_no,
            "insert_char_offset": insert_at,
            "inserted_chars": len(insertion),
        }

    # text anchor
    positions: list[int] = []
    cursor = 0
    while True:
        found = content.find(anchor, cursor)
        if found < 0:
            break
        positions.append(found)
        cursor = found + 1
    if not positions:
        raise ValueError(f"anchor text not found: {anchor!r}; use grep_knowledge to locate the exact text")
    if occurrence is None:
        if len(positions) > 1:
            raise ValueError(
                f"ambiguous anchor: found {len(positions)} occurrences at {_match_context(content, positions)}; "
                "pass occurrence (1-based) or a longer unique anchor"
            )
        idx = 0
    else:
        if not isinstance(occurrence, int) or isinstance(occurrence, bool) or occurrence < 1 or occurrence > len(positions):
            raise ValueError(
                f"occurrence must be an integer between 1 and {len(positions)} (found {len(positions)} occurrences)"
            )
        idx = occurrence - 1
    found = positions[idx]
    insert_at = found if pos_mode == "before" else found + len(anchor)
    updated = content[:insert_at] + insert_content + content[insert_at:]
    return updated, {
        "anchor_type": "text",
        "position": pos_mode,
        "occurrence": idx + 1,
        "total_matches": len(positions),
        "anchor_line": _line_of(content, found),
        "insert_char_offset": insert_at,
        "inserted_chars": len(insert_content),
    }


def build_diff(
    old_text: str,
    new_text: str,
    *,
    old_version: str | None,
    new_version: str | None,
    filename: str | None,
    context_lines: int,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    old_lines = old_text.splitlines()
    new_lines = new_text.splitlines()
    matcher = difflib.SequenceMatcher(None, old_lines, new_lines)
    added = 0
    removed = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            removed += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    old_name = f"{filename or 'file'} ({old_version or 'old'})"
    new_name = f"{filename or 'file'} ({new_version or 'new'})"
    diff_lines = list(
        difflib.unified_diff(
            old_lines,
            new_lines,
            fromfile=old_name,
            tofile=new_name,
            lineterm="",
            n=max(0, min(int(context_lines), 20)),
        )
    )
    diff_text = "\n".join(diff_lines)
    if diff_text:
        diff_text += "\n"
    changed = old_text != new_text
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), 200_000))
    chunk = diff_text[offset:offset + limit]
    end = offset + len(chunk)
    has_more = end < len(diff_text)
    return {
        "changed": changed,
        "added_lines": added,
        "removed_lines": removed,
        "diff": chunk,
        "offset": offset,
        "length": len(chunk),
        "total_length": len(diff_text),
        "has_more": has_more,
        "next_offset": end if has_more else None,
    }


async def _load_live(client, file_id: str, knowledge_id: str | None = None) -> dict[str, Any]:
    if not file_id or not isinstance(file_id, str):
        raise ValueError("file_id is required")
    meta = await client.get(f"/api/v1/files/{file_id}", timeout=60.0)
    if not isinstance(meta, dict) or not meta.get("id", file_id):
        raise ValueError(f"file not found: {file_id}")
    m = meta.get("meta") if isinstance(meta.get("meta"), dict) else {}
    filename = meta.get("filename") or m.get("name")
    ext = _ext_of(filename)
    ctype = m.get("content_type") or meta.get("content_type")
    if ext in STRUCTURED_EXTS:
        raise ValueError(
            f"file is not editable: {filename} is a {ext} structured document (binary format); "
            "in-place editing supports plain text / Markdown only"
        )
    if ext in BINARY_EXTS:
        raise ValueError(
            f"file is not editable: {filename} is a binary file ({ctype or ext}); "
            "in-place editing supports plain text / Markdown only"
        )
    if (
        ctype
        and not _is_text_content_type(ctype)
        and ext not in EDITABLE_EXTS
    ):
        raise ValueError(
            f"file is not editable: {filename} has content type {ctype}; "
            "in-place editing supports plain text / Markdown only"
        )

    # Preferred path: the knowledge document API (authoritative original text +
    # opaque optimistic version + attachment/index metadata). Older backends that
    # do not expose it fall back to the legacy /data/content flow below.
    resolved_kid = knowledge_id if isinstance(knowledge_id, str) and knowledge_id.strip() else knowledge_id_from_meta(meta)
    if resolved_kid:
        try:
            payload = await get_document(client, resolved_kid, file_id)
        except DocumentEndpointUnavailable:
            payload = None
        if payload is not None:
            doc_filename = payload.get("filename") or filename
            doc_ext = _ext_of(doc_filename)
            doc_kind = "markdown" if doc_ext in (".md", ".markdown") else "text"
            content = payload.get("content")
            if not isinstance(content, str):
                raise ValueError("document endpoint returned no text content")
            if "\x00" in content or looks_binary(content.encode("utf-8", "replace")):
                raise ValueError(
                    f"file is not editable: {doc_filename} contains binary data; only plain text / Markdown is supported"
                )
            return {
                "meta": meta,
                "filename": doc_filename,
                "content_type": ctype,
                "kind": doc_kind,
                "content": content,
                "size": len(content),
                "sha256": content_sha256(content),
                "version": str(payload.get("version")),
                "document": payload,
                "knowledge_id": resolved_kid,
                "attachments": payload.get("attachments") if isinstance(payload.get("attachments"), list) else [],
                "index_state": payload.get("index_state"),
            }

    content = await _fetch_data_content(client, file_id)
    if content is None:
        raw = await _fetch_raw(client, file_id)
        if looks_binary(raw):
            raise ValueError(
                f"file is not editable: {filename} contains binary bytes; only plain text / Markdown is supported"
            )
        try:
            content = raw.decode("utf-8")
        except UnicodeDecodeError:
            content = raw.decode("utf-8", errors="replace")
    if "\x00" in content or looks_binary(content.encode("utf-8", "replace")):
        raise ValueError(
            f"file is not editable: {filename} contains binary data; only plain text / Markdown is supported"
        )
    kind = "markdown" if ext in (".md", ".markdown") else "text"
    return {
        "meta": meta,
        "filename": filename,
        "content_type": ctype,
        "kind": kind,
        "content": content,
        "size": len(content),
        "sha256": content_sha256(content),
        "version": content_version(content),
        "document": None,
        "knowledge_id": resolved_kid,
        "attachments": [],
        "index_state": None,
    }


async def _index_status(client, file_id: str, *, update_error: str | None = None) -> dict[str, Any]:
    try:
        meta = await client.get(f"/api/v1/files/{file_id}", timeout=60.0)
    except Exception as exc:
        return {
            "ok": False,
            "state": "unknown",
            "error": update_error or str(exc),
            "indexed": False,
        }
    m = meta.get("meta") if isinstance(meta.get("meta"), dict) else {}
    data = meta.get("data") if isinstance(meta.get("data"), dict) else {}
    status = data.get("status") or m.get("status")
    error = data.get("error") or m.get("error")
    index_state = m.get("index_state") if isinstance(m.get("index_state"), dict) else None
    collection_name = m.get("collection_name")
    errors = [e for e in (error, update_error) if e]
    ok = not errors and (status in (None, "completed"))
    if index_state:
        bad = [
            {"knowledge_id": kid, **(st if isinstance(st, dict) else {"state": st})}
            for kid, st in index_state.items()
            if isinstance(st, dict) and (st.get("state") in ("failed", "error") or st.get("error"))
        ]
        if bad:
            ok = False
            errors.extend(f"{b.get('knowledge_id')}: {b.get('error') or b.get('state')}" for b in bad)
    return {
        "ok": ok,
        "state": "failed" if (not ok and (errors or status in ("failed", "error"))) else (status or ("completed" if ok else "unknown")),
        "indexed": ok,
        "status": status,
        "error": "; ".join(str(e) for e in errors) if errors else None,
        "collection_name": collection_name,
        "index_state": index_state,
    }


def register(mcp, client, settings) -> None:
    state_dir = getattr(settings, "state_dir", "") or os.path.join(
        os.path.expanduser("~"), ".local", "state", "open-webui-mcp"
    )
    store_ref: dict[str, EditStore] = {}
    locks: dict[str, asyncio.Lock] = {}

    def get_store() -> EditStore:
        store = store_ref.get("store")
        if store is None:
            store = EditStore(state_dir)
            store_ref["store"] = store
        return store

    def _content_url(file_id: str) -> str:
        return client.ui_url(f"/api/v1/files/{file_id}/content")

    def _base_extra(
        file_id: str,
        filename: str | None,
        *,
        content_type: str | None,
        old_version: str,
        new_version: str,
        size: int,
        operation: str,
        request_id: str | None,
        extra: dict[str, Any] | None = None,
        index_status: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
    ) -> dict[str, Any]:
        idx = index_status or {"ok": True, "state": "completed", "indexed": True, "error": None}
        out: dict[str, Any] = {
            "ok": True,
            "file_id": file_id,
            "filename": filename,
            "content_type": content_type,
            "operation": operation,
            "applied": True,
            "idempotent_replay": False,
            "old_version": old_version,
            "new_version": new_version,
            "version": new_version,
            "size": size,
            "request_id": request_id,
            "indexed": bool(idx.get("ok")),
            "index_state": idx.get("state"),
            "index_status": idx,
            "content_url": _content_url(file_id),
            "warnings": warnings or [],
        }
        if extra:
            out.update(extra)
        return out

    async def _run_mutation(
        *,
        file_id: str,
        operation: str,
        expected_version: str,
        request_id: str | None,
        compute_target: Callable[[str], tuple[str, dict[str, Any]]],
        summary: str,
        replay_check: Callable[[str], tuple[str, dict[str, Any]]] | None = None,
        knowledge_id: str | None = None,
    ) -> dict[str, Any]:
        if not file_id or not isinstance(file_id, str):
            raise ValueError("file_id is required")
        if expected_version is None or not str(expected_version).strip():
            raise ValueError(
                "expected_version is required (use the `version` returned by read_file_content / "
                "read_knowledge_file_chunks; call list_knowledge_file_versions for history)"
            )
        expected_raw = str(expected_version).strip()
        rid = request_id
        if rid is not None:
            rid = str(rid).strip()
            if not rid:
                raise ValueError("request_id must not be empty when provided")
            if len(rid) > 200:
                raise ValueError("request_id is too long (max 200 characters)")
        store = get_store()
        lock = locks.setdefault(file_id, asyncio.Lock())
        async with lock:
            live = await _load_live(client, file_id, knowledge_id=knowledge_id)
            current = live["content"]
            current_version = live["version"]
            filename = live["filename"]
            is_document = live.get("document") is not None
            expected = expected_raw if is_document else normalize_version(expected_raw)

            # Document API path: authoritative original content, opaque version and
            # backend optimistic concurrency / request_id idempotency.
            if is_document:
                kid = live.get("knowledge_id")
                if not kid:
                    raise ValueError("knowledge_id could not be resolved for this document")

                def _doc_index_status(payload: dict[str, Any] | None, update_error: str | None = None) -> dict[str, Any]:
                    payload = payload or {}
                    return index_status_from_index_state(payload.get("index_state", live.get("index_state")), update_error=update_error)

                # Idempotent replay from the persistent document operation store.
                if rid:
                    prior = store.get_document_operation(file_id, rid)
                    if prior and prior["op"] != operation:
                        raise ValueError(
                            f"request_id {rid!r} was already used for operation {prior['op']!r} on this file"
                        )
                    if prior and prior["status"] == "completed":
                        stored = json.loads(prior.get("result_json") or "{}")
                        stored = dict(stored)
                        stored.update(
                            {
                                "idempotent_replay": True,
                                "applied": False,
                                "current_version": current_version,
                                "stale_replay": current_version != stored.get("version"),
                            }
                        )
                        if stored["stale_replay"]:
                            stored.setdefault("warnings", []).append(
                                "operation already completed earlier; the document has changed again since then"
                            )
                        return stored
                    if prior and prior["status"] == "pending" and current_version != prior["base_version"]:
                        full_prior = store.get_document_operation(file_id, rid, with_content=True) or {}
                        target_content = full_prior.get("target_content", "")
                        if current == target_content or current_version == prior.get("target_version"):
                            idx = _doc_index_status(live.get("document"))
                            result = _base_extra(
                                file_id,
                                filename,
                                content_type=live.get("content_type"),
                                old_version=prior["base_version"],
                                new_version=current_version,
                                size=len(current),
                                operation=operation,
                                request_id=rid,
                                index_status=idx,
                                extra={
                                    "knowledge_id": kid,
                                    "attachments": attachments_from_payload(live.get("document") or {}),
                                    "index_state": live.get("index_state"),
                                    "applied": False,
                                    "idempotent_replay": True,
                                    "current_version": current_version,
                                    "stale_replay": False,
                                },
                            )
                            result = store.complete_document_operation(
                                file_id,
                                rid,
                                knowledge_id=kid,
                                op=operation,
                                base_version=prior["base_version"],
                                target_version=current_version,
                                target_content=target_content,
                                filename=filename,
                                summary=prior.get("summary") or summary,
                                result=result,
                            )
                            return result
                        store.mark_document_operation_failed(file_id, rid)
                        raise ValueError(
                            f"version conflict: expected_version {expected} does not match current version "
                            f"{current_version}; re-read the document and retry"
                        )

                # Optimistic check before computing on a stale snapshot.
                base_content = current
                if expected != current_version:
                    # A timeout retry with a request_id may reach a new MCP process:
                    # compute from the expected snapshot and let the backend replay or 409.
                    if not rid:
                        raise ValueError(
                            f"version conflict: expected_version {expected} does not match current version "
                            f"{current_version}; re-read the document and retry. "
                            "If retrying after a timeout, reuse the same expected_version/request_id."
                        )
                    try:
                        snapshot = await get_document_version(client, kid, file_id, expected)
                        base_content = snapshot["content"]
                    except Exception as exc:
                        raise ValueError(
                            f"version conflict: expected_version {expected} does not match current version "
                            f"{current_version}; re-read the document and retry ({exc})"
                        ) from exc

                target, extra = compute_target(base_content)
                _validate_target(target, what="new content")
                if target == base_content:
                    if operation == "restore":
                        idx = _doc_index_status(live.get("document"))
                        return _base_extra(
                            file_id,
                            filename,
                            content_type=live.get("content_type"),
                            old_version=current_version,
                            new_version=current_version,
                            size=len(current),
                            operation=operation,
                            request_id=rid,
                            index_status=idx,
                            extra={
                                "applied": False,
                                "no_change": True,
                                "knowledge_id": kid,
                                "attachments": attachments_from_payload(live.get("document") or {}),
                                "index_state": live.get("index_state"),
                                **extra,
                            },
                        )
                    raise ValueError("no change: the edit would not modify the file")

                effective_rid = rid or ("auto:" + uuid.uuid4().hex)
                store.begin_document_operation(
                    file_id,
                    effective_rid,
                    knowledge_id=kid,
                    op=operation,
                    base_version=expected,
                    target_version="",
                    target_content=target,
                    filename=filename,
                    summary=summary,
                )

                update_error: str | None = None
                put_payload: dict[str, Any] | None = None
                try:
                    put_payload = await put_document(
                        client,
                        kid,
                        file_id,
                        content=target,
                        expected_version=expected,
                        request_id=effective_rid,
                    )
                except DocumentVersionConflict as exc:
                    store.mark_document_operation_failed(file_id, effective_rid)
                    raise ValueError(
                        f"version conflict: expected_version {expected} no longer matches the document; "
                        f"re-read the document and retry ({exc})"
                    ) from exc
                except OpenWebUIError as exc:
                    update_error = str(exc)
                    invalidate_cache(file_id)
                    try:
                        live_after = await _load_live(client, file_id, knowledge_id=kid)
                    except Exception as verify_exc:
                        store.mark_document_operation_failed(file_id, effective_rid)
                        raise RuntimeError(
                            f"{operation} request failed ({exc}) and its outcome could not be verified ({verify_exc}); "
                            f"retry with the same request_id {effective_rid!r} to resolve safely"
                        ) from exc
                    if live_after["content"] == current and live_after["version"] == current_version:
                        store.mark_document_operation_failed(file_id, effective_rid)
                        raise
                    if live_after["content"] != target:
                        store.mark_document_operation_failed(file_id, effective_rid)
                        raise ValueError(
                            f"update failed ({exc}) and the document is now at an unexpected version "
                            f"{live_after['version']}; re-read before editing"
                        ) from exc
                    put_payload = live_after.get("document") or {
                        "file_id": file_id,
                        "filename": live_after.get("filename") or filename,
                        "content": live_after["content"],
                        "version": live_after["version"],
                        "attachments": live_after.get("attachments") or [],
                        "index_state": live_after.get("index_state"),
                    }
                except Exception as exc:
                    store.mark_document_operation_failed(file_id, effective_rid)
                    raise RuntimeError(f"{operation} failed: {exc}") from exc
                else:
                    invalidate_cache(file_id)
                    response_content = put_payload.get("content")
                    if isinstance(response_content, str) and response_content != target:
                        live_after = await _load_live(client, file_id, knowledge_id=kid)
                        if live_after["content"] != target:
                            store.mark_document_operation_failed(file_id, effective_rid)
                            raise ValueError(
                                f"server content after update is {live_after['version']}, expected the computed content"
                            )
                        put_payload = live_after.get("document") or put_payload

                new_version = str((put_payload or {}).get("version") or "")
                if not new_version:
                    fresh = await _load_live(client, file_id, knowledge_id=kid)
                    put_payload = fresh.get("document") or put_payload or {}
                    new_version = str(fresh.get("version") or "")
                idx = _doc_index_status(put_payload, update_error=update_error)
                warnings: list[str] = []
                if update_error:
                    warnings.append(
                        f"content was saved, but indexing reported an error: {update_error}"
                    )
                result = _base_extra(
                    file_id,
                    (put_payload or {}).get("filename") or filename,
                    content_type=live.get("content_type"),
                    old_version=expected,
                    new_version=new_version,
                    size=len(target),
                    operation=operation,
                    request_id=effective_rid,
                    extra={
                        **extra,
                        "knowledge_id": kid,
                        "attachments": attachments_from_payload(put_payload or {}),
                        "index_state": (put_payload or {}).get("index_state"),
                        "chars_before": len(base_content),
                        "chars_after": len(target),
                    },
                    index_status=idx,
                    warnings=warnings,
                )
                result = store.complete_document_operation(
                    file_id,
                    effective_rid,
                    knowledge_id=kid,
                    op=operation,
                    base_version=expected,
                    target_version=new_version,
                    target_content=target,
                    filename=(put_payload or {}).get("filename") or filename,
                    summary=summary,
                    result=result,
                )
                idx2 = _doc_index_status(put_payload, update_error=update_error)
                result.update(
                    {
                        "indexed": bool(idx2.get("ok")),
                        "index_state": (put_payload or {}).get("index_state"),
                        "index_status": idx2,
                    }
                )
                return result

            # 1) Idempotent retry with a previously seen request_id.
            if rid:
                prior = store.get_operation(file_id, rid)
                if prior and prior["op"] != operation:
                    raise ValueError(
                        f"request_id {rid!r} was already used for operation {prior['op']!r} on this file"
                    )
                if prior and prior["status"] == "completed":
                    stored = json.loads(prior.get("result_json") or "{}")
                    stored = dict(stored)
                    stored.update(
                        {
                            "idempotent_replay": True,
                            "applied": False,
                            "current_version": current_version,
                            "stale_replay": current_version != stored.get("version"),
                        }
                    )
                    if stored["stale_replay"]:
                        stored.setdefault("warnings", []).append(
                            "operation already completed earlier; the file has changed again since then"
                        )
                    return stored
                if prior and prior["status"] == "pending" and current_version != prior["base_version"]:
                    full_prior = store.get_operation(file_id, rid, with_content=True) or {}
                    target_content = full_prior.get("target_content", current)
                    # The earlier call wrote content before we could record it.
                    idx = await _index_status(client, file_id)
                    replay_extra = {}
                    try:
                        replay_extra = json.loads(prior.get("result_json") or "{}")
                    except Exception:
                        replay_extra = {}
                    base_meta = {
                        k: v
                        for k, v in replay_extra.items()
                        if k
                        in (
                            "replaced_occurrences",
                            "total_matches",
                            "occurrence",
                            "match_char_offset",
                            "match_line",
                            "anchor_type",
                            "position",
                            "anchor_line",
                            "insert_char_offset",
                            "inserted_chars",
                            "restored_from_version",
                        )
                    }
                    result = _base_extra(
                        file_id,
                        filename,
                        content_type=live.get("content_type"),
                        old_version=prior["base_version"],
                        new_version=content_version(target_content),
                        size=len(target_content),
                        operation=operation,
                        request_id=rid,
                        extra=base_meta,
                        index_status=idx,
                    )
                    result = store.complete_operation(
                        file_id,
                        rid,
                        operation,
                        prior["base_version"],
                        target_content,
                        filename=filename,
                        summary=prior.get("summary") or summary,
                        result=result,
                    )
                    idx = await _index_status(client, file_id)
                    result.update(
                        {
                            "indexed": bool(idx.get("ok")),
                            "index_state": idx.get("state"),
                            "index_status": idx,
                            "applied": False,
                            "idempotent_replay": True,
                            "current_version": current_version,
                            "stale_replay": live["content"] != target_content,
                        }
                    )
                    return result

            # 2) Optimistic concurrency: expected_version must match live content.
            if expected != current_version:
                # A timeout retry without request_id can still be recognized if the
                # content already equals the deterministic result of this edit on
                # the snapshot the caller originally read.
                snap = store.get_version(file_id, expected, with_content=True)
                if snap:
                    try:
                        replay_fn = replay_check or compute_target
                        target, _extra = replay_fn(snap["content"])
                        if content_version(target) == current_version:
                            idx = await _index_status(client, file_id)
                            return _base_extra(
                                file_id,
                                filename,
                                content_type=live.get("content_type"),
                                old_version=expected,
                                new_version=current_version,
                                size=len(current),
                                operation=operation,
                                request_id=rid,
                                index_status=idx,
                                extra={"idempotent_replay": True, "applied": False, "no_change": True},
                            )
                    except Exception:
                        pass
                raise ValueError(
                    f"version conflict: expected_version {expected} does not match current version "
                    f"{current_version}; re-read the file (read_file_content) and retry. "
                    "If retrying after a timeout, reuse the same expected_version/request_id."
                )

            # 3) Compute the new content and validate it.
            target, extra = compute_target(current)
            _validate_target(target, what="new content")
            if target == current:
                if operation == "restore":
                    idx = await _index_status(client, file_id)
                    return _base_extra(
                        file_id,
                        filename,
                        content_type=live.get("content_type"),
                        old_version=current_version,
                        new_version=current_version,
                        size=len(current),
                        operation=operation,
                        request_id=rid,
                        index_status=idx,
                        extra={"applied": False, "no_change": True, **extra},
                    )
                raise ValueError("no change: the edit would not modify the file")

            target_version = content_version(target)
            effective_rid = rid or ("auto:" + uuid.uuid4().hex)
            store.begin_operation(
                file_id,
                effective_rid,
                operation,
                current,
                target,
                filename=filename,
                summary=summary,
            )

            # 4) Apply in place (same file id; never delete + re-upload).
            update_error: str | None = None
            live_after: dict[str, Any] | None = None
            try:
                await client.post(
                    f"/api/v1/files/{file_id}/data/content/update",
                    json={"content": target},
                    timeout=180.0,
                )
            except OpenWebUIError as exc:
                update_error = str(exc)
                invalidate_cache(file_id)
                try:
                    live_after = await _load_live(client, file_id)
                except Exception as verify_exc:
                    raise RuntimeError(
                        f"{operation} request failed ({exc}) and its outcome could not be verified ({verify_exc}); "
                        f"retry with the same request_id {effective_rid!r} to resolve safely"
                    ) from exc
                if live_after["version"] == current_version:
                    store.mark_failed(file_id, effective_rid)
                    raise
                if live_after["version"] not in (target_version,):
                    # saved content is neither base nor our target
                    store.mark_failed(file_id, effective_rid)
                    raise ValueError(
                        f"update failed ({exc}) and the file is now at an unexpected version "
                        f"{live_after['version']}; re-read before editing"
                    ) from exc
            except Exception as exc:
                update_error = str(exc)
                invalidate_cache(file_id)
                try:
                    live_after = await _load_live(client, file_id)
                except Exception as verify_exc:
                    raise RuntimeError(
                        f"{operation} request failed ({exc}) and its outcome could not be verified ({verify_exc}); "
                        f"retry with the same request_id {effective_rid!r} to resolve safely"
                    ) from exc
                if live_after["version"] == current_version:
                    store.mark_failed(file_id, effective_rid)
                    raise RuntimeError(f"{operation} failed: {exc}") from exc
                if live_after["version"] != target_version:
                    store.mark_failed(file_id, effective_rid)
                    raise ValueError(
                        f"update failed ({exc}) and the file is now at an unexpected version "
                        f"{live_after['version']}; re-read before editing"
                    ) from exc
            else:
                invalidate_cache(file_id)
                try:
                    live_after = await _load_live(client, file_id)
                except Exception as verify_exc:
                    raise RuntimeError(
                        f"update was sent but verification failed ({verify_exc}); "
                        f"retry with the same request_id {effective_rid!r}"
                    ) from verify_exc
                if live_after["content"] != target:
                    raise ValueError(
                        f"server content after update is {live_after['version']}, expected {target_version}"
                    )

            applied_content = live_after["content"]
            idx = await _index_status(client, file_id, update_error=update_error)
            warnings: list[str] = []
            if update_error:
                warnings.append(
                    f"content was saved, but one or more knowledge indexes reported an error: {update_error}"
                )
            result = _base_extra(
                file_id,
                live_after.get("filename") or filename,
                content_type=live_after.get("content_type"),
                old_version=current_version,
                new_version=content_version(applied_content),
                size=len(applied_content),
                operation=operation,
                request_id=effective_rid,
                extra={**extra, "chars_before": len(current), "chars_after": len(applied_content)},
                index_status=idx,
                warnings=warnings,
            )
            result = store.complete_operation(
                file_id,
                effective_rid,
                operation,
                current_version,
                applied_content,
                filename=live_after.get("filename") or filename,
                summary=summary,
                result=result,
            )
            idx2 = await _index_status(client, file_id, update_error=update_error)
            result.update(
                {
                    "indexed": bool(idx2.get("ok")),
                    "index_state": idx2.get("state"),
                    "index_status": idx2,
                }
            )
            return result

    async def _do_edit(
        file_id: str,
        old_string: str,
        new_string: str,
        expected_version: str,
        occurrence: int | None = None,
        request_id: str | None = None,
        knowledge_id: str | None = None,
    ) -> dict[str, Any]:
        def compute(base: str) -> tuple[str, dict[str, Any]]:
            return apply_replace(base, old_string, new_string, occurrence)

        return await _run_mutation(
            file_id=file_id,
            operation="edit",
            expected_version=expected_version,
            request_id=request_id,
            compute_target=compute,
            summary=f"replace 1 occurrence ({len(old_string)}→{len(new_string)} chars)",
            knowledge_id=knowledge_id,
        )

    async def _do_insert(
        file_id: str,
        content: str,
        anchor: str,
        expected_version: str,
        anchor_type: str = "auto",
        position: str = "after",
        occurrence: int | None = None,
        request_id: str | None = None,
        knowledge_id: str | None = None,
    ) -> dict[str, Any]:
        def compute(base: str) -> tuple[str, dict[str, Any]]:
            return apply_insert(
                base,
                content,
                anchor,
                anchor_type=anchor_type,
                position=position,
                occurrence=occurrence,
            )

        return await _run_mutation(
            file_id=file_id,
            operation="insert",
            expected_version=expected_version,
            request_id=request_id,
            compute_target=compute,
            summary=f"insert {len(content)} chars {position} {anchor_type} anchor {anchor[:60]!r}",
            knowledge_id=knowledge_id,
        )

    async def _do_replace(
        file_id: str,
        content: str,
        expected_version: str,
        request_id: str | None = None,
        knowledge_id: str | None = None,
    ) -> dict[str, Any]:
        def compute(_base: str) -> tuple[str, dict[str, Any]]:
            return content, {}

        return await _run_mutation(
            file_id=file_id,
            operation="replace",
            expected_version=expected_version,
            request_id=request_id,
            compute_target=compute,
            summary=f"replace whole text ({len(content)} chars)",
            knowledge_id=knowledge_id,
        )

    async def _do_restore(
        file_id: str,
        version: str,
        expected_version: str,
        request_id: str | None = None,
        knowledge_id: str | None = None,
    ) -> dict[str, Any]:
        if expected_version is None or not str(expected_version).strip():
            raise ValueError("expected_version is required")
        if version is None or not str(version).strip():
            raise ValueError("version is required")
        expected_raw = str(expected_version).strip()
        version_raw = str(version).strip()
        rid = request_id.strip() if isinstance(request_id, str) else request_id
        if rid == "":
            raise ValueError("request_id must not be empty when provided")
        store = get_store()
        lock = locks.setdefault(file_id, asyncio.Lock())

        # Preferred path: backend document version restore.
        live_probe = await _load_live(client, file_id, knowledge_id=knowledge_id)
        if live_probe.get("document") is not None:
            kid = live_probe.get("knowledge_id")
            if not kid:
                raise ValueError("knowledge_id could not be resolved for this document")
            async with lock:
                live = await _load_live(client, file_id, knowledge_id=kid)
                current_version = live["version"]
                filename = live["filename"]
                if rid:
                    prior = store.get_document_operation(file_id, rid)
                    if prior and prior["op"] != "restore":
                        raise ValueError(
                            f"request_id {rid!r} was already used for operation {prior['op']!r} on this file"
                        )
                    if prior and prior["status"] == "completed":
                        stored = dict(json.loads(prior.get("result_json") or "{}"))
                        stored.update(
                            {
                                "idempotent_replay": True,
                                "applied": False,
                                "current_version": current_version,
                                "stale_replay": current_version != stored.get("version"),
                            }
                        )
                        return stored
                if expected_raw != current_version and not rid:
                    raise ValueError(
                        f"version conflict: expected_version {expected_raw} does not match current version "
                        f"{current_version}; re-read the document and retry"
                    )
                effective_rid = rid or ("auto:" + uuid.uuid4().hex)
                store.begin_document_operation(
                    file_id,
                    effective_rid,
                    knowledge_id=kid,
                    op="restore",
                    base_version=expected_raw,
                    target_version="",
                    target_content="",
                    filename=filename,
                    summary=f"restore version {version_raw}",
                )
                try:
                    payload = await restore_document_version(
                        client,
                        kid,
                        file_id,
                        version=version_raw,
                        expected_version=expected_raw,
                        request_id=effective_rid,
                    )
                except DocumentVersionConflict as exc:
                    store.mark_document_operation_failed(file_id, effective_rid)
                    raise ValueError(
                        f"version conflict: expected_version {expected_raw} no longer matches the document; "
                        f"re-read the document and retry ({exc})"
                    ) from exc
                except OpenWebUIError as exc:
                    store.mark_document_operation_failed(file_id, effective_rid)
                    if exc.status in (401, 403) or (
                        exc.status == 404 and "version" not in str(exc).lower()
                    ):
                        raise
                    raise ValueError(
                        f"could not restore version {version_raw} of document {file_id}: {exc}"
                    ) from exc
                except Exception:
                    store.mark_document_operation_failed(file_id, effective_rid)
                    raise
                invalidate_cache(file_id)
                new_version = str(payload.get("version") or "")
                content = payload.get("content")
                idx = index_status_from_index_state(payload.get("index_state"))
                applied = new_version != current_version or live.get("content") != (content if isinstance(content, str) else live.get("content"))
                result = _base_extra(
                    file_id,
                    payload.get("filename") or filename,
                    content_type=live.get("content_type"),
                    old_version=expected_raw,
                    new_version=new_version,
                    size=len(content) if isinstance(content, str) else len(live.get("content") or ""),
                    operation="restore",
                    request_id=effective_rid,
                    extra={
                        "knowledge_id": kid,
                        "attachments": attachments_from_payload(payload),
                        "index_state": payload.get("index_state"),
                        "restored_from_version": version_raw,
                        "applied": applied,
                        "no_change": not applied,
                    },
                    index_status=idx,
                )
                result = store.complete_document_operation(
                    file_id,
                    effective_rid,
                    knowledge_id=kid,
                    op="restore",
                    base_version=expected_raw,
                    target_version=new_version,
                    target_content=content if isinstance(content, str) else "",
                    filename=payload.get("filename") or filename,
                    summary=f"restore version {version_raw}",
                    result=result,
                )
                result.update(
                    {
                        "indexed": bool(idx.get("ok")),
                        "index_state": payload.get("index_state"),
                        "index_status": idx,
                    }
                )
                return result

        # Legacy fallback: local SQLite history.
        store = get_store()
        target_version = normalize_version(version_raw)
        row = store.get_version(file_id, target_version, with_content=True)
        if not row:
            live = await _load_live(client, file_id, knowledge_id=knowledge_id)
            if target_version == live["version"]:
                row = {"content": live["content"], "version": target_version}
            else:
                raise ValueError(
                    f"version {target_version} is not in the history of file {file_id}; "
                    "call list_knowledge_file_versions to see saved versions"
                )
        restored_content = row["content"]

        def compute(_base: str) -> tuple[str, dict[str, Any]]:
            return restored_content, {"restored_from_version": target_version}

        return await _run_mutation(
            file_id=file_id,
            operation="restore",
            expected_version=expected_version,
            request_id=request_id,
            compute_target=compute,
            summary=f"restore version {target_version}",
            knowledge_id=knowledge_id,
        )

    # ------------------------------------------------------------------ tools

    @mcp.tool()
    async def edit_knowledge_file(
        file_id: FileId,
        old_string: Annotated[
            str,
            Field(
                description="Exact text to replace (non-empty). Must match uniquely unless occurrence is given; "
                "not found / ambiguous matches are rejected with offsets and line numbers."
            ),
        ],
        new_string: Annotated[
            str,
            Field(description="Replacement text (plain text/Markdown); use \"\" to delete the matched text."),
        ],
        expected_version: ExpectedVersion,
        occurrence: Occurrence = None,
        request_id: RequestId = None,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id. When present (or inferable from file metadata), the authoritative document API is used instead of the legacy indexed-content endpoint."),
        ] = None,
    ) -> dict[str, Any]:
        """Edit a knowledge-base text/Markdown file IN PLACE with one exact replacement.

        Use this directly online — do NOT download the file, write local scripts/files, or delete +
        re-upload. It keeps the same file id, name, directory and knowledge-base links, updates the
        stored content, keywords and vector index, and records a restorable version.
        Workflow: locate text with grep_knowledge / read_file_content, optionally preview with
        diff_knowledge_file, then call this with the file's current `version` as expected_version.
        Rejects binary/structured files (pptx/docx/pdf), ambiguous matches and concurrent edits
        (version conflict). Pass request_id (idempotency key) so a timeout retry never applies twice.
        """
        return await _do_edit(
            file_id=file_id,
            old_string=old_string,
            new_string=new_string,
            expected_version=expected_version,
            occurrence=occurrence,
            request_id=request_id,
            knowledge_id=knowledge_id,
        )

    @mcp.tool()
    async def insert_knowledge_content(
        file_id: FileId,
        content: Annotated[
            str,
            Field(description="Text/Markdown block to insert (non-empty). Add your own blank lines if needed."),
        ],
        anchor: Annotated[
            str,
            Field(
                description="Markdown heading (e.g. '## 第三节 中断' or just '第三节 中断' with anchor_type=heading) "
                "or exact text/line to insert before/after. Must be unique unless occurrence is given."
            ),
        ],
        expected_version: ExpectedVersion,
        anchor_type: Annotated[
            str,
            Field(
                description="'auto' (default: heading if anchor starts with '#', otherwise text) | 'heading' | "
                "'line' | 'text'. Heading/line inserts whole lines; text inserts at the exact substring position."
            ),
        ] = "auto",
        position: Annotated[
            str,
            Field(description="'after' (default) or 'before' the matched heading/line/anchor text."),
        ] = "after",
        occurrence: Occurrence = None,
        request_id: RequestId = None,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id. Enables the authoritative document API (original bytes + opaque optimistic version)."),
        ] = None,
    ) -> dict[str, Any]:
        """Insert a text/Markdown block before or after a heading or anchor in a knowledge-base file,
        in place (same file id/name/directory/links; no download or re-upload).

        Use this to add sections under an existing heading or next to a known line without
        rewriting the whole file. anchor_type='heading' matches a Markdown heading line (with or
        without leading '#'), 'line' matches a whole line, 'text' matches an exact substring;
        'auto' treats anchors starting with '#' as headings and everything else as text.
        Ambiguous anchors are rejected with offsets/line numbers unless occurrence is passed.
        Pass expected_version from the latest read; pass request_id so a timeout retry is
        idempotent and never inserts twice.
        """
        return await _do_insert(
            file_id=file_id,
            content=content,
            anchor=anchor,
            expected_version=expected_version,
            anchor_type=anchor_type,
            position=position,
            occurrence=occurrence,
            request_id=request_id,
            knowledge_id=knowledge_id,
        )

    @mcp.tool()
    async def replace_knowledge_file(
        file_id: FileId,
        content: Annotated[
            str,
            Field(description="New full plain-text/Markdown content of the file (UTF-8)."),
        ],
        expected_version: ExpectedVersion,
        request_id: RequestId = None,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id. Enables the authoritative document API (original bytes + opaque optimistic version)."),
        ] = None,
    ) -> dict[str, Any]:
        """Replace the full text of a knowledge-base text/Markdown file in place (keeps id, name,
        directory and links; no delete + re-upload).

        Prefer edit_knowledge_file / insert_knowledge_content for local changes to small files;
        use this when rewriting most of the document. Pass expected_version from the latest read
        to prevent overwriting concurrent changes and request_id for idempotent timeout retries.
        The old version stays in history for list_knowledge_file_versions / restore_knowledge_file.
        """
        return await _do_replace(
            file_id=file_id,
            content=content,
            expected_version=expected_version,
            request_id=request_id,
            knowledge_id=knowledge_id,
        )

    @mcp.tool()
    async def restore_knowledge_file(
        file_id: FileId,
        version: Annotated[
            str,
            Field(
                description="Historical content version to restore (discover with list_knowledge_file_versions; "
                "e.g. sha256:0123456789abcdef)."
            ),
        ],
        expected_version: ExpectedVersion,
        request_id: RequestId = None,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id. When present, restores through the backend document versions API."),
        ] = None,
    ) -> dict[str, Any]:
        """Restore a knowledge-base text/Markdown file to a previously saved content version,
        in place (keeps the same file id, name, directory and knowledge-base links).

        Versions are discovered with list_knowledge_file_versions and previewed with
        get_knowledge_file_version / diff_knowledge_file. Pass expected_version (current version)
        to guard against concurrent edits and request_id for idempotent retries.
        """
        return await _do_restore(
            file_id=file_id,
            version=version,
            expected_version=expected_version,
            request_id=request_id,
            knowledge_id=knowledge_id,
        )

    @mcp.tool()
    async def batch_edit_knowledge_files(
        edits: Annotated[
            list[dict[str, Any]],
            Field(
                description="List of edit requests. Each object has: file_id (required), operation "
                "('edit' | 'insert' | 'replace' | 'restore', required), expected_version (required), and "
                "operation fields: edit → old_string, new_string, occurrence?; insert → content, anchor, "
                "anchor_type?, position?, occurrence?; replace → content; restore → version. Optional "
                "per-item request_id (or the top-level request_id is combined with the item index)."
            ),
        ],
        request_id: Annotated[
            str | None,
            Field(
                description="Optional idempotency key for the whole batch; each item's key is derived from it "
                "plus the item index (or pass per-item request_id). Retrying the same batch is safe."
            ),
        ] = None,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional default knowledge base id for items that do not specify one."),
        ] = None,
    ) -> dict[str, Any]:
        """Apply several in-place edits to text/Markdown knowledge-base files in one call.

        Each item is processed independently and reports its own ok/error, old/new version and
        indexing status; one failure never blocks the other items. Supported operations: 'edit'
        (exact replacement), 'insert' (before/after heading or anchor), 'replace' (full text) and
        'restore' (saved version). All edits are pure remote, in place (same file ids, no local
        files, no re-upload), guarded by expected_version and idempotent with request_id.
        """
        if not isinstance(edits, list) or not edits:
            raise ValueError("edits must be a non-empty list")
        if len(edits) > 50:
            raise ValueError("at most 50 edits per batch")
        items: list[dict[str, Any]] = []
        succeeded = 0
        failed = 0
        for index, raw in enumerate(edits):
            item_file_id = raw.get("file_id") if isinstance(raw, dict) else None
            op = ""
            if isinstance(raw, dict):
                op = str(raw.get("operation") or raw.get("op") or "").strip().lower()
            item_rid = None
            if isinstance(raw, dict):
                item_rid = raw.get("request_id")
            if not item_rid and request_id:
                item_rid = f"{request_id}:{index}"
            try:
                if not isinstance(raw, dict):
                    raise ValueError("edit item must be an object")
                if not item_file_id:
                    raise ValueError("file_id is required")
                if op not in ("edit", "insert", "replace", "restore"):
                    raise ValueError("operation must be one of: edit, insert, replace, restore")
                expected_version = raw.get("expected_version")
                if not expected_version:
                    raise ValueError("expected_version is required")
                item_kb_id = raw.get("knowledge_id") or knowledge_id
                if op == "edit":
                    res = await _do_edit(
                        file_id=item_file_id,
                        old_string=raw.get("old_string"),
                        new_string=raw.get("new_string"),
                        expected_version=expected_version,
                        occurrence=raw.get("occurrence"),
                        request_id=item_rid,
                        knowledge_id=item_kb_id,
                    )
                elif op == "insert":
                    res = await _do_insert(
                        file_id=item_file_id,
                        content=raw.get("content"),
                        anchor=raw.get("anchor"),
                        expected_version=expected_version,
                        anchor_type=raw.get("anchor_type") or "auto",
                        position=raw.get("position") or "after",
                        occurrence=raw.get("occurrence"),
                        request_id=item_rid,
                        knowledge_id=item_kb_id,
                    )
                elif op == "replace":
                    res = await _do_replace(
                        file_id=item_file_id,
                        content=raw.get("content"),
                        expected_version=expected_version,
                        request_id=item_rid,
                        knowledge_id=item_kb_id,
                    )
                else:
                    res = await _do_restore(
                        file_id=item_file_id,
                        version=raw.get("version"),
                        expected_version=expected_version,
                        request_id=item_rid,
                        knowledge_id=item_kb_id,
                    )
                items.append({"index": index, **res})
                succeeded += 1
            except Exception as exc:
                failed += 1
                items.append(
                    {
                        "index": index,
                        "ok": False,
                        "file_id": item_file_id,
                        "operation": op or None,
                        "applied": False,
                        "indexed": False,
                        "index_status": {"ok": False, "state": "not_applied", "error": str(exc)},
                        "error": str(exc),
                    }
                )
        return {
            "ok": failed == 0,
            "total": len(edits),
            "succeeded": succeeded,
            "failed": failed,
            "request_id": request_id,
            "items": items,
        }

    @mcp.tool()
    async def diff_knowledge_file(
        file_id: FileId,
        new_content: Annotated[
            str | None,
            Field(description="Proposed full new text to preview against the base content (no write)."),
        ] = None,
        replace_old: Annotated[
            str | None,
            Field(description="Preview an exact replacement without writing: old text (with replace_new)."),
        ] = None,
        replace_new: Annotated[
            str | None,
            Field(description="Replacement text paired with replace_old (may be \"\" to preview deletion)."),
        ] = None,
        old_version: Annotated[
            str | None,
            Field(
                description="Base version to diff from: omit = current live content; a saved version id = that "
                "history snapshot."
            ),
        ] = None,
        expected_version: Annotated[
            str | None,
            Field(description="Alias for old_version (optional); useful to confirm you are previewing from the version you read."),
        ] = None,
        new_version: Annotated[
            str | None,
            Field(description="Preview comparing the base against this saved historical version instead of proposed text."),
        ] = None,
        occurrence: Occurrence = None,
        context_lines: Annotated[
            int,
            Field(description="Unified-diff context lines, 0..20 (default 3)."),
        ] = 3,
        offset: Annotated[
            int,
            Field(description="Character offset into the unified diff for paging (default 0)."),
        ] = 0,
        limit: Annotated[
            int,
            Field(description="Max characters of unified diff to return, 1..200000 (default 20000)."),
        ] = 20_000,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id; when present, historical versions come from the backend document versions API."),
        ] = None,
    ) -> dict[str, Any]:
        """Preview a unified diff for a knowledge-base text/Markdown file without writing anything.

        Compare the current file (or old_version) against: proposed new_content, an exact
        replace_old/replace_new preview, or a saved new_version. Returns old/new versions, changed,
        added/removed line counts and a paged unified diff (has_more / next_offset). Use it before
        edit_knowledge_file / insert_knowledge_content / replace_knowledge_file. Rejects binary files.
        """
        live = await _load_live(client, file_id, knowledge_id=knowledge_id)
        live_version = live["version"]
        is_document = live.get("document") is not None
        kid = live.get("knowledge_id")
        store = get_store()

        async def _load_version_text(raw_version: str, label: str) -> tuple[str, str]:
            raw = str(raw_version).strip()
            if is_document:
                if raw == live_version:
                    return raw, live["content"]
                try:
                    payload = await get_document_version(client, kid, file_id, raw)
                except DocumentEndpointUnavailable as exc:
                    raise ValueError(
                        f"{label} {raw} is not saved in document history: {exc}"
                    ) from exc
                except OpenWebUIError as exc:
                    if exc.status in (401, 403):
                        raise
                    raise ValueError(
                        f"{label} {raw} is not saved in document history: {exc}"
                    ) from exc
                return raw, str(payload.get("content") or "")
            ver = normalize_version(raw)
            if ver == live_version:
                return ver, live["content"]
            row = store.get_version(file_id, ver, with_content=True)
            if not row:
                raise ValueError(
                    f"{label} {ver} is not saved in history; only the current version and edited history versions can be diffed"
                )
            return ver, row["content"]

        base_ver_raw = old_version or expected_version
        if base_ver_raw:
            base_ver, old_text = await _load_version_text(base_ver_raw, "old_version")
        else:
            base_ver = live_version
            old_text = live["content"]

        if new_content is not None:
            _validate_target(new_content, what="new_content")
            new_text = new_content
            new_ver = content_version(new_text)
            source = "new_content"
        elif replace_old is not None:
            if replace_new is None:
                raise ValueError("replace_new is required when replace_old is provided")
            new_text, _ = apply_replace(old_text, replace_old, replace_new, occurrence)
            _validate_target(new_text, what="previewed content")
            new_ver = content_version(new_text)
            source = "replace_preview"
        elif new_version is not None:
            target_ver, new_text = await _load_version_text(new_version, "new_version")
            new_ver = target_ver
            source = "stored_version"
        else:
            raise ValueError("provide new_content, replace_old (+ replace_new), or new_version")
        payload = build_diff(
            old_text,
            new_text,
            old_version=base_ver,
            new_version=new_ver,
            filename=live["filename"],
            context_lines=context_lines,
            offset=offset,
            limit=limit,
        )
        return {
            "file_id": file_id,
            "filename": live["filename"],
            "content_type": live["content_type"],
            "knowledge_id": kid,
            "current_version": live_version,
            "old_version": base_ver,
            "new_version": new_ver,
            "compared": source,
            **payload,
        }

    @mcp.tool()
    async def list_knowledge_file_versions(
        file_id: FileId,
        limit: Annotated[
            int,
            Field(description="Versions per page, 1..200 (default 20)."),
        ] = 20,
        offset: Annotated[
            int,
            Field(description="Version offset for paging (default 0)."),
        ] = 0,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id; when present, history comes from the backend document versions API."),
        ] = None,
    ) -> dict[str, Any]:
        """List saved content versions (history) of a knowledge-base text/Markdown file, with the
        current version first.

        Use this to discover versions for diff_knowledge_file / get_knowledge_file_version /
        restore_knowledge_file. With the document API the history is the backend's authoritative
        version list (opaque version ids); without it, the persistent local snapshot store is used.
        """
        live = await _load_live(client, file_id, knowledge_id=knowledge_id)
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
        kid = live.get("knowledge_id")
        if live.get("document") is not None and kid:
            try:
                listing = await list_document_versions(client, kid, file_id)
            except DocumentEndpointUnavailable:
                listing = None
            if listing is not None:
                raw_items = listing.get("items") or []
                entries: list[dict[str, Any]] = []
                seen_current = False
                for item in raw_items:
                    if not isinstance(item, dict) or not item.get("version"):
                        continue
                    ver = str(item["version"])
                    is_current = ver == live["version"]
                    seen_current = seen_current or is_current
                    entries.append(
                        {
                            "file_id": file_id,
                            "version": ver,
                            "sha256": None,
                            "size": None,
                            "filename": live["filename"],
                            "op": None,
                            "created_at": item.get("created_at"),
                            "updated_at": item.get("created_at"),
                            "current": is_current,
                            "stored": True,
                        }
                    )
                if not seen_current:
                    meta = live.get("meta") or {}
                    updated = meta.get("updated_at") or meta.get("created_at") or time.time()
                    entries.insert(
                        0,
                        {
                            "file_id": file_id,
                            "version": live["version"],
                            "sha256": live.get("sha256"),
                            "size": len(live["content"]),
                            "filename": live["filename"],
                            "op": "current",
                            "created_at": updated,
                            "updated_at": updated,
                            "current": True,
                            "stored": False,
                        },
                    )
                current_entries = [e for e in entries if e.get("current")]
                other_entries = [e for e in entries if not e.get("current")]
                entries = current_entries + other_entries
                total = len(entries)
                page = entries[offset:offset + limit]
                return {
                    "file_id": file_id,
                    "filename": live["filename"],
                    "content_type": live["content_type"],
                    "knowledge_id": kid,
                    "current_version": live["version"],
                    "version": live["version"],
                    "total": total,
                    "offset": offset,
                    "count": len(page),
                    "has_more": offset + len(page) < total,
                    "next_offset": offset + len(page) if offset + len(page) < total else None,
                    "versions": page,
                }

        store = get_store()
        stored, _total_stored = store.versions_for(file_id, limit=10_000, offset=0)
        has_current = any(v["version"] == live["version"] for v in stored)
        entries = []
        if not has_current:
            meta = live.get("meta") or {}
            updated = meta.get("updated_at") or meta.get("created_at") or time.time()
            entries.append(
                {
                    "file_id": file_id,
                    "version": live["version"],
                    "sha256": live["sha256"],
                    "size": len(live["content"]),
                    "filename": live["filename"],
                    "op": "current",
                    "created_at": updated,
                    "updated_at": updated,
                    "current": True,
                    "stored": False,
                }
            )
        for v in stored:
            entries.append({**v, "current": v["version"] == live["version"], "stored": True})
        entries.sort(key=lambda e: (1 if e["current"] else 0, e.get("updated_at") or 0), reverse=True)
        total = len(entries)
        page = entries[offset:offset + limit]
        return {
            "file_id": file_id,
            "filename": live["filename"],
            "content_type": live["content_type"],
            "knowledge_id": kid,
            "current_version": live["version"],
            "version": live["version"],
            "total": total,
            "offset": offset,
            "count": len(page),
            "has_more": offset + len(page) < total,
            "next_offset": offset + len(page) if offset + len(page) < total else None,
            "versions": page,
        }

    @mcp.tool()
    async def get_knowledge_file_version(
        file_id: FileId,
        version: Annotated[
            str,
            Field(description="Version id from list_knowledge_file_versions / read output (opaque string or sha256:...)."),
        ],
        offset: Annotated[
            int,
            Field(description="Character offset into the saved content (default 0)."),
        ] = 0,
        limit: Annotated[
            int,
            Field(description="Max characters to return, 1..200000 (default 20000)."),
        ] = 20_000,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id; when present, the version is read from the backend document versions API."),
        ] = None,
    ) -> dict[str, Any]:
        """Read a paged slice of a saved content version of a knowledge-base text/Markdown file
        (for previewing before restore). Use list_knowledge_file_versions to discover versions."""
        live = await _load_live(client, file_id, knowledge_id=knowledge_id)
        kid = live.get("knowledge_id")
        attachments: list[dict[str, Any]] = []
        index_state: Any = None
        if live.get("document") is not None and kid:
            raw_ver = str(version).strip()
            if not raw_ver:
                raise ValueError("version must not be empty")
            if raw_ver == live["version"]:
                content = live["content"]
                filename = live["filename"]
                stored = False
                op = "current"
                created_at = updated_at = None
                attachments = attachments_from_payload(live.get("document") or {})
                index_state = live.get("index_state")
            else:
                try:
                    payload = await get_document_version(client, kid, file_id, raw_ver)
                except DocumentEndpointUnavailable as exc:
                    raise ValueError(
                        f"version {raw_ver} is not saved for document {file_id}; call list_knowledge_file_versions ({exc})"
                    ) from exc
                except OpenWebUIError as exc:
                    if exc.status in (401, 403):
                        raise
                    raise ValueError(
                        f"version {raw_ver} is not saved for document {file_id}; call list_knowledge_file_versions ({exc})"
                    ) from exc
                content = str(payload.get("content") or "")
                filename = payload.get("filename") or live["filename"]
                stored = True
                op = "version"
                created_at = updated_at = None
                attachments = attachments_from_payload(payload)
                index_state = payload.get("index_state")
            ver = raw_ver
        else:
            ver = normalize_version(version)
            store = get_store()
            row = store.get_version(file_id, ver, with_content=True)
            if row:
                content = row["content"]
                created_at = row.get("created_at")
                updated_at = row.get("updated_at")
                op = row.get("op")
                filename = row.get("filename") or live["filename"]
                stored = True
            elif ver == live["version"]:
                content = live["content"]
                created_at = updated_at = None
                op = "current"
                filename = live["filename"]
                stored = False
            else:
                raise ValueError(
                    f"version {ver} is not saved for file {file_id}; call list_knowledge_file_versions"
                )
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), 200_000))
        chunk = content[offset:offset + limit]
        end = offset + len(chunk)
        has_more = end < len(content)
        return {
            "file_id": file_id,
            "filename": filename,
            "kind": live["kind"],
            "content_type": live["content_type"],
            "knowledge_id": kid,
            "version": ver,
            "current": ver == live["version"],
            "stored": stored,
            "op": op,
            "created_at": created_at,
            "updated_at": updated_at,
            "attachments": attachments,
            "index_state": index_state,
            "content": chunk,
            "offset": offset,
            "length": len(chunk),
            "total_length": len(content),
            "has_more": has_more,
            "next_offset": end if has_more else None,
            "content_url": _content_url(file_id),
        }
