from __future__ import annotations

from typing import Any

import httpx


class OpenWebUIError(RuntimeError):
    """Non-2xx response from open-webui, with the detail message preserved."""

    def __init__(self, status: int, detail: Any, method: str, path: str):
        self.status = status
        self.detail = detail
        self.method = method
        self.path = path
        if isinstance(detail, (dict, list)):
            import json

            text = json.dumps(detail, ensure_ascii=False)
        else:
            text = str(detail)
        if len(text) > 600:
            text = text[:600] + "..."
        super().__init__(f"open-webui {status} on {method} {path}: {text}")


class OpenWebUIClient:
    """Small async wrapper around the open-webui HTTP API using an admin API key."""

    def __init__(
        self,
        base_url: str,
        token: str,
        timeout: float = 60.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(timeout, connect=10.0),
            trust_env=False,
            transport=transport,
        )

    def ui_url(self, path: str) -> str:
        if not path.startswith("/"):
            path = "/" + path
        return f"{self.base_url}{path}"

    async def aclose(self) -> None:
        await self._client.aclose()

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json: Any = None,
        data: dict[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        timeout: float | None = None,
        expect_json: bool = True,
    ) -> Any:
        clean_params = None
        if params:
            clean_params = {k: v for k, v in params.items() if v is not None}
        # Keep the bounded client default when timeout is explicitly None.
        effective_timeout = self.timeout if timeout is None else timeout
        if effective_timeout <= 0:
            raise OpenWebUIError(400, "timeout must be positive", method, path)
        try:
            resp = await self._client.request(
                method, path, params=clean_params, json=json, data=data, files=files,
                timeout=httpx.Timeout(effective_timeout, connect=min(10.0, effective_timeout)),
            )
        except httpx.TimeoutException as exc:
            raise OpenWebUIError(408, f"timeout after {effective_timeout}s", method, path) from exc
        except httpx.HTTPError as exc:
            raise OpenWebUIError(502, f"connection failed: {exc}", method, path) from exc

        if resp.status_code >= 400:
            detail: Any
            try:
                body = resp.json()
                detail = body.get("detail", body) if isinstance(body, dict) else body
            except ValueError:
                detail = resp.text[:400]
            raise OpenWebUIError(resp.status_code, detail, method, path)

        if not expect_json:
            return resp
        if not resp.content:
            return None
        try:
            return resp.json()
        except ValueError:
            return resp.text

    async def get(self, path: str, **kwargs: Any) -> Any:
        return await self.request("GET", path, **kwargs)

    async def post(self, path: str, **kwargs: Any) -> Any:
        return await self.request("POST", path, **kwargs)

    async def put(self, path: str, **kwargs: Any) -> Any:
        return await self.request("PUT", path, **kwargs)

    async def patch(self, path: str, **kwargs: Any) -> Any:
        return await self.request("PATCH", path, **kwargs)

    async def delete(self, path: str, **kwargs: Any) -> Any:
        return await self.request("DELETE", path, **kwargs)
