"""Synthetic isolated tests for unified documents, attachments, versions, health,
image import/insertion and reference repair (no real data or network)."""

from __future__ import annotations

import base64
import hashlib
import json
import re
import uuid

import httpx
import pytest

from conftest import make_env
from openwebui_mcp.documents import scan_markdown_images
from openwebui_mcp.client import OpenWebUIError


def json_resp(data, status=200):
    return httpx.Response(status, json=data)


NOT_FOUND_DETAIL = "We could not find what you're looking for :/"


class FakeDocumentBackend:
    """In-memory mock of the new knowledge document API + image import v2."""

    def __init__(self):
        self.files: dict[str, dict] = {}
        self.kb_files: dict[str, list[str]] = {}
        self.kb_health: dict[str, list[dict]] = {}
        self.forbidden: set[str] = set()
        self.documents_enabled = True
        self.legacy_calls: list[str] = []
        self.raw_content_calls: list[str] = []
        self.import_calls: list[dict] = []
        self.import_results: dict[str, dict] = {}
        self.import_modes: list[str] = []
        self.put_calls: list[dict] = []
        self.version_put_calls: list[dict] = []
        self.mode_queue: list[str] = []
        self.seq = 1
        self.idem: dict[tuple[str, str], dict] = {}

    def add_document(
        self,
        file_id: str,
        content: str,
        *,
        filename: str = "doc.md",
        kb_id: str = "kb1",
        attachments: list[dict] | None = None,
        index_state=None,
    ):
        version = f"opaque-{file_id}-v1"
        rec = {
            "id": file_id,
            "filename": filename,
            "content_type": "text/markdown",
            "kb_ids": [kb_id],
            "directory_id": "dir-1",
            "content": content,
            "version": version,
            "versions": [
                {
                    "version": version,
                    "content": content,
                    "created_at": 1700000000.0,
                    "attachments": attachments,
                }
            ],
            "attachments": attachments,
            "index_state": index_state if index_state is not None else {"state": "completed"},
            "stale_index": f"STALE INDEX for {file_id}",
            "size": len(content.encode()),
            "status": "completed",
            "kind": "document",
        }
        self.files[file_id] = rec
        self.kb_files.setdefault(kb_id, [])
        if file_id not in self.kb_files[kb_id]:
            self.kb_files[kb_id].append(file_id)
        return rec

    def add_image(
        self,
        file_id: str,
        filename: str,
        *,
        kb_id: str = "kb1",
        directory_id: str | None = None,
        content: bytes = b"png",
    ):
        rec = {
            "id": file_id,
            "filename": filename,
            "content_type": "image/png",
            "kb_ids": [kb_id],
            "directory_id": directory_id,
            "content": content.decode("latin1"),
            "version": f"img-{file_id}",
            "versions": [],
            "attachments": [],
            "index_state": {"state": "completed"},
            "size": len(content),
            "status": "completed",
            "kind": "image",
        }
        self.files[file_id] = rec
        self.kb_files.setdefault(kb_id, [])
        if file_id not in self.kb_files[kb_id]:
            self.kb_files[kb_id].append(file_id)
        return rec

    # -------------------------------------------------------------- helpers

    def _compute_attachments(self, content: str) -> list[dict]:
        image_files = [
            f for f in self.files.values() if str(f["filename"]).lower().endswith((".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"))
        ]
        by_name: dict[str, list[dict]] = {}
        for f in image_files:
            by_name.setdefault(f["filename"].lower(), []).append(f)
        out = []
        for ref in scan_markdown_images(content)["refs"]:
            fid = None
            if ref["external"]:
                status = "external"
            else:
                m = re.match(r"^/api/v1/files/([^/]+)/content$", ref["dest"])
                if m:
                    fid = m.group(1)
                    status = "ready" if fid in self.files else "missing"
                else:
                    name = ref["decoded_path"].replace("\\", "/").split("/")[-1].lower()
                    matches = by_name.get(name, [])
                    if len(matches) == 1:
                        fid = matches[0]["id"]
                        status = "ready"
                    elif len(matches) > 1:
                        status = "ambiguous"
                    else:
                        status = "missing"
            out.append(
                {
                    "ref": ref["dest"],
                    "file_id": fid,
                    "alt": ref["alt"],
                    "status": status,
                }
            )
        return out

    def _payload(self, rec: dict, *, version: str | None = None, content: str | None = None, attachments=None):
        content = rec["content"] if content is None else content
        att = rec["attachments"]
        if att is None:
            att = self._compute_attachments(content)
        return {
            "file_id": rec["id"],
            "filename": rec["filename"],
            "content": content,
            "version": version or rec["version"],
            "attachments": att,
            "index_state": rec["index_state"],
        }

    def _record_version(self, rec: dict, content: str) -> str:
        # Mirror the backend's content-addressed behaviour: the same content maps
        # to the same opaque version id. MCP never parses the version string.
        for existing in rec["versions"]:
            if existing["content"] == content:
                rec["version"] = existing["version"]
                rec["content"] = content
                rec["size"] = len(content.encode())
                rec["attachments"] = None
                return existing["version"]
        self.seq += 1
        ver = f"{rec['id']}-v{len(rec['versions']) + 1}-{self.seq}"
        rec["versions"].append(
            {"version": ver, "content": content, "created_at": 1700000000.0 + self.seq, "attachments": None}
        )
        rec["version"] = ver
        rec["content"] = content
        rec["size"] = len(content.encode())
        rec["attachments"] = None
        return ver

    def _parse_multipart(self, rec) -> tuple[dict[str, str], str | None, bytes]:
        body = rec.content
        text = body.decode("latin1")
        fields: dict[str, str] = {}
        for m in re.finditer(r'name="([^"]+)"\r?\n\r?\n([^\r]*)\r?\n', text):
            fields[m.group(1)] = m.group(2)
        filename = None
        m = re.search(r'filename="([^"]*)"', text)
        if m:
            filename = m.group(1)
        return fields, filename, body

    # -------------------------------------------------------------- routing

    def handler(self, rec):
        method, path = rec.method, rec.path
        parts = path.split("/")

        if not self.documents_enabled and (
            "/documents" in path
        ):
            # Simulate an old open-webui build: FastAPI route-not-found detail.
            return json_resp({"detail": "Not Found"}, 404)

        # file metadata
        if method == "GET" and path.startswith("/api/v1/files/") and len(parts) == 5:
            fid = parts[4]
            f = self.files.get(fid)
            if not f:
                return json_resp({"detail": "not found"}, 404)
            return json_resp(
                {
                    "id": f["id"],
                    "filename": f["filename"],
                    "data": {"status": f["status"], "content": f.get("content", "")},
                    "meta": {
                        "name": f["filename"],
                        "content_type": f["content_type"],
                        "size": f["size"],
                        "status": f["status"],
                        "collection_name": f["kb_ids"][0] if f["kb_ids"] else None,
                    },
                    "updated_at": 1700000000,
                }
            )

        if method == "GET" and path.startswith("/api/v1/files/") and path.endswith("/data/content"):
            self.legacy_calls.append(path)
            fid = parts[4]
            return json_resp({"content": self.files[fid]["stale_index"]})
        if method == "POST" and path.startswith("/api/v1/files/") and path.endswith("/data/content/update"):
            self.legacy_calls.append(path)
            fid = parts[4]
            if fid in self.files:
                self.files[fid]["stale_index"] = rec.json.get("content")
            return json_resp({"content": rec.json.get("content")})
        if method == "GET" and path.startswith("/api/v1/files/") and path.endswith("/content"):
            self.raw_content_calls.append(path)
            fid = parts[4]
            return httpx.Response(200, content=self.files[fid].get("content", "").encode())

        # health
        if method == "GET" and re.match(r"^/api/v1/knowledge/[^/]+/documents/health$", path):
            kid = parts[4]
            if kid in self.forbidden:
                return json_resp({"detail": "Access prohibited."}, 403)
            if not self.documents_enabled:
                return json_resp({"detail": "Not Found"}, 404)
            if kid not in self.kb_files and kid not in self.kb_health:
                return json_resp({"detail": NOT_FOUND_DETAIL}, 404)
            items = self.kb_health.get(kid, [])
            try:
                limit = int(rec.params.get("limit", 50))
                offset = int(rec.params.get("offset", 0))
            except ValueError:
                return json_resp({"detail": "invalid query"}, 422)
            if limit < 1 or limit > 500 or offset < 0:
                return json_resp({"detail": "invalid query"}, 422)
            return json_resp(
                {
                    "items": items[offset:offset + limit],
                    "total": len(items),
                }
            )

        # import operation confirm
        m = re.match(r"^/api/v1/knowledge/([^/]+)/import/operations/([^/]+)$", path)
        if method == "GET" and m:
            kid, op = m.group(1), m.group(2)
            res = self.import_results.get(op)
            if res and res.get("knowledge_id") == kid:
                return json_resp(res)
            return json_resp({"detail": "not found"}, 404)

        # import file v2
        m = re.match(r"^/api/v1/knowledge/([^/]+)/import/file$", path)
        if method == "POST" and m:
            kid = m.group(1)
            if kid in self.forbidden:
                return json_resp({"detail": {"code": "access_denied", "stage": "authorization", "message": "forbidden"}}, 403)
            fields, filename, _ = self._parse_multipart(rec)
            call = {"knowledge_id": kid, "fields": fields, "filename": filename, "content": rec.content}
            self.import_calls.append(call)
            try:
                uuid.UUID(fields.get("operation_id", ""))
            except Exception:
                return json_resp({"detail": {"code": "invalid_operation", "stage": "validation", "message": "bad"}}, 422)
            if fields.get("kind") != "image":
                return json_resp({"detail": {"code": "invalid_type", "stage": "validation", "message": "bad"}}, 422)
            if "index_text" in fields:
                return json_resp({"detail": {"code": "invalid_type", "stage": "validation", "message": "bad"}}, 422)
            if not fields.get("source_path") or not re.fullmatch(r"[0-9a-f]{64}", fields.get("source_hash", "")):
                return json_resp({"detail": {"code": "invalid_hash", "stage": "validation", "message": "bad"}}, 422)
            if any(part == ".." for part in fields.get("source_path", "").split("/")):
                return json_resp({"detail": {"code": "invalid_path", "stage": "validation", "message": "bad"}}, 422)
            op = fields["operation_id"]
            mode = self.import_modes.pop(0) if self.import_modes else "ok"
            existing_file = next(
                (
                    f for f in self.files.values()
                    if f.get("import_operation_id") == op
                ),
                None,
            )
            if existing_file:
                if existing_file.get("import_source_hash") != fields.get("source_hash"):
                    return json_resp({"detail": {"code": "operation_conflict", "stage": "confirmation", "message": "conflict"}}, 409)
                return json_resp(existing_file["import_result"])
            if mode == "conflict":
                return json_resp({"detail": {"code": "operation_conflict", "stage": "confirmation", "message": "conflict"}}, 409)
            fid = f"img-{op[:8]}"
            self.add_image(
                fid,
                filename or "image.png",
                kb_id=kid,
                directory_id=fields.get("directory_id"),
                content=rec.content,
            )
            result = {
                "file_id": fid,
                "directory_id": fields.get("directory_id"),
                "source_path": fields.get("source_path"),
                "operation_id": op,
                "status": "completed",
                "indexed": False,
            }
            self.files[fid]["import_operation_id"] = op
            self.files[fid]["import_source_hash"] = fields.get("source_hash")
            self.files[fid]["import_result"] = result
            self.import_results[op] = {**result, "knowledge_id": kid}
            if mode == "unconfirmed":
                return json_resp({"detail": {"code": "operation_unconfirmed", "stage": "confirmation", "message": "unconfirmed"}}, 409)
            if mode == "windup_bad_status":
                return json_resp({**result, "status": "pending"})
            if mode == "windup_mismatch":
                return json_resp({**result, "source_path": "evil/other.png"})
            return json_resp(result)

        # knowledge files listing
        if method == "GET" and re.match(r"^/api/v1/knowledge/[^/]+/files$", path):
            kid = parts[4]
            items = []
            for fid in self.kb_files.get(kid, []):
                f = self.files.get(fid)
                if f:
                    items.append(
                        {
                            "id": f["id"],
                            "filename": f["filename"],
                            "directory_id": f.get("directory_id"),
                            "meta": {
                                "name": f["filename"],
                                "size": f["size"],
                                "content_type": f["content_type"],
                                "status": f["status"],
                            },
                        }
                    )
            return json_resp({"items": items, "total": len(items), "directories": []})

        # document versions list
        m = re.match(r"^/api/v1/knowledge/([^/]+)/documents/([^/]+)/versions$", path)
        if method == "GET" and m:
            kid, fid = m.group(1), m.group(2)
            if kid in self.forbidden:
                return json_resp({"detail": "Access prohibited."}, 403)
            f = self.files.get(fid)
            if not f or kid not in f["kb_ids"]:
                return json_resp({"detail": NOT_FOUND_DETAIL}, 404)
            return json_resp(
                {
                    "items": [
                        {"version": v["version"], "created_at": v["created_at"]}
                        for v in reversed(f["versions"])
                    ]
                }
            )

        # document version GET only; backend has no PUT /versions/{version}
        m = re.match(r"^/api/v1/knowledge/([^/]+)/documents/([^/]+)/versions/(.+)$", path)
        if m:
            kid, fid, ver = m.group(1), m.group(2), m.group(3)
            if method == "PUT":
                self.version_put_calls.append({"path": path, "body": rec.json})
                return json_resp({"detail": "Method Not Allowed"}, 405)
            if method != "GET":
                return json_resp({"detail": "Method Not Allowed"}, 405)
            if kid in self.forbidden:
                return json_resp({"detail": "Access prohibited."}, 403)
            f = self.files.get(fid)
            if not f or kid not in f["kb_ids"]:
                return json_resp({"detail": NOT_FOUND_DETAIL}, 404)
            entry = next((v for v in f["versions"] if v["version"] == ver), None)
            if not entry:
                return json_resp({"detail": "Version not found"}, 404)
            return json_resp(self._payload(f, version=entry["version"], content=entry["content"]))

        # document get/put
        m = re.match(r"^/api/v1/knowledge/([^/]+)/documents/([^/]+)$", path)
        if m and method in ("GET", "PUT"):
            kid, fid = m.group(1), m.group(2)
            if kid in self.forbidden:
                return json_resp({"detail": "Access prohibited."}, 403)
            f = self.files.get(fid)
            if not f or kid not in f["kb_ids"]:
                return json_resp({"detail": NOT_FOUND_DETAIL}, 404)
            if method == "GET":
                return json_resp(self._payload(f))
            body = rec.json or {}
            self.put_calls.append({"knowledge_id": kid, "file_id": fid, "body": body})
            rid = body.get("request_id")
            expected = body.get("expected_version")
            if not isinstance(rid, str) or not rid or len(rid) > 200:
                return json_resp({"detail": "request_id is required (1..200 chars)"}, 422)
            if not isinstance(expected, str) or not expected or len(expected) > 512:
                return json_resp({"detail": "expected_version is required"}, 422)
            key = (fid, rid)
            if key in self.idem:
                prior_body, prior_resp = self.idem[key]
                if prior_body != body:
                    return json_resp(
                        {"detail": {"code": "idempotency_conflict", "message": "different payload"}},
                        409,
                    )
                return json_resp(prior_resp)
            if expected != f["version"]:
                return json_resp(
                    {
                        "detail": {
                            "code": "version_conflict",
                            "message": "Document changed since it was read.",
                            "current_version": f["version"],
                        }
                    },
                    409,
                )
            mode = self.mode_queue.pop(0) if self.mode_queue else "ok"
            if mode == "timeout_before":
                raise httpx.ReadTimeout("simulated timeout before document put")
            content = body.get("content")
            new_ver = self._record_version(f, content)
            payload = self._payload(f, version=new_ver)
            self.idem[key] = (body, payload)
            if mode == "timeout_after":
                raise httpx.ReadTimeout("simulated timeout after document put")
            return json_resp(payload)

        raise AssertionError((method, path, rec.params))


