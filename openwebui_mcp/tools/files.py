from __future__ import annotations

import mimetypes
from typing import Annotated, Any

from pydantic import Field

from ..filetext import DEFAULT_READ_LIMIT, MAX_READ_LIMIT, extract_document
from .common import decode_base64_payload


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
    async def list_files(
        page: Annotated[int, Field(description="1-based page number (50 files per page).")] = 1,
    ) -> dict[str, Any]:
        """List files in the open-webui file store (50 per page, metadata only, no contents)."""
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
        file_id: Annotated[str, Field(description="File id (from list_files, list_knowledge_files or get_knowledge).")],
        offset: Annotated[int, Field(description="Character offset to start reading from (default 0); pass next_offset to continue.")] = 0,
        limit: Annotated[
            int | None, Field(description="Max characters to return, 1..200000 (default 20000).")
        ] = None,
        max_chars: Annotated[
            int | None, Field(description="Legacy alias for limit (used only when limit is omitted).")
        ] = None,
        knowledge_id: Annotated[
            str | None,
            Field(description="Optional knowledge base id. When present (or inferable from file metadata), Markdown is read from the authoritative document API (original text + opaque version)."),
        ] = None,
    ) -> dict[str, Any]:
        """Read a file's text content with offset/limit (cursor) pagination — list files /
        read file / read knowledge file content.

        Returns a slice plus total_length, has_more and next_offset; call again with
        offset=next_offset to continue (never pulls a whole large file at once).
        Supports plain text / markdown and server-side text extraction for pptx
        (slide-marked `--- slide N ---`), docx and pdf (`--- page N ---`); `pages` lists
        each slide/page char range. Unsupported binaries (zip/xlsx/images) raise
        "binary file not readable". `max_chars` is a legacy alias for limit.
        Returns `version` (pass it as expected_version to edit_knowledge_file /
        insert_knowledge_content / replace_knowledge_file / restore_knowledge_file) and
        `editable` (true for plain text / markdown; edit online directly instead of
        downloading and re-uploading). For pdf / pptx / docx, `source` is a safe
        provenance marker: "ocr" for OCR-extracted PDFs or "native" for native
        parser extraction (never includes local paths or private data).
        """
        offset = max(0, int(offset))
        if limit is None:
            limit = int(max_chars) if max_chars is not None else DEFAULT_READ_LIMIT
        limit = max(1, min(int(limit), MAX_READ_LIMIT))
        doc = await extract_document(client, file_id, knowledge_id=knowledge_id)
        total = doc.total_length
        content = doc.text[offset:offset + limit]
        end = offset + len(content)
        has_more = end < total
        out = {
            "file_id": file_id,
            "filename": doc.filename,
            "kind": doc.kind,
            "version": doc.version,
            "editable": doc.kind in ("markdown", "text"),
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
        if doc.public_source is not None:
            out["source"] = doc.public_source
        if doc.knowledge_id:
            out["knowledge_id"] = doc.knowledge_id
        if doc.attachments is not None:
            from ..documents import sanitize_attachments

            atts, att_truncated, _ = sanitize_attachments(doc.attachments)
            out["attachments"] = atts
            out["attachments_truncated"] = att_truncated
        if doc.index_state is not None:
            out["index_state"] = doc.index_state
        return out

    @mcp.tool()
    async def rename_file(
        file_id: Annotated[str, Field(description="File id to rename (a knowledge-base file or a file-store file).")],
        filename: Annotated[str, Field(description="New file name, including the extension, e.g. 第3章-中断.md.")],
    ) -> dict[str, Any]:
        """Rename a file (the name shown in knowledge-base listings and file metadata).

        Note: already-stored vector chunks may keep the old name in their metadata, so
        semantic hits can still show the previous filename until the file is re-indexed;
        keyword grep / read tools use the new name immediately."""
        res = await client.post(f"/api/v1/files/{file_id}/rename", json={"filename": filename})
        source = res if isinstance(res, dict) and res.get("id") else {"id": file_id}
        out = _file_summary(client, source)
        out["renamed"] = True
        out["filename"] = out.get("filename") or filename
        return out

    @mcp.tool()
    async def upload_file(
        filename: Annotated[
            str,
            Field(description="File name WITH extension (e.g. notes.md / handout.pdf) — the extension decides how it is processed."),
        ],
        content_base64: Annotated[
            str,
            Field(description="Base64 of the raw file bytes, inline (data: URL prefix, line breaks and missing '=' padding tolerated)."),
        ],
        process: Annotated[
            bool,
            Field(description="Extract/process the file on the server (default true); false stores it as-is."),
        ] = True,
    ) -> dict[str, Any]:
        """Upload a file into the open-webui file store (NOT attached to a knowledge base).

        Use upload_file_to_knowledge to put a file into a knowledge base instead; use this
        one when you only need a file entity (id + content_url) that can later be attached
        with add_file_to_knowledge. Returns id, filename, size, content_url."""
        content = decode_base64_payload(content_base64)
        content_type = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        if filename.lower().endswith((".md", ".markdown")):
            content_type = "text/markdown"
        uploaded = await client.post(
            "/api/v1/files/",
            params={"process": "true" if process else "false", "process_in_background": "false"},
            files={"file": (filename, content, content_type)},
            timeout=180.0,
        )
        if not isinstance(uploaded, dict) or not uploaded.get("id"):
            raise ValueError(f"open-webui upload returned no file id: {uploaded!r}")
        out = _file_summary(client, uploaded)
        out["uploaded"] = True
        out["size"] = out.get("size") or len(content)
        out["bytes"] = len(content)
        return out

    @mcp.tool()
    async def delete_file(
        file_id: Annotated[str, Field(description="File id to delete.")],
        permanent: Annotated[
            bool, Field(description="false (default) = recycle bin (7 days); true = purge immediately.")
        ] = False,
    ) -> dict[str, Any]:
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
    async def restore_resource(
        resource_type: Annotated[
            str,
            Field(description="Kind of item: file | note | knowledge | chat | share | knowledge_file | knowledge_directory."),
        ],
        resource_id: Annotated[str, Field(description="id (or original_id) of the recycle-bin entry shown by list_recycle_bin.")],
    ) -> dict[str, Any]:
        """Restore an item from the recycle bin. resource_type: file|note|knowledge|chat|share|knowledge_file|knowledge_directory."""
        res = await client.post(
            "/api/v1/resources/restore",
            json={"ids": [resource_id], "type": resource_type},
        )
        return {"resource_type": resource_type, "resource_id": resource_id, "result": res}

    @mcp.tool()
    async def purge_resource(
        resource_type: Annotated[
            str,
            Field(description="Kind of item: file | note | knowledge | chat | share | knowledge_file | knowledge_directory."),
        ],
        resource_id: Annotated[str, Field(description="id of the item to delete permanently (irreversible).")],
        confirm_shared: Annotated[
            bool, Field(description="Must be true when the item is shared with other users.")
        ] = False,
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
