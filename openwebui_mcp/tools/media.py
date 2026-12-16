from __future__ import annotations

import base64
import binascii
import mimetypes
from pathlib import Path
from typing import Any


def _recording_url(client, recording_id: str) -> str:
    return client.ui_url(f"/notes/recordings?id={recording_id}")


def _recording_summary(client, r: dict[str, Any], detailed: bool = False) -> dict[str, Any]:
    out = {
        "id": r.get("id"),
        "title": r.get("title"),
        "state": r.get("state"),
        "duration": r.get("duration"),
        "size_bytes": r.get("size_bytes"),
        "created_at": r.get("created_at"),
        "updated_at": r.get("updated_at"),
        "note_id": r.get("note_id"),
        "source_present": r.get("source_present"),
        "completed_chunks": r.get("completed_chunks"),
        "total_chunks": r.get("total_chunks"),
        "error": r.get("error"),
        "url": _recording_url(client, r.get("id")),
    }
    if out["note_id"]:
        out["note_url"] = client.ui_url(f"/notes/{out['note_id']}")
    if detailed:
        out["config"] = r.get("config")
        out["speaker_names"] = r.get("speaker_names")
        out["summary_note_ids"] = r.get("summary_note_ids")
    return out


def register(mcp, client, settings) -> None:
    @mcp.tool()
    async def transcribe(
        path: str | None = None,
        content_base64: str | None = None,
        filename: str | None = None,
        language: str | None = None,
        timeout_seconds: int | None = None,
    ) -> dict[str, Any]:
        """Transcribe an audio file (Chinese supported) via open-webui STT.
        Provide either `content_base64` (+ filename) or a `path` visible to the MCP service
        process (on the mint systemd unit PrivateTmp=true hides /tmp — prefer base64).
        The Windows ASR model is on-demand: a cold start can take ~50s, hence the 240s timeout."""
        if bool(path) == bool(content_base64):
            raise ValueError("provide exactly one of path or content_base64")
        if path:
            p = Path(path)
            if not p.is_file():
                raise ValueError(f"audio file not found: {path}")
            content = p.read_bytes()
            filename = filename or p.name
        else:
            try:
                content = base64.b64decode(content_base64, validate=True)
            except (binascii.Error, ValueError):
                raise ValueError("content_base64 is not valid base64") from None
        if not content:
            raise ValueError("audio content is empty")
        filename = filename or "audio.wav"
        content_type = mimetypes.guess_type(filename)[0] or "audio/wav"
        timeout = float(timeout_seconds or settings.transcribe_timeout)
        data = {"language": language} if language else None
        res = await client.post(
            "/api/v1/audio/transcriptions",
            data=data,
            files={"file": (filename, content, content_type)},
            timeout=timeout,
        )
        text = res.get("text") if isinstance(res, dict) else str(res)
        return {
            "text": text,
            "filename": filename,
            "size": len(content),
            "language": language,
            "timeout_seconds": timeout,
        }

    @mcp.tool()
    async def list_recordings(offset: int = 0, limit: int = 20) -> dict[str, Any]:
        """List recording-to-document jobs (most recent first, 50 per page from open-webui)."""
        rows = await client.get("/api/v1/recordings/", params={"offset": max(0, int(offset))})
        rows = rows or []
        limit = max(1, min(int(limit), 50))
        items = [_recording_summary(client, r) for r in rows[:limit]]
        return {"items": items, "count": len(items), "offset": max(0, int(offset))}

    @mcp.tool()
    async def get_recording(recording_id: str) -> dict[str, Any]:
        """Get one recording job's status and details (with UI link)."""
        r = await client.get(f"/api/v1/recordings/{recording_id}")
        return _recording_summary(client, r, detailed=True)

    @mcp.tool()
    async def cancel_recording(recording_id: str) -> dict[str, Any]:
        """Cancel a queued/running recording transcription job."""
        r = await client.post(f"/api/v1/recordings/{recording_id}/cancel")
        return _recording_summary(client, r, detailed=True)
