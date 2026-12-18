"""Unified document, attachment, version, health, image and repair tools.

These tools call the backend knowledge document API (authoritative original
content, opaque optimistic version, attachment resolution status, version
history, health check) and keep responses bounded. They never fetch external
image URLs or read local filesystem paths.
"""

from __future__ import annotations

import json
import mimetypes
import os
import uuid
from typing import Annotated, Any

from pydantic import Field

from ..client import OpenWebUIError
from ..filetext import invalidate_cache
from ..documents import (
    ATTACHMENT_STATUSES,
    IMAGE_EXTS,
    MAX_ATTACHMENT_ALT_CHARS,
    MAX_ATTACHMENTS,
    MAX_HEALTH_LIMIT,
    MAX_IMAGE_BYTES,
    MAX_REF_CHARS,
    MAX_VERSION_ITEMS,
    DocumentEndpointUnavailable,
    DocumentVersionConflict,
    attachment_status_counts,
    attachments_from_payload,
    deterministic_operation_id,
    get_document,
    get_document_version as api_get_document_version,
    get_documents_health as api_get_documents_health,
    image_source_hash,
    index_status_from_index_state,
    list_document_versions as api_list_document_versions,
    put_document,
    repair_content_references,
    restore_document_version as api_restore_document_version,
    sanitize_attachment,
    sanitize_attachments,
    shaped_document,
    validate_image_filename,
)
from ..schemas import (
    DocumentAttachmentsResponse,
    DocumentHealthIssue,
    DocumentHealthItem,
    DocumentMutationResponse,
    DocumentVersionItem,
    DocumentVersionsResponse,
    DocumentsHealthResponse,
    InsertedImageResponse,
    KnowledgeDocumentResponse,
    RepairReferencesResponse,
)
from ..state import EditStore
from .common import decode_base64_payload


def _content_url(client, file_id: str) -> str:
    return client.ui_url(f"/api/v1/files/{file_id}/content")


def _kb_url(client, knowledge_id: str) -> str:
    return client.ui_url(f"/workspace/knowledge/{knowledge_id}")


def _make_schema_attachment(att: dict[str, Any]) -> dict[str, Any]:
    # Already sanitized by sanitize_attachment / attachments_from_payload.
    if att.get("status") not in ATTACHMENT_STATUSES:
        att = {**att, "status": "unavailable"}
    return att


