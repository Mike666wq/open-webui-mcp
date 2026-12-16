from __future__ import annotations

from typing import Any

from .common import trim_text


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
    async def read_file_content(file_id: str, max_chars: int = 100000) -> dict[str, Any]:
        """Read the extracted text content of a file."""
        res = await client.get(f"/api/v1/files/{file_id}/data/content")
        content = res.get("content") if isinstance(res, dict) else str(res or "")
        content, truncated = trim_text(content or "", max(1, int(max_chars)))
        meta = await client.get(f"/api/v1/files/{file_id}")
        return {
            "file_id": file_id,
            "filename": (meta or {}).get("filename"),
            "content": content,
            "length": len(content),
            "truncated": truncated,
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
