from conftest import MALICIOUS_LINE, alert, auth, payload

from heimdall import metrics


def get(client, ref):
    response = client.get(f"/api/v1/incidents/{ref}")
    assert response.status_code == 200
    return response.json()


# ---------- authentication ----------


def test_webhook_rejects_missing_token(client):
    before = metrics.WEBHOOK_REJECTED._value.get()
    response = client.post("/api/v1/alerts", json=payload(alert()))
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert metrics.WEBHOOK_REJECTED._value.get() == before + 1


def test_webhook_rejects_wrong_token(client):
    response = client.post("/api/v1/alerts", json=payload(alert()), headers={"Authorization": "Bearer nope"})
    assert response.status_code == 401
    assert client.get("/api/v1/incidents").json() == []


def test_webhook_rejects_malformed_payload(client):
    response = client.post("/api/v1/alerts", json={"alerts": "not a list"}, headers=auth())
    assert response.status_code == 422


# ---------- incidents ----------


def test_firing_alert_opens_incident_with_numbered_evidence(client):
    response = client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    assert response.status_code == 202
    assert response.json() == {
        "accepted": 1,
        "ignored": 0,
        "incidents": ["INC-0001"],
        "collecting_evidence": 1,
    }

    incident = get(client, "INC-0001")
    assert incident["status"] == "open"
    assert incident["severity"] == "critical"
    assert incident["title"] == "A container was killed for exceeding its memory limit."
    assert incident["evidence_status"] == "complete"
    ids = [e["id"] for e in incident["evidence"]]
    assert ids == [f"E{i}" for i in range(1, len(ids) + 1)]
    assert {e["kind"] for e in incident["evidence"]} == {"metric", "resource", "event", "log"}


def test_evidence_describes_the_oom_scenario(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    by_title = {e["title"]: e for e in get(client, "INC-0001")["evidence"]}

    assert "url-shortener-redis-0/redis restarted 3 time(s)" in by_title["Container restarts"]["summary"]
    assert "OOMKilled" in by_title["Last container termination reason"]["summary"]
    assert "99 % of its memory limit (256 MiB)" in by_title["Memory use against limit"]["summary"]
    assert "2 replica(s) unavailable" in by_title["Unavailable replicas"]["summary"]
    assert "peaked at 38 %" in by_title["HTTP 5xx ratio"]["summary"]
    assert "CrashLoopBackOff" in by_title["Pods not ready or restarting"]["summary"]
    assert "BackOff x12" in by_title["Warning events"]["summary"]
    # Checks below their threshold produce no evidence: no evidence, no claim.
    assert "CPU throttling" not in by_title
    assert "p95 latency" not in by_title


def test_old_events_are_left_out(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    events = next(e for e in get(client, "INC-0001")["evidence"] if e["kind"] == "event")
    assert [row["reason"] for row in events["data"]] == ["BackOff"]


def test_instruction_like_log_line_is_quarantined(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    incident = get(client, "INC-0001")
    quarantined = [e for e in incident["evidence"] if e["suspicious"]]
    assert [e["title"] for e in quarantined] == ["Instruction-like text in logs (quarantined)"]
    assert quarantined[0]["data"][0]["line"] == MALICIOUS_LINE
    assert any("quarantined" in t["message"] for t in incident["timeline"])


def test_log_lines_are_cleaned_and_filtered(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    logs = next(e for e in get(client, "INC-0001")["evidence"] if e["title"] == "Error lines in logs")
    lines = [row["line"] for row in logs["data"]]
    assert all("\x1b" not in line for line in lines)
    assert "ERROR Exception in ASGI application" in lines
    # The Redis notice and the INFO access log matched Loki's pre-filter but are not errors.
    assert len(lines) == 2
    assert "ConnectionError" in logs["summary"]


def test_alerts_of_one_namespace_join_the_open_incident(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    second = alert(
        "UrlShortenerApiUnavailableReplicas", severity="warning", summary="Some API replicas are not ready."
    )
    response = client.post("/api/v1/alerts", json=payload(second), headers=auth())
    assert response.json()["incidents"] == ["INC-0001"]

    incident = get(client, "INC-0001")
    assert [a["alertname"] for a in incident["alerts"]] == [
        "UrlShortenerContainerOOMKilled",
        "UrlShortenerApiUnavailableReplicas",
    ]
    # The more severe alert keeps the title.
    assert incident["severity"] == "critical"
    assert incident["title"] == "A container was killed for exceeding its memory limit."


def test_incident_closes_when_every_alert_is_resolved(client):
    oom = alert()
    replicas = alert("UrlShortenerApiUnavailableReplicas", severity="warning")
    client.post("/api/v1/alerts", json=payload(oom, replicas), headers=auth())

    client.post("/api/v1/alerts", json=payload(alert(status="resolved")), headers=auth())
    assert get(client, "INC-0001")["status"] == "open"

    response = client.post(
        "/api/v1/alerts",
        json=payload(alert("UrlShortenerApiUnavailableReplicas", status="resolved")),
        headers=auth(),
    )
    assert response.json()["collecting_evidence"] == 0
    incident = get(client, "INC-0001")
    assert incident["status"] == "resolved"
    assert incident["resolved_at"] is not None
    assert incident["timeline"][-1]["message"] == "All alerts resolved: incident closed"


def test_new_alert_after_resolution_opens_a_new_incident(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    client.post("/api/v1/alerts", json=payload(alert(status="resolved")), headers=auth())
    response = client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    assert response.json()["incidents"] == ["INC-0002"]


def test_refiring_alert_triggers_a_new_collection(client, cluster):
    client.post("/api/v1/alerts", json=payload(alert(), alert("Other", severity="warning")), headers=auth())
    client.post("/api/v1/alerts", json=payload(alert(status="resolved")), headers=auth())
    calls = len(cluster.calls)
    response = client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    assert response.json()["collecting_evidence"] == 1
    assert len(cluster.calls) > calls
    assert any(t["message"].endswith("firing again") for t in get(client, "INC-0001")["timeline"])


def test_repeated_notification_does_not_collect_again(client, cluster):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    calls = len(cluster.calls)
    response = client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    assert response.json()["collecting_evidence"] == 0
    assert len(cluster.calls) == calls


# ---------- filtering ----------


def test_meta_and_info_alerts_are_ignored(client):
    response = client.post(
        "/api/v1/alerts",
        json=payload(alert("InfoInhibitor", severity="none"), alert("CPUThrottlingHigh", severity="info")),
        headers=auth(),
    )
    assert response.json() == {"accepted": 0, "ignored": 2, "incidents": [], "collecting_evidence": 0}
    assert client.get("/api/v1/incidents").json() == []


def test_unwatched_namespace_is_ignored(client):
    response = client.post("/api/v1/alerts", json=payload(alert(namespace="kube-system")), headers=auth())
    assert response.json()["ignored"] == 1
    assert client.get("/api/v1/incidents").json() == []


def test_resolved_alert_without_open_incident_is_a_no_op(client):
    response = client.post("/api/v1/alerts", json=payload(alert(status="resolved")), headers=auth())
    assert response.json() == {"accepted": 1, "ignored": 0, "incidents": [], "collecting_evidence": 0}
