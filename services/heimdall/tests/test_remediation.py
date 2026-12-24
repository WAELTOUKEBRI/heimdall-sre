"""Step 4: from a diagnosis to a pull request, then from the merge to a verdict."""

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from conftest import (
    MALICIOUS_LINE,
    POLICY,
    PROD_VALUES,
    VALUES_PATH,
    FakeGitea,
    alert,
    auth,
    good_proposal,
    payload,
    remediation_settings,
)
from fastapi.testclient import TestClient

from heimdall.diagnosis.models import Diagnosis
from heimdall.main import create_app
from heimdall.remediation.gitea import GiteaClient
from heimdall.remediation.patch import read_key, set_key, unified_diff
from heimdall.remediation.policy import Policy, PolicyRefusal, new_value, refusal
from heimdall.remediation.quantity import format_memory, parse_cpu, parse_memory
from heimdall.remediation.service import Remediator

# ---------- policy ----------


@pytest.mark.parametrize(
    ("text", "value"),
    [("256Mi", 268435456), ("1Gi", 2**30), ("512M", 512 * 10**6), ("1048576", 2**20)],
)
def test_parse_memory(text, value):
    assert parse_memory(text) == value


def test_cpu_and_memory_round_trip():
    assert (parse_cpu("250m"), parse_cpu("1"), parse_cpu("0.5")) == (250, 1000, 500)
    assert (format_memory(384 * 2**20), format_memory(2**30)) == ("384Mi", "1Gi")


@pytest.mark.parametrize(
    ("kind", "current", "expected"),
    [
        ("raise_memory_limit", "256Mi", "384Mi"),
        ("raise_memory_limit", "100Mi", "192Mi"),  # 150Mi rounded up to 64Mi steps
        ("raise_memory_limit", "768Mi", "1Gi"),  # capped
        ("raise_cpu_limit", "250m", "400m"),  # 375m rounded up to 50m steps
        ("raise_cpu_limit", "800m", "1"),  # capped
        ("scale_out", "5", "6"),
    ],
)
def test_new_values_are_bounded(kind, current, expected):
    assert new_value(kind, current, Policy())[0] == expected


@pytest.mark.parametrize(
    ("kind", "current", "message"),
    [
        ("raise_memory_limit", "1Gi", "already at the policy maximum (1Gi)"),
        ("raise_cpu_limit", "1", "already at the policy maximum (1)"),
        ("scale_out", "10", "already at the policy maximum of 10 replicas"),
        ("rollback_image", "0.2.1", "no earlier image tag"),
    ],
)
def test_policy_refuses_beyond_its_limits(kind, current, message):
    with pytest.raises(PolicyRefusal, match=message.replace("(", r"\(").replace(")", r"\)")):
        new_value(kind, current, Policy())


def test_policy_from_json():
    policy = Policy.from_json(POLICY)
    assert policy.min_confidence == 0.7 and policy.max_memory == "1Gi"
    assert policy.target_for("url-shortener-redis/redis")[0] == "url-shortener-redis/redis"
    assert policy.target_for("url-shortener-api")[0] == "url-shortener-api/api"  # one container: found
    assert policy.target_for("coredns") is None
    assert Policy.from_json("").targets == {}


def diagnosis(**changes) -> Diagnosis:
    fields = {**good_proposal(), "source": "rules", "rule": "oom", "created_at": "2026-12-10T14:10:00Z"}
    fields["action"] = {**fields["action"], "target": "url-shortener-redis/redis"}
    for key, value in changes.items():
        fields[key] = {**fields[key], **value} if isinstance(value, dict) else value
    return Diagnosis.model_validate(fields)


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"action": {"kind": "investigate"}}, "the diagnosis proposes investigate"),
        ({"confidence": 0.5}, "confidence 0.50 is below the minimum of 0.70"),
        ({"source": "llm", "rules_agree": False}, "the LLM and the rules engine disagree"),
        ({"source": "llm", "rules_agree": None}, "no rule confirms the LLM diagnosis"),
        ({"action": {"target": "coredns/coredns"}}, "no GitOps mapping for coredns/coredns"),
        ({"action": {"kind": "scale_out"}}, "scale_out is not allowed on url-shortener-redis/redis"),
    ],
)
def test_refusals(changes, reason):
    assert refusal(diagnosis(**changes), Policy.from_json(POLICY)).startswith(reason)


