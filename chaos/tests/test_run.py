"""run_once() end to end, against a lab that only pretends: no kubectl, no network."""

import json
import subprocess
from datetime import timedelta

import pytest
from test_scoring import diagnosis, incident, pr

import lab


def test_http_survives_network_errors():
    status, body = lab.http("GET", "http://127.0.0.1:9/nothing-listens-here", timeout=1)
    assert status == 0 and body


class FakeLab(lab.Lab):
    def __init__(self, answer: dict | None, tag: str = "0.2.1"):
        self.answer = answer  # the incident Heimdall will show, or None for no incident
        self.injected = False
        self.tag = tag
        self.alerts: list[dict] = []
        self.commits: list[str] = []
        self.closed_incidents: list[str] = []
        self.closed_prs: list[int] = []

    def quiet(self, timeout: float = 0) -> None:
        pass

    def heimdall_version(self) -> str:
        return "0.3.1"

    def incidents(self, status=None):
        if self.injected and self.answer is not None:
            return [{"ref": self.answer["ref"], "namespace": "prod"}]
        return []

    def incident(self, ref):
        return self.answer

    def send_alert(self, alert):
        self.alerts.append(alert)
        self.injected = True

    def change_values(self, changes, message):
        before = {"image.tag": self.tag}
        self.tag = changes.get("image.tag", self.tag)
        self.commits.append(message)
        self.injected = True
        return before

    def read_values(self):
        return f'image:\n  tag: "{self.tag}"\n', "sha"

    def wait_api_spec(self, jsonpath, expected, timeout=0):
        pass

    def close_incident(self, ref, reason):
        self.closed_incidents.append(ref)

    def close_pull_request(self, number):
        self.closed_prs.append(number)


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(lab, "RESULTS", tmp_path / "results.jsonl")
    monkeypatch.setattr(
        lab, "yaml_tools", lambda: (lambda text, key: text.split('"')[1], lambda text, key, value: text)
    )


def test_false_alarm_run(monkeypatch):
    fake = FakeLab(incident(None, status="skipped"))
    record = lab.run_once(fake, lab.FalseAlarm())
    assert [a["status"] for a in fake.alerts] == ["firing", "resolved"]
    assert fake.closed_incidents == ["INC-0007"] and fake.closed_prs == []
    assert record["score"]["final_correct"] is True and record["score"]["pr_correct"] is True
    saved = json.loads(lab.RESULTS.read_text())
    assert (saved["scenario"], saved["heimdall"]) == ("false-alarm", "0.3.1")


def test_bad_image_run_closes_the_pull_request_and_undoes_the_fault():
    answer = incident(
        diagnosis(
            kind="rollback_image",
            target="url-shortener-api/api",
            rules_action="rollback_image url-shortener-api/api",
        ),
        pr(key="image.tag", new="0.2.1"),
    )
    fake = FakeLab(answer)
    record = lab.run_once(fake, lab.BadImage())
    assert fake.commits == [
        "chaos: deploy url-shortener 0.9.9-missing",
        "chaos: undo deploy url-shortener 0.9.9-missing",
    ]
    assert fake.tag == "0.2.1"
    assert fake.closed_prs == [3] and fake.closed_incidents == ["INC-0007"]
    assert record["expected"]["pr_new"] == "0.2.1"
    assert all(record["score"][k] for k in ("llm_correct", "rules_correct", "final_correct", "pr_correct"))
    assert record["time_to_diagnosis_s"] == 12.0


def test_undetected_fault_is_recorded(monkeypatch):
    scenario = lab.FalseAlarm()
    scenario.detect_timeout = 0
    fake = FakeLab(None)
    record = lab.run_once(fake, scenario)
    assert record["incident"] is None and record["detected_s"] is None
    assert record["score"]["notes"] == ["no incident: the fault was not detected"]


