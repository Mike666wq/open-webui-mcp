"""Persistent edit history for knowledge-base files.

Kept in a small SQLite database under the service state directory so history,
idempotency records and version snapshots survive restarts. Content is stored
zlib-compressed and addressed by a content hash; no plaintext temp files are
written to the caller's machine.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
import time
import zlib
from typing import Any

VERSION_PREFIX = "sha256:"
VERSION_HEX_LEN = 16


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_version(text: str) -> str:
    return VERSION_PREFIX + content_sha256(text)[:VERSION_HEX_LEN]


def normalize_version(value: str) -> str:
    """Normalize an opaque version returned by the tools (also accepts full sha256 hex)."""
    raw = (value or "").strip()
    if not raw:
        raise ValueError("version must not be empty")
    if raw.startswith(VERSION_PREFIX):
        raw = raw[len(VERSION_PREFIX):]
    raw = raw.strip().lower()
    if re.fullmatch(r"[0-9a-f]{64}", raw):
        raw = raw[:VERSION_HEX_LEN]
    if not re.fullmatch(rf"[0-9a-f]{{{VERSION_HEX_LEN}}}", raw):
        raise ValueError(
            "invalid version (expected a value like the one returned by read_file_content, e.g. sha256:0123456789abcdef)"
        )
    return VERSION_PREFIX + raw


def _compress(text: str) -> bytes:
    return zlib.compress(text.encode("utf-8"), level=6)


def _decompress(blob: bytes | memoryview | None) -> str:
    if blob is None:
        return ""
    if isinstance(blob, memoryview):
        blob = blob.tobytes()
    return zlib.decompress(blob).decode("utf-8")


class EditStore:
    def __init__(self, state_dir: str):
        self.state_dir = state_dir
        self.path = os.path.join(state_dir, "file_edits.sqlite3")
        self._lock = threading.RLock()
        os.makedirs(state_dir, mode=0o700, exist_ok=True)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 30000")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS versions (
                    file_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    sha256 TEXT NOT NULL,
                    content BLOB NOT NULL,
                    size INTEGER NOT NULL,
                    filename TEXT,
                    op TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (file_id, version)
                );
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    file_id TEXT NOT NULL,
                    version TEXT NOT NULL,
                    op TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    request_id TEXT,
                    base_version TEXT,
                    summary TEXT,
                    result_json TEXT
                );
                CREATE TABLE IF NOT EXISTS operations (
                    file_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    op TEXT NOT NULL,
                    status TEXT NOT NULL,
                    base_version TEXT,
                    target_version TEXT NOT NULL,
                    target_content BLOB NOT NULL,
                    filename TEXT,
                    summary TEXT,
                    result_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (file_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS document_operations (
                    file_id TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    knowledge_id TEXT,
                    op TEXT NOT NULL,
                    status TEXT NOT NULL,
                    base_version TEXT,
                    target_version TEXT,
                    target_content BLOB NOT NULL,
                    filename TEXT,
                    summary TEXT,
                    result_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (file_id, request_id)
                );
                CREATE INDEX IF NOT EXISTS idx_versions_file ON versions(file_id, updated_at DESC);
                CREATE INDEX IF NOT EXISTS idx_events_file ON events(file_id, id DESC);
                """
            )

    # ------------------------------------------------------------------ rows

    @staticmethod
    def _version_row(row: sqlite3.Row, *, with_content: bool = False) -> dict[str, Any]:
        out = {
            "file_id": row["file_id"],
            "version": row["version"],
            "sha256": row["sha256"],
            "size": row["size"],
            "filename": row["filename"],
            "op": row["op"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if with_content:
            out["content"] = _decompress(row["content"])
        return out

    @staticmethod
    def _operation_row(row: sqlite3.Row, *, with_content: bool = False) -> dict[str, Any]:
        out = {
            "file_id": row["file_id"],
            "request_id": row["request_id"],
            "op": row["op"],
            "status": row["status"],
            "base_version": row["base_version"],
            "target_version": row["target_version"],
            "filename": row["filename"],
            "summary": row["summary"],
            "result_json": row["result_json"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if with_content:
            out["target_content"] = _decompress(row["target_content"])
        return out

    def _store_version_locked(
        self,
        conn: sqlite3.Connection,
        file_id: str,
        text: str,
        *,
        filename: str | None,
        op: str,
        now: float,
        version: str | None = None,
        update_existing_op: bool = False,
    ) -> str:
        ver = version or content_version(text)
        sha = content_sha256(text)
        existing = conn.execute(
            "SELECT version FROM versions WHERE file_id = ? AND version = ?", (file_id, ver)
        ).fetchone()
        if existing:
            if update_existing_op:
                conn.execute(
                    "UPDATE versions SET updated_at = ?, filename = COALESCE(?, filename), op = ? WHERE file_id = ? AND version = ?",
                    (now, filename, op, file_id, ver),
                )
            else:
                conn.execute(
                    "UPDATE versions SET updated_at = ?, filename = COALESCE(?, filename) WHERE file_id = ? AND version = ?",
                    (now, filename, file_id, ver),
                )
        else:
            conn.execute(
                "INSERT INTO versions(file_id, version, sha256, content, size, filename, op, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (file_id, ver, sha, _compress(text), len(text), filename, op, now, now),
            )
        return ver

    # ------------------------------------------------------------------ API

    def versions_for(self, file_id: str, *, limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        with self._lock, self._connect() as conn:
            total = conn.execute(
                "SELECT COUNT(*) AS c FROM versions WHERE file_id = ?", (file_id,)
            ).fetchone()["c"]
            rows = conn.execute(
                "SELECT * FROM versions WHERE file_id = ? ORDER BY updated_at DESC, created_at DESC LIMIT ? OFFSET ?",
                (file_id, int(limit), int(offset)),
            ).fetchall()
            return [self._version_row(r) for r in rows], int(total)

    def get_version(self, file_id: str, version: str, *, with_content: bool = False) -> dict[str, Any] | None:
        ver = normalize_version(version)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM versions WHERE file_id = ? AND version = ?", (file_id, ver)
            ).fetchone()
            if not row:
                return None
            return self._version_row(row, with_content=with_content)

    def get_operation(self, file_id: str, request_id: str, *, with_content: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM operations WHERE file_id = ? AND request_id = ?", (file_id, request_id)
            ).fetchone()
            if not row:
                return None
            return self._operation_row(row, with_content=with_content)

    def begin_operation(
        self,
        file_id: str,
        request_id: str,
        op: str,
        base_content: str,
        target_content: str,
        *,
        filename: str | None,
        summary: str | None = None,
    ) -> None:
        now = time.time()
        base_version = content_version(base_content)
        target_version = content_version(target_content)
        with self._lock, self._connect() as conn:
            self._store_version_locked(
                conn, file_id, base_content, filename=filename, op="baseline", now=now, version=base_version
            )
            conn.execute(
                "INSERT INTO operations(file_id, request_id, op, status, base_version, target_version, "
                "target_content, filename, summary, result_json, created_at, updated_at) "
                "VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, NULL, ?, ?) "
                "ON CONFLICT(file_id, request_id) DO UPDATE SET op=excluded.op, status='pending', "
                "base_version=excluded.base_version, target_version=excluded.target_version, "
                "target_content=excluded.target_content, filename=excluded.filename, summary=excluded.summary, "
                "result_json=NULL, updated_at=excluded.updated_at",
                (
                    file_id,
                    request_id,
                    op,
                    base_version,
                    target_version,
                    _compress(target_content),
                    filename,
                    summary,
                    now,
                    now,
                ),
            )

    def complete_operation(
        self,
        file_id: str,
        request_id: str,
        op: str,
        base_version: str | None,
        target_content: str,
        *,
        filename: str | None,
        summary: str | None,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        now = time.time()
        target_version = content_version(target_content)
        result = {
            **result,
            "file_id": file_id,
            "filename": filename,
            "operation": op,
            "old_version": normalize_version(base_version) if base_version else None,
            "new_version": target_version,
            "version": target_version,
            "size": len(target_content),
            "request_id": request_id,
        }
        result_json = json.dumps(result, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            self._store_version_locked(
                conn,
                file_id,
                target_content,
                filename=filename,
                op=op,
                now=now,
                version=target_version,
                update_existing_op=True,
            )
            conn.execute(
                "INSERT INTO events(file_id, version, op, created_at, request_id, base_version, summary, result_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    file_id,
                    target_version,
                    op,
                    now,
                    request_id,
                    normalize_version(base_version) if base_version else None,
                    summary,
                    result_json,
                ),
            )
            conn.execute(
                "UPDATE operations SET status='completed', result_json=?, updated_at=? "
                "WHERE file_id=? AND request_id=?",
                (result_json, now, file_id, request_id),
            )
        return result

    def mark_failed(self, file_id: str, request_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE operations SET status='failed', updated_at=? WHERE file_id=? AND request_id=?",
                (time.time(), file_id, request_id),
            )

    # -------------------------------------------- document API operations (opaque versions)

    @staticmethod
    def _document_operation_row(row: sqlite3.Row, *, with_content: bool = False) -> dict[str, Any]:
        out = {
            "file_id": row["file_id"],
            "request_id": row["request_id"],
            "knowledge_id": row["knowledge_id"],
            "op": row["op"],
            "status": row["status"],
            "base_version": row["base_version"],
            "target_version": row["target_version"],
            "filename": row["filename"],
            "summary": row["summary"],
            "result_json": row["result_json"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if with_content:
            out["target_content"] = _decompress(row["target_content"])
        return out

    def get_document_operation(
        self, file_id: str, request_id: str, *, with_content: bool = False
    ) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM document_operations WHERE file_id = ? AND request_id = ?",
                (file_id, request_id),
            ).fetchone()
            if not row:
                return None
            return self._document_operation_row(row, with_content=with_content)

    def begin_document_operation(
        self,
        file_id: str,
        request_id: str,
        *,
        knowledge_id: str | None,
        op: str,
        base_version: str | None,
        target_version: str | None,
        target_content: str,
        filename: str | None,
        summary: str | None = None,
    ) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO document_operations(file_id, request_id, knowledge_id, op, status, "
                "base_version, target_version, target_content, filename, summary, result_json, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, NULL, ?, ?) "
                "ON CONFLICT(file_id, request_id) DO UPDATE SET knowledge_id=excluded.knowledge_id, "
                "op=excluded.op, status='pending', base_version=excluded.base_version, "
                "target_version=excluded.target_version, target_content=excluded.target_content, "
                "filename=excluded.filename, summary=excluded.summary, result_json=NULL, "
                "updated_at=excluded.updated_at",
                (
                    file_id,
                    request_id,
                    knowledge_id,
                    op,
                    base_version,
                    target_version,
                    _compress(target_content),
                    filename,
                    summary,
                    now,
                    now,
                ),
            )

    def complete_document_operation(
        self,
        file_id: str,
        request_id: str,
        *,
        knowledge_id: str | None,
        op: str,
        base_version: str | None,
        target_version: str,
        target_content: str,
        filename: str | None,
        summary: str | None,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        now = time.time()
        result = {
            **result,
            "file_id": file_id,
            "filename": filename,
            "operation": op,
            "old_version": base_version,
            "new_version": target_version,
            "version": target_version,
            "size": len(target_content),
            "request_id": request_id,
        }
        result_json = json.dumps(result, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE document_operations SET knowledge_id=?, op=?, status='completed', "
                "base_version=?, target_version=?, target_content=?, filename=?, summary=?, "
                "result_json=?, updated_at=? WHERE file_id=? AND request_id=?",
                (
                    knowledge_id,
                    op,
                    base_version,
                    target_version,
                    _compress(target_content),
                    filename,
                    summary,
                    result_json,
                    now,
                    file_id,
                    request_id,
                ),
            )
        return result

    def mark_document_operation_failed(self, file_id: str, request_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE document_operations SET status='failed', updated_at=? "
                "WHERE file_id=? AND request_id=?",
                (time.time(), file_id, request_id),
            )