def _mutation_dict(
    *,
    knowledge_id: str | None,
    file_id: str,
    filename: str | None,
    operation: str,
    applied: bool,
    old_version: str | None,
    new_version: str,
    size: int,
    request_id: str | None,
    payload: dict[str, Any] | None,
    content_url: str | None,
    extra: dict[str, Any] | None = None,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    payload = payload or {}
    idx = index_status_from_index_state(payload.get("index_state"))
    out: dict[str, Any] = {
        "ok": True,
        "knowledge_id": knowledge_id,
        "file_id": file_id,
        "filename": payload.get("filename") or filename,
        "operation": operation,
        "applied": applied,
        "idempotent_replay": False,
        "old_version": old_version,
        "new_version": new_version,
        "version": new_version,
        "size": size,
        "request_id": request_id,
        "attachments": attachments_from_payload(payload),
        "index_state": payload.get("index_state"),
        "indexed": bool(idx.get("ok")),
        "index_status": idx,
        "content_url": content_url,
        "warnings": warnings or [],
    }
    if extra:
        out.update(extra)
    return out


def _replay_stored(stored: dict[str, Any], current_version: str | None = None) -> dict[str, Any]:
    out = dict(stored)
    out.update(
        {
            "idempotent_replay": True,
            "applied": False,
        }
    )
    if current_version is not None:
        out["current_version"] = current_version
        out["stale_replay"] = current_version != stored.get("version")
    return out


async def _list_kb_image_candidates(client, knowledge_id: str) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    page = 1
    seen = 0
    while True:
        res = await client.get(
            f"/api/v1/knowledge/{knowledge_id}/files",
            params={"page": page, "limit": 100},
            timeout=120.0,
        )
        if not isinstance(res, dict):
            break
        batch = res.get("items") or []
        for item in batch:
            if not isinstance(item, dict):
                continue
            meta = item.get("meta") if isinstance(item.get("meta"), dict) else {}
            fid = item.get("id") or item.get("file_id")
            filename = item.get("filename") or meta.get("name")
            if not fid or not filename:
                continue
            dot = str(filename).rfind(".")
            ext = str(filename)[dot:].lower() if dot > 0 else ""
            if ext not in IMAGE_EXTS:
                continue
            directory_path = item.get("directory_path")
            path = f"{directory_path}/{filename}" if directory_path else filename
            candidates.append(
                {
                    "file_id": str(fid),
                    "filename": str(filename),
                    "path": str(path),
                    "directory_id": item.get("directory_id"),
                }
            )
        seen += len(batch)
        total = int(res.get("total") or 0)
        if not batch or seen >= total or page >= 100:
            break
        page += 1
    return candidates


async def _confirm_import(client, knowledge_id: str, operation_id: str) -> dict[str, Any] | None:
    try:
        res = await client.get(
            f"/api/v1/knowledge/{knowledge_id}/import/operations/{operation_id}",
            timeout=120.0,
        )
    except OpenWebUIError as exc:
        if exc.status in (401, 403):
            raise
        return None
    except Exception:
        return None
    if isinstance(res, dict) and res.get("status") == "completed" and res.get("file_id"):
        return res
    return None


def _valid_image_import_result(
    result: Any,
    *,
    operation_id: str,
    source_path: str,
    directory_id: str | None,
) -> bool:
    """Validate the import v2 response/confirmation contract strictly."""
    if not isinstance(result, dict):
        return False
    if result.get("status") != "completed":
        return False
    file_id = result.get("file_id")
    if not isinstance(file_id, str) or not file_id.strip():
        return False
    if result.get("indexed") is not False:
        return False
    if "operation_id" in result and str(result.get("operation_id")) != operation_id:
        return False
    if "source_path" in result and str(result.get("source_path")) != source_path:
        return False
    expected_dir = directory_id or None
    if "directory_id" in result and (result.get("directory_id") or None) != expected_dir:
        return False
    return True


def _import_error_code(exc: OpenWebUIError) -> str | None:
    detail = exc.detail
    if isinstance(detail, dict):
        code = detail.get("code")
        return str(code) if code else None
    return None


async def _import_image(
    client,
    *,
    knowledge_id: str,
    filename: str,
    raw: bytes,
    content_type: str,
    source_path: str,
    source_hash: str,
    operation_id: str,
    directory_id: str | None,
) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "source_path": source_path,
        "source_hash": source_hash,
        "operation_id": operation_id,
        "kind": "image",
    }
    if directory_id is not None:
        fields["directory_id"] = directory_id
    result: dict[str, Any] | None = None
    last_error: OpenWebUIError | None = None
    try:
        res = await client.post(
            f"/api/v1/knowledge/{knowledge_id}/import/file",
            data=fields,
            files={"file": (filename, raw, content_type)},
            timeout=180.0,
        )
        if _valid_image_import_result(
            res,
            operation_id=operation_id,
            source_path=source_path,
            directory_id=directory_id,
        ):
            result = res
    except OpenWebUIError as exc:
        last_error = exc
        code = _import_error_code(exc)
        # Authorization, not-found and validation/size errors must surface directly.
        if exc.status in (401, 403, 404):
            raise
        if exc.status in (413, 422):
            if isinstance(exc.detail, dict):
                raise ValueError(
                    f"image import rejected ({code or exc.status}): {exc.detail}"
                ) from exc
            raise
        if exc.status == 409 and code == "operation_conflict":
            raise ValueError(
                f"image import operation_conflict: request_id/operation_id {operation_id} "
                "was already used with different image inputs"
            ) from exc
        if exc.status not in (409, 502, 503, 504):
            raise
    if result is None:
        confirmed = await _confirm_import(client, knowledge_id, operation_id)
        if _valid_image_import_result(
            confirmed,
            operation_id=operation_id,
            source_path=source_path,
            directory_id=directory_id,
        ):
            result = confirmed
        else:
            if last_error is not None:
                detail = last_error.detail
                code = _import_error_code(last_error)
                if isinstance(detail, dict):
                    raise ValueError(
                        f"image import failed ({code or last_error.status}): {detail}"
                    ) from last_error
                raise last_error
            raise ValueError(
                "image import did not return a confirmed completed operation "
                "(status/source_path/directory_id/operation_id/indexed mismatch)"
            )
    file_id = result.get("file_id")
    if not isinstance(file_id, str) or not file_id:
        raise ValueError("image import returned no file_id")
    return result