def setup(files=None, images=None):
    backend = FakeDocumentBackend()
    for spec in files or []:
        backend.add_document(**spec) if isinstance(spec, dict) else backend.add_document(*spec)
    for spec in images or []:
        backend.add_image(**spec) if isinstance(spec, dict) else backend.add_image(*spec)
    tools, router, client = make_env(backend.handler)
    return tools, backend, router


async def test_get_document_attachments_and_health_are_paged_and_bounded():
    content = (
        "# Doc\n\n"
        "![ready](/api/v1/files/img1/content)\n"
        "![missing](pic.png)\n"
        "![ext](https://example.com/x.png)\n"
    )
    tools, backend, _ = setup(
        files=[{"file_id": "f1", "content": content, "attachments": [
            {"ref": "/api/v1/files/img1/content", "file_id": "img1", "alt": "ready", "status": "ready"},
            {"ref": "pic.png", "file_id": None, "alt": "missing", "status": "missing"},
            {"ref": "https://example.com/x.png", "file_id": None, "alt": "ext", "status": "external"},
        ]}],
        images=[{"file_id": "img1", "filename": "pic.png"}],
    )
    backend.kb_health["kb1"] = [
        {"file_id": f"f{i}", "filename": f"d{i}.md", "issues": [{"code": "missing_attachment", "ref": "x" * 900}]}
        for i in range(5)
    ]

    doc = await tools["get_knowledge_document"]("kb1", "f1", offset=6, limit=10)
    assert doc["knowledge_id"] == "kb1" and doc["file_id"] == "f1"
    assert doc["content"] == content[6:16]
    assert doc["total_length"] == len(content) and doc["has_more"] is True
    assert doc["next_offset"] == 16
    assert doc["version"] == "opaque-f1-v1"  # opaque, not a content hash
    assert [a["status"] for a in doc["attachments"]] == ["ready", "missing", "external"]
    assert doc["attachments"][0]["file_id"] == "img1"
    assert doc["index_state"] == {"state": "completed"}

    atts = await tools["get_document_attachments"]("kb1", "f1", offset=1, limit=1)
    assert atts["total"] == 3 and atts["count"] == 1 and atts["has_more"] is True
    assert atts["next_offset"] == 2
    assert atts["attachments"][0]["status"] == "missing"
    assert atts["attachment_counts"] == {
        "ready": 1, "missing": 1, "ambiguous": 0, "external": 1, "unavailable": 0
    }
    assert "content" not in atts

    health = await tools["check_documents_health"]("kb1", limit=2, offset=1)
    assert health["total"] == 5 and health["offset"] == 1 and health["limit"] == 2
    assert len(health["items"]) == 2 and health["has_more"] is True
    assert health["next_offset"] == 3
    # long refs are clipped to the response bound
    assert len(health["items"][0]["issues"][0]["ref"]) <= 512 + 1
    # backend accepts limit up to 500; invalid paging is rejected before the call
    big = await tools["check_documents_health"]("kb1", limit=500, offset=0)
    assert big["limit"] == 500 and big["total"] == 5
    with pytest.raises(ValueError, match="limit must be between 1 and 500"):
        await tools["check_documents_health"]("kb1", limit=501)
    with pytest.raises(ValueError, match="limit must be between 1 and 500"):
        await tools["check_documents_health"]("kb1", limit=0)
    with pytest.raises(ValueError, match="offset must be non-negative"):
        await tools["check_documents_health"]("kb1", offset=-1)


