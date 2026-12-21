from __future__ import annotations

import asyncio
import math
import mimetypes
import time
import uuid
from typing import Annotated, Any

from pydantic import Field

from .common import decode_base64_payload, trim_text

_JOB_STATES = ("queued", "running", "completed", "failed")


def _job_status(payload: dict[str, Any]) -> str:
    status = str(payload.get("status") or "").lower()
    if status not in _JOB_STATES:
        raise ValueError(
            "UNSUPPORTED_JOB_STATUS: missing or invalid backend task status. Stop polling and check backend compatibility."
        )
    return status


KnowledgeId = Annotated[str, Field(description="Knowledge base id (from list_knowledge_bases).")]
DirectoryId = Annotated[
    str | None,
    Field(
        description="Directory id inside the knowledge base. Omit (null) = all files; "
        "empty string '' = the knowledge base root only."
    ),
]
WaitSeconds = Annotated[
    int,
    Field(
        description="Seconds to poll until open-webui finishes indexing the file (0 = return immediately "
        "with indexed=false). Default 30."
    ),
]


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _semantic_score(metadata: dict[str, Any] | None, distance: Any) -> float | None:
    # Hybrid retrieval also puts relevance in distances. Only invert legacy distances.
    data = metadata if isinstance(metadata, dict) else {}
    score = _finite_number(data.get("score"))
    if score is not None:
        return round(score, 4)
    dist = _finite_number(distance)
    return round(1.0 - dist, 4) if dist is not None else None


def _kb_url(client, kb_id: str) -> str:
    return client.ui_url(f"/workspace/knowledge/{kb_id}")


def _kb_summary(client, kb: dict[str, Any]) -> dict[str, Any]:
    kb_id = kb.get("id")
    return {
        "id": kb_id,
        "name": kb.get("name"),
        "description": kb.get("description"),
        "user_id": kb.get("user_id"),
        "file_count": kb.get("file_count"),
        "meta": kb.get("meta"),
        "write_access": kb.get("write_access"),
        "created_at": kb.get("created_at"),
        "updated_at": kb.get("updated_at"),
        "url": _kb_url(client, kb_id),
    }


def _file_item(client, kb_id: str, item: dict[str, Any]) -> dict[str, Any]:
    meta = item.get("meta") or {}
    data = item.get("data") or {}
    file_id = item.get("id")
    raw_index = item.get("index_state", meta.get("index_state"))
    if isinstance(raw_index, dict):
        index_state = raw_index.get("state") or raw_index.get("status")
    else:
        index_state = raw_index
    return {
        "file_id": file_id,
        "filename": item.get("filename") or meta.get("name"),
        "size": meta.get("size"),
        "content_type": meta.get("content_type"),
        "status": index_state or meta.get("status") or data.get("status"),
        "index_state": index_state,
        "directory_id": item.get("directory_id"),
        "directory_path": item.get("directory_path"),
        "has_original": item.get("has_original"),
        "created_at": item.get("created_at"),
        "updated_at": item.get("updated_at"),
        "knowledge_url": _kb_url(client, kb_id),
        "content_url": client.ui_url(f"/api/v1/files/{file_id}/content"),
    }


async def _wait_for_index(
    client, knowledge_id: str, file_id: str, timeout_seconds: float
) -> dict[str, Any]:
    """Poll the file until its indexing state for this KB settles."""
    if timeout_seconds <= 0:
        return {"file_id": file_id, "indexed": False, "state": "unchecked"}
    deadline = time.monotonic() + timeout_seconds
    while True:
        f = await client.get(f"/api/v1/files/{file_id}")
        meta = (f or {}).get("meta") or {}
        data = (f or {}).get("data") or {}
        index_state = (meta.get("index_state") or {}).get(knowledge_id)
        state = None
        error = None
        if isinstance(index_state, dict):
            state = index_state.get("state")
            error = index_state.get("error")
        if not state:
            # Upload processing marks data.status completed, but only knowledge
            # indexing sets meta.status + meta.collection_name to the KB id.
            meta_status = meta.get("status")
            if meta_status == "completed" and meta.get("collection_name") == knowledge_id:
                state = "completed"
            elif meta_status == "failed":
                state = "failed"
                error = meta.get("error")
        if state in ("completed", "complete"):
            return {"file_id": file_id, "indexed": True, "state": state}
        if state in ("failed", "error"):
            raise ValueError(f"open-webui indexing failed for file {file_id}: {error}")
        if time.monotonic() >= deadline:
            return {"file_id": file_id, "indexed": False, "state": state or "indexing"}
        await asyncio.sleep(0.3)


