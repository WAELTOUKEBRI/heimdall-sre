import time
from datetime import timedelta

import pytest
from conftest import alert, auth, payload
from fastapi.testclient import TestClient

from heimdall.config import Settings
from heimdall.main import create_app


def evidence_titles(client, ref="INC-0001"):
    return [e["title"] for e in client.get(f"/api/v1/incidents/{ref}").json()["evidence"]]


def test_refresh_adds_findings_that_appear_later(client, cluster):
    cluster.hidden = {"working_set"}  # memory peak not scraped yet
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    assert "Memory use against limit" not in evidence_titles(client)

    cluster.hidden = set()
    assert client.portal.call(client.app.state.service.refresh, 1) is True

    assert "Memory use against limit" in evidence_titles(client)
    timeline = client.get("/api/v1/incidents/INC-0001").json()["timeline"]
    assert timeline[-2]["message"] == "Evidence refreshed, new finding(s): Memory use against limit"
    # The new finding gets the next free id, and the diagnosis is updated with it.
    assert timeline[-1]["message"].startswith(
        "Diagnosis updated after new evidence by rules engine (oom rule)"
    )


def test_a_finding_that_disappears_stays_on_record(client, cluster, clock):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    first = {e["title"]: e for e in client.get("/api/v1/incidents/INC-0001").json()["evidence"]}
    assert "Memory use against limit" in first

    clock.now += timedelta(minutes=2)
    cluster.hidden = {"working_set"}  # the memory peak is no longer in the window
    before = client.get("/api/v1/incidents/INC-0001").json()["timeline"]
    assert client.portal.call(client.app.state.service.refresh, 1) is True

    data = client.get("/api/v1/incidents/INC-0001").json()
    now = {e["title"]: e for e in data["evidence"]}
    assert now["Memory use against limit"] == first["Memory use against limit"]  # same id, same time
    assert now["Container restarts"]["collected_at"] > first["Container restarts"]["collected_at"]
    assert [int(e["id"][1:]) for e in data["evidence"]] == sorted(int(e["id"][1:]) for e in data["evidence"])
    assert data["timeline"] == before  # nothing new: no entry, no new diagnosis


def test_refresh_without_new_findings_keeps_the_timeline_quiet(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    before = client.get("/api/v1/incidents/INC-0001").json()["timeline"]
    assert client.portal.call(client.app.state.service.refresh, 1) is True
    assert client.get("/api/v1/incidents/INC-0001").json()["timeline"] == before


def test_refresh_stops_once_the_incident_is_closed(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    client.post("/api/v1/alerts", json=payload(alert(status="resolved")), headers=auth())
    assert client.portal.call(client.app.state.service.refresh, 1) is False


def test_refresh_stops_after_its_window(client, clock):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    clock.now += timedelta(minutes=16)
    assert client.portal.call(client.app.state.service.refresh, 1) is False


@pytest.fixture
def fast_refresh_client(settings, cluster, clock):
    fast = Settings(**{**settings.__dict__, "evidence_refresh_seconds": 0.02})
    with TestClient(create_app(fast, transports=cluster.transports(), clock=clock)) as test_client:
        yield test_client


def test_refresh_loop_runs_in_the_background_until_resolution(fast_refresh_client, cluster):
    client = fast_refresh_client
    service = client.app.state.service
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    assert 1 in service._refresh_tasks

    calls = len(cluster.calls)
    time.sleep(0.2)
    assert len(cluster.calls) > calls  # refreshed at least once

    client.post("/api/v1/alerts", json=payload(alert(status="resolved")), headers=auth())
    deadline = time.monotonic() + 2
    while service._refresh_tasks and time.monotonic() < deadline:
        time.sleep(0.02)
    assert service._refresh_tasks == {}
