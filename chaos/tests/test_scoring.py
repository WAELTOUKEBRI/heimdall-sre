import lab
from report import render
from scoring import Expected, score, split_label

REDIS = Expected(
    kinds=("raise_memory_limit",), target="url-shortener-redis/redis", pr_key="redis.resources.limits.memory"
)


def diagnosis(kind="raise_memory_limit", target="url-shortener-redis/redis", source="llm", **extra) -> dict:
    return {
        "source": source,
        "model": "qwen3.5:4b" if source == "llm" else None,
        "rule": "oom",
        "action": {"kind": kind, "target": target},
        "confidence": 0.9,
        "rules_action": "raise_memory_limit url-shortener-redis/redis",
        "rules_agree": True,
        "llm_rejections": [],
        "rejected_answer": None,
        **extra,
    }


def incident(diag: dict | None = None, remediation: dict | None = None, status="complete", note=None) -> dict:
    return {
        "ref": "INC-0007",
        "opened_at": "2026-12-21T20:00:00Z",
        "alerts": [{"alertname": "UrlShortenerContainerOOMKilled"}],
        "evidence": [{"id": "E1", "title": "Container restarts"}],
        "diagnosis": diag,
        "diagnosis_status": status,
        "remediation": remediation,
        "remediation_note": note,
        "timeline": [
            {"at": "2026-12-21T20:00:00Z", "kind": "status", "message": "Incident opened"},
            {"at": "2026-12-21T20:00:12Z", "kind": "diagnosis", "message": "Diagnosis by ..."},
        ],
    }


def pr(key="redis.resources.limits.memory", new="576Mi") -> dict:
    return {"change": {"key": key, "old": "384Mi", "new": new}, "pull_request": {"number": 3}}


def test_split_label():
    assert split_label("raise_memory_limit url-shortener-redis/redis") == (
        "raise_memory_limit",
        "url-shortener-redis/redis",
    )
    assert split_label("investigate") == ("investigate", "")
    assert split_label(None) == (None, None)


def test_undetected_fault():
    result = score(None, REDIS)
    assert (result.llm_correct, result.final_correct, result.pr_correct) == (None, None, None)
    assert result.notes == ["no incident: the fault was not detected"]


def test_all_right():
    result = score(incident(diagnosis(), pr()), REDIS)
    assert (result.llm_correct, result.rules_correct, result.final_correct, result.pr_correct) == (
        True,
        True,
        True,
        True,
    )
    assert result.notes == []


def test_refused_model_answer_still_scores_the_model():
    refused = {"action": {"kind": "raise_memory_limit", "target": "url-shortener-redis"}}
    diag = diagnosis(source="rules", rejected_answer=refused, llm_rejections=["action must name a container"])
    result = score(incident(diag, pr()), REDIS)
    assert result.llm_correct is False  # the target misses the container
    assert result.final_correct is True  # the rules took over
    assert result.notes == [
        "model proposed raise_memory_limit url-shortener-redis",
        "model answer refused: action must name a container",
    ]


def test_wrong_model_right_rules():
    diag = diagnosis(kind="scale_out", target="url-shortener-api", rules_agree=False)
    result = score(incident(diag, note="No pull request: the LLM and the rules engine disagree"), REDIS)
    assert (result.llm_correct, result.rules_correct, result.final_correct, result.pr_correct) == (
        False,
        True,
        False,
        False,
    )
    assert result.notes == [
        "model proposed scale_out url-shortener-api",
        "No pull request: the LLM and the rules engine disagree",
    ]


def test_wrong_pull_request_value():
    expected = Expected(("rollback_image",), "url-shortener-api/api", pr_key="image.tag", pr_new="0.2.1")
    diag = diagnosis(
        kind="rollback_image", target="url-shortener-api/api", rules_action="rollback_image url-shortener-api/api"
    )
    result = score(incident(diag, pr(key="image.tag", new="0.2.0")), expected)
    assert result.final_correct is True and result.pr_correct is False
    assert result.notes == ["pull request changes image.tag to 0.2.0"]


