"""Native MCP output schemas for unified knowledge documents, attachments,
versions, health checks, image insertion and reference repair.

Returning these models (or dicts shaped like them) from ``@mcp.tool`` functions
gives FastMCP a real ``outputSchema`` and keeps every field documented.
"""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

AttachmentStatus = Literal["ready", "missing", "ambiguous", "external", "unavailable"]


class DocumentAttachment(BaseModel):
    ref: str = Field(
        description="Image reference as stored in the Markdown document (raw syntax or resolved target)."
    )
    file_id: str | None = Field(
        default=None,
        description="Resolved open-webui file id of the attachment, or null when not uniquely resolved.",
    )
    alt: str = Field(default="", description="Alt text of the image reference (may be empty).")
    status: AttachmentStatus = Field(
        description="Backend resolution status: ready | missing | ambiguous | external | unavailable."
    )


class KnowledgeDocumentResponse(BaseModel):
    knowledge_id: str = Field(description="Knowledge base id.")
    file_id: str = Field(description="Document / file id.")
    filename: str = Field(description="Document filename.")
    content: str = Field(description="Requested slice of the authoritative Markdown content.")
    version: str = Field(
        description="Opaque optimistic-concurrency version. Pass it unchanged as expected_version when writing."
    )
    attachments: list[DocumentAttachment] = Field(
        default_factory=list, description="Image attachments discovered in the authoritative document."
    )
    index_state: Any = Field(
        default=None, description="Backend indexing state (structure is backend-defined)."
    )
    offset: int = Field(description="Character offset of the returned content slice.")
    length: int = Field(description="Number of characters in the returned content slice.")
    total_length: int = Field(description="Total document character length.")
    has_more: bool = Field(description="True when more content follows this slice.")
    next_offset: int | None = Field(
        default=None, description="Offset to pass on the next call when has_more is true."
    )
    attachments_truncated: bool = Field(
        default=False, description="True when the attachment list was clipped to the response limit."
    )
    content_url: str | None = Field(
        default=None, description="Authenticated URL to download the original file bytes."
    )


class DocumentAttachmentsResponse(BaseModel):
    knowledge_id: str = Field(description="Knowledge base id.")
    file_id: str = Field(description="Document / file id.")
    filename: str = Field(description="Document filename.")
    version: str = Field(description="Opaque current document version.")
    index_state: Any = Field(default=None, description="Backend indexing state.")
    attachments: list[DocumentAttachment] = Field(
        default_factory=list, description="Paged attachment references with resolution status."
    )
    attachment_counts: dict[str, int] = Field(
        default_factory=dict, description="Counts of attachments per status."
    )
    total: int = Field(description="Total number of attachment references in the document.")
    offset: int = Field(description="Attachment offset for this page.")
    count: int = Field(description="Number of attachments returned in this page.")
    has_more: bool = Field(description="True when more attachments follow.")
    next_offset: int | None = Field(default=None, description="Next attachment offset or null.")
    content_url: str | None = Field(default=None, description="Authenticated URL to the original file.")


class DocumentVersionItem(BaseModel):
    version: str = Field(description="Opaque historical version identifier.")
    created_at: Any = Field(default=None, description="Creation timestamp reported by the backend.")


class DocumentVersionsResponse(BaseModel):
    knowledge_id: str = Field(description="Knowledge base id.")
    file_id: str = Field(description="Document / file id.")
    filename: str | None = Field(default=None, description="Document filename when known.")
    version: str | None = Field(default=None, description="Current document version when known.")
    items: list[DocumentVersionItem] = Field(
        default_factory=list, description="Paged version history (newest first when reported by backend)."
    )
    total: int = Field(description="Total number of versions in history.")
    offset: int = Field(description="Version offset for this page.")
    count: int = Field(description="Number of versions returned in this page.")
    has_more: bool = Field(description="True when more versions follow.")
    next_offset: int | None = Field(default=None, description="Next version offset or null.")


class DocumentHealthIssue(BaseModel):
    code: str = Field(description="Stable issue code reported by the backend health check.")
    ref: str | None = Field(default=None, description="Reference or location the issue applies to.")


class DocumentHealthItem(BaseModel):
    file_id: str = Field(description="Document / file id.")
    filename: str = Field(description="Document filename.")
    issues: list[DocumentHealthIssue] = Field(
        default_factory=list, description="Issues found in this document (bounded list)."
    )


class DocumentsHealthResponse(BaseModel):
    knowledge_id: str = Field(description="Knowledge base id.")
    items: list[DocumentHealthItem] = Field(
        default_factory=list, description="Documents with health issues."
    )
    total: int = Field(description="Total number of documents with issues.")
    limit: int = Field(description="Page size used.")
    offset: int = Field(description="Offset used.")
    has_more: bool = Field(description="True when more items follow.")
    next_offset: int | None = Field(default=None, description="Next offset or null.")
    truncated: bool = Field(default=False, description="True if issues were clipped by the response limit.")


