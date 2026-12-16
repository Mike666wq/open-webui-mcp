"""Cross-source search, one-call capture, recent activity and overview tools.

All tools are pure-remote: they only take ids, text, URLs and inline base64; nothing is
read from a local filesystem.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from typing import Annotated, Any

from pydantic import Field

from .knowledge import (
    WaitSeconds,
    _kb_url,
    _upload_file_bytes,
    _wait_for_index,
)
from .knowledge_read import all_kb_ids, grep_targets
from .media import transcribe_audio
from .notes import _note_md, _note_summary, _note_tags, _note_url

_ALL_SOURCES = ("notes", "knowledge", "recordings")
_ALL_RECENT_KINDS = ("note", "knowledge_file", "recording")


# --------------------------------------------------------------------------- helpers


def _split_list(value: str | None, *, seps: str = r"[,|\s]+") -> list[str]:
    raw = (value or "").strip().lower()
    if not raw:
        return []
    return [p for p in re.split(seps, raw) if p]


def _parse_sources(sources: str | None) -> list[str]:
    raw = (sources or "all").strip().lower()
    if raw in ("", "all"):
        return list(_ALL_SOURCES)
    out: list[str] = []
    aliases = {
        "note": "notes",
        "notes": "notes",
        "knowledge": "knowledge",
        "knowledge_chunk": "knowledge",
        "knowledge_chunks": "knowledge",
        "knowledge_file": "knowledge",
        "knowledge_files": "knowledge",
        "recording": "recordings",
        "recordings": "recordings",
    }
    for part in _split_list(raw):
        if part == "all":
            return list(_ALL_SOURCES)
        target = aliases.get(part)
        if not target:
            raise ValueError(
                "sources must be 'all' or a comma/pipe separated list of: notes, knowledge, recordings"
            )
        if target not in out:
            out.append(target)
    if not out:
        raise ValueError(
            "sources must be 'all' or a comma/pipe separated list of: notes, knowledge, recordings"
        )
    return out


def _ts_key(value: Any) -> float:
    """Normalize mixed epoch timestamps (some open-webui fields are seconds, some ns/ms)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    v = float(value)
    if v > 1e15:  # nanoseconds
        return v / 1e9
    if v > 1e12:  # milliseconds
        return v / 1e3
    return v


def _query_terms(query: str) -> list[str]:
    q = query.strip().lower()
    terms = [q] + [w for w in re.split(r"\s+", q) if w and w != q]
    out: list[str] = []
    for t in terms:
        if t and t not in out:
            out.append(t)
    return out


