"""Heimdall API.

    POST /api/v1/alerts                      Alertmanager webhook (bearer token)
    GET  /api/v1/incidents                   latest incidents, newest first
    GET  /api/v1/incidents/{ref}             one incident: alerts, evidence, diagnosis, timeline
    POST /api/v1/incidents/{ref}/diagnose    run the diagnosis again (bearer token)
    POST /api/v1/incidents/{ref}/close       close an open incident by hand (bearer token)
    GET  /api/v1/llm                         is the local model reachable and pulled?
    GET  /api/v1/remediation                 can Heimdall open pull requests on the GitOps repo?
    GET  /healthz, /readyz, /metrics

Heimdall only reads from the cluster. Nothing here can change a workload: a change
is a pull request on the GitOps repository, which only a human can merge.
"""

import hmac
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

import httpx
from fastapi import BackgroundTasks, Body, Depends, FastAPI, Header, HTTPException, Query
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from heimdall import __version__, console, metrics
from heimdall.config import Settings, load_settings
from heimdall.diagnosis.llm import OllamaClient
from heimdall.diagnosis.rules import RulesEngine
from heimdall.diagnosis.service import Diagnoser
from heimdall.evidence.clients import KubernetesClient, LokiClient, PrometheusClient, ServiceAccountAuth
from heimdall.evidence.collector import EvidenceCollector
from heimdall.incidents import IncidentService
from heimdall.models import AlertmanagerPayload, Incident, IncidentSummary
from heimdall.remediation.gitea import GiteaClient
from heimdall.remediation.policy import Policy
from heimdall.remediation.service import Remediator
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
    """Builds the app. Tests pass fake transports for Prometheus, Loki, Kubernetes, the LLM and Gitea."""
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
    llm = None
    if settings.llm_url:
        clients["llm"] = httpx.AsyncClient(
            base_url=settings.llm_url,
            timeout=httpx.Timeout(settings.llm_timeout_seconds, connect=5.0),
            transport=transports.get("llm"),
        )
        llm = OllamaClient(
            clients["llm"],
            settings.llm_model,
            num_ctx=settings.llm_num_ctx,
            keep_alive=settings.llm_keep_alive,
        )
    clock_kwargs = {"clock": clock} if clock else {}
    policy = Policy.from_json(settings.remediation_policy)
    remediator = None
    if settings.gitea_url and settings.gitea_token:
        clients["gitea"] = httpx.AsyncClient(
            base_url=settings.gitea_url,
            timeout=httpx.Timeout(10.0),
            transport=transports.get("gitea"),
            headers={"Authorization": f"token {settings.gitea_token}"},
        )
        remediator = Remediator(
            GiteaClient(clients["gitea"], settings.gitea_repo, public_url=settings.gitea_public_url),
            KubernetesClient(clients["kubernetes"]),
            policy,
            verify_minutes=settings.verify_minutes,
            rollout_minutes=settings.rollout_minutes,
            console_url=settings.console_url,
            **clock_kwargs,
        )
    collector = EvidenceCollector(
        PrometheusClient(clients["prometheus"]),
        LokiClient(clients["loki"]),
        KubernetesClient(clients["kubernetes"]),
        window_minutes=settings.evidence_window_minutes,
        max_log_lines=settings.max_log_lines,
        **clock_kwargs,
    )
    store = IncidentStore(settings.db_path)
    diagnoser = Diagnoser(RulesEngine(**clock_kwargs), llm, **clock_kwargs)
    service = IncidentService(
        store,
        collector,
        settings.watch_namespaces,
        refresh_seconds=settings.evidence_refresh_seconds,
        refresh_for_minutes=settings.evidence_refresh_for_minutes,
        diagnoser=diagnoser,
        remediator=remediator,
        **clock_kwargs,
    )

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        service.start_following(settings.remediation_poll_seconds)
        yield
        await service.shutdown()
        for client in clients.values():
            await client.aclose()

    app = FastAPI(title="Heimdall", version=__version__, lifespan=lifespan)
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

    @app.post("/api/v1/incidents/{ref}/diagnose", status_code=202, dependencies=[Depends(require_token)])
    def rediagnose(ref: str, background: BackgroundTasks):
        incident = store.get(_parse_ref(ref))
        if incident is None:
            raise HTTPException(status_code=404, detail="unknown incident")
        background.add_task(service.diagnose, incident.id, True)
        return {"incident": incident.ref, "diagnosing": True}

    @app.post("/api/v1/incidents/{ref}/close", dependencies=[Depends(require_token)])
    def close_incident(
        ref: str, reason: Annotated[str, Body(embed=True, max_length=200)] = "no reason given"
    ):
        incident = service.close(_parse_ref(ref), reason)
        if incident is None:
            raise HTTPException(status_code=404, detail="unknown incident")
        return {"incident": incident.ref, "status": incident.status}

    @app.get("/api/v1/llm")
    async def llm_status():
        return await diagnoser.status()

    @app.get("/api/v1/remediation")
    async def remediation_status():
        if remediator is None:
            return {"enabled": False, "reachable": False}
        return await remediator.status()

    @app.get("/api/v1/about")
    def about():
        """What the console shows that does not change while Heimdall runs."""
        return {
            "version": __version__,
            "namespaces": list(settings.watch_namespaces),
            "llm": {"enabled": llm is not None, "model": settings.llm_model if llm else None},
            "remediation": {
                "enabled": remediator is not None,
                "repo": settings.gitea_repo,
                "verify_minutes": settings.verify_minutes,
                "rollout_minutes": settings.rollout_minutes,
                "policy": policy.describe(),
            },
            "links": {
                "gitea": (
                    f"{settings.gitea_public_url}/{settings.gitea_repo}" if settings.gitea_public_url else ""
                ),
                "grafana": settings.grafana_url,
                "argocd": settings.argocd_url,
            },
        }

    @app.get("/api/v1/benchmark")
    def benchmark():
        return console.read_benchmark(Path(settings.benchmark_path))

    console.mount(app)
    return app
