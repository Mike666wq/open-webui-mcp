from __future__ import annotations

from . import documents, editing, files, knowledge, knowledge_read, media, notes, search_capture, system


def register_all(mcp, client, settings) -> None:
    knowledge.register(mcp, client)
    knowledge_read.register(mcp, client)
    editing.register(mcp, client, settings)
    documents.register(mcp, client, settings)
    files.register(mcp, client)
    notes.register(mcp, client)
    media.register(mcp, client, settings)
    system.register(mcp, client)
    search_capture.register(mcp, client, settings)