def _snippet(text: str, query: str, max_chars: int = 240) -> str:
    if not text:
        return ""
    compact = re.sub(r"\s+", " ", text).strip()
    if len(compact) <= max_chars:
        return compact
    low = compact.lower()
    pos = -1
    for term in _query_terms(query):
        pos = low.find(term)
        if pos != -1:
            break
    if pos == -1:
        start = 0
    else:
        start = max(0, pos - max_chars // 3)
    end = start + max_chars
    if end >= len(compact):
        start = max(0, len(compact) - max_chars)
        end = len(compact)
        return compact[start:end]
    return compact[start:end]


def _split_tags(tags: list[str] | str | None) -> list[str]:
    if tags is None:
        return []
    raw: list[str] = []
    if isinstance(tags, str):
        raw = [tags]
    elif isinstance(tags, (list, tuple)):
        raw = [t for t in tags if isinstance(t, str)]
    out: list[str] = []
    for entry in raw:
        for part in re.split(r"[,，|]", entry):
            name = part.strip()
            if not name:
                continue
            name = name[:64]
            if name not in out:
                out.append(name)
    return out


def _derive_title(text: str) -> str:
    for line in text.splitlines():
        cleaned = line.strip().lstrip("#").strip()
        if cleaned:
            return cleaned[:30]
    return "Untitled"


def _filename_from_title(title: str | None) -> str | None:
    if not title or not title.strip():
        return None
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", title).strip().strip(".")[:60].strip()
    if not cleaned:
        return None
    if cleaned.lower().endswith((".md", ".markdown", ".txt")):
        return cleaned
    return cleaned + ".md"


async def _all_kbs(client) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        res = await client.get("/api/v1/knowledge/", params={"page": page})
        batch = res.get("items") or [] if isinstance(res, dict) else (res or [])
        items.extend(b for b in batch if isinstance(b, dict))
        total = res.get("total") if isinstance(res, dict) else len(items)
        if not batch or len(items) >= int(total or 0) or page >= 50:
            break
        page += 1
    return items


async def _timed(coro) -> tuple[Any, str | None, int]:
    started = time.monotonic()
    try:
        value = await coro
        return value, None, int((time.monotonic() - started) * 1000)
    except Exception as exc:  # partial failures are reported, never fatal
        return None, str(exc) or exc.__class__.__name__, int((time.monotonic() - started) * 1000)


# --------------------------------------------------------------------------- search legs


async def _notes_leg(
    client, query: str, limit: int, include_snippets: bool
) -> tuple[list[dict[str, Any]], int]:
    res = await client.get("/api/v1/notes/search", params={"query": query, "page": 1})
    if isinstance(res, dict):
        raw = res.get("items") or []
        total = int(res.get("total", len(raw)) or 0)
    else:
        raw = res or []
        total = len(raw)
    out: list[dict[str, Any]] = []
    for n in raw[:limit]:
        if not isinstance(n, dict):
            continue
        item: dict[str, Any] = {
            "kind": "note",
            "id": n.get("id"),
            "title": n.get("title"),
            "url": _note_url(client, n.get("id")),
            "tags": _note_tags(n),
            "created_at": n.get("created_at"),
            "updated_at": n.get("updated_at"),
        }
        if include_snippets:
            item["snippet"] = _snippet(_note_md(n.get("data")), query)
        out.append(item)
    return out, total


async def _semantic_search(
    client, query: str, kb_ids: list[str], limit: int
) -> list[dict[str, Any]]:
    if not kb_ids:
        return []
    k = max(1, min(50, limit))
    res = await client.post(
        "/api/v1/retrieval/query/collection",
        json={"collection_names": kb_ids, "query": query, "k": k},
        timeout=120.0,
    )
    documents = (res or {}).get("documents") or []
    metadatas = (res or {}).get("metadatas") or []
    distances = (res or {}).get("distances") or []
    out: list[dict[str, Any]] = []
    for i, docs in enumerate(documents):
        docs = docs or []
        metas = (metadatas[i] if i < len(metadatas) else None) or []
        dists = (distances[i] if i < len(distances) else None) or []
        kb_id = kb_ids[i] if i < len(kb_ids) else None
        for j, doc in enumerate(docs):
            meta = metas[j] if j < len(metas) and isinstance(metas[j], dict) else {}
            dist = dists[j] if j < len(dists) else None
            text = doc if isinstance(doc, str) else str(doc)
            file_id = meta.get("file_id")
            filename = (
                meta.get("source") or meta.get("name") or meta.get("title") or file_id
            )
            score = None
            if isinstance(dist, (int, float)):
                score = round(1.0 - float(dist), 4)
            start = meta.get("start_index")
            start = start if isinstance(start, int) else None
            chunk_id = meta.get("_chunk_hash") or (
                f"{file_id}:{start}" if start is not None else f"{file_id}:{j}"
            )
            out.append(
                {
                    "kind": "knowledge_chunk",
                    "id": str(chunk_id),
                    "title": filename,
                    "snippet": _snippet(text, query, 400),
                    "score": score,
                    "via": "semantic",
                    "url": _kb_url(client, kb_id) if kb_id else None,
                    "content_url": client.ui_url(f"/api/v1/files/{file_id}/content")
                    if file_id
                    else None,
                    "knowledge_id": kb_id,
                    "file_id": file_id,
                    "filename": filename,
                    "chunk_start_index": start,
                    "chunk_char_length": len(text),
                }
            )
    return out


async def _keyword_search(
    client,
    query: str,
    sem_hits: list[dict[str, Any]],
    limit: int,
) -> list[dict[str, Any]]:
    """Keyword grep over the files already surfaced by the semantic leg.

    Scanning every file in every knowledge base takes minutes on a cold cache (the
    extraction cache holds ~96 files), so the keyword pass is scoped to the few files the
    semantic search actually matched — fast, and merged/deduped with the semantic hits.
    """
    targets: list[dict[str, Any]] = []
    seen_files: set[Any] = set()
    for r in sem_hits:
        fid = r.get("file_id")
        if not fid or fid in seen_files:
            continue
        seen_files.add(fid)
        targets.append(
            {
                "file_id": fid,
                "filename": r.get("filename"),
                "knowledge_id": r.get("knowledge_id"),
                "directory_id": None,
                "size": None,
            }
        )
        if len(targets) >= 10:
            break
    if not targets:
        return []
    terms = _query_terms(query)
    if len(terms) > 1:
        pattern = "|".join(re.escape(t) for t in sorted(terms, key=len, reverse=True))
        is_regex = True
    else:
        pattern = query
        is_regex = False
    gr = await grep_targets(
        client,
        targets,
        pattern,
        is_regex=is_regex,
        context_lines=1,
        max_results=max(limit * 2, 10),
    )
    out: list[dict[str, Any]] = []
    for m in gr["matches"]:
        text = m.get("context") or m.get("line") or ""
        node = m.get("char_offset")
        file_id = m.get("file_id")
        kb_id = m.get("knowledge_id")
        out.append(
            {
                "kind": "knowledge_chunk",
                "id": f"kw:{file_id}:{node}",
                "title": m.get("filename"),
                "snippet": _snippet(text, query, 400),
                "score": None,
                "via": "keyword",
                "url": _kb_url(client, kb_id) if kb_id else None,
                "content_url": client.ui_url(f"/api/v1/files/{file_id}/content")
                if file_id
                else None,
                "knowledge_id": kb_id,
                "file_id": file_id,
                "filename": m.get("filename"),
                "line_number": m.get("line_number"),
                "char_offset": node,
                "match": m.get("match"),
                "page": m.get("page"),
            }
        )
    return out


def _merge_knowledge(
    semantic: list[dict[str, Any]], keyword: list[dict[str, Any]], limit: int
) -> list[dict[str, Any]]:
    semantic = sorted(
        semantic, key=lambda r: (r.get("score") is None, -(r.get("score") or 0.0))
    )
    merged: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    spans: list[tuple[Any, int | None, int | None]] = []
    for r in semantic:
        rid = str(r.get("id"))
        if rid in seen_ids:
            continue
        seen_ids.add(rid)
        merged.append(r)
        spans.append((r.get("file_id"), r.get("chunk_start_index"), r.get("chunk_char_length")))
    for r in keyword:
        rid = str(r.get("id"))
        if rid in seen_ids:
            continue
        off = r.get("char_offset")
        dup = False
        for fid, start, length in spans:
            if (
                fid
                and fid == r.get("file_id")
                and isinstance(off, int)
                and isinstance(start, int)
                and isinstance(length, int)
                and start <= off < start + length
            ):
                dup = True
                break
        if dup:
            continue
        seen_ids.add(rid)
        merged.append(r)
    return merged[:limit]


async def _knowledge_leg(
    client,
    query: str,
    limit: int,
    knowledge_ids: list[str] | None,
    include_snippets: bool,
    keyword_timeout: float = 20.0,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    kb_ids = list(knowledge_ids) if knowledge_ids else await all_kb_ids(client)
    if not kb_ids:
        return [], {
            "kb_ids": [],
            "semantic": {"count": 0, "ms": 0},
            "keyword": {"count": 0, "ms": 0, "files": 0},
        }

    sem, sem_err, sem_ms = await _timed(_semantic_search(client, query, kb_ids, limit))
    sem_list = sem or []
    detail: dict[str, Any] = {
        "kb_ids": kb_ids,
        "semantic": {
            "ms": sem_ms,
            "count": len(sem_list),
            **({"error": sem_err} if sem_err else {}),
        },
        "keyword": {"ms": 0, "count": 0, "files": 0},
    }
    if sem_err:
        raise RuntimeError(f"semantic: {sem_err}")

    kw_list: list[dict[str, Any]] = []
    kw_files = len({r.get("file_id") for r in sem_list if r.get("file_id")})
    detail["keyword"]["files"] = kw_files
    if kw_files:
        kw, kw_err, kw_ms = await _timed(
            asyncio.wait_for(_keyword_search(client, query, sem_list, limit), keyword_timeout)
        )
        detail["keyword"]["ms"] = kw_ms
        if kw_err:
            if isinstance(kw_err, str) and "Timeout" in kw_err:
                detail["keyword"]["timed_out"] = True
            detail["keyword"]["error"] = kw_err
        else:
            kw_list = kw or []
            detail["keyword"]["count"] = len(kw_list)

    merged = _merge_knowledge(sem_list, kw_list, limit)
    if not include_snippets:
        for r in merged:
            r.pop("snippet", None)
    return merged, detail


async def _recordings_leg(
    client, query: str, limit: int, include_snippets: bool
) -> list[dict[str, Any]]:
    rows = await client.get("/api/v1/recordings/")
    rows = [r for r in (rows or []) if isinstance(r, dict)]
    terms = _query_terms(query)
    # Newest first; cap how many transcript notes we fetch so the search stays fast.
    candidates = rows[:30]
    matched_title: list[dict[str, Any]] = []
    need_notes: list[dict[str, Any]] = []
    for r in candidates:
        title = str(r.get("title") or "")
        hay = title.lower()
        if any(t in hay for t in terms):
            matched_title.append(r)
        elif r.get("note_id"):
            need_notes.append(r)

    sem = asyncio.Semaphore(5)

    async def fetch_note(rec: dict[str, Any]) -> str | None:
        async with sem:
            try:
                note = await client.get(f"/api/v1/notes/{rec.get('note_id')}")
                return _note_md((note or {}).get("data"))
            except Exception:
                return None

    texts = await asyncio.gather(*(fetch_note(r) for r in need_notes))
    matched_transcript: list[tuple[dict[str, Any], str]] = []
    for r, txt in zip(need_notes, texts):
        if not txt:
            continue
        low = txt.lower()
        if any(t in low for t in terms):
            matched_transcript.append((r, txt))

    out: list[dict[str, Any]] = []
    ordered = [(r, None) for r in matched_title] + matched_transcript
    for r, txt in ordered:
        if len(out) >= limit:
            break
        item: dict[str, Any] = {
            "kind": "recording",
            "id": r.get("id"),
            "title": r.get("title"),
            "url": client.ui_url(f"/notes/recordings?id={r.get('id')}"),
            "state": r.get("state"),
            "note_id": r.get("note_id"),
            "created_at": r.get("created_at"),
            "updated_at": r.get("updated_at"),
        }
        if r.get("note_id"):
            item["note_url"] = _note_url(client, r.get("note_id"))
        if include_snippets:
            item["snippet"] = _snippet(txt if txt is not None else str(r.get("title") or ""), query)
        out.append(item)
    return out


# --------------------------------------------------------------------------- capture


async def _capture_text(
    client,
    text: str,
    *,
    title: str | None,
    target: str,
    knowledge_id: str | None,
    directory_id: str | None,
    tags: list[str],
    source: str | None,
    source_url: str | None = None,
    wait_seconds: int = 30,
) -> dict[str, Any]:
    if not isinstance(text, str) or not text.strip():
        raise ValueError("text must not be empty")
    tgt = (target or "note").strip().lower()
    if tgt in ("note", "notes"):
        tgt = "note"
    elif tgt in ("knowledge", "kb", "knowledge_base"):
        tgt = "knowledge"
    else:
        raise ValueError("target must be 'note' or 'knowledge'")

    if tgt == "note":
        note_title = (title or "").strip() or _derive_title(text)
        meta: dict[str, Any] = {}
        if tags:
            meta["tags"] = tags
        if source:
            meta["source"] = source
        if source_url:
            meta["source_url"] = source_url
        body: dict[str, Any] = {
            "title": note_title,
            "data": {"content": {"md": text}},
        }
        if meta:
            body["meta"] = meta
        note = await client.post("/api/v1/notes/create", json=body)
        note_id = (note or {}).get("id")
        applied: list[str] = []
        tag_errors: list[dict[str, Any]] = []
        for tag in tags:
            try:
                await client.post(f"/api/v1/notes/{note_id}/tags", json={"name": tag})
                applied.append(tag)
            except Exception as exc:
                tag_errors.append({"tag": tag, "error": str(exc)})
        out: dict[str, Any] = {
            "target": "note",
            "id": note_id,
            "note_id": note_id,
            "title": note_title,
            "url": _note_url(client, note_id),
            "tags": applied,
            "tags_requested": tags,
            "meta": meta,
            "created_at": (note or {}).get("created_at"),
            "updated_at": (note or {}).get("updated_at"),
        }
        if source:
            out["source"] = source
        if source_url:
            out["source_url"] = source_url
        if tag_errors:
            out["tag_errors"] = tag_errors
        return out

    if not knowledge_id or not knowledge_id.strip():
        raise ValueError("knowledge_id is required when target='knowledge'")
    knowledge_id = knowledge_id.strip()
    name = _filename_from_title(title) or f"text-{uuid.uuid4().hex[:8]}.md"
    if "." not in name:
        name += ".md"
    ct = "text/markdown" if name.lower().endswith((".md", ".markdown")) else "text/plain"
    uploaded = await _upload_file_bytes(client, name, text.encode("utf-8"), ct, process=True)
    file_id = uploaded["id"]
    await client.post(
        f"/api/v1/knowledge/{knowledge_id}/file/add",
        json={"file_id": file_id, "directory_id": directory_id, "process": True},
    )
    wait = await _wait_for_index(client, knowledge_id, file_id, wait_seconds)
    out = {
        "target": "knowledge",
        "id": file_id,
        "file_id": file_id,
        "knowledge_id": knowledge_id,
        "title": title or None,
        "filename": name,
        "directory_id": directory_id,
        "indexed": wait["indexed"],
        "state": wait["state"],
        "url": _kb_url(client, knowledge_id),
        "content_url": client.ui_url(f"/api/v1/files/{file_id}/content"),
        "tags": [],
        "tags_requested": tags,
        "tags_supported": False,
    }
    if tags:
        out["tags_note"] = (
            "open-webui knowledge files have no tags field; tags were not stored "
            "(save as target='note' if you need tags)"
        )
    if source:
        out["source"] = source
    if source_url:
        out["source_url"] = source_url
    return out


# --------------------------------------------------------------------------- register


def register(mcp, client, settings) -> None:
    @mcp.tool()
    async def search_everywhere(
        query: Annotated[str, Field(description="What to search for (required, non-empty).")],
        top_k: Annotated[int, Field(description="Max total results returned, 1..50 (default 5).")] = 5,
        max_per_source: Annotated[
            int | None,
            Field(
                description="Max results from any single source (notes / knowledge / recordings), 1..50; "
                "default = top_k.",
            ),
        ] = None,
        sources: Annotated[
            str,
            Field(
                description="Which sources to search: 'all' (default) or a comma/pipe separated subset of "
                "notes, knowledge, recordings (e.g. 'notes' or 'notes,knowledge')."
            ),
        ] = "all",
        knowledge_ids: Annotated[
            list[str] | None,
            Field(
                description="Only search these knowledge base ids (knowledge source only; omit = all knowledge bases)."
            ),
        ] = None,
        include_snippets: Annotated[
            bool,
            Field(description="Include a short matched snippet per result (default true; false omits 'snippet' to save tokens)."),
        ] = True,
    ) -> dict[str, Any]:
        """Search notes, knowledge bases (semantic + keyword) and recordings in parallel.

        Returns one unified list of results sorted by round-robin across sources, each with
        {kind: "note"|"knowledge_chunk"|"recording", id, title, snippet, score?, url,
        knowledge_id?, file_id?, updated_at?}. Each source reports its own timing/count/error
        in `source_status`; a failing source does not fail the whole search."""
        if not query or not query.strip():
            raise ValueError("query must not be empty")
        query = query.strip()
        top_k = max(1, min(int(top_k), 50))
        per_source = top_k if max_per_source is None else max(1, min(int(max_per_source), 50))
        per_source = min(per_source, top_k)
        selected = _parse_sources(sources)

        coros: dict[str, Any] = {}
        if "notes" in selected:
            coros["notes"] = _notes_leg(client, query, per_source, include_snippets)
        if "knowledge" in selected:
            coros["knowledge"] = _knowledge_leg(
                client, query, per_source, knowledge_ids, include_snippets
            )
        if "recordings" in selected:
            coros["recordings"] = _recordings_leg(
                client, query, per_source, include_snippets
            )

        names = list(coros.keys())
        gathered = await asyncio.gather(*(_timed(coros[n]) for n in names))

        per_source_items: dict[str, list[dict[str, Any]]] = {}
        source_status: dict[str, Any] = {}
        for name, (value, error, ms) in zip(names, gathered):
            if error:
                source_status[name] = {"ms": ms, "count": 0, "error": error}
                per_source_items[name] = []
                continue
            if name == "knowledge":
                items, detail = value
                per_source_items[name] = items
                source_status[name] = {
                    "ms": ms,
                    "count": len(items),
                    "detail": detail,
                }
            elif name == "notes":
                items, total = value
                per_source_items[name] = items
                source_status[name] = {"ms": ms, "count": len(items), "total": total}
            else:
                items = value
                per_source_items[name] = items
                source_status[name] = {"ms": ms, "count": len(items)}

        merged: list[dict[str, Any]] = []
        rank = 0
        while len(merged) < top_k:
            progressed = False
            for name in names:
                items = per_source_items.get(name) or []
                if rank < len(items):
                    merged.append(items[rank])
                    progressed = True
                    if len(merged) >= top_k:
                        break
            if not progressed:
                break
            rank += 1

        return {
            "query": query,
            "top_k": top_k,
            "max_per_source": per_source,
            "sources_requested": selected,
            "count": len(merged),
            "results": merged,
            "source_status": source_status,
        }

    @mcp.tool()
    async def capture(
        text: Annotated[str, Field(description="Text / markdown content to save (required, non-empty).")],
        title: Annotated[
            str | None,
            Field(
                description="Optional title. For target='note' default = first non-empty line (max 30 chars); "
                "for target='knowledge' it becomes the file name (<title>.md) when given."
            ),
        ] = None,
        target: Annotated[
            str,
            Field(
                description="Where to save: 'note' (default, markdown note) or 'knowledge' (new file in a "
                "knowledge base, processed + indexed for search)."
            ),
        ] = "note",
        knowledge_id: Annotated[
            str | None,
            Field(description="Target knowledge base id; required when target='knowledge'."),
        ] = None,
        directory_id: Annotated[
            str | None,
            Field(description="Directory id inside the knowledge base (target='knowledge' only); null/omit = root."),
        ] = None,
        tags: Annotated[
            list[str] | str | None,
            Field(
                description="Optional tags (list of strings or comma/pipe separated string). For target='note' "
                "they go into note.meta.tags AND become real note tags; knowledge files have no tags "
                "(ignored, response has tags_supported=false)."
            ),
        ] = None,
        source: Annotated[
            str | None,
            Field(
                description="Optional origin label (e.g. 'chat', 'alma', a URL). Stored in note.meta.source "
                "for target='note'; echoed in the response."
            ),
        ] = None,
        wait_seconds: WaitSeconds = 30,
    ) -> dict[str, Any]:
        """One-call capture: save a piece of text as a markdown note OR as a knowledge-base file.

        target='note' creates a note (returns note id + url; tags stored in meta.tags and as note
        tags). target='knowledge' requires knowledge_id: creates a file, attaches it to the knowledge
        base, waits for indexing (wait_seconds) and returns file_id + url."""
        tag_list = _split_tags(tags)
        return await _capture_text(
            client,
            text,
            title=title,
            target=target,
            knowledge_id=knowledge_id,
            directory_id=directory_id,
            tags=tag_list,
            source=source,
            wait_seconds=wait_seconds,
        )

    @mcp.tool()
    async def capture_url(
        url: Annotated[
            str,
            Field(description="http:// or https:// URL of the web page to fetch and save."),
        ],
        title: Annotated[
            str | None,
            Field(description="Optional title (note title, or file name for target='knowledge'); default derives it from the page text."),
        ] = None,
        target: Annotated[
            str,
            Field(description="Where to save the fetched text: 'note' (default) or 'knowledge' (requires knowledge_id)."),
        ] = "note",
        knowledge_id: Annotated[
            str | None,
            Field(description="Target knowledge base id; required when target='knowledge'."),
        ] = None,
        directory_id: Annotated[
            str | None,
            Field(description="Directory id inside the knowledge base (target='knowledge' only); null/omit = root."),
        ] = None,
        tags: Annotated[
            list[str] | str | None,
            Field(description="Optional tags (same rules as capture: stored for notes, ignored for knowledge files)."),
        ] = None,
        source: Annotated[
            str | None,
            Field(description="Optional origin label stored in note.meta.source (default 'url')."),
        ] = "url",
        wait_seconds: WaitSeconds = 30,
    ) -> dict[str, Any]:
        """Fetch a web page's text (via open-webui's SSRF-safe URL loader) and save it as a note or knowledge file.

        Uses POST /api/v1/retrieval/process/url?process=false (no vector collection side effect).
        Returns the capture result plus fetch_type and source_url."""
        u = (url or "").strip()
        if not re.match(r"^https?://", u, re.IGNORECASE):
            raise ValueError("url must start with http:// or https://")
        res = await client.post(
            "/api/v1/retrieval/process/url",
            params={"process": "false"},
            json={"url": u},
            timeout=120.0,
        )
        res = res if isinstance(res, dict) else {}
        content = res.get("content")
        file_obj = res.get("file") if isinstance(res.get("file"), dict) else None
        file_id_created = file_obj.get("id") if file_obj else None
        if not content and file_obj:
            data = file_obj.get("data") if isinstance(file_obj.get("data"), dict) else {}
            content = data.get("content")
        if not isinstance(content, str) or not content.strip():
            msg = f"could not extract text from {u}"
            if file_id_created:
                msg += f" (open-webui saved it as file {file_id_created}; use read_file_content)"
            raise ValueError(msg)
        tag_list = _split_tags(tags)
        out = await _capture_text(
            client,
            content,
            title=title,
            target=target,
            knowledge_id=knowledge_id,
            directory_id=directory_id,
            tags=tag_list,
            source=source,
            source_url=u,
            wait_seconds=wait_seconds,
        )
        out["fetch_type"] = res.get("type")
        return out

    @mcp.tool()
    async def capture_audio(
        content_base64: Annotated[
            str,
            Field(
                description="Base64 of the audio bytes, passed inline (wav/mp3/m4a/ogg/flac; a leading "
                "data:audio/...;base64, prefix, line breaks and missing '=' padding are tolerated)."
            ),
        ],
        title: Annotated[
            str | None,
            Field(description="Optional title for the saved note / knowledge file; default derives it from the transcript."),
        ] = None,
        target: Annotated[
            str,
            Field(description="Where to save the transcript: 'note' (default) or 'knowledge' (requires knowledge_id)."),
        ] = "note",
        knowledge_id: Annotated[
            str | None,
            Field(description="Target knowledge base id; required when target='knowledge'."),
        ] = None,
        directory_id: Annotated[
            str | None,
            Field(description="Directory id inside the knowledge base (target='knowledge' only); null/omit = root."),
        ] = None,
        tags: Annotated[
            list[str] | str | None,
            Field(description="Optional tags (same rules as capture: stored for notes, ignored for knowledge files)."),
        ] = None,
        source: Annotated[
            str | None,
            Field(description="Optional origin label stored in note.meta.source (e.g. 'voice', 'meeting')."),
        ] = None,
        filename: Annotated[
            str | None,
            Field(description="Audio file name WITH extension, e.g. memo.wav (controls the audio MIME type); default audio.wav."),
        ] = None,
        language: Annotated[
            str | None,
            Field(description="Optional spoken language hint (e.g. zh, en); default auto."),
        ] = None,
        timeout_seconds: Annotated[
            int | None,
            Field(description="Client-side wait for the STT call in seconds; default 240 (ASR cold-starts in ~50s)."),
        ] = None,
        wait_seconds: WaitSeconds = 30,
    ) -> dict[str, Any]:
        """Transcribe an inline base64 audio clip, then save the transcript as a note or knowledge file.

        Returns the capture result plus `transcription` (full text) and `audio` metadata."""
        tag_list = _split_tags(tags)
        tr = await transcribe_audio(
            client,
            settings,
            content_base64,
            filename=filename,
            language=language,
            timeout_seconds=timeout_seconds,
        )
        text = tr.get("text")
        if not isinstance(text, str) or not text.strip():
            raise ValueError("transcription returned empty text")
        out = await _capture_text(
            client,
            text,
            title=title,
            target=target,
            knowledge_id=knowledge_id,
            directory_id=directory_id,
            tags=tag_list,
            source=source,
            wait_seconds=wait_seconds,
        )
        out["transcription"] = text
        out["audio"] = {
            "filename": tr.get("filename"),
            "size": tr.get("size"),
            "language": tr.get("language"),
            "timeout_seconds": tr.get("timeout_seconds"),
        }
        return out

    @mcp.tool()
    async def list_recent(
        limit: Annotated[int, Field(description="Max items to return overall, 1..100 (default 20).")] = 20,
        kinds: Annotated[
            str,
            Field(
                description="Kinds to include as a comma/pipe separated list: note, knowledge_file, recording "
                "(default all three), or 'all'."
            ),
        ] = "note|knowledge_file|recording",
    ) -> dict[str, Any]:
        """Most recently created/updated notes, knowledge files and recordings, newest first.

        Each item has kind/id/title/url/created_at/updated_at. Useful for 'what did I note
        recently?'. Per-kind failures are reported in `errors` without failing the whole call."""
        limit = max(1, min(int(limit), 100))
        raw = (kinds or "").strip().lower()
        if raw in ("", "all"):
            selected = list(_ALL_RECENT_KINDS)
        else:
            alias = {
                "note": "note",
                "notes": "note",
                "knowledge_file": "knowledge_file",
                "knowledge_files": "knowledge_file",
                "knowledge": "knowledge_file",
                "recording": "recording",
                "recordings": "recording",
            }
            selected = []
            for part in _split_list(raw):
                if part == "all":
                    selected = list(_ALL_RECENT_KINDS)
                    break
                k = alias.get(part)
                if not k:
                    raise ValueError(
                        "kinds must be 'all' or a comma/pipe separated list of: note, knowledge_file, recording"
                    )
                if k not in selected:
                    selected.append(k)
            if not selected:
                raise ValueError(
                    "kinds must be 'all' or a comma/pipe separated list of: note, knowledge_file, recording"
                )

        async def notes_leg() -> list[dict[str, Any]]:
            rows = await client.get("/api/v1/notes/", params={"page": 1})
            rows = rows if isinstance(rows, list) else (rows or {}).get("items", [])
            out: list[dict[str, Any]] = []
            for n in (rows or [])[:limit]:
                if not isinstance(n, dict):
                    continue
                summary = _note_summary(client, n, 120)
                out.append(
                    {
                        "kind": "note",
                        "id": summary["id"],
                        "title": summary["title"],
                        "preview": summary["preview"],
                        "url": summary["url"],
                        "tags": summary["tags"],
                        "created_at": summary["created_at"],
                        "updated_at": summary["updated_at"],
                    }
                )
            return out

        async def knowledge_leg() -> list[dict[str, Any]]:
            kbs = await _all_kbs(client)
            sem = asyncio.Semaphore(5)
            collected: list[dict[str, Any]] = []

            async def one(kb: dict[str, Any]) -> None:
                kb_id = kb.get("id")
                if not kb_id:
                    return
                async with sem:
                    try:
                        res = await client.get(
                            f"/api/v1/knowledge/{kb_id}/files",
                            params={
                                "page": 1,
                                "limit": min(limit, 50),
                                "order_by": "updated_at",
                                "direction": "desc",
                            },
                        )
                    except Exception:
                        return
                for it in (res or {}).get("items") or []:
                    if not isinstance(it, dict):
                        continue
                    file_id = it.get("id") or it.get("file_id")
                    meta = it.get("meta") or {}
                    collected.append(
                        {
                            "kind": "knowledge_file",
                            "id": file_id,
                            "file_id": file_id,
                            "title": it.get("filename") or meta.get("name"),
                            "filename": it.get("filename") or meta.get("name"),
                            "knowledge_id": kb_id,
                            "knowledge_name": kb.get("name"),
                            "url": _kb_url(client, kb_id),
                            "content_url": client.ui_url(f"/api/v1/files/{file_id}/content")
                            if file_id
                            else None,
                            "created_at": it.get("created_at"),
                            "updated_at": it.get("updated_at"),
                        }
                    )

            await asyncio.gather(*(one(kb) for kb in kbs))
            collected.sort(key=lambda r: _ts_key(r.get("updated_at")), reverse=True)
            return collected[:limit]

        async def recordings_leg() -> list[dict[str, Any]]:
            rows = await client.get("/api/v1/recordings/")
            out: list[dict[str, Any]] = []
            for r in (rows or [])[:limit]:
                if not isinstance(r, dict):
                    continue
                item: dict[str, Any] = {
                    "kind": "recording",
                    "id": r.get("id"),
                    "title": r.get("title"),
                    "state": r.get("state"),
                    "duration": r.get("duration"),
                    "url": client.ui_url(f"/notes/recordings?id={r.get('id')}"),
                    "note_id": r.get("note_id"),
                    "created_at": r.get("created_at"),
                    "updated_at": r.get("updated_at"),
                }
                if r.get("note_id"):
                    item["note_url"] = _note_url(client, r.get("note_id"))
                out.append(item)
            return out

        legs = {
            "note": notes_leg,
            "knowledge_file": knowledge_leg,
            "recording": recordings_leg,
        }
        names = [k for k in _ALL_RECENT_KINDS if k in selected]
        gathered = await asyncio.gather(*(_timed(legs[n]()) for n in names))
        items: list[dict[str, Any]] = []
        errors: dict[str, str] = {}
        per_kind: dict[str, int] = {}
        for name, (value, error, _ms) in zip(names, gathered):
            if error:
                errors[name] = error
                per_kind[name] = 0
                continue
            rows = value or []
            per_kind[name] = len(rows)
            items.extend(rows)
        items.sort(
            key=lambda r: _ts_key(r.get("updated_at") or r.get("created_at")), reverse=True
        )
        items = items[:limit]
        out: dict[str, Any] = {
            "limit": limit,
            "kinds": names,
            "count": len(items),
            "items": items,
            "per_kind": per_kind,
        }
        if errors:
            out["errors"] = errors
        return out

    @mcp.tool()
    async def get_overview() -> dict[str, Any]:
        """One-call overview of the whole knowledge base: all knowledge bases with file counts and
        last update, total notes count + latest note, recordings count + latest recording.
        Per-section failures are reported in `errors` instead of failing the call."""
        import time as _time

        async def knowledge_section() -> dict[str, Any]:
            kbs = await _all_kbs(client)
            bases = [
                {
                    "id": kb.get("id"),
                    "name": kb.get("name"),
                    "file_count": kb.get("file_count"),
                    "updated_at": kb.get("updated_at"),
                    "created_at": kb.get("created_at"),
                    "url": _kb_url(client, kb.get("id")),
                }
                for kb in kbs
            ]
            return {
                "count": len(bases),
                "total_files": sum(int(b.get("file_count") or 0) for b in bases),
                "bases": bases,
            }

        async def notes_section() -> dict[str, Any]:
            res = await client.get("/api/v1/notes/search", params={"page": 1})
            if isinstance(res, dict):
                rows = res.get("items") or []
                total = int(res.get("total", len(rows)) or 0)
            else:
                rows = res or []
                total = len(rows)
            latest = None
            if rows and isinstance(rows[0], dict):
                n = rows[0]
                latest = {
                    "id": n.get("id"),
                    "title": n.get("title"),
                    "url": _note_url(client, n.get("id")),
                    "updated_at": n.get("updated_at"),
                    "created_at": n.get("created_at"),
                }
            return {"count": total, "latest": latest}

        async def recordings_section() -> dict[str, Any]:
            rows = await client.get("/api/v1/recordings/")
            rows = [r for r in (rows or []) if isinstance(r, dict)]
            latest = None
            if rows:
                r = rows[0]
                latest = {
                    "id": r.get("id"),
                    "title": r.get("title"),
                    "state": r.get("state"),
                    "url": client.ui_url(f"/notes/recordings?id={r.get('id')}"),
                    "created_at": r.get("created_at"),
                    "updated_at": r.get("updated_at"),
                }
            return {
                "count": len(rows),
                "capped": len(rows) >= 50,
                "latest": latest,
            }

        sections = {
            "knowledge": knowledge_section,
            "notes": notes_section,
            "recordings": recordings_section,
        }
        gathered = await asyncio.gather(*(_timed(fn()) for fn in sections.values()))
        out: dict[str, Any] = {
            "knowledge": None,
            "notes": None,
            "recordings": None,
            "totals": {},
            "errors": {},
            "generated_at": int(_time.time()),
        }
        for name, (value, error, _ms) in zip(sections.keys(), gathered):
            if error:
                out["errors"][name] = error
                continue
            out[name] = value
        knowledge = out.get("knowledge") or {}
        notes = out.get("notes") or {}
        recordings = out.get("recordings") or {}
        out["totals"] = {
            "knowledge_bases": knowledge.get("count"),
            "knowledge_files": knowledge.get("total_files"),
            "notes": notes.get("count"),
            "recordings": recordings.get("count"),
        }
        if not out["errors"]:
            out.pop("errors")
        return out