async def test_existing_read_and_edit_tools_use_authoritative_document_api():
    content = "# 标题\n\n旧词内容\n\n![a](a.png)\n"
    tools, backend, router = setup(
        files=[{"file_id": "f1", "content": content, "filename": "笔记.md",
                "index_state": {"state": "completed"}}],
        images=[{"file_id": "img1", "filename": "a.png"}],
    )
    backend.files["f1"]["stale_index"] = "STALE INDEX TEXT"
    backend.files["f1"]["attachments"] = [
        {"ref": "a.png", "file_id": "img1", "alt": "a", "status": "ready"}
    ]

    read = await tools["read_file_content"]("f1", knowledge_id="kb1")
    assert read["content"] == content  # authoritative original, not stale index
    assert read["version"] == "opaque-f1-v1"
    assert read["knowledge_id"] == "kb1"
    chunks = await tools["read_knowledge_file_chunks"]("f1", knowledge_id="kb1")
    assert chunks["version"] == "opaque-f1-v1"
    assert "旧词内容" in chunks["chunks"][0]["text"]
    assert backend.legacy_calls == [] and backend.raw_content_calls == []

    edited = await tools["edit_knowledge_file"](
        "f1", old_string="旧词", new_string="新词",
        expected_version="opaque-f1-v1", request_id="edit-1", knowledge_id="kb1",
    )
    assert edited["ok"] is True and edited["applied"] is True
    assert edited["old_version"] == "opaque-f1-v1"
    assert edited["version"] == edited["new_version"] != "opaque-f1-v1"
    assert edited["knowledge_id"] == "kb1"
    assert edited["index_state"] == {"state": "completed"}
    assert edited["attachments"][0]["status"] == "ready"
    assert backend.put_calls[-1]["body"] == {
        "content": "# 标题\n\n新词内容\n\n![a](a.png)\n",
        "expected_version": "opaque-f1-v1",
        "request_id": "edit-1",
    }
    assert backend.legacy_calls == []
    assert backend.files["f1"]["content"] == "# 标题\n\n新词内容\n\n![a](a.png)\n"

    # insert + replace also route through the document PUT
    ins = await tools["insert_knowledge_content"](
        "f1", content="补充", anchor="# 标题", expected_version=edited["version"],
        knowledge_id="kb1",
    )
    assert ins["applied"] is True and "补充" in backend.files["f1"]["content"]

    # stale expected_version -> version conflict, document untouched
    before = backend.files["f1"]["content"]
    with pytest.raises(ValueError, match="version conflict"):
        await tools["edit_knowledge_file"](
            "f1", old_string="新词", new_string="X",
            expected_version="opaque-f1-v1", knowledge_id="kb1",
        )
    assert backend.files["f1"]["content"] == before

    # 409 from backend (with request_id retry path) is surfaced as version conflict
    backend.files["f1"]["version"] = "changed-externally"
    with pytest.raises(ValueError, match="version conflict"):
        await tools["edit_knowledge_file"](
            "f1", old_string="新词", new_string="X",
            expected_version=ins["version"], request_id="edit-conflict",
            knowledge_id="kb1",
        )
    assert backend.legacy_calls == []


