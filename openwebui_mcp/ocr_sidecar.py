"""Read trusted offline OCR only after downloading the authorized source PDF."""
import hashlib
import io
import json
import os
from pathlib import Path


def recognized_pages(raw: bytes) -> list[str] | None:
    state = os.environ.get('OPENWEBUI_MCP_STATE_DIR', '').strip()
    if not state:
        return None
    directory = Path(state) / 'ocr'
    if not directory.is_dir():
        return None
    digest = hashlib.sha256(raw).hexdigest()
    path = directory / (digest + '.json')
    try:
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 16_777_216:
            return None
        data = json.loads(path.read_bytes())
        if not isinstance(data, dict) or data.get('format') != 1 or data.get('sha256') != digest:
            return None
        pages = data.get('pages')
        if not isinstance(pages, list) or not pages or not all(isinstance(p, str) for p in pages):
            return None
        if not any(p.strip() for p in pages):
            return None
        from pypdf import PdfReader
        pdf = PdfReader(io.BytesIO(raw))
        # Some readable PDFs set encryption flags for editing restrictions.
        # A locked file will fail page access and use the ordinary parser.
        if len(pdf.pages) != len(pages):
            return None
        # Preserve searchable native lines, including headings on mixed scan/text pages.
        for i, page in enumerate(pages):
            try:
                native = pdf.pages[i].extract_text() or ''
            except Exception:
                native = ''
            seen = {''.join(line.split()).lower() for line in native.splitlines()}
            lines = []
            native_lines = native.splitlines()
            for n, line in enumerate(native_lines + page.splitlines()):
                compact = ''.join(line.split()).lower()
                if (not compact or compact in {'软考达人', '【软考达人】', 'kaodaren.com', 'uankaodaren.com'} or
                        any(s in compact for s in ('手机端题库', 'pc端题库', 'ruankaodaren.com',
                                                   '软考专业备考平台', '网络工程师交流群'))):
                    continue
                if n >= len(native_lines) and compact in seen:
                    continue
                lines.append(line)
            pages[i] = '\n'.join(lines)
        if not any(p.strip() for p in pages):
            return None
        return pages
    except Exception:
        # Broken/absent supplemental data must never prevent normal PDF parsing.
        return None