def test_accepted_diagnosis():
    assert refusal(diagnosis(), Policy.from_json(POLICY)) is None
    assert refusal(diagnosis(source="llm", rules_agree=True), Policy.from_json(POLICY)) is None


# ---------- YAML edit ----------


def test_edit_changes_one_line_and_keeps_comments():
    updated = set_key(PROD_VALUES, "redis.resources.limits.memory", "384Mi")
    assert read_key(updated, "redis.resources.limits.memory") == "384Mi"
    assert "memory: 384Mi  # raised by pull request only" in updated
    assert updated.replace("384Mi", "256Mi") == PROD_VALUES
    diff = unified_diff(VALUES_PATH, PROD_VALUES, updated)
    assert [line for line in diff.splitlines() if line[:1] in "+-" and line[:3] not in ("+++", "---")] == [
        "-      memory: 256Mi  # raised by pull request only",
        "+      memory: 384Mi  # raised by pull request only",
    ]


def test_edit_keeps_types_and_quotes():
    updated = set_key(set_key(PROD_VALUES, "autoscaling.maxReplicas", "6"), "image.tag", "0.2.0")
    assert "  maxReplicas: 6\n" in updated
    assert '  tag: "0.2.0"\n' in updated


def test_edit_refuses_a_missing_key():
    with pytest.raises(PolicyRefusal, match="key redis.resources.limits.gpu not found"):
        set_key(PROD_VALUES, "redis.resources.limits.gpu", "1")
    with pytest.raises(PolicyRefusal, match="does not hold a single value"):
        read_key(PROD_VALUES, "redis.resources")


def test_previous_image_tag_comes_from_the_file_history():
    gitea = FakeGitea()
    gitea.history = [
        ("c0", {VALUES_PATH: PROD_VALUES.replace('"0.2.1"', '"0.2.0"')}),
        ("c1", {VALUES_PATH: PROD_VALUES}),
    ]

    async def previous():
        async with httpx.AsyncClient(
            base_url="http://gitea.test",
            transport=httpx.MockTransport(gitea),
            headers={"Authorization": "token gitea-test-token"},
        ) as http:
            remediator = Remediator(GiteaClient(http, "heimdall/gitops"), None, Policy.from_json(POLICY))
            return await remediator._previous_value(VALUES_PATH, "image.tag", "0.2.1")

    assert asyncio.run(previous()) == "0.2.0"


# ---------- pull request ----------


def get(client, ref="INC-0001") -> dict:
    return client.get(f"/api/v1/incidents/{ref}").json()


def open_incident(client) -> dict:
    client.post("/api/v1/alerts", json=payload(alert()), headers=auth())
    return get(client)


def follow(client) -> dict:
    client.portal.call(client.app.state.service.follow_remediations)
    return get(client)


def test_diagnosis_becomes_a_pull_request(remediation_client, gitea):
    data = open_incident(remediation_client)
    rem = data["remediation"]
    assert rem["status"] == "proposed"
    assert rem["change"] | {"diff": None} == {
        "file": VALUES_PATH,
        "key": "redis.resources.limits.memory",
        "old": "256Mi",
        "new": "384Mi",
        "diff": None,
    }
    assert rem["rationale"] == "x1.5, rounded up to 64Mi, at most 1Gi"
    assert rem["pull_request"]["number"] == 1
    assert rem["pull_request"]["branch"] == "heimdall/inc-0001-raise-memory-limit-141000"

    # main is untouched: the change only lives on the branch.
    assert gitea.branches["main"][VALUES_PATH] == PROD_VALUES
    assert "memory: 384Mi" in gitea.branches[rem["pull_request"]["branch"]][VALUES_PATH]

    pr = gitea.pulls[1]
    assert pr["title"] == (
        "INC-0001: raise the memory limit of url-shortener-redis/redis from 256Mi to 384Mi"
    )
    assert pr["base"] == "main"
    assert "+      memory: 384Mi" in pr["body"]
    assert "**E2** Last container termination reason" in pr["body"]
    assert "ignore" not in pr["body"].lower() and MALICIOUS_LINE[:30] not in pr["body"]
    assert "Heimdall, which cannot merge" in pr["body"]

    assert data["timeline"][-1]["message"] == (
        "Pull request #1 opened: redis.resources.limits.memory 256Mi -> 384Mi "
        "(http://localhost:3300/heimdall/gitops/pulls/1)"
    )
    summary = remediation_client.get("/api/v1/incidents").json()[0]
    assert summary["remediation_status"] == "proposed"
    assert summary["pull_request"] == "http://localhost:3300/heimdall/gitops/pulls/1"
    assert summary["pull_request_number"] == 1
    assert summary["change"] == "redis.resources.limits.memory: 256Mi -> 384Mi"
    assert summary["diagnosed_after_seconds"] == 0.0
    assert summary["fixed_after_seconds"] is None