async def test_document_versions_history_and_restore_tools():
    tools, backend, _ = setup(files=[{"file_id": "f1", "content": "v1"}])
    e1 = await tools["replace_knowledge_file"](
        "f1", content="v2", expected_version="opaque-f1-v1", request_id="r1", knowledge_id="kb1"
    )
    e2 = await tools["replace_knowledge_file"](
        "f1", content="v3", expected_version=e1["version"], request_id="r2", knowledge_id="kb1"
    )
    v0 = "opaque-f1-v1"
    v1, v2 = e1["version"], e2["version"]

    listing = await tools["list_document_versions"]("kb1", "f1", limit=2, offset=0)
    assert listing["total"] == 3 and len(listing["items"]) == 2
    assert listing["items"][0]["version"] == v2 and listing["has_more"] is True
    assert listing["next_offset"] == 2
    all_items = (await tools["list_document_versions"]("kb1", "f1"))["items"]
    assert [i["version"] for i in all_items] == [v2, v1, v0]

    historical = await tools["get_document_version"]("kb1", "f1", v0, limit=100)
    assert historical["content"] == "v1" and historical["version"] == v0
    assert "attachments" in historical and "index_state" in historical
    with pytest.raises(OpenWebUIError) as missing_ver:
        await tools["get_document_version"]("kb1", "f1", "no-such-version")
    assert missing_ver.value.status == 404

    # existing version tools also use the backend document versions with knowledge_id
    legacy_shape = await tools["list_knowledge_file_versions"]("f1", knowledge_id="kb1")
    assert legacy_shape["current_version"] == v2
    assert [v["version"] for v in legacy_shape["versions"]] == [v2, v1, v0]
    old = await tools["get_knowledge_file_version"]("f1", v0, knowledge_id="kb1")
    assert old["content"] == "v1"

    restored = await tools["restore_document_version"](
        "kb1", "f1", v0, expected_version=v2, request_id="restore-1"
    )
    assert restored["applied"] is True
    assert restored["restored_from_version"] == v0
    assert restored["version"] != v2
    # Restore = GET /versions/{version} then PUT /documents/{file_id} with content,
    # expected_version and required request_id (there is no PUT /versions/{version}).
    assert backend.version_put_calls == []
    restore_put = backend.put_calls[-1]["body"]
    assert restore_put == {
        "content": "v1",
        "expected_version": v2,
        "request_id": "restore-1",
    }
    assert backend.files["f1"]["content"] == "v1"

    # existing restore_knowledge_file also reads the historical body and PUTs the document
    legacy_restore = await tools["restore_knowledge_file"](
        "f1", version=v1, expected_version=restored["version"], request_id="restore-legacy-1",
        knowledge_id="kb1",
    )
    assert legacy_restore["applied"] is True
    assert backend.files["f1"]["content"] == "v2"
    legacy_put = backend.put_calls[-1]["body"]
    assert legacy_put["content"] == "v2"
    assert legacy_put["request_id"] == "restore-legacy-1"
    assert legacy_put["expected_version"] == restored["version"]
    assert backend.version_put_calls == []

    with pytest.raises(ValueError, match="version conflict"):
        await tools["restore_document_version"](
            "kb1", "f1", v1, expected_version=v2, request_id="restore-bad"
        )
    assert backend.version_put_calls == []


