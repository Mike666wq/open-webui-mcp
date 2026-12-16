from __future__ import annotations

import mimetypes
from typing import Annotated, Any

from pydantic import Field

from .common import decode_base64_payload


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


async def transcribe_audio(
    client,
    settings,
    content_base64: str,
    *,
    filename: str | None = None,
    language: str | None = None,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    """Shared inline-base64 STT call used by `transcribe` and `capture_audio`."""
    content = decode_base64_payload(content_base64)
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


def register(mcp, client, settings) -> None:
    @mcp.tool()
    async def transcribe(
        content_base64: Annotated[
            str,
            Field(
                description="Base64 of the audio bytes, passed inline (wav/mp3/m4a/ogg/flac; "
                "a leading data:audio/...;base64, prefix, line breaks and missing '=' padding are tolerated). "
                "This is the only way to pass audio: nothing is read from the caller's or server's disk."
            ),
        ],
        filename: Annotated[
            str | None,
            Field(description="File name WITH audio extension, e.g. memo.wav (controls the audio type); default audio.wav."),
        ] = None,
        language: Annotated[
            str | None,
            Field(description="Optional spoken language hint (e.g. zh, en); default auto."),
        ] = None,
        timeout_seconds: Annotated[
            int | None,
            Field(description="Client-side wait for the STT call in seconds; default 240 (the ASR model cold-starts in ~50s)."),
        ] = None,
    ) -> dict[str, Any]:
        """Transcribe an audio clip (Chinese supported) to text via open-webui STT.

        Pass the audio inline as base64 (`content_base64` + `filename`); no filesystem path
        and no upload step. Returns {text, filename, size, language, timeout_seconds}."""
        return await transcribe_audio(
            client,
            settings,
            content_base64,
            filename=filename,
            language=language,
            timeout_seconds=timeout_seconds,
        )

    @mcp.tool()
    async def list_recordings(
        offset: Annotated[int, Field(description="Number of most-recent jobs to skip (default 0).")] = 0,
        limit: Annotated[int, Field(description="Max jobs to return, 1..50 (default 20).")] = 20,
    ) -> dict[str, Any]:
        """List recording-to-document jobs (most recent first, 50 per page from open-webui)."""
        rows = await client.get("/api/v1/recordings/", params={"offset": max(0, int(offset))})
        rows = rows or []
        limit = max(1, min(int(limit), 50))
        items = [_recording_summary(client, r) for r in rows[:limit]]
        return {"items": items, "count": len(items), "offset": max(0, int(offset))}

    @mcp.tool()
    async def get_recording(
        recording_id: Annotated[str, Field(description="Recording job id from list_recordings.")],
    ) -> dict[str, Any]:
        """Get one recording job's status and details (with UI link)."""
        r = await client.get(f"/api/v1/recordings/{recording_id}")
        return _recording_summary(client, r, detailed=True)

    @mcp.tool()
    async def cancel_recording(
        recording_id: Annotated[str, Field(description="Recording job id to cancel.")],
    ) -> dict[str, Any]:
        """Cancel a queued/running recording transcription job."""
        r = await client.post(f"/api/v1/recordings/{recording_id}/cancel")
        return _recording_summary(client, r, detailed=True)
