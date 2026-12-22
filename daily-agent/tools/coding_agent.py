from __future__ import annotations

import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx


class CodingWorkerError(Exception):
    """Raised when the worker sidecar returns an error or cannot be reached."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _extract_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict) and payload.get("detail"):
            return str(payload["detail"])
    except Exception:
        pass
    text = response.text.strip()
    return text[:500] if text else f"HTTP {response.status_code}"


class CodingAgentClient:
    """Async HTTP/SSE client for the isolated Antigravity CLI worker sidecar."""

    def __init__(
        self,
        base_url: str,
        shared_secret: str,
        timeout_seconds: int = 600,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout_seconds = timeout_seconds
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers={"X-Worker-Secret": shared_secret},
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0),
        )
        self._repos_cache: list[str] = []
        self._repos_cached_at: float = 0.0
        self._repos_cache_ttl: float = 15.0
        self._skills_cache: list[dict[str, Any]] = []
        self._skills_cached_at: float = 0.0
        self._skills_cache_ttl: float = 15.0

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _request_json(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            raise CodingWorkerError(f"Could not reach worker: {exc}") from exc

        if response.status_code >= 400:
            raise CodingWorkerError(
                _extract_error_detail(response),
                status_code=response.status_code,
            )

        try:
            data = response.json()
        except ValueError as exc:
            raise CodingWorkerError("Worker response is not valid JSON.", status_code=response.status_code) from exc

        if not isinstance(data, dict):
            raise CodingWorkerError("Unexpected worker response format.", status_code=response.status_code)
        return data

    async def health(self) -> dict[str, Any]:
        return await self._request_json("GET", "/health")

    async def list_repos(self, *, use_cache: bool = True) -> list[str]:
        now = time.monotonic()
        if use_cache and self._repos_cache and (now - self._repos_cached_at) < self._repos_cache_ttl:
            return list(self._repos_cache)

        data = await self._request_json("GET", "/repos")
        repos = [str(r) for r in data.get("repos", []) if isinstance(r, str)]
        self._repos_cache = repos
        self._repos_cached_at = now
        return list(repos)

    async def clone_repo(
        self,
        url: str,
        *,
        name: str | None = None,
        branch: str | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"url": url}
        if name:
            payload["name"] = name
        if branch:
            payload["branch"] = branch
        result = await self._request_json(
            "POST",
            "/repos/clone",
            json=payload,
            timeout=httpx.Timeout(connect=10.0, read=200.0, write=30.0, pool=10.0),
        )
        self._repos_cache = []
        self._repos_cached_at = 0.0
        return result

    async def stream_task(
        self,
        task_id: str,
        repo: str,
        prompt: str,
        *,
        is_revision: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        stream_timeout = httpx.Timeout(
            connect=10.0,
            read=float(self.timeout_seconds + 60),
            write=30.0,
            pool=10.0,
        )
        payload = {
            "task_id": task_id,
            "repo": repo,
            "prompt": prompt,
            "is_revision": is_revision,
        }
        try:
            async with self._client.stream("POST", "/tasks", json=payload, timeout=stream_timeout) as response:
                if response.status_code >= 400:
                    body = await response.aread()
                    detail = body.decode("utf-8", errors="replace").strip()
                    try:
                        parsed = json.loads(detail)
                        if isinstance(parsed, dict) and parsed.get("detail"):
                            detail = str(parsed["detail"])
                    except Exception:
                        pass
                    raise CodingWorkerError(
                        detail[:500] or f"HTTP {response.status_code}",
                        status_code=response.status_code,
                    )

                async for line in response.aiter_lines():
                    if not line or not line.startswith("data:"):
                        continue
                    raw = line[5:].strip()
                    if not raw:
                        continue
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        yield {"type": "log", "message": raw[:500]}
                        continue
                    if isinstance(event, dict):
                        yield event
        except CodingWorkerError:
            raise
        except httpx.HTTPError as exc:
            raise CodingWorkerError(f"Worker stream disconnected: {exc}") from exc

    async def get_diff(self, task_id: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/tasks/{task_id}/diff")

    async def push_task(self, task_id: str) -> dict[str, Any]:
        return await self._request_json(
            "POST",
            f"/tasks/{task_id}/push",
            timeout=httpx.Timeout(connect=10.0, read=150.0, write=30.0, pool=10.0),
        )

    async def discard_task(self, task_id: str) -> dict[str, Any]:
        return await self._request_json("POST", f"/tasks/{task_id}/discard")

    def _invalidate_skills_cache(self) -> None:
        self._skills_cache = []
        self._skills_cached_at = 0.0

    async def list_skills(self, *, use_cache: bool = True) -> list[dict[str, Any]]:
        now = time.monotonic()
        if use_cache and self._skills_cache and (now - self._skills_cached_at) < self._skills_cache_ttl:
            return list(self._skills_cache)

        data = await self._request_json("GET", "/skills")
        skills = [item for item in data.get("skills", []) if isinstance(item, dict) and item.get("name")]
        self._skills_cache = skills
        self._skills_cached_at = now
        return list(skills)

    async def get_skill(self, name: str) -> dict[str, Any]:
        return await self._request_json("GET", f"/skills/{name}")

    async def save_skill(self, name: str, description: str, body: str) -> dict[str, Any]:
        result = await self._request_json(
            "POST",
            "/skills",
            json={"name": name, "description": description, "body": body},
        )
        self._invalidate_skills_cache()
        return result

    async def import_skills_repo(self, source: str, *, branch: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {"source": source}
        if branch:
            payload["branch"] = branch
        result = await self._request_json(
            "POST",
            "/skills/import",
            json=payload,
            timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0),
        )
        self._invalidate_skills_cache()
        return result

    async def delete_skill(self, name: str) -> dict[str, Any]:
        result = await self._request_json("DELETE", f"/skills/{name}")
        self._invalidate_skills_cache()
        return result