async def test_edit_timeout_retry_is_idempotent_with_document_backend():
    tools, backend, _ = setup(files=[{"file_id": "f1", "content": "A B\n"}])
    backend.mode_queue.append("timeout_after")
    first = await tools["edit_knowledge_file"](
        "f1", old_string="A", new_string="A1",
        expected_version="opaque-f1-v1", request_id="timeout-edit", knowledge_id="kb1",
    )
    assert first["applied"] is True
    assert backend.files["f1"]["content"] == "A1 B\n"
    puts_after_first = len(backend.put_calls)

    retry = await tools["edit_knowledge_file"](
        "f1", old_string="A", new_string="A1",
        expected_version="opaque-f1-v1", request_id="timeout-edit", knowledge_id="kb1",
    )
    assert retry["applied"] is False and retry["idempotent_replay"] is True
    assert backend.files["f1"]["content"] == "A1 B\n"
    assert len(backend.put_calls) == puts_after_first


async def test_upload_and_insert_image_import_v2_idempotent_and_optimistic():
    tools, backend, _ = setup(
        files=[{"file_id": "f1", "content": "# 文档\n\n## 图表\n\n正文\n"}],
    )
    raw = b"\x89PNG\r\n\x1a\nfake"
    b64 = base64.b64encode(raw).decode()
    args = dict(
        knowledge_id="kb1",
        file_id="f1",
        filename="diagram.png",
        content_base64=b64,
        alt="示意图",
        anchor="## 图表",
        anchor_type="heading",
        position="after",
        expected_version="opaque-f1-v1",
        request_id="img-req-1",
    )
    res = await tools["upload_and_insert_image"](**args)
    assert res["applied"] is True and res["ok"] is True
    image = res["image"]
    assert image["filename"] == "diagram.png"
    assert image["url"] == f"/api/v1/files/{image['file_id']}/content"
    assert image["indexed"] is False
    assert res["inserted_ref"] == f"![示意图](/api/v1/files/{image['file_id']}/content)"
    content_after = backend.files["f1"]["content"]
    assert content_after == (
        f"# 文档\n\n## 图表\n![示意图](/api/v1/files/{image['file_id']}/content)\n\n正文\n"
    )
    assert len(backend.import_calls) == 1
    call = backend.import_calls[0]
    assert call["fields"]["kind"] == "image"
    assert call["fields"]["source_path"] == "diagram.png"
    assert call["fields"]["source_hash"] == hashlib.sha256(raw).hexdigest()
    assert "index_text" not in call["fields"]
    assert uuid.UUID(call["fields"]["operation_id"])
    assert backend.put_calls[-1]["body"] == {
        "content": content_after,
        "expected_version": "opaque-f1-v1",
        "request_id": "img-req-1",
    }
    assert backend.raw_content_calls == []

    # Retry with same request_id: replay without a second import/upload or doc PUT.
    put_count = len(backend.put_calls)
    replay = await tools["upload_and_insert_image"](**args)
    assert replay["applied"] is False and replay["idempotent_replay"] is True
    assert replay["image"]["file_id"] == image["file_id"]
    assert len(backend.import_calls) == 1
    assert len(backend.put_calls) == put_count

    # Stale expected_version is rejected before uploading the image.
    with pytest.raises(ValueError, match="version conflict"):
        await tools["upload_and_insert_image"](
            knowledge_id="kb1", file_id="f1", filename="other.png",
            content_base64=b64, expected_version="opaque-f1-v1", request_id="img-stale",
        )
    assert len(backend.import_calls) == 1

    with pytest.raises(ValueError, match="image extension"):
        await tools["upload_and_insert_image"](
            knowledge_id="kb1", file_id="f1", filename="not-image.txt",
            content_base64=b64, expected_version=res["version"],
        )
    with pytest.raises(ValueError, match="content_base64"):
        await tools["upload_and_insert_image"](
            knowledge_id="kb1", file_id="f1", filename="x.png",
            content_base64="", expected_version=res["version"],
        )
    for bad_name, pattern in [
        ("../evil.png", "plain image filename"),
        ("a%2Fb.png", "percent-encoded"),
        ("C:evil.png", "Windows drive prefix"),
    ]:
        with pytest.raises(ValueError, match=pattern):
            await tools["upload_and_insert_image"](
                knowledge_id="kb1", file_id="f1", filename=bad_name,
                content_base64=b64, expected_version=res["version"],
            )

    # Import 409 operation_unconfirmed is resolved through the operations endpoint.
    backend.import_modes.append("unconfirmed")
    confirmed = await tools["upload_and_insert_image"](
        knowledge_id="kb1", file_id="f1", filename="confirm.png",
        content_base64=b64, directory_id="dir-img", expected_version=res["version"],
        request_id="img-confirm-1",
    )
    assert confirmed["applied"] is True
    assert confirmed["image"]["directory_id"] == "dir-img"
    assert backend.import_calls[-1]["fields"]["directory_id"] == "dir-img"
    assert backend.import_calls[-1]["fields"]["source_path"] == "confirm.png"

    # Import 409 operation_conflict is a hard error (confirmed old operation not reused).
    backend.import_modes.append("conflict")
    puts_before = len(backend.put_calls)
    with pytest.raises(ValueError, match="operation_conflict"):
        await tools["upload_and_insert_image"](
            knowledge_id="kb1", file_id="f1", filename="conflict.png",
            content_base64=b64, expected_version=confirmed["version"],
            request_id="img-conflict-1",
        )
    assert len(backend.put_calls) == puts_before

    # Invalid 200 body (wrong source_path) is not trusted; confirmation must match.
    backend.import_modes.append("windup_mismatch")
    verified = await tools["upload_and_insert_image"](
        knowledge_id="kb1", file_id="f1", filename="verified.png",
        content_base64=b64, expected_version=confirmed["version"],
        request_id="img-verified-1",
    )
    assert verified["applied"] is True
    assert verified["image"]["source_path"] == "verified.png"
    assert verified["image"]["operation_id"] == backend.import_calls[-1]["fields"]["operation_id"]

    # Invalid 200 status also goes through confirmation; final mismatch fails.
    backend.import_modes.append("windup_bad_status")
    bad = await tools["upload_and_insert_image"](
        knowledge_id="kb1", file_id="f1", filename="badstatus.png",
        content_base64=b64, expected_version=verified["version"],
        request_id="img-badstatus-1",
    )
    assert bad["applied"] is True
    assert bad["image"]["status"] == "completed"


