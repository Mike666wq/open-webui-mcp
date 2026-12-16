from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from .common import trim_text


def _note_url(client, note_id: str) -> str:
    return client.ui_url(f"/notes/{note_id}")


def _note_md(data: Any) -> str:
    if isinstance(data, dict):
        content = data.get("content")
        if isinstance(content, dict) and isinstance(content.get("md"), str):
            return content["md"]
        if isinstance(data.get("md"), str):
            return data["md"]
    return ""


def _note_tags(note: dict[str, Any]) -> list[str]:
    tags = note.get("tags") or []
    out: list[str] = []
    for t in tags:
        if isinstance(t, dict):
            name = t.get("name")
        else:
            name = t
        if name:
            out.append(str(name))
    return out


def _note_summary(client, note: dict[str, Any], preview_chars: int = 300) -> dict[str, Any]:
    md = _note_md(note.get("data"))
    preview, truncated = trim_text(md, preview_chars)
    return {
        "id": note.get("id"),
        "title": note.get("title"),
        "preview": preview,
        "preview_truncated": truncated,
        "tags": _note_tags(note),
        "is_pinned": note.get("is_pinned"),
        "folder_id": note.get("folder_id"),
        "write_access": note.get("write_access"),
        "created_at": note.get("created_at"),
        "updated_at": note.get("updated_at"),
        "url": _note_url(client, note.get("id")),
    }


def _note_full(client, note: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": note.get("id"),
        "title": note.get("title"),
        "content_md": _note_md(note.get("data")),
        "data": note.get("data"),
        "meta": note.get("meta"),
        "tags": _note_tags(note),
        "folder_id": note.get("folder_id"),
        "is_pinned": note.get("is_pinned"),
        "write_access": note.get("write_access"),
        "created_at": note.get("created_at"),
        "updated_at": note.get("updated_at"),
        "url": _note_url(client, note.get("id")),
    }


def _note_data(content: str | None) -> dict[str, Any] | None:
    if content is None:
        return None
    return {"content": {"md": content}}


def register(mcp, client) -> None:
    @mcp.tool()
    async def list_notes(
        limit: Annotated[int, Field(description="Max notes to return, 1..200 (default 50).")] = 50,
        page: Annotated[int, Field(description="1-based page number (default 1).")] = 1,
    ) -> dict[str, Any]:
        """List notes (newest first). Returns short previews (first ~300 chars) and UI links."""
        notes = await client.get("/api/v1/notes/", params={"page": page})
        notes = notes or []
        limit = max(1, min(int(limit), 200))
        items = [_note_summary(client, n) for n in notes[:limit]]
        return {"items": items, "count": len(items), "page": page}

    @mcp.tool()
    async def get_note(note_id: Annotated[str, Field(description="Note id (from list_notes / search_notes).")]) -> dict[str, Any]:
        """Get a note with its full markdown content."""
        note = await client.get(f"/api/v1/notes/{note_id}")
        out = _note_full(client, note)
        # open-webui's GET /notes/{id} omits the tag list; fetch it separately when available.
        try:
            tags = await client.get(f"/api/v1/notes/{note_id}/tags")
            if isinstance(tags, list):
                out["tags"] = [
                    t.get("name") if isinstance(t, dict) else str(t)
                    for t in tags
                    if (t.get("name") if isinstance(t, dict) else t)
                ]
        except Exception:
            pass
        return out

    @mcp.tool()
    async def create_note(
        title: Annotated[str, Field(description="Note title.")],
        content: Annotated[str, Field(description="Note body in markdown (default empty).")] = "",
        meta: Annotated[dict[str, Any] | None, Field(description="Optional note metadata object.")] = None,
    ) -> dict[str, Any]:
        """Create a markdown note. Returns the note with its id, content_md and UI url."""
        if not title.strip():
            raise ValueError("title must not be empty")
        body: dict[str, Any] = {
            "title": title,
            "data": {"content": {"md": content or ""}},
        }
        if meta is not None:
            body["meta"] = meta
        note = await client.post("/api/v1/notes/create", json=body)
        return _note_full(client, note)

    @mcp.tool()
    async def update_note(
        note_id: Annotated[str, Field(description="Note id to update.")],
        title: Annotated[str | None, Field(description="New title; omit to keep.")] = None,
        content: Annotated[str | None, Field(description="New markdown body (replaces the whole content); omit to keep.")] = None,
        meta: Annotated[dict[str, Any] | None, Field(description="New metadata object (replaces the old meta); omit to keep.")] = None,
    ) -> dict[str, Any]:
        """Update a note's title, markdown content and/or meta (only provided fields change)."""
        if title is None and content is None and meta is None:
            raise ValueError("provide at least one of title, content, meta")
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if content is not None:
            body["data"] = _note_data(content)
        if meta is not None:
            body["meta"] = meta
        note = await client.post(f"/api/v1/notes/{note_id}/update", json=body)
        return _note_full(client, note)

    @mcp.tool()
    async def delete_note(
        note_id: Annotated[str, Field(description="Note id to delete.")],
        permanent: Annotated[
            bool, Field(description="false (default) = recycle bin; true = purge immediately.")
        ] = False,
    ) -> dict[str, Any]:
        """Delete a note. Default goes to the recycle bin; permanent=true purges it."""
        res = await client.delete(f"/api/v1/notes/{note_id}/delete")
        out: dict[str, Any] = {
            "note_id": note_id,
            "deleted": True,
            "permanent": False,
            "recycle_bin": True,
            "result": res,
        }
        if permanent:
            out["purge"] = await client.post(
                "/api/v1/resources/delete",
                json={"ids": [note_id], "type": "note", "permanent": True},
            )
            out["permanent"] = True
        return out

    @mcp.tool()
    async def search_notes(
        query: Annotated[str, Field(description="Keyword / phrase to search for in notes.")],
        page: Annotated[int, Field(description="1-based page number (default 1).")] = 1,
        limit: Annotated[int, Field(description="Max notes to return, 1..100 (default 30).")] = 30,
    ) -> dict[str, Any]:
        """Search notes by keyword."""
        if not query.strip():
            raise ValueError("query must not be empty")
        res = await client.get(
            "/api/v1/notes/search", params={"query": query, "page": page}
        )
        if isinstance(res, dict):
            raw_items = res.get("items") or []
            total = res.get("total", len(raw_items))
        else:
            raw_items = res or []
            total = len(raw_items)
        limit = max(1, min(int(limit), 100))
        items = [_note_summary(client, n) for n in raw_items[:limit]]
        return {"query": query, "items": items, "count": len(items), "total": total, "page": page}