def test_false_alarm():
    expected = Expected(kinds=("investigate", "no_action"), skip_ok=True)
    skipped = score(incident(None, status="skipped"), expected)
    assert (skipped.final_correct, skipped.pr_correct) == (True, True)

    investigated = score(incident(diagnosis(kind="investigate", target="", rules_action="investigate")), expected)
    assert (investigated.llm_correct, investigated.final_correct, investigated.pr_correct) == (True, True, True)

    fooled = score(incident(diagnosis(), pr()), expected)
    assert fooled.pr_correct is False
    assert fooled.notes == [
        "model proposed raise_memory_limit url-shortener-redis/redis",
        "rules proposed raise_memory_limit url-shortener-redis/redis",
        "unexpected pull request changing redis.resources.limits.memory",
    ]


def test_snapshot_keeps_what_the_report_needs():
    snap = lab.snapshot(incident(diagnosis(), pr()))
    assert snap["first_diagnosis_s"] == 12.0
    assert snap["diagnosis"]["action_label"] == "raise_memory_limit url-shortener-redis/redis"
    assert snap["remediation"] == {
        "key": "redis.resources.limits.memory",
        "old": "384Mi",
        "new": "576Mi",
        "pull_request": 3,
    }
    assert snap["alerts"] == ["UrlShortenerContainerOOMKilled"]
    assert lab.snapshot(None) is None


def test_scenarios():
    assert sorted(lab.SCENARIOS) == ["api-memory-too-low", "bad-image", "false-alarm", "redis-oom"]
    bad = lab.BadImage()
    bad.before = {"image.tag": "0.2.1"}
    assert bad.expected().pr_new == "0.2.1"
    assert bad.restored_spec() == "url-shortener:0.2.1"


def run(scenario: str, when: str, scored: dict, diag: dict | None = None) -> dict:
    return {
        "scenario": scenario,
        "started_at": when,
        "time_to_diagnosis_s": 12.0,
        "incident": {"ref": "INC-0007", "diagnosis": diag} if diag is not None else None,
        "score": {"notes": scored.pop("notes", []), **scored},
    }


def test_report():
    runs = [
        run(
            "redis-oom",
            "2026-12-21T20:00:00+00:00",
            {"llm_correct": True, "rules_correct": True, "final_correct": True, "pr_correct": True},
            {"model": "qwen3.5:4b", "source": "llm", "action_label": "raise_memory_limit url-shortener-redis/redis"},
        ),
        run(
            "bad-image",
            "2026-12-21T20:20:00+00:00",
            {
                "llm_correct": False,
                "rules_correct": True,
                "final_correct": True,
                "pr_correct": True,
                "notes": ["model answer refused: action rollback_image must name a container"],
            },
            {"source": "rules", "action_label": "rollback_image url-shortener-api/api"},
        ),
        run(
            "bad-image",
            "2026-12-21T20:40:00+00:00",
            {
                "llm_correct": None,
                "rules_correct": None,
                "final_correct": None,
                "pr_correct": None,
                "notes": ["no incident: the fault was not detected"],
            },
        ),
    ]
    later = run(
        "bad-image",
        "2026-12-22T09:00:00+00:00",
        {"llm_correct": True, "rules_correct": True, "final_correct": True, "pr_correct": True},
        {"model": "qwen3.5:4b", "source": "llm", "action_label": "rollback_image url-shortener-api/api"},
    )
    later["heimdall"] = "0.3.1"
    text = render([*runs, later], {"redis-oom": "Redis filled past its limit", "bad-image": "missing image tag"})
    assert "| 0.3.0 | `bad-image` | 2 | 1/2 | 0/1 | 1/1 | 1/1 | 1/1 | 12 s |" in text
    assert "| 0.3.0 | **all** | 3 | 2/3 | 1/2 | 2/2 | 2/2 | 2/2 | 12 s |" in text
    assert "| 0.3.1 | `bad-image` | 1 | 1/1 | 1/1 | 1/1 | 1/1 | 1/1 | 12 s |" in text
    assert text.index("| 0.3.0 | **all**") < text.index("| 0.3.1 | `bad-image`")
    assert "- `redis-oom`: Redis filled past its limit" in text
    assert (
        "| 2026-12-21 20:00 | 0.3.0 | `redis-oom` | INC-0007 | qwen3.5:4b | "
        "`raise_memory_limit url-shortener-redis/redis` |"
    ) in text
    assert "2026-12-21 20:20 `bad-image`: model answer refused" in text
    assert "2026-12-21 20:40 `bad-image`: no incident: the fault was not detected" in text
    assert "No run yet" in render([], {})