async def test_repair_document_references_rewrites_unique_leaves_ambiguous_and_external():
    content = (
        "# 图集\n"
        "![ok](/api/v1/files/img1/content)\n"
        "![missing](pic.png)\n"
        "<img src=\"pic.png\" alt=\"html pic\" />\n"
        "![amb](dup.png)\n"
        "![ext](https://example.com/never-download.png)\n"
        "![gone](nope.png)\n"
    )
    attachments = [
        {"ref": "/api/v1/files/img1/content", "file_id": "img1", "alt": "ok", "status": "ready"},
        {"ref": "pic.png", "file_id": None, "alt": "missing", "status": "missing"},
        {"ref": "pic.png", "file_id": None, "alt": "html pic", "status": "missing"},
        {"ref": "dup.png", "file_id": None, "alt": "amb", "status": "ambiguous"},
        {"ref": "https://example.com/never-download.png", "file_id": None, "alt": "ext", "status": "external"},
        {"ref": "nope.png", "file_id": None, "alt": "gone", "status": "missing"},
    ]
    tools, backend, _ = setup(
        files=[{"file_id": "f1", "content": content, "attachments": attachments}],
        images=[
            {"file_id": "img1", "filename": "pic.png"},
            {"file_id": "d1", "filename": "dup.png"},
            {"file_id": "d2", "filename": "dup.png"},
        ],
    )
    res = await tools["repair_document_references"](
        "kb1", "f1", expected_version="opaque-f1-v1", request_id="repair-1"
    )
    assert res["applied"] is True and res["changed"] is True
    updated = backend.files["f1"]["content"]
    assert f"![missing](/api/v1/files/img1/content)" in updated
    assert '<img src="/api/v1/files/img1/content" alt="html pic" />' in updated
    assert "![amb](dup.png)" in updated  # ambiguous left untouched
    assert "![ext](https://example.com/never-download.png)" in updated  # external untouched
    assert "![gone](nope.png)" in updated
    assert any(r["file_id"] == "img1" for r in res["repaired"])
    assert {u["status"] for u in res["unresolved"]} >= {"ambiguous", "missing"}
    assert any("example.com" in s for s in res["skipped_external"])
    # external links and raw file contents were never downloaded
    assert backend.raw_content_calls == []

    # replay with same request_id does not write again
    puts = len(backend.put_calls)
    replay = await tools["repair_document_references"](
        "kb1", "f1", expected_version="opaque-f1-v1", request_id="repair-1"
    )
    assert replay["applied"] is False and replay["idempotent_replay"] is True
    assert len(backend.put_calls) == puts

    # explicit replacement resolves the ambiguous reference on the next version
    res2 = await tools["repair_document_references"](
        "kb1", "f1", expected_version=res["version"], request_id="repair-2",
        replacements={"dup.png": "d2"},
    )
    assert res2["applied"] is True
    assert f"![amb](/api/v1/files/d2/content)" in backend.files["f1"]["content"]

    # no remaining changes -> no PUT
    puts = len(backend.put_calls)
    noop = await tools["repair_document_references"](
        "kb1", "f1", expected_version=res2["version"], request_id="repair-3"
    )
    assert noop["applied"] is False and noop["changed"] is False
    assert len(backend.put_calls) == puts


