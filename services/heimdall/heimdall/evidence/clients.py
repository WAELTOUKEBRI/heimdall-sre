"""Thin read-only clients for Prometheus, Loki and the Kubernetes API.

Each method raises SourceError when its backend is unreachable or answers with an
error, so the collector can record the failure and carry on with the other sources.
"""

from datetime import UTC, datetime
from pathlib import Path

import httpx


class SourceError(Exception):
    def __init__(self, source: str, message: str):
        super().__init__(f"{source}: {message}")
        self.source = source


async def _get_json(client: httpx.AsyncClient, source: str, path: str, params=None) -> dict:
    try:
        response = await client.get(path, params=params)
    except httpx.HTTPError as err:
        raise SourceError(source, f"{type(err).__name__} on {path}") from err
    if response.status_code != 200:
        raise SourceError(source, f"HTTP {response.status_code} on {path}")
    try:
        return response.json()
    except ValueError as err:
        raise SourceError(source, f"invalid JSON on {path}") from err


class PrometheusClient:
    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def _query(self, path: str, params: dict) -> list[dict]:
        body = await _get_json(self._client, "prometheus", path, params)
        if body.get("status") != "success":
            raise SourceError("prometheus", body.get("error", "query failed"))
        return body["data"]["result"]

    async def instant(self, expr: str, at: datetime) -> list[dict]:
        return await self._query("/api/v1/query", {"query": expr, "time": at.timestamp()})

    async def range(self, expr: str, start: datetime, end: datetime, step_seconds: int = 30) -> list[dict]:
        params = {"query": expr, "start": start.timestamp(), "end": end.timestamp(), "step": step_seconds}
        return await self._query("/api/v1/query_range", params)


class LokiClient:
    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def lines(self, query: str, start: datetime, end: datetime, limit: int) -> list[dict]:
        """Newest first: [{"ts": datetime, "labels": {...}, "line": str}]."""
        params = {
            "query": query,
            "start": int(start.timestamp() * 1e9),
            "end": int(end.timestamp() * 1e9),
            "limit": limit,
            "direction": "backward",
        }
        body = await _get_json(self._client, "loki", "/loki/api/v1/query_range", params)
        if body.get("status") != "success":
            raise SourceError("loki", "query failed")
        entries = [
            {"ts": datetime.fromtimestamp(int(ts) / 1e9, tz=UTC), "labels": stream["stream"], "line": line}
            for stream in body["data"]["result"]
            for ts, line in stream["values"]
        ]
        entries.sort(key=lambda e: e["ts"], reverse=True)
        return entries[:limit]


class ServiceAccountAuth(httpx.Auth):
    """Bearer auth with the pod's service account token, re-read on every request
    because the kubelet rotates projected tokens."""

    def __init__(self, token_path: str):
        self._token_path = Path(token_path)

    def auth_flow(self, request):
        if self._token_path.exists():
            request.headers["Authorization"] = f"Bearer {self._token_path.read_text().strip()}"
        yield request


class KubernetesClient:
    def __init__(self, client: httpx.AsyncClient):
        self._client = client

    async def pods(self, namespace: str) -> list[dict]:
        body = await _get_json(self._client, "kubernetes", f"/api/v1/namespaces/{namespace}/pods")
        return body.get("items", [])

    async def warning_events(self, namespace: str) -> list[dict]:
        body = await _get_json(
            self._client,
            "kubernetes",
            f"/api/v1/namespaces/{namespace}/events",
            {"fieldSelector": "type=Warning"},
        )
        return body.get("items", [])

    async def replicasets(self, namespace: str) -> list[dict]:
        body = await _get_json(
            self._client, "kubernetes", f"/apis/apps/v1/namespaces/{namespace}/replicasets"
        )
        return body.get("items", [])

    async def rollout_events(self, namespace: str) -> list[dict]:
        """ScalingReplicaSet events: when a Deployment started rolling to a ReplicaSet,
        also one it reuses (a rollback, or a version deployed again)."""
        body = await _get_json(
            self._client,
            "kubernetes",
            f"/api/v1/namespaces/{namespace}/events",
            {"fieldSelector": "reason=ScalingReplicaSet"},
        )
        return body.get("items", [])

    async def _get_or_none(self, path: str) -> dict | None:
        try:
            return await _get_json(self._client, "kubernetes", path)
        except SourceError as err:
            if "HTTP 404" in str(err):
                return None
            raise

    async def workload(self, namespace: str, name: str) -> tuple[str, dict] | None:
        """("statefulset" or "deployment", object), or None when neither exists."""
        for kind, plural in (("statefulset", "statefulsets"), ("deployment", "deployments")):
            obj = await self._get_or_none(f"/apis/apps/v1/namespaces/{namespace}/{plural}/{name}")
            if obj is not None:
                return kind, obj
        return None

    async def hpa(self, namespace: str, name: str) -> dict | None:
        return await self._get_or_none(
            f"/apis/autoscaling/v2/namespaces/{namespace}/horizontalpodautoscalers/{name}"
        )
