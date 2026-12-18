"""Server-side text extraction for open-webui files.

Everything here runs on the MCP server: raw bytes are fetched from open-webui on the
same LAN and turned into text (with slide/page boundaries where the format has them)
before anything is sent to the caller. Extracted text is cached briefly by file id so
repeated reads/greps do not re-download or re-parse large decks.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
import time
import zipfile
import xml.etree.ElementTree as ET
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from .client import OpenWebUIError

DEFAULT_READ_LIMIT = 20000
MAX_READ_LIMIT = 200000

# Formats we parse ourselves (raw bytes -> text with boundaries).
STRUCTURED_EXTS = {".pptx", ".docx", ".pdf"}

TEXT_EXTS = {
    ".md", ".markdown", ".txt", ".text", ".csv", ".tsv", ".json", ".yaml", ".yml",
    ".xml", ".html", ".htm", ".css", ".js", ".ts", ".jsx", ".tsx", ".py", ".c",
    ".h", ".cpp", ".hpp", ".java", ".go", ".rs", ".sh", ".sql", ".log", ".ini",
    ".cfg", ".conf", ".toml", ".rst", ".tex", ".srt", ".vtt",
}

BINARY_EXTS = {
    ".zip", ".gz", ".tar", ".tgz", ".7z", ".rar", ".xz", ".bz2",
    ".xlsx", ".xls", ".xlsm", ".doc", ".ppt", ".pptx.bin",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff", ".ico",
    ".mp3", ".wav", ".m4a", ".ogg", ".flac", ".mp4", ".mov", ".avi", ".mkv", ".webm",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".dmg", ".iso", ".woff", ".woff2", ".ttf",
}

TEXT_CONTENT_TYPES = (
    "text/",
    "application/json",
    "application/xml",
    "application/javascript",
    "application/x-yaml",
    "application/yaml",
    "application/x-sh",
    "application/sql",
)


@dataclass
class PageSpan:
    page: int  # 1-based slide / page number
    start: int  # char offset of this page block in ExtractedDoc.text
    end: int
    chars: int  # number of chars of this page's own text (without marker)


@dataclass
class ExtractedDoc:
    file_id: str
    filename: str | None
    kind: str  # text | markdown | pptx | docx | pdf | extracted
    text: str
    pages: list[PageSpan] = field(default_factory=list)
    source: str = "open-webui /data/content"  # where the text came from
    content_type: str | None = None
    version_override: str | None = None
    knowledge_id: str | None = None
    attachments: list[dict[str, Any]] | None = None
    index_state: Any = None

    @property
    def total_length(self) -> int:
        return len(self.text)

    def page_at(self, offset: int) -> int | None:
        for span in self.pages:
            if span.start <= offset < span.end:
                return span.page
        return None

    @property
    def version(self) -> str:
        return self.version_override or content_version(self.text)

    def page_spans_json(self) -> list[dict[str, Any]]:
        return [
            {"page": s.page, "start": s.start, "end": s.end, "chars": s.chars}
            for s in self.pages
        ]

    @property
    def public_source(self) -> str | None:
        """Safe provenance label for structured formats (no paths/private data)."""
        if self.kind not in {"pdf", "pptx", "docx"}:
            return None
        return "ocr" if "ocr" in (self.source or "").lower() else "native"


# --------------------------------------------------------------------------- cache

_CACHE_TTL_SECONDS = 600.0
_CACHE_MAX_ENTRIES = 96
_CACHE_MAX_CHARS = 24_000_000

# Cache key is (knowledge_id scope, file_id): attachments/index metadata from the
# document API are resolved per knowledge base, so entries must never leak across
# knowledge permissions/scopes. Empty scope is used for file-store-only reads.
_CacheKey = tuple[str, str]
_cache: "OrderedDict[_CacheKey, tuple[float, str, ExtractedDoc]]" = OrderedDict()
_cache_lock = asyncio.Lock()


def clear_cache() -> None:
    _cache.clear()


def invalidate_cache(file_id: str | None = None) -> None:
    """Drop cached extraction for one file (all knowledge scopes) or everything."""
    if file_id is None:
        _cache.clear()
        return
    for key in [k for k in _cache if k[1] == file_id]:
        _cache.pop(key, None)


def content_sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def content_version(text: str) -> str:
    """Opaque short content version shown by read tools and accepted by edit tools."""
    return "sha256:" + content_sha256(text)[:16]


def _cache_stamp(meta: dict[str, Any] | None, fallback: str | None) -> str:
    if fallback:
        return fallback
    if not isinstance(meta, dict):
        return "?"
    m = meta.get("meta") if isinstance(meta.get("meta"), dict) else meta
    parts = [
        str(m.get("file_hash") or meta.get("hash") or ""),
        str(m.get("size") or ""),
        str(meta.get("updated_at") or m.get("updated_at") or ""),
        str(m.get("name") or meta.get("filename") or ""),
    ]
    return "|".join(parts)


def normalize_prefetched_meta(item: Any) -> dict[str, Any] | None:
    """Turn a knowledge file-list item / metadata response into a metadata-shaped dict."""
    if not isinstance(item, dict):
        return None
    m = item.get("meta") if isinstance(item.get("meta"), dict) else {}
    name = item.get("filename") or m.get("name")
    file_hash = m.get("file_hash") or item.get("hash") or item.get("file_hash")
    updated_at = item.get("updated_at") if item.get("updated_at") is not None else m.get("updated_at")
    norm_meta = dict(m)
    if name:
        norm_meta["name"] = name
    if file_hash:
        norm_meta["file_hash"] = file_hash
    if updated_at is not None:
        norm_meta["updated_at"] = updated_at
    out: dict[str, Any] = {
        "id": item.get("id") or item.get("file_id"),
        "filename": name,
        "hash": item.get("hash") or file_hash,
        "updated_at": updated_at,
        "meta": norm_meta,
    }
    for key in ("knowledge_id", "collection_name"):
        if item.get(key):
            out[key] = item[key]
        if m.get(key):
            norm_meta[key] = m[key]
    return out


def prefetched_meta_is_trusted(meta: dict[str, Any] | None) -> bool:
    """A listing snapshot is trusted for stamping when it carries a change signal."""
    if not isinstance(meta, dict):
        return False
    m = meta.get("meta") if isinstance(meta.get("meta"), dict) else {}
    return bool(
        meta.get("updated_at") not in (None, "")
        or meta.get("hash")
        or m.get("file_hash")
    )


def cache_get(
    file_id: str, stamp: str, *, knowledge_id: str | None = None
) -> ExtractedDoc | None:
    key = (knowledge_id or "", file_id)
    entry = _cache.get(key)
    if not entry:
        return None
    ts, old_stamp, doc = entry
    if old_stamp == stamp and (time.monotonic() - ts) < _CACHE_TTL_SECONDS:
        _cache.move_to_end(key)
        return doc
    return None


def cache_put(
    file_id: str, stamp: str, doc: ExtractedDoc, *, knowledge_id: str | None = None
) -> None:
    key = (knowledge_id or "", file_id)
    _cache[key] = (time.monotonic(), stamp, doc)
    _cache.move_to_end(key)
    total = sum(len(v[2].text) for v in _cache.values())
    while (_len := len(_cache)) > _CACHE_MAX_ENTRIES or (
        total > _CACHE_MAX_CHARS and _len > 1
    ):
        _, (_, _, dropped) = _cache.popitem(last=False)
        total -= len(dropped.text)


# ---------------------------------------------------------------------- extraction


def _clean_block(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _join_blocks(kind: str, label: str, blocks: list[tuple[int, str]]) -> tuple[str, list[PageSpan]]:
    """blocks: list of (page_number, page_text). Returns text with markers + spans."""
    parts: list[str] = []
    spans: list[PageSpan] = []
    pos = 0
    for number, body in blocks:
        body = _clean_block(body)
        if not body:
            continue
        marker = f"--- {label} {number} ---\n"
        start = pos
        block = marker + body + "\n\n"
        parts.append(block)
        pos += len(block)
        spans.append(PageSpan(page=number, start=start, end=pos, chars=len(body)))
    if not parts:
        return "", spans
    text = "".join(parts).rstrip() + "\n"
    if spans:
        # The final trailing "\n\n" is normalized to a single "\n"; clamp the
        # last span end to the actual text length (no text/version/page changes).
        last = spans[-1]
        spans[-1] = PageSpan(page=last.page, start=last.start, end=len(text), chars=last.chars)
    return text, spans


def _pptx_slide_order(zf: zipfile.ZipFile, names: set[str]) -> list[str]:
    pres_name = "ppt/presentation.xml"
    rels_name = "ppt/_rels/presentation.xml.rels"
    slides: list[str] = []
    try:
        pres = ET.fromstring(zf.read(pres_name))
        rels_root = ET.fromstring(zf.read(rels_name))
        rel_map: dict[str, str] = {}
        for rel in rels_root:
            rid = rel.get("Id")
            target = rel.get("Target") or ""
            if rid and target:
                target = target.lstrip("/")
                if not target.startswith("ppt/"):
                    target = "ppt/" + target
                rel_map[rid] = target
        r_ns = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        p_ns = "{http://schemas.openxmlformats.org/presentationml/2006/main}"
        for sld in pres.iter(p_ns + "sldId"):
            rid = sld.get(r_ns)
            target = rel_map.get(rid or "")
            if target and target in names and target not in slides:
                slides.append(target)
    except (KeyError, ET.ParseError):
        slides = []
    if not slides:
        def num(name: str) -> int:
            m = re.search(r"slide(\d+)\.xml$", name)
            return int(m.group(1)) if m else 0

        slides = sorted(
            (n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
            key=num,
        )
    return slides


def extract_pptx(data: bytes) -> tuple[str, list[PageSpan]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("not a valid pptx (bad zip)") from exc
    with zf:
        names = set(zf.namelist())
        slides = _pptx_slide_order(zf, names)
        if not slides:
            raise ValueError("pptx contains no slides")
        a_ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
        blocks: list[tuple[int, str]] = []
        for idx, slide_name in enumerate(slides, 1):
            try:
                root = ET.fromstring(zf.read(slide_name))
            except (KeyError, ET.ParseError):
                continue
            lines: list[str] = []
            for para in root.iter(a_ns + "p"):
                buf: list[str] = []
                for el in para.iter():
                    if el.tag == a_ns + "t":
                        buf.append(el.text or "")
                    elif el.tag == a_ns + "br":
                        buf.append("\n")
                line = "".join(buf).strip()
                if line:
                    lines.append(line)
            blocks.append((idx, "\n".join(lines)))
    return _join_blocks("pptx", "slide", blocks)


def extract_docx(data: bytes) -> tuple[str, list[PageSpan]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ValueError("not a valid docx (bad zip)") from exc
    with zf:
        try:
            xml_bytes = zf.read("word/document.xml")
        except KeyError as exc:
            raise ValueError("docx has no word/document.xml") from exc
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        raise ValueError("docx document.xml is not valid XML") from exc
    w_ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    lines: list[str] = []
    for para in root.iter(w_ns + "p"):
        buf: list[str] = []
        for el in para.iter():
            if el.tag == w_ns + "t":
                buf.append(el.text or "")
            elif el.tag == w_ns + "tab":
                buf.append("\t")
            elif el.tag in (w_ns + "br", w_ns + "cr"):
                buf.append("\n")
        line = "".join(buf).strip()
        if line:
            lines.append(line)
    text = "\n".join(lines)
    if not text.strip():
        raise ValueError("docx contains no extractable text")
    return text + "\n", []


def extract_pdf(data: bytes) -> tuple[str, list[PageSpan]]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise ValueError("pdf extraction needs the pypdf package on the server") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise ValueError(f"pdf could not be parsed: {exc}") from exc
    blocks: list[tuple[int, str]] = []
    try:
        for idx, page in enumerate(reader.pages, 1):
            try:
                txt = page.extract_text() or ""
            except Exception:
                txt = ""
            blocks.append((idx, txt))
    except Exception as exc:
        raise ValueError(f"pdf could not be read: {exc}") from exc
    text, spans = _join_blocks("pdf", "page", blocks)
    if not text.strip():
        raise ValueError(
            "pdf has no extractable text (it may be a scanned image without an OCR layer)"
        )
    return text, spans


def looks_binary(data: bytes) -> bool:
    if not data:
        return False
    head = data[:512]
    if head.startswith((b"PK\x03\x04", b"%PDF-", b"\x1f\x8b", b"\x7fELF", b"\x89PNG", b"\xff\xd8\xff")):
        return True
    if b"\x00" in head:
        return True
    # count control chars other than tab/newline/cr
    bad = sum(1 for b in head if b < 9 or (13 < b < 32))
    return bad / len(head) > 0.05


def _ext_of(filename: str | None) -> str:
    if not filename or "." not in filename:
        return ""
    return ("." + filename.rsplit(".", 1)[-1]).lower()


def _is_text_content_type(ct: str | None) -> bool:
    if not ct:
        return False
    ct = ct.lower()
    return any(ct.startswith(prefix) for prefix in TEXT_CONTENT_TYPES)


async def _fetch_raw(client, file_id: str) -> bytes:
    resp = await client.request(
        "GET",
        f"/api/v1/files/{file_id}/content",
        expect_json=False,
        timeout=180.0,
    )
    content = getattr(resp, "content", None)
    if content is None:
        raise ValueError(f"open-webui returned no bytes for file {file_id}")
    return content


async def _fetch_data_content(client, file_id: str) -> str | None:
    try:
        res = await client.get(
            f"/api/v1/files/{file_id}/data/content", timeout=120.0
        )
    except OpenWebUIError:
        return None
    if isinstance(res, dict):
        content = res.get("content")
        if isinstance(content, str):
            return content
        return None
    if isinstance(res, str):
        return res
    return None


async def _file_meta(client, file_id: str) -> dict[str, Any]:
    try:
        meta = await client.get(f"/api/v1/files/{file_id}", timeout=60.0)
    except OpenWebUIError:
        return {}
    return meta if isinstance(meta, dict) else {}


async def get_file_meta(client, file_id: str) -> dict[str, Any]:
    """Public wrapper used by tools that need filename/content_type without the text."""
    return await _file_meta(client, file_id)


def _filename_of(meta: dict[str, Any], fallback: str | None) -> str | None:
    if fallback:
        return fallback
    m = meta.get("meta") if isinstance(meta.get("meta"), dict) else {}
    return meta.get("filename") or m.get("name")


def _content_type_of(meta: dict[str, Any]) -> str | None:
    m = meta.get("meta") if isinstance(meta.get("meta"), dict) else {}
    return m.get("content_type") or meta.get("content_type")


def _binary_error(filename: str | None, content_type: str | None) -> ValueError:
    name = filename or "(unknown name)"
    ct = content_type or "unknown content type"
    return ValueError(
        f"binary file not readable: {name} ({ct}). "
        "Supported text formats: plain text / markdown, pptx, docx, pdf."
    )


async def extract_document(
    client,
    file_id: str,
    *,
    filename: str | None = None,
    size: int | None = None,
    knowledge_id: str | None = None,
    file_meta: dict[str, Any] | None = None,
) -> ExtractedDoc:
    """Fetch a file server-side and return its extracted text (cached).

    ``file_meta`` may be a prefetched metadata response or a knowledge file-list
    item. When it carries a change signal (updated_at / hash / meta.file_hash) the
    extra per-file ``GET /api/v1/files/{id}`` is skipped and the cache is keyed by
    that stamp. Weak listings (no change signal) are never cached across calls;
    Markdown still skips the metadata request and reads the authoritative document
    endpoint directly.
    """
    from .documents import (
        DocumentEndpointUnavailable,
        get_document,
        knowledge_id_from_meta,
    )

    prefetched = normalize_prefetched_meta(file_meta)
    light_stamp = f"{filename}|{size}" if filename is not None and size is not None else None
    lightweight_direct = False
    stamp: str | None

    if prefetched is not None:
        pf_name = _filename_of(prefetched, filename)
        pf_ctype = _content_type_of(prefetched)
        pf_ext = _ext_of(pf_name)
        pf_kid = knowledge_id or knowledge_id_from_meta(prefetched)
        trusted = prefetched_meta_is_trusted(prefetched)
        if not trusted:
            # Known binary files can be rejected without any per-file backend call.
            if pf_ext not in STRUCTURED_EXTS and (
                pf_ext in BINARY_EXTS
                or (
                    pf_ctype
                    and not _is_text_content_type(pf_ctype)
                    and pf_ext not in TEXT_EXTS
                    and pf_ext not in ("", ".md")
                )
            ):
                raise _binary_error(pf_name, pf_ctype)
            if pf_ext in (".md", ".markdown", ".txt") and pf_kid:
                # Authoritative document GET is enough; do not cache under a weak stamp.
                meta = prefetched
                name = pf_name
                ctype = pf_ctype
                resolved_kid = pf_kid
                stamp = None
                lightweight_direct = True
            else:
                meta = await _file_meta(client, file_id)
                name = _filename_of(meta, filename) or pf_name
                ctype = _content_type_of(meta) or pf_ctype
                resolved_kid = knowledge_id or knowledge_id_from_meta(meta) or pf_kid
                stamp = _cache_stamp(meta, None)
                if stamp == "|||":
                    stamp = light_stamp or "?"
        else:
            meta = prefetched
            name = pf_name
            ctype = pf_ctype
            resolved_kid = pf_kid
            stamp = _cache_stamp(meta, None)
            if stamp == "|||":
                stamp = light_stamp or "?"
    else:
        meta = await _file_meta(client, file_id)
        name = _filename_of(meta, filename)
        ctype = _content_type_of(meta)
        resolved_kid = knowledge_id or knowledge_id_from_meta(meta)
        stamp = _cache_stamp(meta, None)
        if stamp == "|||":
            stamp = light_stamp or "?"

    # Never serve stale text after a failed authorization lookup. Scope the
    # cache to the backend identity even in multi-client processes.
    if not meta or not prefetched_meta_is_trusted(meta):
        stamp = None
    if stamp is not None:
        identity = f"{getattr(client, 'base_url', '')}:{getattr(client, 'token', id(client))}"
        stamp = hashlib.sha256(identity.encode()).hexdigest() + ':' + stamp
    scope_kid = resolved_kid or ""
    if stamp is not None:
        cached = cache_get(file_id, stamp, knowledge_id=scope_kid)
        if cached:
            return cached

    ext = _ext_of(name)
    doc: ExtractedDoc | None = None

    if ext in STRUCTURED_EXTS:
        raw = await _fetch_raw(client, file_id)
        if ext == ".pptx":
            text, spans = extract_pptx(raw)
            doc = ExtractedDoc(file_id, name, "pptx", text, spans, "server pptx parser", ctype)
        elif ext == ".docx":
            text, spans = extract_docx(raw)
            doc = ExtractedDoc(file_id, name, "docx", text, spans, "server docx parser", ctype)
        else:
            from .ocr_sidecar import recognized_pages
            pages = await asyncio.to_thread(recognized_pages, raw)
            if pages is None:
                text, spans = await asyncio.to_thread(extract_pdf, raw)
                source = "server pypdf parser"
            else:
                text, spans = _join_blocks("pdf", "page", list(enumerate(pages, 1)))
                source = "offline OCR (verify against original PDF)"
            doc = ExtractedDoc(file_id, name, "pdf", text, spans, source, ctype)
    elif ext in BINARY_EXTS or (
        ctype and not _is_text_content_type(ctype) and ext not in TEXT_EXTS and ext not in ("", ".md")
    ):
        raise _binary_error(name, ctype)
    else:
        # Knowledge-base Markdown: prefer the authoritative document endpoint
        # (original bytes + opaque optimistic version) over the derived index text.
        if resolved_kid and ext in (".md", ".markdown", ".txt"):
            try:
                payload = await get_document(client, resolved_kid, file_id)
            except DocumentEndpointUnavailable:
                payload = None
            except Exception:
                # Authorization and transport errors must not be hidden behind a
                # silent fallback to stale indexed text.
                raise
            if payload is not None:
                text = payload.get("content") if isinstance(payload.get("content"), str) else ""
                doc = ExtractedDoc(
                    file_id,
                    payload.get("filename") or name,
                    "markdown" if ext in (".md", ".markdown") else "text",
                    text,
                    [],
                    "open-webui documents API",
                    ctype,
                    version_override=str(payload.get("version")),
                    knowledge_id=resolved_kid,
                    attachments=payload.get("attachments") if isinstance(payload.get("attachments"), list) else [],
                    index_state=payload.get("index_state"),
                )
        # Plain text-ish: prefer open-webui's extracted content, fall back to raw bytes.
        if doc is None:
            content = await _fetch_data_content(client, file_id)
            if content is not None and (
                ext in TEXT_EXTS
                or _is_text_content_type(ctype)
                or not looks_binary(content.encode("utf-8", "ignore"))
            ):
                doc = ExtractedDoc(
                    file_id, name,
                    "markdown" if ext in (".md", ".markdown") else "text",
                    content, [], "open-webui /data/content", ctype,
                )
            if doc is None:
                raw = await _fetch_raw(client, file_id)
                if looks_binary(raw):
                    raise _binary_error(name, ctype)
                doc = ExtractedDoc(
                    file_id, name,
                    "markdown" if ext in (".md", ".markdown") else "text",
                    raw.decode("utf-8", errors="replace"), [], "raw file download", ctype,
                )

    if not lightweight_direct and stamp is not None:
        cache_put(file_id, stamp, doc, knowledge_id=scope_kid)
    return doc


# ---------------------------------------------------------------------- utilities


def chunk_spans(total_length: int, chunk_size: int, overlap: int) -> list[tuple[int, int]]:
    if total_length <= 0:
        return []
    chunk_size = max(1, chunk_size)
    overlap = max(0, min(overlap, chunk_size - 1))
    step = chunk_size - overlap
    spans: list[tuple[int, int]] = []
    start = 0
    while start < total_length:
        end = min(total_length, start + chunk_size)
        spans.append((start, end))
        if end >= total_length:
            break
        start += step
    return spans


def line_spans(text: str) -> list[tuple[int, int, str]]:
    """Return (offset, line_number, line_text) for every line (without trailing newline)."""
    out: list[tuple[int, int, str]] = []
    pos = 0
    for num, line in enumerate(text.split("\n"), 1):
        out.append((pos, num, line))
        pos += len(line) + 1
    return out


_LINE_RE = re.compile(r"[^\n]*")


def scan_line_matches(
    text: str,
    regex: re.Pattern[str],
    *,
    collect_from: int = 0,
    collect_limit: int = 500,
    context_lines: int = 1,
) -> tuple[int, list[dict[str, Any]]]:
    """Return (exact total matching lines, selected match records).

    Scans the whole text once so total counts stay exact for pagination, but only
    builds context/record dicts for matches inside the requested global window.
    """
    lines = text.split("\n")
    total = 0
    out: list[dict[str, Any]] = []
    collect_from = max(0, int(collect_from))
    collect_limit = max(0, int(collect_limit))
    context_lines = max(0, int(context_lines))
    pos = 0
    for i, line in enumerate(lines):
        if not line:
            pos += len(line) + 1
            continue
        m = regex.search(line)
        if m:
            rank = total
            total += 1
            if collect_limit and collect_from <= rank < collect_from + collect_limit:
                stripped = line.strip()
                ctx_before = "\n".join(lines[max(0, i - context_lines):i]) if context_lines > 0 else ""
                ctx_after = "\n".join(lines[i + 1:i + 1 + context_lines]) if context_lines > 0 else ""
                out.append(
                    {
                        "line_number": i + 1,
                        "char_offset": pos,
                        "match_offset": pos + m.start(),
                        "match": m.group(0),
                        "line": stripped,
                        "context": "\n".join(x for x in (ctx_before, stripped, ctx_after) if x),
                    }
                )
        pos += len(line) + 1
    return total, out


def find_line_matches(
    text: str,
    regex: re.Pattern[str],
    *,
    max_matches: int,
    context_lines: int = 1,
) -> list[dict[str, Any]]:
    """Find regex matches line by line; returns match records with offsets/context."""
    lines = text.split("\n")
    offsets: list[int] = []
    pos = 0
    for line in lines:
        offsets.append(pos)
        pos += len(line) + 1
    out: list[dict[str, Any]] = []
    for i, line in enumerate(lines):
        if not line:
            continue
        m = regex.search(line)
        if not m:
            continue
        ctx_before = "\n".join(lines[max(0, i - context_lines):i]) if context_lines > 0 else ""
        ctx_after = (
            "\n".join(lines[i + 1:i + 1 + context_lines]) if context_lines > 0 else ""
        )
        out.append(
            {
                "line_number": i + 1,
                "char_offset": offsets[i],
                "match_offset": offsets[i] + m.start(),
                "match": m.group(0),
                "line": line.strip(),
                "context": "\n".join(x for x in (ctx_before, line.strip(), ctx_after) if x),
            }
        )
        if len(out) >= max_matches:
            break
    return out
