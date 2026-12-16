from __future__ import annotations

import uvicorn

from .config import Settings
from .server import build_app


def main() -> None:
    settings = Settings.from_env()
    app = build_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        proxy_headers=False,
        access_log=False,
        ws="none",
        limit_concurrency=25,
        log_level="warning",
    )


if __name__ == "__main__":
    main()