async def test_authorization_errors_propagate_and_never_fall_back():
    tools, backend, _ = setup(
        files=[
            {"file_id": "f1", "content": "secret"},
            {"file_id": "f2", "content": "other kb", "kb_id": "kb-other"},
        ]
    )
    backend.forbidden.add("kb1")
    with pytest.raises(OpenWebUIError) as exc:
        await tools["get_knowledge_document"]("kb1", "f1")
    assert exc.value.status == 403
    with pytest.raises(OpenWebUIError) as exc2:
        await tools["read_file_content"]("f1", knowledge_id="kb1")
    assert exc2.value.status == 403
    with pytest.raises(OpenWebUIError) as exc3:
        await tools["edit_knowledge_file"](
            "f1", "secret", "x", expected_version="opaque-f1-v1", knowledge_id="kb1"
        )
    assert exc3.value.status == 403
    assert backend.legacy_calls == []

    # New-backend resource 404 (not linked / blocked) carries Open WebUI's
    # application 404 detail and must propagate, never fall back to legacy content.
    backend.forbidden.clear()
    with pytest.raises(OpenWebUIError) as exc4:
        await tools["get_knowledge_document"]("kb1", "f2")
    assert exc4.value.status == 404
    with pytest.raises(OpenWebUIError) as exc5:
        await tools["read_file_content"]("f2", knowledge_id="kb1")
    assert exc5.value.status == 404
    with pytest.raises(OpenWebUIError) as exc6:
        await tools["edit_knowledge_file"](
            "f2", "other", "x", expected_version="opaque-f2-v1", knowledge_id="kb1"
        )
    assert exc6.value.status == 404
    with pytest.raises(OpenWebUIError) as exc7:
        await tools["get_knowledge_document"]("missing-kb", "f1")
    assert exc7.value.status == 404
    with pytest.raises(OpenWebUIError) as exc8:
        await tools["check_documents_health"]("missing-kb")
    assert exc8.value.status == 404
    assert backend.legacy_calls == []