def test_diagnosis_is_kept_once_a_pull_request_rests_on_it(remediation_client, cluster):
    cluster.hidden = {"working_set"}  # the memory peak shows up only later
    diagnosis = open_incident(remediation_client)["diagnosis"]

    cluster.hidden = set()
    assert remediation_client.portal.call(remediation_client.app.state.service.refresh, 1) is True
    data = get(remediation_client)
    assert "Memory use against limit" in [e["title"] for e in data["evidence"]]
    assert data["diagnosis"] == diagnosis
    assert data["timeline"][-1]["message"] == (
        "Evidence refreshed, new finding(s): Memory use against limit; "
        "diagnosis kept, pull request #1 rests on it"
    )


def test_an_alert_that_joins_later_leaves_the_diagnosis_alone(remediation_client):
    """Seen live: UrlShortenerRedisRestarting fired minutes after the pull request."""
    diagnosis = open_incident(remediation_client)["diagnosis"]
    remediation_client.post(
        "/api/v1/alerts", json=payload(alert(name="UrlShortenerRedisRestarting")), headers=auth()
    )
    data = get(remediation_client)
    assert len(data["alerts"]) == 2
    assert data["diagnosis"] == diagnosis
    collected = [t["message"] for t in data["timeline"] if t["message"].startswith("Evidence collected")]
    assert len(collected) == 2
    assert collected[-1].endswith("; diagnosis kept, pull request #1 rests on it")
    assert not [t for t in data["timeline"] if t["message"].startswith("Diagnosis updated")]


def test_one_pull_request_per_incident(remediation_client, gitea):
    open_incident(remediation_client)
    remediation_client.post("/api/v1/incidents/INC-0001/diagnose", headers=auth())
    assert len(gitea.pulls) == 1


def test_refused_diagnosis_is_noted_once(settings, cluster, clock, gitea, ollama):
    ollama.reply = good_proposal(
        action={"kind": "scale_out", "target": "url-shortener-api", "evidence": ["E4"]}
    )
    transports = {
        **cluster.transports(),
        "gitea": httpx.MockTransport(gitea),
        "llm": httpx.MockTransport(ollama),
    }
    app = create_app(
        remediation_settings(settings, llm_url="http://ollama.test"), transports=transports, clock=clock
    )
    with TestClient(app) as client:
        open_incident(client)
        client.post("/api/v1/incidents/INC-0001/diagnose", headers=auth())
        data = get(client)
    notes = [t["message"] for t in data["timeline"] if t["kind"] == "remediation"]
    assert notes == ["No pull request: the LLM and the rules engine disagree: a human decides"]
    assert data["remediation"] is None and gitea.pulls == {}


def test_gitea_down_is_noted(remediation_client, gitea):
    gitea.down = True
    data = open_incident(remediation_client)
    assert data["remediation"] is None
    assert data["remediation_note"] == "Pull request not opened: ConnectError calling Gitea"


def test_remediation_status(remediation_client, client):
    status = remediation_client.get("/api/v1/remediation").json()
    assert status["reachable"] and status["bot"] == "heimdall-bot"
    assert status["can_push"] is True and status["is_admin"] is False
    assert status["targets"] == ["url-shortener-api/api", "url-shortener-redis/redis"]
    assert client.get("/api/v1/remediation").json() == {"enabled": False, "reachable": False}


# ---------- after the merge ----------