async def _upload_file_bytes(
    client, filename: str, content: bytes, content_type: str, process: bool
) -> dict[str, Any]:
    uploaded = await client.post(
        "/api/v1/files/",
        params={
            "process": "true" if process else "false",
            "process_in_background": "false",
        },
        files={"file": (filename, content, content_type)},
        timeout=180.0,
    )
    if not isinstance(uploaded, dict) or not uploaded.get("id"):
        raise ValueError(f"open-webui upload returned no file id: {uploaded!r}")
    return uploaded


async def _kb_files_all_with_dirs(
    client, knowledge_id: str
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], bool]:
    """Page all KB files once, also capturing directory trees from the first response."""
    items: list[dict[str, Any]] = []
    directories: list[dict[str, Any]] = []
    has_directories_key = False
    page = 1
    while True:
        res = await client.get(
            f"/api/v1/knowledge/{knowledge_id}/files",
            params={"page": page, "limit": 100},
        )
        batch = res.get("items") or []
        if page == 1 and isinstance(res, dict) and "directories" in res:
            has_directories_key = True
            directories = res.get("directories") or []
        items.extend(batch)
        total = res.get("total")
        if not batch or len(items) >= int(total or 0):
            break
        page += 1
        if page > 100:
            break
    return items, directories, has_directories_key


async def _kb_files_all(client, knowledge_id: str) -> list[dict[str, Any]]:
    items, _directories, _has = await _kb_files_all_with_dirs(client, knowledge_id)
    return items


def _directory_list(directories: list[dict[str, Any]], client, knowledge_id: str) -> list[dict[str, Any]]:
    by_id = {d["id"]: d for d in directories if d.get("id")}

    def path_of(d: dict[str, Any]) -> str:
        parts = [d.get("name") or ""]
        seen = {d.get("id")}
        parent = d.get("parent_id")
        while parent and parent in by_id and parent not in seen:
            seen.add(parent)
            p = by_id[parent]
            parts.append(p.get("name") or "")
            parent = p.get("parent_id")
        return "/".join(reversed(parts))

    return [
        {
            "id": d.get("id"),
            "name": d.get("name"),
            "parent_id": d.get("parent_id"),
            "path": path_of(d),
            "created_at": d.get("created_at"),
            "updated_at": d.get("updated_at"),
            "knowledge_url": _kb_url(client, knowledge_id),
        }
        for d in directories
    ]


