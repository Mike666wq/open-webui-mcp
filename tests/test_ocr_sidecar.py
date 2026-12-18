import hashlib
import io
import json

import pytest
from pypdf import PdfWriter

from openwebui_mcp.ocr_sidecar import recognized_pages


@pytest.fixture
def sample(tmp_path, monkeypatch):
    monkeypatch.setenv('OPENWEBUI_MCP_STATE_DIR', str(tmp_path))
    root = tmp_path / 'ocr'
    root.mkdir()
    pdf = PdfWriter()
    pdf.add_blank_page(width=200, height=200)
    pdf.add_blank_page(width=200, height=200)
    output = io.BytesIO()
    pdf.write(output)
    raw = output.getvalue()
    digest = hashlib.sha256(raw).hexdigest()
    path = root / (digest + '.json')
    data = {'sha256': digest, 'format': 1, 'pages': ['', '数据链路层']}
    path.write_text(json.dumps(data))
    return raw, path, data


@pytest.mark.parametrize('locked', [False, True])
def test_pdf_page_access_controls_ocr(sample, locked):
    _, path, data = sample
    writer = PdfWriter()
    for _ in range(2):
        writer.add_blank_page(width=200, height=200)
    writer.encrypt('locked-fixture' if locked else '', owner_password='fixture-owner')
    stream = io.BytesIO()
    writer.write(stream)
    raw = stream.getvalue()
    data['sha256'] = hashlib.sha256(raw).hexdigest()
    path.with_name(data['sha256'] + '.json').write_text(json.dumps(data))
    assert recognized_pages(raw) == (None if locked else data['pages'])


def test_standalone_scan_watermarks_only(sample):
    raw, path, data = sample
    data['pages'][0] = '【软考达人】\nuankaodaren.com\n资料来自【软考达人】\n数据包'
    path.write_text(json.dumps(data))
    assert recognized_pages(raw) == ['资料来自【软考达人】\n数据包', '数据链路层']


def test_ocr_by_content_only(sample, monkeypatch):
    raw, path, data = sample
    assert recognized_pages(raw) == data['pages']
    assert recognized_pages(raw + b' ') is None
    monkeypatch.delenv('OPENWEBUI_MCP_STATE_DIR')
    assert recognized_pages(raw) is None


@pytest.mark.parametrize('invalid', [{'sha256': 'old'}, {'format': 2}, {'pages': ['one']}, {'pages': ['', 3]}, {'pages': ['', '']}])
def test_invalid_ocr_falls_back(sample, invalid):
    raw, path, data = sample
    path.write_text(json.dumps({**data, **invalid}))
    assert recognized_pages(raw) is None
    path.write_text('{')
    assert recognized_pages(raw) is None
    path.unlink()
    assert recognized_pages(raw) is None


async def test_pdf_reader_permissions_and_page_mapping(sample):
    from types import SimpleNamespace
    from openwebui_mcp.filetext import extract_document
    from openwebui_mcp.client import OpenWebUIError
    raw, path, data = sample
    data['pages'][1] += '\n软考达人\n网络工程师交流群：123'
    path.write_text(json.dumps(data))

    class Reader:
        token = 'reader-a'
        allowed = True

        async def get(self, url, **kwargs):
            if not self.allowed:
                raise OpenWebUIError(403, 'denied', 'GET', url)
            return {'filename': 'lecture.pdf', 'hash': data['sha256']}

        async def request(self, method, url, **kwargs):
            if self.token != 'reader-a' or not self.allowed:
                raise OpenWebUIError(403, 'denied', method, url)
            return SimpleNamespace(content=raw)

    reader = Reader()
    doc = await extract_document(reader, 'scan', filename='lecture.pdf')
    assert 'OCR' in doc.source and doc.page_at(doc.text.index('数据链路层')) == 2
    assert '软考达人' not in doc.text and '交流群' not in doc.text
    reader.token = 'reader-b'
    with pytest.raises(OpenWebUIError):
        await extract_document(reader, 'scan', filename='lecture.pdf')
    reader.token = 'reader-a'
    reader.allowed = False
    with pytest.raises(OpenWebUIError):
        await extract_document(reader, 'scan', filename='lecture.pdf')
