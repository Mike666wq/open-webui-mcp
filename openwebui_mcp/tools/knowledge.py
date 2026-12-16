from __future__ import annotations

import asyncio
import base64
import binascii
import mimetypes
import time
import uuid
from pathlib import Path
from typing import Any

from .common import trim_text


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
    return {
        "file_id": file_id,
        "filename": item.get("filename") or meta.get("name"),
        "size": meta.get("size"),
        "content_type": meta.get("content_type"),
        "status": meta.get("status") or data.get("status"),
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


async def _kb_files_all(client, knowledge_id: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    page = 1
    while True:
        res = await client.get(
            f"/api/v1/knowledge/{knowledge_id}/files",
            params={"page": page, "limit": 100},
        )
        batch = res.get("items") or []
        items.extend(batch)
        total = res.get("total")
        if not batch or len(items) >= int(total or 0):
            break
        page += 1
        if page > 100:
            break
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
    async def list_knowledge_bases(query: str | None = None, page: int = 1) -> dict[str, Any]:
        """List knowledge bases (paged). Optional `query` does a name/description search."""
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
    async def get_knowledge(knowledge_id: str) -> dict[str, Any]:
        """Get one knowledge base with its file list (metadata only)."""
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
    async def create_knowledge(name: str, description: str = "") -> dict[str, Any]:
        """Create a knowledge base. Returns the new knowledge base with its UI url."""
        if not name.strip():
            raise ValueError("name must not be empty")
        kb = await client.post(
            "/api/v1/knowledge/create",
            json={"name": name, "description": description or ""},
        )
        return _kb_summary(client, kb)

    @mcp.tool()
    async def update_knowledge(
        knowledge_id: str,
        name: str | None = None,
        description: str | None = None,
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
        knowledge_id: str, permanent: bool = False, confirm_shared: bool = False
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
        knowledge_id: str, file_ids: list[str] | None = None
    ) -> dict[str, Any]:
        """Re-index files of one knowledge base (optionally only the given file_ids)."""
        files = await _kb_files_all(client, knowledge_id)
        wanted = set(file_ids) if file_ids else None
        targets = [
            f.get("id") for f in files if wanted is None or f.get("id") in wanted
        ]
        reindexed: list[str] = []
        failed: list[dict[str, Any]] = []
        for fid in targets:
            try:
                await client.post(
                    f"/api/v1/knowledge/{knowledge_id}/file/update",
                    json={"file_id": fid},
                    timeout=180.0,
                )
                reindexed.append(fid)
            except Exception as exc:  # keep going, report per-file failure
                failed.append({"file_id": fid, "error": str(exc)})
        return {
            "knowledge_id": knowledge_id,
            "total": len(targets),
            "reindexed": reindexed,
            "failed": failed,
        }

    @mcp.tool()
    async def list_knowledge_files(
        knowledge_id: str,
        query: str | None = None,
        directory_id: str | None = None,
        page: int = 1,
        limit: int = 50,
    ) -> dict[str, Any]:
        """List files in a knowledge base. `directory_id` = "" lists root only;
        omit it for all files. Returns files, directories and breadcrumbs."""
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
        knowledge_id: str,
        file_id: str,
        directory_id: str | None = None,
        process: bool = True,
        wait_seconds: int = 30,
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
        knowledge_id: str,
        filename: str,
        directory_id: str | None = None,
        path: str | None = None,
        content_base64: str | None = None,
        wait_seconds: int = 30,
    ) -> dict[str, Any]:
        """Upload a new file (from a server-local `path` or base64 content) into a knowledge base,
        process it and index it."""
        if bool(path) == bool(content_base64):
            raise ValueError("provide exactly one of path or content_base64")
        if path:
            file_path = Path(path)
            if not file_path.is_file():
                raise ValueError(f"file not found: {path}")
            content = file_path.read_bytes()
            filename = filename or file_path.name
        else:
            try:
                content = base64.b64decode(content_base64, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("content_base64 is not valid base64") from None
        if not content:
            raise ValueError("file content is empty")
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
        knowledge_id: str,
        text: str,
        filename: str | None = None,
        directory_id: str | None = None,
        wait_seconds: int = 30,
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
        knowledge_id: str, file_id: str, confirm_shared: bool = False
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
    async def list_directories(knowledge_id: str) -> dict[str, Any]:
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
        knowledge_id: str, name: str, parent_id: str | None = None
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
        knowledge_id: str,
        directory_id: str,
        name: str | None = None,
        new_parent_id: str | None = None,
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
        knowledge_id: str,
        directory_id: str,
        move_files: bool = True,
        confirm_shared: bool = False,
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
        knowledge_id: str,
        file_ids: list[str],
        directory_id: str | None = None,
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
        query: str,
        knowledge_ids: list[str] | None = None,
        collection: str | None = None,
        top_k: int = 5,
        hybrid: bool | None = None,
    ) -> dict[str, Any]:
        """RAG search across knowledge bases. Returns chunks with filename, score and jump links.
        If neither knowledge_ids nor collection is given, searches all knowledge bases."""
        if not query.strip():
            raise ValueError("query must not be empty")
        top_k = max(1, min(int(top_k), 50))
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
        if not names:
            return {"query": query, "collections": [], "results": [], "count": 0}

        body: dict[str, Any] = {
            "collection_names": names,
            "query": query,
            "k": top_k,
        }
        if hybrid is not None:
            body["hybrid"] = hybrid
        res = await client.post("/api/v1/retrieval/query/collection", json=body, timeout=120.0)
        documents = res.get("documents") or []
        metadatas = res.get("metadatas") or []
        distances = res.get("distances") or []

        results: list[dict[str, Any]] = []
        for i, docs in enumerate(documents):
            docs = docs or []
            metas = (metadatas[i] if i < len(metadatas) else None) or []
            dists = (distances[i] if i < len(distances) else None) or []
            for j, doc in enumerate(docs):
                meta = metas[j] if j < len(metas) and isinstance(metas[j], dict) else {}
                dist = dists[j] if j < len(dists) else None
                kb_id = meta.get("collection_name") or (names[i] if i < len(names) else None)
                file_id = meta.get("file_id")
                filename = (
                    meta.get("source")
                    or meta.get("name")
                    or meta.get("title")
                    or file_id
                )
                score = None
                if isinstance(dist, (int, float)):
                    score = round(1.0 - float(dist), 4)
                results.append(
                    {
                        "text": doc,
                        "filename": filename,
                        "file_id": file_id,
                        "knowledge_id": kb_id,
                        "score": score,
                        "distance": dist,
                        "url": _kb_url(client, kb_id) if kb_id else None,
                        "content_url": client.ui_url(f"/api/v1/files/{file_id}/content") if file_id else None,
                    }
                )
        return {
            "query": query,
            "collections": names,
            "top_k": top_k,
            "count": len(results),
            "results": results,
        }