def register(mcp, client) -> None:
    @mcp.tool()
    async def list_knowledge_bases(
        query: Annotated[
            str | None,
            Field(description="Optional name/description search; omit to list all knowledge bases."),
        ] = None,
        page: Annotated[int, Field(description="1-based page number (default 1).")] = 1,
    ) -> dict[str, Any]:
        """List knowledge bases (paged). Optional `query` does a name/description search.
        Returns items[] with id/name/file_count/url, plus total and page."""
        if query:
            res = await client.get(
                "/api/v1/knowledge/search", params={"query": query, "page": page}
            )
        else:
            res = await client.get("/api/v1/knowledge/", params={"page": page})
        if isinstance(res, list):
            return {"items": [_kb_summary(client, kb) for kb in res], "total": len(res), "page": page}
        items = res.get("items") or []
        return {
            "items": [_kb_summary(client, kb) for kb in items],
            "total": res.get("total", len(items)),
            "page": page,
        }

    @mcp.tool()
    async def get_knowledge(knowledge_id: KnowledgeId) -> dict[str, Any]:
        """Get one knowledge base with its file list (metadata only, no file contents)."""
        kb = await client.get(f"/api/v1/knowledge/{knowledge_id}")
        summary = _kb_summary(client, kb)
        files = kb.get("files") or []
        out_files = []
        for f in files:
            if not isinstance(f, dict):
                continue
            meta = f.get("meta") or {}
            file_id = f.get("id")
            out_files.append(
                {
                    "file_id": file_id,
                    "filename": meta.get("name") or f.get("filename"),
                    "size": meta.get("size"),
                    "content_type": meta.get("content_type"),
                    "status": meta.get("status"),
                    "created_at": f.get("created_at"),
                    "updated_at": f.get("updated_at"),
                    "content_url": client.ui_url(f"/api/v1/files/{file_id}/content"),
                }
            )
        summary["files"] = out_files
        summary["file_list_total"] = len(out_files)
        return summary

    @mcp.tool()
    async def create_knowledge(
        name: Annotated[str, Field(description="Display name of the new knowledge base.")],
        description: Annotated[str, Field(description="Optional description.")] = "",
    ) -> dict[str, Any]:
        """Create a knowledge base. Returns the new knowledge base with its id and UI url."""
        if not name.strip():
            raise ValueError("name must not be empty")
        kb = await client.post(
            "/api/v1/knowledge/create",
            json={"name": name, "description": description or ""},
        )
        return _kb_summary(client, kb)

    @mcp.tool()
    async def update_knowledge(
        knowledge_id: KnowledgeId,
        name: Annotated[
            str | None, Field(description="New name; omit to keep the current name.")
        ] = None,
        description: Annotated[
            str | None, Field(description="New description; omit to keep the current one.")
        ] = None,
    ) -> dict[str, Any]:
        """Rename or re-describe a knowledge base (keeps whichever field you omit)."""
        if name is None and description is None:
            raise ValueError("provide at least one of name, description")
        current = await client.get(f"/api/v1/knowledge/{knowledge_id}")
        body = {
            "name": name if name is not None else current.get("name"),
            "description": description if description is not None else (current.get("description") or ""),
        }
        kb = await client.post(f"/api/v1/knowledge/{knowledge_id}/update", json=body)
        return _kb_summary(client, kb)

    @mcp.tool()
    async def delete_knowledge(
        knowledge_id: KnowledgeId,
        permanent: Annotated[
            bool,
            Field(description="false (default) = move to recycle bin (7 days); true = purge immediately."),
        ] = False,
        confirm_shared: Annotated[
            bool,
            Field(description="Must be true to delete a knowledge base shared with other users."),
        ] = False,
    ) -> dict[str, Any]:
        """Delete a knowledge base. By default it goes to the recycle bin (7 days);
        permanent=true purges it immediately."""
        await client.delete(
            f"/api/v1/knowledge/{knowledge_id}/delete",
            params={"confirm_shared": str(confirm_shared).lower()},
        )
        result: dict[str, Any] = {
            "id": knowledge_id,
            "deleted": True,
            "permanent": False,
            "recycle_bin": True,
        }
        if permanent:
            purge = await client.post(
                "/api/v1/resources/delete",
                json={
                    "ids": [knowledge_id],
                    "type": "knowledge",
                    "permanent": True,
                    "confirm_shared": confirm_shared,
                },
            )
            result["permanent"] = True
            result["purge"] = purge
        return result

    @mcp.tool()
    async def reindex_knowledge(
        knowledge_id: KnowledgeId,
        file_ids: Annotated[list[str] | None, Field(description="File ids are trimmed. Empty lists and blank ids are rejected. Omit only when all_files=true.")] = None,
        all_files: Annotated[bool, Field(description="Explicitly queue every file in this knowledge base.")] = False,
    ) -> dict[str, Any]:
        """Queue an asynchronous reindex job. Explicit ids never scan the whole base.

        Omit file_ids only with all_files=true. A queued response means accepted
        work, and completion must be checked with get_reindex_status.
        """
        if file_ids is None and not all_files:
            raise ValueError("all_files=true is required when file_ids is omitted")
        if file_ids is not None and not file_ids:
            raise ValueError("file_ids must contain at least one id when provided")
        if file_ids is not None and all_files:
            raise ValueError("file_ids and all_files are mutually exclusive")
        if file_ids is not None:
            file_ids = [file_id.strip() for file_id in file_ids]
            if any(not file_id for file_id in file_ids):
                raise ValueError("file_ids must not contain empty or whitespace-only ids")
        body: dict[str, Any] = {"all_files": True} if all_files else {"file_ids": file_ids}
        payload = await client.post(f"/api/v1/knowledge/{knowledge_id}/reindex-jobs", json=body, timeout=30.0)
        if not isinstance(payload, dict):
            raise ValueError("backend returned an invalid reindex job response")
        status = _job_status(payload)
        return {"job_id": payload.get("job_id"), "knowledge_id": payload.get("knowledge_id") or knowledge_id,
                "status": status, "total": int(payload.get("total") or 0),
                "completed": int(payload.get("completed") or 0), "failed": int(payload.get("failed") or 0)}

    @mcp.tool()
    async def get_reindex_status(knowledge_id: KnowledgeId, job_id: Annotated[str, Field(description="Reindex job id returned by reindex_knowledge.")]) -> dict[str, Any]:
        """Read asynchronous reindex progress without claiming queued work completed."""
        payload = await client.get(f"/api/v1/knowledge/{knowledge_id}/reindex-jobs/{job_id}", timeout=15.0)
        if not isinstance(payload, dict):
            raise ValueError("backend returned an invalid reindex status response")
        status = _job_status(payload)
        return {"job_id": payload.get("job_id") or job_id, "knowledge_id": payload.get("knowledge_id") or knowledge_id,
                "status": status, "total": int(payload.get("total") or 0),
                "completed": int(payload.get("completed") or 0), "failed": int(payload.get("failed") or 0)}

    @mcp.tool()
    async def get_knowledge_file_index_status(knowledge_id: KnowledgeId, file_id: Annotated[str, Field(description="File id inside the knowledge base.")]) -> dict[str, Any]:
        """Read nullable task status and independent file index_state without fetching content."""
        payload = await client.get(f"/api/v1/knowledge/{knowledge_id}/files/{file_id}/index-status", timeout=15.0)
        if not isinstance(payload, dict):
            raise ValueError("backend returned an invalid index status response")
        state = payload.get("index_state", payload.get("status", payload.get("state")))
        if isinstance(state, dict):
            state = state.get("state") or state.get("status")
        # Older responses may use job vocabulary for a file still awaiting completion.
        if state in ("queued", "running"):
            state = "pending"
        elif state not in ("pending", "completed", "failed", "unknown"):
            state = "unknown"
        status = payload.get("status")
        return {
            "knowledge_id": knowledge_id,
            "file_id": file_id,
            "status": status if status in _JOB_STATES else None,
            "index_state": state,
        }

    @mcp.tool()
    async def list_knowledge_files(
        knowledge_id: KnowledgeId,
        query: Annotated[
            str | None, Field(description="Optional filename substring filter.")
        ] = None,
        directory_id: DirectoryId = None,
        page: Annotated[int, Field(description="1-based page number (default 1).")] = 1,
        limit: Annotated[
            int, Field(description="Files per page, 1..200 (default 50).")
        ] = 50,
    ) -> dict[str, Any]:
        """List files in a knowledge base. `directory_id` = "" lists root only;
        omit it for all files. Returns files (metadata + file_id), directories and breadcrumbs."""
        params: dict[str, Any] = {
            "page": page,
            "limit": max(1, min(limit, 200)),
            "query": query,
            "include_content": "false",
        }
        if directory_id is not None:
            params["directory_id"] = directory_id
        res = await client.get(f"/api/v1/knowledge/{knowledge_id}/files", params=params)
        directories = res.get("directories") or []
        return {
            "knowledge_id": knowledge_id,
            "items": [_file_item(client, knowledge_id, it) for it in (res.get("items") or [])],
            "directories": _directory_list(directories, client, knowledge_id),
            "breadcrumbs": res.get("breadcrumbs") or [],
            "total": res.get("total", len(res.get("items") or [])),
            "page": page,
            "knowledge_url": _kb_url(client, knowledge_id),
        }

    @mcp.tool()
    async def add_file_to_knowledge(
        knowledge_id: KnowledgeId,
        file_id: Annotated[
            str,
            Field(description="Existing open-webui file id (from list_files or an earlier upload)."),
        ],
        directory_id: Annotated[
            str | None,
            Field(description="Directory id to place the file in; null/omit = knowledge base root."),
        ] = None,
        process: Annotated[
            bool, Field(description="Process + index the file after attaching (default true).")
        ] = True,
        wait_seconds: WaitSeconds = 30,
    ) -> dict[str, Any]:
        """Attach an existing open-webui file (by file_id) to a knowledge base and index it."""
        res = await client.post(
            f"/api/v1/knowledge/{knowledge_id}/file/add",
            json={
                "file_id": file_id,
                "directory_id": directory_id,
                "process": process,
            },
        )
        wait = (
            await _wait_for_index(client, knowledge_id, file_id, wait_seconds)
            if process
            else {"file_id": file_id, "indexed": False, "state": "not_processing"}
        )
        return {
            "knowledge_id": knowledge_id,
            "file_id": file_id,
            "directory_id": directory_id,
            **wait,
            "knowledge_url": _kb_url(client, knowledge_id),
            "result_name": res.get("name") if isinstance(res, dict) else None,
        }

    @mcp.tool()
    async def upload_file_to_knowledge(
        knowledge_id: KnowledgeId,
        filename: Annotated[
            str,
            Field(
                description="File name WITH extension, e.g. notes.md / lecture.pptx — the extension "
                "decides how open-webui processes the file."
            ),
        ],
        content_base64: Annotated[
            str,
            Field(
                description="Base64 of the raw file bytes, passed inline (a leading data:<mime>;base64, "
                "prefix, line breaks and missing '=' padding are tolerated). This is the only way to "
                "upload: nothing is read from the caller's machine or the server's disk."
            ),
        ],
        directory_id: Annotated[
            str | None,
            Field(description="Directory id to place the file in; null/omit = knowledge base root."),
        ] = None,
        wait_seconds: WaitSeconds = 30,
    ) -> dict[str, Any]:
        """Upload a new file into a knowledge base from inline base64 content, process it and index it.

        Works for any file type open-webui accepts (md/txt/pptx/docx/pdf/...). Returns file_id,
        size, indexed/state, knowledge_url and content_url. The file is processed on the server;
        the caller never needs a local path or a shared filesystem."""
        content = decode_base64_payload(content_base64)
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if filename.lower().endswith((".md", ".markdown")):
            content_type = "text/markdown"
        uploaded = await _upload_file_bytes(client, filename, content, content_type, process=True)
        file_id = uploaded["id"]
        await client.post(
            f"/api/v1/knowledge/{knowledge_id}/file/add",
            json={"file_id": file_id, "directory_id": directory_id, "process": True},
        )
        wait = await _wait_for_index(client, knowledge_id, file_id, wait_seconds)
        return {
            "knowledge_id": knowledge_id,
            "file_id": file_id,
            "filename": filename,
            "size": len(content),
            "directory_id": directory_id,
            **wait,
            "knowledge_url": _kb_url(client, knowledge_id),
            "content_url": client.ui_url(f"/api/v1/files/{file_id}/content"),
        }

    @mcp.tool()
    async def add_text_to_knowledge(
        knowledge_id: KnowledgeId,
        text: Annotated[str, Field(description="Plain text / markdown content (UTF-8) to store as a file.")],
        filename: Annotated[
            str | None,
            Field(description="Optional file name; default text-<random>.md. Add an extension to control the type."),
        ] = None,
        directory_id: Annotated[
            str | None,
            Field(description="Directory id to place the file in; null/omit = knowledge base root."),
        ] = None,
        wait_seconds: WaitSeconds = 30,
    ) -> dict[str, Any]:
        """Create a text note as a file and add it to a knowledge base (indexed for search)."""
        if not text or not text.strip():
            raise ValueError("text must not be empty")
        name = filename or f"text-{uuid.uuid4().hex[:8]}.md"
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
        return {
            "knowledge_id": knowledge_id,
            "file_id": file_id,
            "filename": name,
            "directory_id": directory_id,
            **wait,
            "knowledge_url": _kb_url(client, knowledge_id),
            "content_url": client.ui_url(f"/api/v1/files/{file_id}/content"),
        }

    @mcp.tool()
    async def remove_file_from_knowledge(
        knowledge_id: KnowledgeId,
        file_id: Annotated[str, Field(description="File id to detach from the knowledge base.")],
        confirm_shared: Annotated[
            bool, Field(description="Must be true when the file is shared to other users/knowledge bases.")
        ] = False,
    ) -> dict[str, Any]:
        """Detach a file from a knowledge base (the link goes to the recycle bin for 7 days)."""
        await client.post(
            f"/api/v1/knowledge/{knowledge_id}/file/remove",
            json={"file_id": file_id, "confirm_shared": confirm_shared},
        )
        return {
            "knowledge_id": knowledge_id,
            "file_id": file_id,
            "removed": True,
            "url": _kb_url(client, knowledge_id),
        }

    @mcp.tool()
    async def list_directories(knowledge_id: KnowledgeId) -> dict[str, Any]:
        """List all directories of a knowledge base with their full paths."""
        res = await client.get(
            f"/api/v1/knowledge/{knowledge_id}/files",
            params={"page": 1, "limit": 1},
        )
        directories = res.get("directories") or []
        return {
            "knowledge_id": knowledge_id,
            "directories": _directory_list(directories, client, knowledge_id),
            "url": _kb_url(client, knowledge_id),
        }

    @mcp.tool()
    async def create_directory(
        knowledge_id: KnowledgeId,
        name: Annotated[str, Field(description="Directory name.")],
        parent_id: Annotated[
            str | None, Field(description="Parent directory id; null/omit = knowledge base root.")
        ] = None,
    ) -> dict[str, Any]:
        """Create a directory inside a knowledge base (parent_id null = root)."""
        if not name.strip():
            raise ValueError("name must not be empty")
        d = await client.post(
            f"/api/v1/knowledge/{knowledge_id}/dirs/create",
            json={"name": name, "parent_id": parent_id},
        )
        return {
            "knowledge_id": knowledge_id,
            "directory": d,
            "url": _kb_url(client, knowledge_id),
        }

    @mcp.tool()
    async def rename_directory(
        knowledge_id: KnowledgeId,
        directory_id: Annotated[str, Field(description="Directory id to rename and/or move.")],
        name: Annotated[str | None, Field(description="New name; omit to keep the current name.")] = None,
        new_parent_id: Annotated[
            str | None,
            Field(description="New parent directory id; '' moves it to the root; omit to keep the current parent."),
        ] = None,
    ) -> dict[str, Any]:
        """Rename and/or move a directory. new_parent_id="" moves it to the root."""
        if name is None and new_parent_id is None:
            raise ValueError("provide name and/or new_parent_id")
        body: dict[str, Any] = {}
        if name is not None:
            body["name"] = name
        if new_parent_id is not None:
            body["parent_id"] = new_parent_id or None
        else:
            body["parent_id"] = "__unset__"
        d = await client.post(
            f"/api/v1/knowledge/{knowledge_id}/dirs/{directory_id}/update",
            json=body,
        )
        return {
            "knowledge_id": knowledge_id,
            "directory": d,
            "url": _kb_url(client, knowledge_id),
        }

    @mcp.tool()
    async def delete_directory(
        knowledge_id: KnowledgeId,
        directory_id: Annotated[str, Field(description="Directory id to delete.")],
        move_files: Annotated[
            bool,
            Field(
                description="true (default) = move contained files to the parent directory; "
                "false = recycle the contained files too."
            ),
        ] = True,
        confirm_shared: Annotated[
            bool, Field(description="Must be true when contained files are shared.")
        ] = False,
    ) -> dict[str, Any]:
        """Delete a directory. move_files=true (default) moves contained files to its parent;
        false recycles the contained files too."""
        res = await client.delete(
            f"/api/v1/knowledge/{knowledge_id}/dirs/{directory_id}/delete",
            params={
                "move_files": str(move_files).lower(),
                "confirm_shared": str(confirm_shared).lower(),
            },
        )
        return {
            "knowledge_id": knowledge_id,
            "directory_id": directory_id,
            "deleted": True,
            "move_files": move_files,
            "result": res,
            "url": _kb_url(client, knowledge_id),
        }

    @mcp.tool()
    async def move_files(
        knowledge_id: KnowledgeId,
        file_ids: Annotated[list[str], Field(description="File ids to move (one or more).")],
        directory_id: Annotated[
            str | None, Field(description="Target directory id; null/omit = knowledge base root.")
        ] = None,
    ) -> dict[str, Any]:
        """Move files into a directory (directory_id null = knowledge base root)."""
        if not file_ids:
            raise ValueError("file_ids must not be empty")
        moved: list[str] = []
        failed: list[dict[str, Any]] = []
        for fid in file_ids:
            try:
                await client.post(
                    f"/api/v1/knowledge/{knowledge_id}/file/move",
                    json={"file_id": fid, "directory_id": directory_id},
                )
                moved.append(fid)
            except Exception as exc:
                failed.append({"file_id": fid, "error": str(exc)})
        return {
            "knowledge_id": knowledge_id,
            "directory_id": directory_id,
            "moved": moved,
            "failed": failed,
        }

    @mcp.tool()
    async def search_knowledge(
        query: Annotated[str, Field(description="What to search for (natural language for semantic, phrase/substring for keyword).")],
        knowledge_ids: Annotated[
            list[str] | None,
            Field(description="Knowledge base ids to search. Omit together with collection to search all knowledge bases."),
        ] = None,
        collection: Annotated[
            str | None, Field(description="Single knowledge base id (alias for knowledge_ids=[id]).")
        ] = None,
        top_k: Annotated[int, Field(description="Results per page, 1..50 (default 5).")] = 5,
        hybrid: Annotated[
            bool | None,
            Field(description="Passed to open-webui's RAG query (overrides its default hybrid setting)."),
        ] = None,
        mode: Annotated[
            str,
            Field(description="semantic (default) | keyword | hybrid. keyword = substring/keyword search with line numbers; use grep_knowledge for regex/context."),
        ] = "semantic",
        file_ids: Annotated[
            list[str] | None, Field(description="Only return matches from these file ids.")
        ] = None,
        file_id: Annotated[str | None, Field(description="Single file id filter (alias for file_ids=[id]).")] = None,
        directory_id: Annotated[
            str | None,
            Field(description="Directory filter: omit = all; '' = root; a directory id = that directory plus subdirectories."),
        ] = None,
        filename_contains: Annotated[
            str | None, Field(description="Only return matches whose filename contains this substring (case-insensitive).")
        ] = None,
        offset: Annotated[
            int, Field(description="Result offset for paging; response returns has_more / next_offset.")
        ] = 0,
    ) -> dict[str, Any]:
        """Search knowledge bases: semantic RAG search, keyword/grep search, or both.

        mode="semantic": vector search (default). mode="keyword": server-side keyword /
        substring search (use grep_knowledge for regex / context lines). mode="hybrid":
        semantic results + keyword matches. Filter by file (file_id or file_ids=[...]),
        directory_id (omit = all; "" = root; includes subdirectories) and
        filename_contains (filename substring). top_k (1..50) is the page size; use offset
        to page through results. Semantic results include chunk_start_index (char offset of
        the chunk in the file), chunk_char_length and chunk_hash; keyword results include
        line_number/char_offset. If neither knowledge_ids nor collection is given, searches
        all knowledge bases."""
        if not query.strip():
            raise ValueError("query must not be empty")
        mode = (mode or "semantic").lower()
        if mode not in ("semantic", "keyword", "hybrid"):
            raise ValueError("mode must be one of: semantic, keyword, hybrid")
        if file_id and not file_ids:
            file_ids = [file_id]
        elif file_id and file_ids and file_id not in file_ids:
            file_ids = list(file_ids) + [file_id]
        top_k = max(1, min(int(top_k), 50))
        offset = max(0, int(offset))
        names: list[str]
        if knowledge_ids:
            names = list(knowledge_ids)
        elif collection:
            names = [collection]
        else:
            names = []
            page = 1
            while True:
                kb_res = await client.get("/api/v1/knowledge/", params={"page": page})
                batch = kb_res.get("items") or []
                names.extend(kb["id"] for kb in batch if kb.get("id"))
                if not batch or len(names) >= int(kb_res.get("total") or 0) or page >= 50:
                    break
                page += 1

        from .knowledge_read import grep_targets, kb_targets, targets_for_file_ids

        filtered = bool(file_ids or directory_id is not None or filename_contains)
        targets: list[dict[str, Any]] | None = None
        if mode in ("keyword", "hybrid") or filtered:
            if file_ids:
                targets = await targets_for_file_ids(
                    client, file_ids, names[0] if len(names) == 1 else None
                )
            else:
                groups = await asyncio.gather(
                    *(kb_targets(client, kb_id, directory_id) for kb_id in names)
                )
                targets = []
                for group in groups:
                    targets.extend(group)
            if directory_id is not None and file_ids:
                allowed = {
                    t["file_id"] for t in await kb_targets(client, names[0], directory_id)
                } if len(names) == 1 else None
                if allowed is not None:
                    targets = [t for t in targets if t["file_id"] in allowed]
            if filename_contains:
                needle = filename_contains.lower()
                targets = [
                    t for t in targets if needle in (t.get("filename") or "").lower()
                ]

        keyword_hits: list[dict[str, Any]] = []
        keyword_total = 0
        keyword_has_more = False
        keyword_next_offset: int | None = None
        if mode in ("keyword", "hybrid") and targets is not None:
            gr = await grep_targets(
                client,
                targets,
                query,
                context_lines=1,
                max_results=top_k if mode == "keyword" else top_k + offset + top_k,
                offset=offset if mode == "keyword" else 0,
            )
            keyword_total = int(gr.get("total_matches") or 0)
            keyword_has_more = bool(gr.get("has_more"))
            keyword_next_offset = gr.get("next_offset")
            for m in gr["matches"]:
                keyword_hits.append(
                    {
                        "text": m.get("context") or m.get("line"),
                        "line": m.get("line"),
                        "filename": m.get("filename"),
                        "file_id": m.get("file_id"),
                        "knowledge_id": m.get("knowledge_id") or (names[0] if len(names) == 1 else None),
                        "score": None,
                        "line_number": m.get("line_number"),
                        "char_offset": m.get("char_offset"),
                        "match_offset": m.get("match_offset"),
                        "match": m.get("match"),
                        "page": m.get("page"),
                        "version": m.get("version"),
                        "via": "keyword",
                        "url": _kb_url(client, m.get("knowledge_id")) if m.get("knowledge_id") else None,
                        "content_url": client.ui_url(f"/api/v1/files/{m.get('file_id')}/content")
                        if m.get("file_id") else None,
                    }
                )
        if mode == "keyword":
            page_hits = keyword_hits
            return {
                "query": query,
                "mode": "keyword",
                "collections": names,
                "top_k": top_k,
                "offset": offset,
                "total_matches": keyword_total,
                "count": len(page_hits),
                "has_more": keyword_has_more,
                "next_offset": keyword_next_offset,
                "results": page_hits,
            }
        if not names:
            return {
                "query": query,
                "mode": mode,
                "collections": [],
                "top_k": top_k,
                "offset": offset,
                "count": 0,
                "has_more": False,
                "results": [],
            }

        # Semantic request; over-fetch when filters are active (filtering is client-side).
        wanted = top_k + offset
        k_req = wanted * 3 if filtered else wanted
        k_req = max(1, min(k_req, 50))
        body: dict[str, Any] = {
            "collection_names": names,
            "query": query,
            "k": k_req,
        }
        if hybrid is not None:
            body["hybrid"] = hybrid
        res = await client.post("/api/v1/retrieval/query/collection", json=body, timeout=120.0)
        documents = res.get("documents") or []
        metadatas = res.get("metadatas") or []
        distances = res.get("distances") or []

        allowed_ids = {t["file_id"] for t in targets} if targets is not None else None
        needle = filename_contains.lower() if filename_contains else None
        sem_results: list[dict[str, Any]] = []
        for i, docs in enumerate(documents):
            docs = docs or []
            metas = (metadatas[i] if i < len(metadatas) else None) or []
            dists = (distances[i] if i < len(distances) else None) or []
            kb_id = names[i] if i < len(names) else None
            for j, doc in enumerate(docs):
                meta = metas[j] if j < len(metas) and isinstance(metas[j], dict) else {}
                dist = dists[j] if j < len(dists) else None
                file_id = meta.get("file_id")
                filename = (
                    meta.get("source")
                    or meta.get("name")
                    or meta.get("title")
                    or file_id
                )
                if allowed_ids is not None and file_id not in allowed_ids:
                    continue
                if needle and needle not in str(filename or "").lower():
                    continue
                score = _semantic_score(meta, dist)
                start_index = meta.get("start_index")
                sem_results.append(
                    {
                        "text": doc,
                        "filename": filename,
                        "file_id": file_id,
                        "knowledge_id": kb_id,
                        "score": score,
                        "distance": dist,
                        "chunk_start_index": start_index if isinstance(start_index, int) else None,
                        "chunk_char_length": len(doc) if isinstance(doc, str) else None,
                        "chunk_hash": meta.get("_chunk_hash"),
                        "via": "semantic",
                        "url": _kb_url(client, kb_id) if kb_id else None,
                        "content_url": client.ui_url(f"/api/v1/files/{file_id}/content") if file_id else None,
                    }
                )

        if mode == "semantic":
            page_results = sem_results[offset:offset + top_k]
            return {
                "query": query,
                "mode": "semantic",
                "collections": names,
                "top_k": top_k,
                "offset": offset,
                "count": len(page_results),
                "has_more": len(sem_results) > offset + top_k,
                "next_offset": offset + top_k if len(sem_results) > offset + top_k else None,
                "results": page_results,
            }

        # hybrid: semantic results first, then keyword hits not already covered.
        combined = sem_results + keyword_hits
        page_size = top_k * 2
        page_results = combined[offset:offset + page_size]
        keyword_more = keyword_total > len(keyword_hits)
        has_more = len(combined) > offset + page_size or keyword_more
        return {
            "query": query,
            "mode": "hybrid",
            "collections": names,
            "top_k": top_k,
            "offset": offset,
            "count": len(page_results),
            "has_more": has_more,
            "next_offset": offset + page_size if has_more else None,
            "results": page_results,
        }