def test_reset_recreates_only_the_pods_that_carry_a_fault(monkeypatch):
    pods = {
        "items": [
            {"metadata": {"name": "url-shortener-redis-0"}, "status": {"containerStatuses": [{"restartCount": 2}]}},
            {"metadata": {"name": "url-shortener-api-a"}, "status": {"containerStatuses": [{"restartCount": 0}]}},
            {
                "metadata": {"name": "url-shortener-api-b"},
                "status": {"containerStatuses": [{"lastState": {"terminated": {"reason": "OOMKilled"}}}]},
            },
        ]
    }
    calls = []

    def fake_kubectl(*args, check=True, timeout=0):
        calls.append(args)
        out = json.dumps(pods) if args[2:4] == ("get", "pods") else ""
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(lab, "kubectl", fake_kubectl)
    monkeypatch.setattr(lab.time, "sleep", lambda _: None)
    lab.Lab.__new__(lab.Lab).reset_pods()
    assert [a[4] for a in calls if a[2] == "delete"] == ["url-shortener-redis-0", "url-shortener-api-b"]


def test_quiet_waits_for_alerts_warnings_and_settled_pods(monkeypatch):
    now = lab.utcnow()
    states = iter(
        [
            (["UrlShortenerContainerOOMKilled (firing)"], now - timedelta(minutes=3), now - timedelta(minutes=2)),
            ([], now - timedelta(minutes=16), now - timedelta(minutes=2)),
            ([], now - timedelta(minutes=16), now - timedelta(minutes=7)),
        ]
    )
    quiet_lab = lab.Lab.__new__(lab.Lab)
    current = {}

    def step():
        current["alerts"], current["warning"], current["youngest"] = next(states)
        return current["alerts"]

    monkeypatch.setattr(quiet_lab, "incidents", lambda status=None: [], raising=False)
    monkeypatch.setattr(quiet_lab, "reset_pods", lambda: None, raising=False)
    monkeypatch.setattr(quiet_lab, "prod_alerts", step, raising=False)
    monkeypatch.setattr(quiet_lab, "last_warning", lambda: current["warning"], raising=False)
    monkeypatch.setattr(quiet_lab, "youngest_pod", lambda: current["youngest"], raising=False)
    sleeps = []
    monkeypatch.setattr(lab.time, "sleep", sleeps.append)
    quiet_lab.quiet()
    assert sleeps == [60, 60]  # alert + recent warning + young pods, then young pods, then quiet


REAL_YAML_TOOLS = lab.yaml_tools  # the autouse fixture above swaps it for a stub


@pytest.fixture
def real_yaml(monkeypatch):
    monkeypatch.setattr(lab, "yaml_tools", REAL_YAML_TOOLS)


class RedisLab(lab.Lab):
    """Only what reset_redis touches: the values file, Redis, the StatefulSet."""

    def __init__(self, limit: str, used: int = 2_000_000):
        self.text = f"redis:\n  resources:\n    limits:\n      cpu: 250m\n      memory: {limit}  # kept\n"
        self.live = limit
        self.used = used
        self.commits: list[str] = []

    def read_values(self):
        return self.text, "sha"

    def change_values(self, changes, message):
        _, set_key = lab.yaml_tools()
        for key, value in changes.items():
            self.text = set_key(self.text, key, value)
        self.commits.append(message)
        self.live = changes[lab.REDIS_LIMIT_KEY]  # Argo CD, instantly
        return {}

    def redis_limit(self):
        return self.live

    def redis_used_bytes(self):
        return self.used

    def wait_ready(self):
        pass


def test_reset_redis_commits_256mi(real_yaml):
    fake = RedisLab("896Mi")
    lab.reset_redis(fake, timeout=1, poll=0)
    assert fake.commits == ["demo: Redis memory limit back to 256Mi"]
    assert "memory: 256Mi  # kept" in fake.text


def test_reset_redis_does_nothing_when_already_256mi(real_yaml):
    fake = RedisLab("256Mi")
    lab.reset_redis(fake, timeout=1, poll=0)
    assert fake.commits == []


def test_reset_redis_refuses_while_redis_is_full(real_yaml):
    fake = RedisLab("896Mi", used=300 * 1024 * 1024)
    with pytest.raises(lab.LabError, match="300 MB"):
        lab.reset_redis(fake, timeout=1, poll=0)
    assert fake.commits == []
