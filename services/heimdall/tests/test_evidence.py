import asyncio
from datetime import datetime, timedelta

import httpx
import pytest
from conftest import NOW, FakeCluster

from heimdall.evidence.clients import KubernetesClient, LokiClient, PrometheusClient
from heimdall.evidence.collector import EvidenceCollector, fmt_bytes, fmt_seconds, restart_steps


def collect(cluster: FakeCluster):
    async def run():
        transports = cluster.transports()
        async with (
            httpx.AsyncClient(base_url="http://prom", transport=transports["prometheus"]) as prom,
            httpx.AsyncClient(base_url="http://loki", transport=transports["loki"]) as loki,
            httpx.AsyncClient(base_url="https://k8s", transport=transports["kubernetes"]) as k8s,
        ):
            collector = EvidenceCollector(
                PrometheusClient(prom), LokiClient(loki), KubernetesClient(k8s), clock=lambda: NOW
            )
            return await collector.collect("prod")

    return asyncio.run(run())


def test_healthy_namespace_yields_no_evidence():
    result = collect(FakeCluster(healthy=True))
    assert result.evidence == []
    assert result.errors == []
    assert result.checks_run == 12


def test_numbering_is_stable_across_runs():
    first = [(e.id, e.title) for e in collect(FakeCluster()).evidence]
    second = [(e.id, e.title) for e in collect(FakeCluster()).evidence]
    assert first == second


def test_prometheus_down_keeps_the_other_sources():
    cluster = FakeCluster()
    cluster.down = {"prometheus"}
    result = collect(cluster)
    assert {e.source for e in result.evidence} == {"kubernetes", "loki"}
    assert all("prometheus" in error for error in result.errors)
    assert len(result.errors) == 7  # every Prometheus check


def test_every_source_down_reports_errors_without_raising():
    cluster = FakeCluster()
    cluster.down = {"prometheus", "loki", "kubernetes"}
    result = collect(cluster)
    assert result.evidence == []
    assert len(result.errors) == result.checks_run
    assert any("HTTP 503" in e for e in result.errors)
    assert any("HTTP 403" in e for e in result.errors)


def test_incident_evidence_status_reflects_failures(client, cluster):
    from conftest import alert, auth, payload

    cluster.down = {"loki"}
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    incident = client.get("/api/v1/incidents/INC-0001").json()
    assert incident["evidence_status"] == "partial"
    assert incident["evidence_errors"] == [
        "error-logs: loki: HTTP 503 on /loki/api/v1/query_range",
        "instruction-scan: loki: HTTP 503 on /loki/api/v1/query_range",
    ]
    collected = [t["message"] for t in incident["timeline"] if t["kind"] == "evidence"]
    assert "2 check(s) failed" in collected[-1]


def test_formatting_helpers():
    assert fmt_bytes(268435456) == "256 MiB"
    assert fmt_bytes(512) == "512 B"
    assert fmt_bytes(3 * 1024**3) == "3.0 GiB"
    assert fmt_seconds(0.0123) == "12 ms"
    assert fmt_seconds(2.5) == "2.5 s"


@pytest.mark.parametrize(
    ("values", "restarts"),
    [
        ([0, 1, 2, 3], 3),
        ([5, 5, 5], 0),
        ([9, 9, 0, 1], 1),  # pod recreated under the same name: the drop is not a restart
        ([3, 0, 0], 0),
        ([2], 0),
    ],
)
def test_restart_steps(values, restarts):
    assert restart_steps(values) == restarts


def replicaset(name: str, revision: int, image: str, memory: str = "128Mi", created: datetime = NOW) -> dict:
    return {
        "metadata": {
            "name": name,
            "creationTimestamp": created.isoformat(),
            "annotations": {"deployment.kubernetes.io/revision": str(revision)},
            "ownerReferences": [{"kind": "Deployment", "name": "url-shortener-api"}],
        },
        "spec": {
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "api",
                            "image": image,
                            "resources": {"limits": {"memory": memory, "cpu": "250m"}},
                        }
                    ]
                }
            }
        },
    }


def scaled_up(rs: str, at: datetime) -> dict:
    return {
        "metadata": {"creationTimestamp": at.isoformat()},
        "lastTimestamp": at.isoformat(),
        "reason": "ScalingReplicaSet",
        "message": f"Scaled up replica set {rs} from 0 to 1",
    }


def changes_finding(cluster: FakeCluster):
    return next((e for e in collect(cluster).evidence if e.check == "changes"), None)


def test_recent_image_change_is_evidence():
    cluster = FakeCluster()
    cluster.replicasets = [
        replicaset("api-old", 6, "url-shortener:0.2.1", created=NOW - timedelta(days=1)),
        replicaset("api-new", 7, "url-shortener:0.9.9-missing", created=NOW - timedelta(minutes=2)),
    ]
    finding = changes_finding(cluster)
    assert finding.id == "E1"  # the first check: a change is often the cause
    assert finding.title == "Recent changes"
    assert finding.summary == (
        "url-shortener-api rolled out revision 7 2 min ago (was 6): "
        "container api: image url-shortener:0.2.1 -> url-shortener:0.9.9-missing."
    )


def test_a_version_deployed_again_is_timed_by_its_rollout():
    cluster = FakeCluster()
    # The broken ReplicaSet exists since yesterday; the Deployment went back to it now.
    cluster.replicasets = [
        replicaset("api-old", 8, "url-shortener:0.2.1", created=NOW - timedelta(days=2)),
        replicaset("api-broken", 9, "url-shortener:0.9.9-missing", "32Mi", created=NOW - timedelta(days=1)),
    ]
    cluster.rollout_events = [scaled_up("api-broken", NOW - timedelta(minutes=3))]
    finding = changes_finding(cluster)
    assert finding.data[0]["changes"] == [
        "container api: image url-shortener:0.2.1 -> url-shortener:0.9.9-missing",
        "container api: memory limit 128Mi -> 32Mi",
    ]
    assert finding.data[0]["minutes_ago"] == 3.0


def test_old_changes_and_first_deployments_are_not_evidence():
    cluster = FakeCluster()
    cluster.replicasets = [
        replicaset("api-old", 1, "url-shortener:0.2.0", created=NOW - timedelta(days=1)),
        replicaset("api-new", 2, "url-shortener:0.2.1", created=NOW - timedelta(hours=2)),
    ]
    assert changes_finding(cluster) is None
    first = replicaset("api-only", 1, "url-shortener:0.2.1", created=NOW - timedelta(minutes=1))
    cluster.replicasets = [first]
    assert changes_finding(cluster) is None
