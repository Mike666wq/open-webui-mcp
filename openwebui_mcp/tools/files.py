from __future__ import annotations

from typing import Any

from ..filetext import DEFAULT_READ_LIMIT, MAX_READ_LIMIT, extract_document


def _file_summary(client, f: dict[str, Any]) -> dict[str, Any]:
    meta = f.get("meta") or {}
    data = f.get("data") or {}
    file_id = f.get("id")
    return {
        "id": file_id,
        "filename": f.get("filename") or meta.get("name"),
        "size": meta.get("size"),
        "content_type": meta.get("content_type"),
        "status": meta.get("status") or data.get("status"),
        "created_at": f.get("created_at"),
        "updated_at": f.get("updated_at"),
        "content_url": client.ui_url(f"/api/v1/files/{file_id}/content"),
    }


def register(mcp, client) -> None:
    @mcp.tool()
    async def list_files(page: int = 1) -> dict[str, Any]:
        """List files in the open-webui file store (50 per page, metadata only)."""
        res = await client.get(
            "/api/v1/files/", params={"page": max(1, page), "content": "false"}
        )
        items = res.get("items") or []
        return {
            "items": [_file_summary(client, f) for f in items],
            "total": res.get("total", len(items)),
            "page": max(1, page),
        }

    @mcp.tool()
    async def read_file_content(
        file_id: str,
        offset: int = 0,
        limit: int | None = None,
        max_chars: int | None = None,
    ) -> dict[str, Any]:
        """Read a file's text content with offset/limit (cursor) pagination — list files /
        read file / read knowledge file content.

        Returns a slice plus total_length, has_more and next_offset; call again with
        offset=next_offset to continue (never pulls a whole large file at once).
        Supports plain text / markdown and server-side text extraction for pptx
        (slide-marked `--- slide N ---`), docx and pdf (`--- page N ---`); `pages` lists
        each slide/page char range. Unsupported binaries (zip/xlsx/images) raise
        "binary file not readable". `max_chars` is a legacy alias for limit.
        """
        offset = max(0, int(offset))
        if limit is None:
            limit = int(max_chars) if max_chars is not None else DEFAULT_READ_LIMIT
        limit = max(1, min(int(limit), MAX_READ_LIMIT))
        doc = await extract_document(client, file_id)
        total = doc.total_length
        content = doc.text[offset:offset + limit]
        end = offset + len(content)
        has_more = end < total
        return {
            "file_id": file_id,
            "filename": doc.filename,
            "kind": doc.kind,
            "content": content,
            "offset": offset,
            "length": len(content),
            "total_length": total,
            "has_more": has_more,
            "next_offset": end if has_more else None,
            "truncated": has_more,
            "pages": doc.page_spans_json(),
            "page": doc.page_at(offset) if offset < total else None,
            "content_url": client.ui_url(f"/api/v1/files/{file_id}/content"),
        }

    @mcp.tool()
    async def delete_file(file_id: str, permanent: bool = False) -> dict[str, Any]:
        """Delete a file. By default it goes to the recycle bin; permanent=true purges it."""
        res = await client.delete(f"/api/v1/files/{file_id}")
        out: dict[str, Any] = {
            "file_id": file_id,
            "deleted": True,
            "permanent": False,
            "recycle_bin": True,
            "result": res,
        }
        if permanent:
            out["purge"] = await client.post(
                "/api/v1/resources/delete",
                json={"ids": [file_id], "type": "file", "permanent": True},
            )
            out["permanent"] = True
        return out

    @mcp.tool()
    async def list_recycle_bin() -> dict[str, Any]:
        """List recycled resources (files, notes, knowledge bases...) awaiting purge."""
        rows = await client.get("/api/v1/resources/recycle-bin")
        items = []
        for r in rows or []:
            items.append(
                {
                    "id": r.get("id"),
                    "original_id": r.get("original_id"),
                    "type": r.get("type"),
                    "title": r.get("title"),
                    "size_bytes": r.get("size_bytes"),
                    "deleted_at": r.get("deleted_at"),
                    "expires_at": r.get("expires_at"),
                    "state": r.get("state"),
                    "restorable": r.get("restorable"),
                }
            )
        return {"items": items, "count": len(items)}

    @mcp.tool()
    async def restore_resource(resource_type: str, resource_id: str) -> dict[str, Any]:
        """Restore an item from the recycle bin. resource_type: file|note|knowledge|chat|share|knowledge_file|knowledge_directory."""
        res = await client.post(
            "/api/v1/resources/restore",
            json={"ids": [resource_id], "type": resource_type},
        )
        return {"resource_type": resource_type, "resource_id": resource_id, "result": res}

    @mcp.tool()
    async def purge_resource(
        resource_type: str,
        resource_id: str,
        confirm_shared: bool = False,
    ) -> dict[str, Any]:
        """Permanently delete a resource (also clears its recycle-bin entry)."""
        res = await client.post(
            "/api/v1/resources/delete",
            json={
                "ids": [resource_id],
                "type": resource_type,
                "permanent": True,
                "confirm_shared": confirm_shared,
            },
        )
        return {"resource_type": resource_type, "resource_id": resource_id, "result": res}
