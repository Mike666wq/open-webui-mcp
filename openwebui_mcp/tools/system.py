from __future__ import annotations

from typing import Annotated, Any

from pydantic import Field

from .common import redact_secrets


def register(mcp, client) -> None:
    @mcp.tool()
    async def list_models(
        purpose: Annotated[
            str,
            Field(description="Model purpose: chat | embedding | transcription | speech | image | all (default chat)."),
        ] = "chat",
    ) -> dict[str, Any]:
        """List visible models for a purpose (chat, embedding, transcription, speech, image, all)."""
        res = await client.get("/api/v1/providers/models", params={"purpose": purpose})
        rows = res.get("data") if isinstance(res, dict) else (res or [])
        items = [
            {
                "id": m.get("id"),
                "name": m.get("name"),
                "upstream_id": m.get("upstream_id"),
                "connection_id": m.get("connection_id"),
                "connection_name": m.get("connection_name"),
                "enabled": m.get("enabled", True),
                "uses": m.get("uses"),
                "capabilities": m.get("capabilities"),
            }
            for m in rows or []
        ]
        out: dict[str, Any] = {"purpose": purpose, "items": items, "count": len(items)}
        if isinstance(res, dict):
            out["errors"] = res.get("errors") or []
        return out

    @mcp.tool()
    async def list_provider_connections() -> dict[str, Any]:
        """List model provider connections (no credentials) with their enabled models."""
        rows = await client.get("/api/v1/providers/connections")
        items = []
        for c in rows or []:
            config = c.get("config") or {}
            models = c.get("models") or []
            items.append(
                {
                    "id": c.get("id"),
                    "name": c.get("name"),
                    "provider_id": c.get("provider_id"),
                    "provider_template": c.get("provider_template"),
                    "protocol": c.get("protocol"),
                    "is_enabled": c.get("is_enabled"),
                    "status": c.get("status"),
                    "visibility": c.get("visibility"),
                    "auth_type": c.get("auth_type"),
                    "base_url": config.get("base_url"),
                    "model_count": len(models),
                    "models": [
                        {
                            "id": m.get("id"),
                            "upstream_id": m.get("upstream_id"),
                            "name": m.get("name"),
                            "enabled": m.get("enabled", True),
                            "uses": m.get("uses"),
                        }
                        for m in models
                    ],
                    "updated_at": c.get("updated_at"),
                }
            )
        return {"items": items, "count": len(items)}

    @mcp.tool()
    async def get_services_status() -> dict[str, Any]:
        """Get embedding / ASR on-demand service status (Windows hosts, idle timers, MCP reachability)."""
        res = await client.get("/api/v1/services/status")
        return redact_secrets(res)

    @mcp.tool()
    async def service_control(
        service_id: Annotated[str, Field(description="On-demand service id, e.g. embedding or asr.")],
        action: Annotated[str, Field(description="start | stop | restart.")],
    ) -> dict[str, Any]:
        """Control an on-demand service: action = start | stop | restart (service_id e.g. embedding, asr)."""
        action = action.strip().lower()
        if action not in ("start", "stop", "restart"):
            raise ValueError("action must be one of start, stop, restart")
        res = await client.post(f"/api/v1/services/{service_id}/{action}")
        return redact_secrets(res)

    @mcp.tool()
    async def get_retrieval_config() -> dict[str, Any]:
        """Get the RAG / retrieval configuration (secrets masked)."""
        res = await client.get("/api/v1/retrieval/config")
        return redact_secrets(res)
