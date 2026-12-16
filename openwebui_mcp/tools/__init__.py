from __future__ import annotations

from . import files, knowledge, media, notes, system


def register_all(mcp, client, settings) -> None:
    knowledge.register(mcp, client)
    files.register(mcp, client)
    notes.register(mcp, client)
    media.register(mcp, client, settings)
    system.register(mcp, client)