def register(mcp, client, settings) -> None:
    state_dir = getattr(settings, "state_dir", "") or os.path.join(
        os.path.expanduser("~"), ".local", "state", "open-webui-mcp"
    )
    store_ref: dict[str, EditStore] = {}

    def get_store() -> EditStore:
        store = store_ref.get("store")
        if store is None:
            store = EditStore(state_dir)
            store_ref["store"] = store
        return store

    @mcp.tool()
    async def get_knowledge_document(
        knowledge_id: Annotated[str, Field(description="Knowledge base id.")],
        file_id: Annotated[str, Field(description="Document / file id inside the knowledge base.")],
        offset: Annotated[
            int, Field(description="Character offset into the authoritative content (default 0).")
        ] = 0,
        limit: Annotated[
            int, Field(description="Max characters of content to return, 1..200000 (default 20000).")
        ] = 20_000,
        include_attachments: Annotated[
            bool,
            Field(description="Include attachment references (statuses ready/missing/ambiguous/external/unavailable)."),
        ] = True,
    ) -> KnowledgeDocumentResponse:
        """Read the authoritative original Markdown document with its opaque optimistic
        `version`, resolved image attachments and index state (content is paged to keep
        the response bounded).

        Pass the returned `version` unchanged as expected_version to edit_knowledge_file /
        insert_knowledge_content / replace_knowledge_file / restore_knowledge_file /
        union image/repair tools. Attachments are reported, not downloaded; external links
        are never fetched.
        """
        payload = await get_document(client, knowledge_id, file_id)
        return shaped_document(
            payload,
            knowledge_id=knowledge_id,
            file_id=file_id,
            content_url=_content_url(client, payload.get("file_id") or file_id),
            offset=offset,
            limit=limit,
            include_attachments=include_attachments,
        )

    @mcp.tool()
    async def get_document_attachments(
        knowledge_id: Annotated[str, Field(description="Knowledge base id.")],
        file_id: Annotated[str, Field(description="Document / file id inside the knowledge base.")],
        offset: Annotated[int, Field(description="Attachment offset for paging (default 0).")] = 0,
        limit: Annotated[
            int, Field(description="Attachments per page, 1..200 (default 50).")
        ] = 50,
    ) -> DocumentAttachmentsResponse:
        """Query the resolved image attachments of a knowledge-base Markdown document.

        Returns each attachment's `ref`, resolved `file_id` (or null), `alt` and backend
        `status`: ready | missing | ambiguous | external | unavailable. Paged and bounded;
        no attachment bytes are downloaded and external links are never fetched.
        """
        payload = await get_document(client, knowledge_id, file_id)
        raw_attachments = payload.get("attachments") if isinstance(payload.get("attachments"), list) else []
        total = len(raw_attachments)
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), MAX_ATTACHMENTS))
        page_raw = raw_attachments[offset:offset + limit]
        items = [sanitize_attachment(item, index=offset + i) for i, item in enumerate(page_raw)]
        end = offset + len(items)
        has_more = end < total
        return {
            "knowledge_id": knowledge_id,
            "file_id": payload.get("file_id") or file_id,
            "filename": payload.get("filename") or "",
            "version": str(payload.get("version")),
            "index_state": payload.get("index_state"),
            "attachments": items,
            "attachment_counts": attachment_status_counts(raw_attachments),
            "total": total,
            "offset": offset,
            "count": len(items),
            "has_more": has_more,
            "next_offset": end if has_more else None,
            "content_url": _content_url(client, payload.get("file_id") or file_id),
        }

    @mcp.tool()
    async def list_document_versions(
        knowledge_id: Annotated[str, Field(description="Knowledge base id.")],
        file_id: Annotated[str, Field(description="Document / file id inside the knowledge base.")],
        offset: Annotated[int, Field(description="Version offset for paging (default 0).")] = 0,
        limit: Annotated[int, Field(description="Versions per page, 1..200 (default 200).")] = MAX_VERSION_ITEMS,
    ) -> DocumentVersionsResponse:
        """List the authoritative version history of a knowledge-base document.

        Returns opaque version ids and timestamps from the backend document versions
        endpoint (paged and bounded). Pass a returned version to get_document_version
        to preview its content or restore_document_version to restore it in place.
        """
        listing = await api_list_document_versions(client, knowledge_id, file_id)
        raw_items = listing.get("items") or []
        total = len(raw_items)
        offset = max(0, int(offset))
        limit = max(1, min(int(limit), MAX_VERSION_ITEMS))
        page_raw = raw_items[offset:offset + limit]
        items = [
            {
                "version": str(item.get("version")),
                "created_at": item.get("created_at"),
            }
            for item in page_raw
            if isinstance(item, dict) and item.get("version") is not None
        ]
        end = offset + len(items)
        has_more = end < total
        return {
            "knowledge_id": knowledge_id,
            "file_id": file_id,
            "filename": None,
            "version": None,
            "items": items,
            "total": total,
            "offset": offset,
            "count": len(items),
            "has_more": has_more,
            "next_offset": end if has_more else None,
        }

    @mcp.tool()
    async def get_document_version(
        knowledge_id: Annotated[str, Field(description="Knowledge base id.")],
        file_id: Annotated[str, Field(description="Document / file id inside the knowledge base.")],
        version: Annotated[str, Field(description="Opaque version id from list_document_versions.")],
        offset: Annotated[int, Field(description="Character offset into the historical content (default 0).")] = 0,
        limit: Annotated[
            int, Field(description="Max characters of content to return, 1..200000 (default 20000).")
        ] = 20_000,
    ) -> KnowledgeDocumentResponse:
        """Read a paged slice of a historical document version (same structure as the
        current document: content, opaque version, attachments, index_state) for previewing
        before restore. Use list_document_versions to discover versions.
        """
        payload = await api_get_document_version(client, knowledge_id, file_id, version)
        return shaped_document(
            payload,
            knowledge_id=knowledge_id,
            file_id=file_id,
            content_url=_content_url(client, payload.get("file_id") or file_id),
            offset=offset,
            limit=limit,
        )

    @mcp.tool()
    async def restore_document_version(
        knowledge_id: Annotated[str, Field(description="Knowledge base id.")],
        file_id: Annotated[str, Field(description="Document / file id inside the knowledge base.")],
        version: Annotated[str, Field(description="Opaque historical version id to restore.")],
        expected_version: Annotated[
            str,
            Field(description="Current document version (optimistic concurrency guard). A stale value fails with a version conflict."),
        ],
        request_id: Annotated[
            str | None,
            Field(description="Optional idempotency key; reuse it when retrying after a timeout."),
        ] = None,
    ) -> DocumentMutationResponse:
        """Restore a knowledge-base document to a historical version in place.

        The backend exposes GET /versions/{version} only (no PUT on versions): this
        reads the historical body and PUTs it to /documents/{file_id} with
        content, expected_version and request_id (generated if omitted). Optimistic
        conflicts return a version conflict; request_id makes timeout retries safe.
        """
        expected = str(expected_version).strip()
        if not expected:
            raise ValueError("expected_version is required")
        rid = None
        if request_id is not None:
            rid = str(request_id).strip()
            if not rid:
                raise ValueError("request_id must not be empty when provided")
            if len(rid) > 200:
                raise ValueError("request_id is too long (max 200 characters)")
        effective_rid = rid or f"auto:{uuid.uuid4().hex}"
        store = get_store()
        current_doc = await get_document(client, knowledge_id, file_id)
        current_version_before = str(current_doc.get("version"))
        if rid:
            prior = store.get_document_operation(file_id, rid)
            if prior and prior["op"] != "restore":
                raise ValueError(
                    f"request_id {rid!r} was already used for operation {prior['op']!r} on this file"
                )
            if prior and prior["status"] == "completed":
                stored = json.loads(prior.get("result_json") or "{}")
                return _replay_stored(stored, current_version_before)
        try:
            payload = await api_restore_document_version(
                client,
                knowledge_id,
                file_id,
                version=version,
                expected_version=expected,
                request_id=effective_rid,
            )
        except DocumentVersionConflict as exc:
            raise ValueError(
                f"version conflict: expected_version {expected} no longer matches the document; "
                f"re-read the document and retry ({exc})"
            ) from exc
        content = payload.get("content") if isinstance(payload.get("content"), str) else ""
        new_version = str(payload.get("version"))
        applied = new_version != expected
        invalidate_cache(file_id)
        result = _mutation_dict(
            knowledge_id=knowledge_id,
            file_id=file_id,
            filename=payload.get("filename"),
            operation="restore",
            applied=applied,
            old_version=expected,
            new_version=new_version,
            size=len(content),
            request_id=rid,
            payload=payload,
            content_url=_content_url(client, payload.get("file_id") or file_id),
            extra={"restored_from_version": str(version)},
        )
        if rid:
            store.begin_document_operation(
                file_id,
                rid,
                knowledge_id=knowledge_id,
                op="restore",
                base_version=expected,
                target_version=new_version,
                target_content=content,
                filename=payload.get("filename"),
                summary=f"restore version {version}",
            )
            result = store.complete_document_operation(
                file_id,
                rid,
                knowledge_id=knowledge_id,
                op="restore",
                base_version=expected,
                target_version=new_version,
                target_content=content,
                filename=payload.get("filename"),
                summary=f"restore version {version}",
                result=result,
            )
        return result

    @mcp.tool()
    async def check_documents_health(
        knowledge_id: Annotated[str, Field(description="Knowledge base id.")],
        limit: Annotated[int, Field(description="Documents per page, 1..200 (default 50).")] = 50,
        offset: Annotated[int, Field(description="Document offset for paging (default 0).")] = 0,
    ) -> DocumentsHealthResponse:
        """Run the backend document health check for a knowledge base (paged).

        Returns documents with issues as `{file_id, filename, issues:[{code, ref}]}` plus
        `total` (backend contract: limit 1..500, offset >= 0). Issue refs/codes and
        filenames are bounded in length. Read-only: no documents are modified.
        """
        if isinstance(limit, bool) or isinstance(offset, bool):
            raise ValueError("limit and offset must be integers")
        try:
            limit_i = int(limit)
            offset_i = int(offset)
        except (TypeError, ValueError):
            raise ValueError("limit and offset must be integers") from None
        if limit_i < 1 or limit_i > MAX_HEALTH_LIMIT:
            raise ValueError(f"limit must be between 1 and {MAX_HEALTH_LIMIT}")
        if offset_i < 0:
            raise ValueError("offset must be non-negative")
        limit, offset = limit_i, offset_i
        res = await api_get_documents_health(client, knowledge_id, limit=limit, offset=offset)
        raw_items = res.get("items") or []
        items: list[dict[str, Any]] = []
        truncated = False
        for entry in raw_items:
            if not isinstance(entry, dict):
                continue
            issues_raw = entry.get("issues") if isinstance(entry.get("issues"), list) else []
            issues: list[dict[str, Any]] = []
            for issue in issues_raw[:MAX_ATTACHMENTS]:
                if not isinstance(issue, dict):
                    continue
                ref = issue.get("ref")
                ref_text = None if ref is None else str(ref)[:MAX_REF_CHARS]
                issues.append(
                    {
                        "code": str(issue.get("code") or "unknown")[:128],
                        "ref": ref_text,
                    }
                )
            if len(issues_raw) > MAX_ATTACHMENTS:
                truncated = True
            items.append(
                {
                    "file_id": str(entry.get("file_id") or "")[:512],
                    "filename": str(entry.get("filename") or "")[:MAX_REF_CHARS],
                    "issues": issues,
                }
            )
        raw_total = res.get("total")
        total = int(raw_total) if isinstance(raw_total, (int, float)) else len(items)
        end = offset + len(items)
        has_more = end < total
        return {
            "knowledge_id": knowledge_id,
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "has_more": has_more,
            "next_offset": end if has_more else None,
            "truncated": truncated,
        }

    @mcp.tool()
    async def upload_and_insert_image(
        knowledge_id: Annotated[str, Field(description="Knowledge base id where the image is imported and the document lives.")],
        file_id: Annotated[str, Field(description="Target Markdown document / file id.")],
        filename: Annotated[
            str,
            Field(description="Plain image filename with an image extension (e.g. diagram.png); no path separators."),
        ],
        content_base64: Annotated[
            str,
            Field(description="Base64 of the raw image bytes (data: prefix/whitespace tolerated). Nothing is read from local disk."),
        ],
        alt: Annotated[
            str | None,
            Field(description="Alt text for the inserted Markdown image; omit to use the filename stem."),
        ] = None,
        anchor: Annotated[
            str | None,
            Field(description="Optional Markdown heading/line/text anchor; omit to append at the end of the document."),
        ] = None,
        anchor_type: Annotated[
            str,
            Field(description="'auto' (default) | 'heading' | 'line' | 'text' (used with anchor)."),
        ] = "auto",
        position: Annotated[
            str,
            Field(description="'after' (default) or 'before' the anchor."),
        ] = "after",
        occurrence: Annotated[
            int | None,
            Field(description="Optional 1-based occurrence when the anchor matches more than once."),
        ] = None,
        directory_id: Annotated[
            str | None,
            Field(description="Knowledge directory id for the imported image; null/omit = root."),
        ] = None,
        expected_version: Annotated[
            str | None,
            Field(description="Current document version from get_knowledge_document / read tools; omit to use the version fetched just before the write."),
        ] = None,
        request_id: Annotated[
            str | None,
            Field(description="Optional idempotency key; determines the import operation_id and is passed to the document PUT. Retrying with the same value never duplicates the image or insertion."),
        ] = None,
    ) -> InsertedImageResponse:
        """Upload an inline-base64 image into a knowledge base using import v2 (kind=image)
        and insert a Markdown reference `![alt](/api/v1/files/{id}/content)` into a document
        in one optimistic-version guarded step.

        The image is imported before the document write; retries with the same request_id
        reuse the deterministic import operation_id (idempotent). If the document changed
        concurrently, the upload result is reported in the version-conflict error so the
        reference can be re-inserted without uploading again. External URLs are never fetched.
        """
        name = validate_image_filename(filename)
        raw = decode_base64_payload(content_base64, field_name="content_base64")
        if not raw:
            raise ValueError("image bytes must not be empty")
        if len(raw) > MAX_IMAGE_BYTES:
            raise ValueError(f"image is too large ({len(raw)} bytes > {MAX_IMAGE_BYTES})")
        rid = None
        if request_id is not None:
            rid = str(request_id).strip()
            if not rid:
                raise ValueError("request_id must not be empty when provided")
            if len(rid) > 200:
                raise ValueError("request_id is too long (max 200 characters)")
        expected_req = expected_version.strip() if isinstance(expected_version, str) and expected_version.strip() else None
        if directory_id is not None:
            if not isinstance(directory_id, str) or "\x00" in directory_id:
                raise ValueError("directory_id must be a string or null")
            directory_id = directory_id.strip() or None
        doc = await get_document(client, knowledge_id, file_id)
        current_version = str(doc.get("version"))
        store = get_store()
        if rid:
            prior = store.get_document_operation(file_id, rid)
            if prior and prior["op"] != "upload_insert_image":
                raise ValueError(
                    f"request_id {rid!r} was already used for operation {prior['op']!r} on this file"
                )
            if prior and prior["status"] == "completed":
                stored = json.loads(prior.get("result_json") or "{}")
                return _replay_stored(stored, current_version)
        expected = expected_req or current_version
        if expected != current_version:
            raise ValueError(
                f"version conflict: expected_version {expected} does not match current version "
                f"{current_version}; re-read the document and retry"
            )

        operation_id = deterministic_operation_id(knowledge_id, file_id, rid)
        content_type = mimetypes.guess_type(name)[0] or ""
        if not content_type.startswith("image/"):
            # Backend import v2 accepts image/* or application/octet-stream.
            content_type = "application/octet-stream"
        source_hash = image_source_hash(raw)
        alt_text = (alt if alt is not None else name.rsplit(".", 1)[0]).replace("\r", " ").replace("\n", " ")
        alt_text = alt_text[:MAX_ATTACHMENT_ALT_CHARS]
        if "]" in alt_text:
            alt_text = alt_text.replace("]", "\\]")

        from .editing import _validate_target, apply_insert

        # Pending retry after a timeout where the document write may already have landed:
        # check stored target content first, then re-confirm the image import idempotently.
        prior_pending = None
        prior_target = None
        if rid:
            prior_pending = store.get_document_operation(file_id, rid)
            if prior_pending and prior_pending["status"] == "pending":
                full = store.get_document_operation(file_id, rid, with_content=True) or {}
                prior_target = full.get("target_content")
        replay_after_upload = bool(prior_pending and prior_target and doc.get("content") == prior_target)

        uploaded = await _import_image(
            client,
            knowledge_id=knowledge_id,
            filename=name,
            raw=raw,
            content_type=content_type,
            source_path=name,
            source_hash=source_hash,
            operation_id=operation_id,
            directory_id=directory_id,
        )
        image_id = str(uploaded["file_id"])
        image_url = f"/api/v1/files/{image_id}/content"
        reference = f"![{alt_text}]({image_url})"
        base_content = str(doc.get("content") or "")
        if anchor is not None and str(anchor).strip():
            updated, insert_info = apply_insert(
                base_content,
                reference,
                str(anchor),
                anchor_type=anchor_type,
                position=position,
                occurrence=occurrence,
            )
        else:
            prefix = "" if (not base_content or base_content.endswith("\n")) else "\n"
            updated = base_content + prefix + reference + "\n"
            insert_info = {"position": "append", "anchor": None}
        _validate_target(updated, what="new document content")

        image_info = {
            "file_id": image_id,
            "filename": name,
            "source_path": name,
            "directory_id": directory_id,
            "operation_id": operation_id,
            "url": image_url,
            "size": len(raw),
            "content_type": content_type,
            "status": str(uploaded.get("status") or "completed"),
            "indexed": False,
        }

        if replay_after_upload:
            payload = {
                "file_id": file_id,
                "filename": doc.get("filename"),
                "content": base_content,
                "version": current_version,
                "attachments": doc.get("attachments") or [],
                "index_state": doc.get("index_state"),
            }
            result = _mutation_dict(
                knowledge_id=knowledge_id,
                file_id=file_id,
                filename=doc.get("filename"),
                operation="upload_insert_image",
                applied=False,
                old_version=prior_pending.get("base_version") if prior_pending else expected,
                new_version=current_version,
                size=len(base_content),
                request_id=rid,
                payload=payload,
                content_url=_content_url(client, file_id),
                extra={
                    "idempotent_replay": True,
                    "image": image_info,
                    "inserted_ref": reference,
                    "insert_info": insert_info,
                },
            )
            if rid:
                result = store.complete_document_operation(
                    file_id,
                    rid,
                    knowledge_id=knowledge_id,
                    op="upload_insert_image",
                    base_version=(prior_pending or {}).get("base_version") if prior_pending else expected,
                    target_version=current_version,
                    target_content=prior_target or base_content,
                    filename=doc.get("filename"),
                    summary="upload and insert image",
                    result=result,
                )
            return result

        effective_rid = rid or f"auto:{uuid.uuid4().hex}"
        store.begin_document_operation(
            file_id,
            effective_rid,
            knowledge_id=knowledge_id,
            op="upload_insert_image",
            base_version=expected,
            target_version="",
            target_content=updated,
            filename=doc.get("filename"),
            summary=f"upload image {name} and insert reference",
        )
        try:
            put_payload = await put_document(
                client,
                knowledge_id,
                file_id,
                content=updated,
                expected_version=expected,
                request_id=effective_rid,
            )
        except DocumentVersionConflict as exc:
            store.mark_document_operation_failed(file_id, effective_rid)
            raise ValueError(
                f"version conflict: document changed before insertion; image {image_id} was "
                f"uploaded at {image_url} and can be re-inserted with a fresh expected_version "
                f"({exc})"
            ) from exc
        except Exception as exc:
            store.mark_document_operation_failed(file_id, effective_rid)
            raise

        payload_out = dict(put_payload)
        if not isinstance(payload_out.get("content"), str):
            payload_out["content"] = updated
        new_version = str(payload_out.get("version"))
        invalidate_cache(file_id)
        result = _mutation_dict(
            knowledge_id=knowledge_id,
            file_id=file_id,
            filename=payload_out.get("filename") or doc.get("filename"),
            operation="upload_insert_image",
            applied=True,
            old_version=expected,
            new_version=new_version,
            size=len(updated),
            request_id=rid,
            payload=payload_out,
            content_url=_content_url(client, payload_out.get("file_id") or file_id),
            extra={
                "image": image_info,
                "inserted_ref": reference,
                "insert_info": insert_info,
            },
        )
        if rid:
            result = store.complete_document_operation(
                file_id,
                rid,
                knowledge_id=knowledge_id,
                op="upload_insert_image",
                base_version=expected,
                target_version=new_version,
                target_content=updated,
                filename=payload_out.get("filename") or doc.get("filename"),
                summary=f"upload image {name} and insert reference",
                result=result,
            )
        return result

    @mcp.tool()
    async def repair_document_references(
        knowledge_id: Annotated[str, Field(description="Knowledge base id.")],
        file_id: Annotated[str, Field(description="Markdown document / file id to repair.")],
        expected_version: Annotated[
            str,
            Field(description="Current document version from get_knowledge_document / read tools; stale values fail with a version conflict."),
        ],
        request_id: Annotated[
            str | None,
            Field(description="Optional idempotency key for safe timeout retries."),
        ] = None,
        replacements: Annotated[
            dict[str, str] | None,
            Field(description="Optional explicit map {ref: file_id} to resolve ambiguous/unavailable references; file_id must be an image in this knowledge base."),
        ] = None,
    ) -> RepairReferencesResponse:
        """Repair broken Markdown image references in a knowledge-base document using the
        backend attachment statuses and existing knowledge-base image files.

        Missing/unavailable references are matched by unique filename against images in the
        knowledge base and rewritten to `/api/v1/files/{id}/content`; ready references are
        canonicalized; ambiguous references are left unchanged unless `replacements` maps
        them explicitly. External (`http(s)://`) references are skipped and **never
        downloaded**. The write is guarded by expected_version and idempotent per request_id.
        """
        expected = str(expected_version).strip()
        if not expected:
            raise ValueError("expected_version is required")
        rid = None
        if request_id is not None:
            rid = str(request_id).strip()
            if not rid:
                raise ValueError("request_id must not be empty when provided")
            if len(rid) > 200:
                raise ValueError("request_id is too long (max 200 characters)")
        if replacements is not None:
            if not isinstance(replacements, dict):
                raise ValueError("replacements must be an object mapping ref to image file_id")
            replacements = {str(k): str(v) for k, v in replacements.items()}
        doc = await get_document(client, knowledge_id, file_id)
        current_version = str(doc.get("version"))
        store = get_store()
        if rid:
            prior = store.get_document_operation(file_id, rid)
            if prior and prior["op"] != "repair_references":
                raise ValueError(
                    f"request_id {rid!r} was already used for operation {prior['op']!r} on this file"
                )
            if prior and prior["status"] == "completed":
                stored = json.loads(prior.get("result_json") or "{}")
                return _replay_stored(stored, current_version)
        if expected != current_version:
            raise ValueError(
                f"version conflict: expected_version {expected} does not match current version "
                f"{current_version}; re-read the document and retry"
            )
        content = str(doc.get("content") or "")
        attachments = doc.get("attachments") if isinstance(doc.get("attachments"), list) else None
        candidates = await _list_kb_image_candidates(client, knowledge_id)
        outcome = repair_content_references(
            content,
            attachments,
            candidates,
            replacements or None,
        )
        updated = outcome["content"]
        repaired = outcome["repaired"]
        unresolved = outcome["unresolved"]
        skipped_external = outcome["skipped_external"]
        warnings: list[str] = []
        if outcome.get("repaired_truncated") or outcome.get("unresolved_truncated") or outcome.get("skipped_external_truncated"):
            warnings.append("reference lists were truncated to the response limit")
        if outcome.get("unmatched_attachments"):
            warnings.append(
                f"{len(outcome['unmatched_attachments'])} attachment(s) were not matched to scannable Markdown/HTML images"
            )

        if not outcome["changed"]:
            idx = index_status_from_index_state(doc.get("index_state"))
            return {
                "ok": True,
                "knowledge_id": knowledge_id,
                "file_id": file_id,
                "filename": doc.get("filename"),
                "operation": "repair_references",
                "applied": False,
                "changed": False,
                "idempotent_replay": False,
                "old_version": expected,
                "version": current_version,
                "new_version": current_version,
                "size": len(content),
                "request_id": rid,
                "repaired": repaired,
                "unresolved": unresolved,
                "skipped_external": skipped_external,
                "attachments": attachments_from_payload(doc),
                "index_state": doc.get("index_state"),
                "indexed": bool(idx.get("ok")),
                "index_status": idx,
                "content_url": _content_url(client, doc.get("file_id") or file_id),
                "warnings": warnings,
            }

        from .editing import _validate_target

        _validate_target(updated, what="repaired document content")
        effective_rid = rid or f"auto:{uuid.uuid4().hex}"
        store.begin_document_operation(
            file_id,
            effective_rid,
            knowledge_id=knowledge_id,
            op="repair_references",
            base_version=expected,
            target_version="",
            target_content=updated,
            filename=doc.get("filename"),
            summary="repair document image references",
        )
        try:
            put_payload = await put_document(
                client,
                knowledge_id,
                file_id,
                content=updated,
                expected_version=expected,
                request_id=effective_rid,
            )
        except DocumentVersionConflict as exc:
            store.mark_document_operation_failed(file_id, effective_rid)
            raise ValueError(
                f"version conflict: expected_version {expected} no longer matches the document; "
                f"re-read the document and retry ({exc})"
            ) from exc
        except Exception:
            store.mark_document_operation_failed(file_id, effective_rid)
            raise
        out_payload = dict(put_payload)
        if not isinstance(out_payload.get("content"), str):
            out_payload["content"] = updated
        new_version = str(out_payload.get("version"))
        invalidate_cache(file_id)
        result = _mutation_dict(
            knowledge_id=knowledge_id,
            file_id=file_id,
            filename=out_payload.get("filename") or doc.get("filename"),
            operation="repair_references",
            applied=True,
            old_version=expected,
            new_version=new_version,
            size=len(updated),
            request_id=rid,
            payload=out_payload,
            content_url=_content_url(client, out_payload.get("file_id") or file_id),
            extra={
                "changed": True,
                "repaired": repaired,
                "unresolved": unresolved,
                "skipped_external": skipped_external,
                "warnings": warnings,
            },
        )
        if rid:
            result = store.complete_document_operation(
                file_id,
                rid,
                knowledge_id=knowledge_id,
                op="repair_references",
                base_version=expected,
                target_version=new_version,
                target_content=updated,
                filename=out_payload.get("filename") or doc.get("filename"),
                summary="repair document image references",
                result=result,
            )
        return result
