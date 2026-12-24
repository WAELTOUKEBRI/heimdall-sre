"""The web console: its files, their security headers, and the two endpoints it adds."""

import json
import re
from pathlib import Path

import pytest
from conftest import alert, auth, payload

from heimdall import __version__
from heimdall.console import STATIC_DIR

CONSOLE_FILES = ["app.js", "app.css", "favicon.svg"]


def test_index_is_served_with_a_strict_policy(client):
    response = client.get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    csp = response.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "default-src 'none'" in csp
    assert "frame-ancestors 'none'" in csp and "unsafe" not in csp
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert '<script src="/console/app.js"' in response.text


@pytest.mark.parametrize("name", CONSOLE_FILES)
def test_console_files(client, name):
    response = client.get(f"/console/{name}")
    assert response.status_code == 200
    assert response.content == (STATIC_DIR / name).read_bytes()
    assert "content-security-policy" in response.headers


@pytest.mark.parametrize("name", ["index.html", "missing.js", "..%2Fmain.py", "%2e%2e%2fconfig.py"])
def test_only_listed_files_are_served(client, name):
    assert client.get(f"/console/{name}").status_code == 404


def test_the_page_loads_nothing_from_another_site():
    for name in ["index.html", *CONSOLE_FILES]:
        text = (STATIC_DIR / name).read_text()
        assert not re.search(r"""(src|href)=["']https?://""", text), name
        assert "@import" not in text and "fonts.googleapis" not in text, name


def test_the_script_never_parses_html():
    """Alert text, log lines and model output reach the page; none may become markup."""
    script = (STATIC_DIR / "app.js").read_text()
    for sink in ["innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval(", "new Function"]:
        assert sink not in script, sink
    assert "style=" not in (STATIC_DIR / "index.html").read_text()  # CSP style-src 'self' only


def test_about(remediation_client, client):
    about = remediation_client.get("/api/v1/about").json()
    assert about["version"] == __version__
    assert about["namespaces"] == ["prod"]
    assert about["llm"] == {"enabled": False, "model": None}
    assert about["links"]["gitea"] == "http://localhost:3300/heimdall/gitops"
    policy = about["remediation"]["policy"]
    assert about["remediation"]["enabled"] is True and about["remediation"]["verify_minutes"] == 5
    assert policy["min_confidence"] == 0.7
    assert policy["memory"] == {"factor": 1.5, "step_mib": 64, "max": "1Gi"}
    assert policy["targets"]["url-shortener-redis/redis"]["actions"]["raise_memory_limit"] == (
        "redis.resources.limits.memory"
    )
    assert client.get("/api/v1/about").json()["remediation"]["enabled"] is False


def test_benchmark_not_published(client):
    body = client.get("/api/v1/benchmark").json()
    assert body["available"] is False
    assert "make benchmark-publish" in body["reason"]


def test_benchmark_published(client, settings):
    runs = [{"scenario": "bad-image", "heimdall": "0.3.2", "score": {"pr_correct": True}}]
    doc = {"generated_at": "2026-12-22T10:00:00+00:00", "scenarios": {"bad-image": "text"}, "runs": runs}
    Path(settings.benchmark_path).write_text(json.dumps(doc))
    body = client.get("/api/v1/benchmark").json()
    assert body["available"] is True
    assert body["runs"] == runs and body["scenarios"] == {"bad-image": "text"}
    assert body["dropped_runs"] == 0


@pytest.mark.parametrize("content", ["{not json", "[]", '{"runs": {}}', '{"runs": [], "scenarios": []}'])
def test_benchmark_unreadable(client, settings, content):
    Path(settings.benchmark_path).write_text(content)
    body = client.get("/api/v1/benchmark").json()
    assert body["available"] is False and body["reason"]


def test_summary_times_the_first_diagnosis(client):
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    summary = client.get("/api/v1/incidents").json()[0]
    assert summary["diagnosed_after_seconds"] == 0.0  # the test clock does not move
    assert summary["pull_request_number"] is None and summary["change"] is None