class DocumentMutationResponse(BaseModel):
    ok: bool = Field(default=True, description="Whether the operation succeeded.")
    knowledge_id: str | None = Field(default=None, description="Knowledge base id, when known.")
    file_id: str = Field(description="Document / file id.")
    filename: str | None = Field(default=None, description="Document filename.")
    operation: str = Field(description="Operation name (edit / insert / replace / restore / repair / image_insert).")
    applied: bool = Field(description="True when this call changed the document; false on replay/no-op.")
    idempotent_replay: bool = Field(
        default=False, description="True when a previous identical request_id result was replayed."
    )
    old_version: str | None = Field(default=None, description="Version before the operation.")
    new_version: str = Field(description="Opaque document version after the operation.")
    version: str = Field(description="Alias of new_version.")
    size: int = Field(description="Length in characters of the document after the operation.")
    request_id: str | None = Field(default=None, description="Idempotency key used for the operation.")
    attachments: list[DocumentAttachment] = Field(
        default_factory=list, description="Bounded attachment list after the operation."
    )
    index_state: Any = Field(default=None, description="Raw backend indexing state.")
    indexed: bool = Field(default=True, description="Best-effort indexing success flag.")
    index_status: dict[str, Any] = Field(
        default_factory=dict, description="Normalized indexing status details."
    )
    content_url: str | None = Field(default=None, description="Authenticated URL to the original file.")
    warnings: list[str] = Field(default_factory=list, description="Non-fatal warnings.")
    restored_from_version: str | None = Field(
        default=None, description="Historical version restored, when operation is restore."
    )
    changed: bool | None = Field(default=None, description="Whether content changed (repair).")


class ImageUploadInfo(BaseModel):
    file_id: str = Field(description="File id of the uploaded image.")
    filename: str = Field(description="Image filename.")
    source_path: str = Field(description="Normalized source path submitted to import v2.")
    directory_id: str | None = Field(default=None, description="Target knowledge directory id (null = root).")
    operation_id: str = Field(description="Import operation id (deterministic for a request_id).")
    url: str = Field(description="Relative authenticated content URL, /api/v1/files/{id}/content.")
    size: int = Field(description="Image size in bytes.")
    content_type: str | None = Field(default=None, description="Image content type.")
    status: str = Field(description="Import status (completed).")
    indexed: bool = Field(default=False, description="Images are not vector-indexed.")


class InsertedImageResponse(BaseModel):
    ok: bool = Field(default=True, description="Whether the image was uploaded and inserted.")
    knowledge_id: str = Field(description="Knowledge base id.")
    file_id: str = Field(description="Target document / file id.")
    filename: str | None = Field(default=None, description="Target document filename.")
    operation: str = Field(default="upload_insert_image", description="Operation name.")
    applied: bool = Field(description="True when the document was updated; false on replay.")
    idempotent_replay: bool = Field(default=False, description="True when replayed from request_id.")
    old_version: str = Field(description="Document version before insertion.")
    version: str = Field(description="Opaque document version after insertion.")
    new_version: str = Field(description="Alias of version.")
    size: int = Field(description="Document character length after insertion.")
    request_id: str | None = Field(default=None, description="Idempotency key.")
    image: ImageUploadInfo = Field(description="Uploaded image metadata.")
    inserted_ref: str = Field(description="Markdown reference inserted into the document.")
    attachments: list[DocumentAttachment] = Field(default_factory=list, description="Bounded attachments.")
    index_state: Any = Field(default=None, description="Raw backend indexing state.")
    indexed: bool = Field(default=True, description="Best-effort indexing success flag.")
    index_status: dict[str, Any] = Field(default_factory=dict, description="Normalized indexing status.")
    content_url: str | None = Field(default=None, description="Authenticated URL to the document.")
    warnings: list[str] = Field(default_factory=list, description="Non-fatal warnings.")


class RepairedReference(BaseModel):
    ref: str = Field(description="Original image reference (bounded).")
    old: str | None = Field(default=None, description="Previous target URL/path.")
    new: str | None = Field(default=None, description="Replacement URL/path.")
    file_id: str | None = Field(default=None, description="Resolved attachment file id.")
    reason: str | None = Field(default=None, description="Why the reference was repaired.")


class UnresolvedReference(BaseModel):
    ref: str = Field(description="Image reference that could not be repaired (bounded).")
    status: str = Field(description="Attachment status: missing | ambiguous | unavailable | external ...")
    reason: str = Field(description="Why it was left unchanged.")


class RepairReferencesResponse(BaseModel):
    ok: bool = Field(default=True, description="Whether the repair call completed.")
    knowledge_id: str = Field(description="Knowledge base id.")
    file_id: str = Field(description="Document / file id.")
    filename: str | None = Field(default=None, description="Document filename.")
    operation: str = Field(default="repair_references", description="Operation name.")
    applied: bool = Field(description="True when the document was updated.")
    changed: bool = Field(description="True when content changed.")
    idempotent_replay: bool = Field(default=False, description="True when replayed from request_id.")
    old_version: str = Field(description="Document version before repair.")
    version: str = Field(description="Opaque document version after repair.")
    new_version: str = Field(description="Alias of version.")
    size: int = Field(description="Document length after repair.")
    request_id: str | None = Field(default=None, description="Idempotency key.")
    repaired: list[RepairedReference] = Field(default_factory=list, description="References rewritten.")
    unresolved: list[UnresolvedReference] = Field(
        default_factory=list, description="References intentionally left unchanged."
    )
    skipped_external: list[str] = Field(
        default_factory=list, description="External references skipped without downloading."
    )
    attachments: list[DocumentAttachment] = Field(
        default_factory=list, description="Bounded attachment list after repair."
    )
    index_state: Any = Field(default=None, description="Raw backend indexing state.")
    indexed: bool = Field(default=True, description="Best-effort indexing success flag.")
    index_status: dict[str, Any] = Field(default_factory=dict, description="Normalized indexing status.")
    content_url: str | None = Field(default=None, description="Authenticated URL to the document.")
    warnings: list[str] = Field(default_factory=list, description="Non-fatal warnings.")