async def test_all_document_puts_send_required_request_id_when_omitted():
    tools, backend, _ = setup(files=[{"file_id": "f1", "content": "old"}])
    res = await tools["replace_knowledge_file"](
        "f1", content="new", expected_version="opaque-f1-v1", knowledge_id="kb1"
    )
    assert res["applied"] is True
    body = backend.put_calls[-1]["body"]
    assert isinstance(body.get("request_id"), str) and 0 < len(body["request_id"]) <= 200
    assert "content" in body and "expected_version" in body

    # restore without request_id also generates one and PUTs the document
    res2 = await tools["restore_document_version"](
        "kb1", "f1", "opaque-f1-v1", expected_version=res["version"]
    )
    assert res2["applied"] is True
    body2 = backend.put_calls[-1]["body"]
    assert isinstance(body2.get("request_id"), str) and 0 < len(body2["request_id"]) <= 200
    assert body2["content"] == "old"
    assert backend.version_put_calls == []


async def test_legacy_backend_without_document_routes_still_works():
    tools, backend, _ = setup(files=[{"file_id": "f1", "content": "legacy body"}])
    backend.documents_enabled = False
    # legacy read uses /data/content
    read = await tools["read_file_content"]("f1")
    assert read["content"] == "STALE INDEX for f1"
    assert backend.legacy_calls  # fallback was actually used
    # legacy edit falls back to /data/content/update and returns sha256 version
    edited = await tools["edit_knowledge_file"](
        "f1", old_string="STALE", new_string="NEW", expected_version=read["version"]
    )
    assert edited["applied"] is True
    assert any(p.endswith("/data/content/update") for p in backend.legacy_calls)
