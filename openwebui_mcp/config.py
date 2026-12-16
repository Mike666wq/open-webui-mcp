from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_BASE_URL = "http://192.168.31.60:3000"


@dataclass(frozen=True)
class Settings:
    openwebui_base_url: str
    openwebui_token: str
    mcp_token: str
    host: str = "0.0.0.0"
    port: int = 18766
    request_timeout: float = 60.0
    transcribe_timeout: float = 240.0
    extra_allowed_hosts: tuple[str, ...] = ()
    state_dir: str = ""

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "Settings":
        env = os.environ if environ is None else environ

        base_url = env.get("OPENWEBUI_BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
        token = env.get("OPENWEBUI_TOKEN", "").strip()
        mcp_token = env.get("MCP_TOKEN", "").strip()
        if not base_url:
            raise ValueError("OPENWEBUI_BASE_URL must not be empty")
        if not token:
            raise ValueError("OPENWEBUI_TOKEN is required (open-webui admin API key)")
        if not mcp_token:
            raise ValueError("MCP_TOKEN is required (Bearer token protecting this MCP endpoint)")
        if len(mcp_token) < 16:
            raise ValueError("MCP_TOKEN must be at least 16 characters")

        try:
            port = int(env.get("PORT", "18766"))
            request_timeout = float(env.get("OPENWEBUI_TIMEOUT", "60"))
            transcribe_timeout = float(env.get("OPENWEBUI_TRANSCRIBE_TIMEOUT", "240"))
        except ValueError as exc:
            raise ValueError("PORT / timeouts must be numeric") from exc
        if not 1 <= port <= 65535:
            raise ValueError("PORT must be within 1..65535")

        extra = tuple(
            h.strip() for h in env.get("MCP_ALLOWED_HOSTS", "").split(",") if h.strip()
        )
        state_dir = env.get("OPENWEBUI_MCP_STATE_DIR", "").strip()
        if not state_dir:
            xdg = env.get("XDG_STATE_HOME", "").strip()
            base = Path(xdg) if xdg else Path.home() / ".local" / "state"
            state_dir = str(base / "open-webui-mcp")
        return cls(
            openwebui_base_url=base_url,
            openwebui_token=token,
            mcp_token=mcp_token,
            host=env.get("HOST", "0.0.0.0").strip() or "0.0.0.0",
            port=port,
            request_timeout=request_timeout,
            transcribe_timeout=transcribe_timeout,
            extra_allowed_hosts=extra,
            state_dir=state_dir,
        )

    def allowed_hosts(self) -> list[str]:
        hosts = {
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
            f"172.24.0.1:{self.port}",  # docker bridge gateway used by magpie hub
            f"192.168.31.60:{self.port}",
            "testserver",
        }
        if self.host not in ("0.0.0.0", "::", ""):
            hosts.add(f"{self.host}:{self.port}")
        hosts.update(self.extra_allowed_hosts)
        return sorted(hosts)
