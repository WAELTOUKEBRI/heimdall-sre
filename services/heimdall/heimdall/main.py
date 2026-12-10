"""Heimdall API.

    POST /api/v1/alerts              Alertmanager webhook (bearer token)
    GET  /api/v1/incidents           latest incidents, newest first
    GET  /api/v1/incidents/{ref}     one incident: alerts, evidence, timeline
    GET  /healthz, /readyz, /metrics

Heimdall only reads from the cluster. Nothing here can change a workload.
"""

import hmac
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import BackgroundTasks, Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from heimdall import metrics
from heimdall.config import Settings, load_settings
from heimdall.evidence.clients import KubernetesClient, LokiClient, PrometheusClient, ServiceAccountAuth
from heimdall.evidence.collector import EvidenceCollector
from heimdall.incidents import IncidentService
from heimdall.models import AlertmanagerPayload, Incident, IncidentSummary
from heimdall.store import IncidentStore


def _parse_ref(ref: str) -> int:
    number = ref.upper().removeprefix("INC-")
    if not number.isdigit():
        raise HTTPException(status_code=404, detail="unknown incident")
    return int(number)


def _incident_document(incident: Incident) -> dict:
    return {"ref": incident.ref, **incident.model_dump(mode="json", exclude={"id"})}


def create_app(
    settings: Settings | None = None,
    *,
    transports: dict[str, httpx.AsyncBaseTransport] | None = None,
    clock: Callable[[], datetime] | None = None,
) -> FastAPI:
    """Builds the app. Tests pass fake transports for Prometheus, Loki and Kubernetes."""
    settings = settings or load_settings()
    transports = transports or {}
    timeout = httpx.Timeout(settings.http_timeout_seconds)

    clients = {
        "prometheus": httpx.AsyncClient(
            base_url=settings.prometheus_url, timeout=timeout, transport=transports.get("prometheus")
        ),
        "loki": httpx.AsyncClient(
            base_url=settings.loki_url, timeout=timeout, transport=transports.get("loki")
        ),
        "kubernetes": httpx.AsyncClient(
            base_url=settings.kubernetes_url,
            timeout=timeout,
            transport=transports.get("kubernetes"),
            auth=ServiceAccountAuth(settings.kubernetes_token_path),
            verify=settings.kubernetes_ca_path if Path(settings.kubernetes_ca_path).exists() else True,
        ),
    }
    clock_kwargs = {"clock": clock} if clock else {}
    collector = EvidenceCollector(
        PrometheusClient(clients["prometheus"]),
        LokiClient(clients["loki"]),
        KubernetesClient(clients["kubernetes"]),
        window_minutes=settings.evidence_window_minutes,
        max_log_lines=settings.max_log_lines,
        **clock_kwargs,
    )
    store = IncidentStore(settings.db_path)
    service = IncidentService(
        store,
        collector,
        settings.watch_namespaces,
        refresh_seconds=settings.evidence_refresh_seconds,
        refresh_for_minutes=settings.evidence_refresh_for_minutes,
        **clock_kwargs,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        yield
        await service.shutdown()
        for client in clients.values():
            await client.aclose()

    app = FastAPI(title="Heimdall", version="0.1.3", lifespan=lifespan)
    app.state.service = service

    def require_token(authorization: Annotated[str | None, Header()] = None) -> None:
        expected = f"Bearer {settings.webhook_token}"
        if authorization is None or not hmac.compare_digest(authorization.encode(), expected.encode()):
            metrics.WEBHOOK_REJECTED.inc()
            raise HTTPException(
                status_code=401, detail="invalid token", headers={"WWW-Authenticate": "Bearer"}
            )

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/readyz")
    def readyz():
        if not store.ping():
            return JSONResponse({"status": "store unavailable"}, status_code=503)
        return {"status": "ready"}

    @app.get("/metrics", include_in_schema=False)
    def metrics_endpoint():
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/api/v1/alerts", status_code=202, dependencies=[Depends(require_token)])
    def receive_alerts(payload: AlertmanagerPayload, background: BackgroundTasks):
        result = service.ingest(payload)
        for incident_id in result.to_collect:
            background.add_task(service.collect_evidence, incident_id)
        return {
            "accepted": result.accepted,
            "ignored": result.ignored,
            "incidents": result.incidents,
            "collecting_evidence": len(result.to_collect),
        }

    @app.get("/api/v1/incidents", response_model=list[IncidentSummary])
    def list_incidents(
        status: Literal["open", "resolved"] | None = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ):
        return [IncidentSummary.of(i) for i in store.list(status=status, limit=limit)]

    @app.get("/api/v1/incidents/{ref}")
    def get_incident(ref: str):
        incident = store.get(_parse_ref(ref))
        if incident is None:
            raise HTTPException(status_code=404, detail="unknown incident")
        return _incident_document(incident)

    return app