def test_merge_apply_verify(remediation_client, gitea, cluster, clock):
    open_incident(remediation_client)
    assert follow(remediation_client)["remediation"]["status"] == "proposed"  # nobody merged yet

    gitea.merge(1)
    data = follow(remediation_client)
    assert data["remediation"]["status"] == "merged"
    assert data["remediation"]["merged_by"] == "gitea_admin"
    assert data["timeline"][-1]["message"] == "PR #1 merged by gitea_admin: waiting for Argo CD to apply it"

    assert follow(remediation_client)["remediation"]["status"] == "merged"  # Argo CD has not synced

    cluster.redis_limit, cluster.redis_ready = "384Mi", True  # Argo CD applied it, pods rolled
    data = follow(remediation_client)
    assert data["remediation"]["status"] == "applied"
    assert data["remediation"]["baseline_restarts"] == {"url-shortener-redis-0": 3}
    assert data["timeline"][-1]["message"].startswith(
        "Change live: redis.resources.limits.memory is 384Mi on url-shortener-redis, rollout complete"
    )

    clock.now += timedelta(minutes=2)
    assert follow(remediation_client)["remediation"]["status"] == "applied"  # still watching

    clock.now += timedelta(minutes=4)
    data = follow(remediation_client)
    verdict = "Verified: no restart of url-shortener-redis/redis in the 5 min after the change."
    assert data["remediation"]["status"] == "verified"
    assert data["remediation"]["verdict"] == verdict
    assert gitea.comments[1] == [f"**Heimdall:** {verdict}"]
    assert remediation_client.get("/api/v1/incidents").json()[0]["fixed_after_seconds"] == 360.0


def test_symptom_back_means_not_fixed(remediation_client, gitea, cluster, clock):
    open_incident(remediation_client)
    gitea.merge(1)
    follow(remediation_client)
    cluster.redis_limit, cluster.redis_ready = "384Mi", True
    follow(remediation_client)

    cluster.redis_restarts = 4  # OOMKilled again
    data = follow(remediation_client)
    assert data["remediation"]["status"] == "not_fixed"
    assert data["remediation"]["verdict"].startswith(
        "Not fixed: url-shortener-redis/redis restarted 1 time(s) (OOMKilled) after the change."
    )
    assert len(gitea.comments[1]) == 1


def test_closed_pull_request_is_declined(remediation_client, gitea):
    open_incident(remediation_client)
    gitea.close(1)
    data = follow(remediation_client)
    assert data["remediation"]["status"] == "declined"
    assert data["timeline"][-1]["message"] == "PR #1 closed without merging: change declined"
    assert follow(remediation_client)["remediation"]["status"] == "declined"  # no longer followed


def test_failed_rollout_is_reverted(remediation_client, gitea, cluster, clock):
    open_incident(remediation_client)
    gitea.merge(1)
    follow(remediation_client)
    cluster.redis_limit, cluster.redis_rolled_out = "384Mi", False  # applied, but pods never ready

    clock.now += timedelta(minutes=5)
    assert follow(remediation_client)["remediation"]["status"] == "merged"  # within the timeout

    clock.now += timedelta(minutes=6)
    data = follow(remediation_client)
    rem = data["remediation"]
    assert rem["status"] == "revert_proposed"
    assert rem["revert"]["number"] == 2
    revert = gitea.pulls[2]
    assert revert["title"] == "Revert #1: restore redis.resources.limits.memory to 256Mi"
    assert "memory: 256Mi" in gitea.branches[revert["head"]][VALUES_PATH]
    assert gitea.comments[1][0].endswith("Revert proposed in #2.")

    gitea.merge(2)
    data = follow(remediation_client)
    assert data["remediation"]["status"] == "reverted"
    assert data["timeline"][-1]["message"] == "Revert #2 merged: redis.resources.limits.memory back to 256Mi"


def test_follow_survives_an_unreachable_gitea(remediation_client, gitea):
    open_incident(remediation_client)
    gitea.down = True
    assert follow(remediation_client)["remediation"]["status"] == "proposed"
    gitea.down = False
    gitea.merge(1)
    assert follow(remediation_client)["remediation"]["status"] == "merged"


def test_policy_json_in_settings_is_valid_json():
    assert json.loads(POLICY)["targets"]
