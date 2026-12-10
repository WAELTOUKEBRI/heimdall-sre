import pytest
from conftest import TOKEN, alert, auth, payload

from heimdall.config import load_settings
from heimdall.store import IncidentStore


def test_health_endpoints(client):
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/readyz").json() == {"status": "ready"}


def test_metrics_endpoint_exposes_heimdall_metrics(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    text = client.get("/metrics").text
    assert 'heimdall_alerts_received_total{outcome="accepted"}' in text
    assert "heimdall_evidence_collection_seconds_bucket" in text
    assert "heimdall_incidents_open 1.0" in text


def test_list_incidents_newest_first_with_filters(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    client.post("/api/v1/alerts", json=payload(alert(status="resolved")), headers=auth())
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())

    listed = client.get("/api/v1/incidents").json()
    assert [i["ref"] for i in listed] == ["INC-0002", "INC-0001"]
    assert listed[0]["evidence_count"] > 0
    assert listed[0]["suspicious_evidence"] == 1
    assert [i["ref"] for i in client.get("/api/v1/incidents?status=resolved").json()] == ["INC-0001"]
    assert client.get("/api/v1/incidents?limit=0").status_code == 422


@pytest.mark.parametrize("ref", ["INC-0001", "inc-0001", "1"])
def test_get_incident_by_ref(client, ref):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    body = client.get(f"/api/v1/incidents/{ref}").json()
    assert body["ref"] == "INC-0001"
    assert "id" not in body


@pytest.mark.parametrize("ref", ["INC-0042", "abc", "INC-"])
def test_unknown_incident_is_404(client, ref):
    assert client.get(f"/api/v1/incidents/{ref}").status_code == 404


def test_store_survives_restart(tmp_path):
    from datetime import UTC, datetime

    from heimdall.models import Incident

    path = str(tmp_path / "db" / "heimdall.db")
    first = IncidentStore(path)
    saved = first.save(Incident(namespace="prod", title="t", severity="warning", opened_at=datetime.now(UTC)))
    second = IncidentStore(path)
    assert second.get(saved.id).title == "t"
    assert second.find_open("prod").id == saved.id
    assert second.find_open("staging") is None


def test_settings_require_a_long_webhook_token():
    with pytest.raises(RuntimeError):
        load_settings({"HEIMDALL_WEBHOOK_TOKEN": "short"})
    settings = load_settings({"HEIMDALL_WEBHOOK_TOKEN": TOKEN, "HEIMDALL_WATCH_NAMESPACES": "prod, staging"})
    assert settings.watch_namespaces == ("prod", "staging")
