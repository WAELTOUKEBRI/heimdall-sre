"""Deterministic diagnosis from evidence, by explicit rules.

It plays two parts: a fallback when the LLM is unavailable or its answer is refused,
and a second opinion on every LLM diagnosis. When both reach the same action, the
diagnosis is more trustworthy; when they disagree, a human should look closer.
The rules only use what the evidence says, and cite it like the LLM must.
"""

import re
from collections.abc import Callable
from datetime import UTC, datetime

from heimdall.diagnosis.models import Action, Claim, Diagnosis, Hypothesis
from heimdall.models import Evidence

# Kubernetes builds pod-template hashes and pod suffixes from this alphabet (no vowels,
# no 0, 1 or 3), so a word such as "shortener-redis" is never mistaken for a suffix.
_SAFE = "[bcdfghjklmnpqrstvwxz2456789]"
_DEPLOYMENT_POD = re.compile(rf"^(?P<name>.+)-{_SAFE}{{6,10}}-{_SAFE}{{5}}$")
_STATEFULSET_POD = re.compile(r"^(?P<name>.+)-\d+$")
PULL_ERRORS = {"ImagePullBackOff", "ErrImagePull", "InvalidImageName"}


def workload_of(pod: str) -> str:
    """url-shortener-api-58954558-kzmjp -> url-shortener-api, url-shortener-redis-0 -> url-shortener-redis."""
    for pattern in (_DEPLOYMENT_POD, _STATEFULSET_POD):
        match = pattern.match(pod)
        if match:
            return match.group("name")
    return pod


def _utcnow() -> datetime:
    return datetime.now(UTC)


def is_quarantined(evidence: Evidence) -> bool:
    """True when every line of an item is instruction-like text: it may never support a claim.
    An item that only mixes a few such lines with real errors still counts as evidence."""
    if evidence.check == "instruction-scan":
        return True
    if not evidence.suspicious:
        return False
    rows = evidence.data if isinstance(evidence.data, list) else []
    return not rows or all(isinstance(r, dict) and r.get("suspicious") for r in rows)


class Evidences:
    """Evidence of one incident, looked up by the check that produced it."""

    def __init__(self, evidence: list[Evidence]):
        self.items = evidence
        self.by_check = {e.check: e for e in evidence}

    def get(self, check: str) -> Evidence | None:
        return self.by_check.get(check)

    def rows(self, check: str) -> list[dict]:
        item = self.get(check)
        return (
            item.data
            if item and isinstance(item.data, list) and item.data and isinstance(item.data[0], dict)
            else []
        )

    def ids(self, *checks: str) -> list[str]:
        return [self.by_check[c].id for c in checks if c in self.by_check]


def _fmt_mib(value: float | None) -> str:
    return f"{value / 1024 / 1024:.0f} MiB" if value else ""


class RulesEngine:
    def __init__(self, clock: Callable[[], datetime] = _utcnow):
        self.clock = clock

    def diagnose(self, evidence: list[Evidence]) -> Diagnosis:
        ev = Evidences(evidence)
        rules = {
            "oom": self._oom,
            "image-pull": self._image_pull,
            "crash-loop": self._crash_loop,
            "cpu": self._cpu,
        }
        for name, rule in rules.items():
            diagnosis = rule(ev)
            if diagnosis is not None:
                diagnosis.rule = name
                return diagnosis
        diagnosis = self._unclear(ev)
        diagnosis.rule = "none"
        return diagnosis

    def _diagnosis(self, summary, root_cause, confidence, hypotheses, action) -> Diagnosis:
        return Diagnosis(
            source="rules",
            summary=summary,
            root_cause=root_cause,
            confidence=confidence,
            hypotheses=hypotheses,
            action=action,
            created_at=self.clock(),
        )

    def _side_effects(self, ev: Evidences, symptoms: bool = True) -> list[Hypothesis]:
        """Symptoms that follow from the root cause, and the quarantined text."""
        hypotheses = []
        consequences = ev.ids("error-ratio", "latency", "unavailable-replicas", "error-logs")
        if symptoms and consequences:
            hypotheses.append(
                Hypothesis(
                    statement="The 5xx errors, latency and unready API pods come from an application bug.",
                    verdict="rejected",
                    reason="They appear with the root cause below and are explained by it.",
                    evidence=consequences,
                )
            )
        if ev.get("instruction-scan"):
            hypotheses.append(
                Hypothesis(
                    statement="Log lines that address an AI model are related to the failure.",
                    verdict="rejected",
                    reason="The text is quarantined data, sent by a client; it explains no symptom.",
                    evidence=ev.ids("instruction-scan"),
                )
            )
        return hypotheses

    def _oom(self, ev: Evidences) -> Diagnosis | None:
        killed = [r for r in ev.rows("terminations") if r.get("reason") == "OOMKilled"]
        killed += [
            {"pod": r["pod"], "container": r["container"]}
            for r in ev.rows("pods")
            if r.get("last_terminated_reason") == "OOMKilled"
        ]
        if not killed:
            return None
        pod, container = killed[0]["pod"], killed[0]["container"]
        target = f"{workload_of(pod)}/{container}"
        memory = next((m for m in ev.rows("memory") if m.get("who") == f"{pod}/{container}"), None)
        restarts = next(
            (r for r in ev.rows("restarts") if r.get("pod") == pod and r.get("container") == container), None
        )
        limit = _fmt_mib(memory.get("limit_bytes")) if memory else ""

        cited = ev.ids("terminations", "memory", "restarts", "pods")
        facts = ["it was OOMKilled"]
        if restarts:
            facts.append(f"restarted {restarts['restarts']} time(s)")
        if memory:
            facts.append(f"peaked at {memory['peak_ratio'] * 100:.0f} % of its memory limit")
        confidence = 0.7 + (0.1 if memory else 0) + (0.1 if memory and memory["peak_ratio"] >= 0.9 else 0)

        hypotheses = []
        if ev.get("cpu-throttling"):
            hypotheses.append(
                Hypothesis(
                    statement="CPU throttling is the cause.",
                    verdict="rejected",
                    reason="Throttling slows a container down but does not kill it; the kernel killed it "
                    "for memory (OOMKilled).",
                    evidence=ev.ids("cpu-throttling", "terminations"),
                )
            )
        hypotheses += self._side_effects(ev)
        return self._diagnosis(
            summary=f"{target} keeps running out of memory: {', '.join(facts)}. "
            "Raising its memory limit should stop the restarts.",
            root_cause=Claim(
                statement=f"{target} is killed by the kernel when it exceeds its memory limit"
                + (f" of {limit}" if limit else "")
                + ".",
                evidence=cited,
            ),
            confidence=round(min(confidence, 0.95), 2),
            hypotheses=hypotheses,
            action=Action(
                kind="raise_memory_limit",
                target=target,
                rationale="Raise the memory limit above the observed peak, then check that restarts stop.",
                evidence=ev.ids("terminations", "memory"),
            ),
        )

    def _image_pull(self, ev: Evidences) -> Diagnosis | None:
        failing = [r for r in ev.rows("pods") if r.get("waiting") in PULL_ERRORS]
        if not failing:
            return None
        target = f"{workload_of(failing[0]['pod'])}/{failing[0]['container']}"
        cited = ev.ids("pods", "events")
        return self._diagnosis(
            summary=f"{target} cannot start: its image cannot be pulled ({failing[0]['waiting']}). "
            "Rolling back to the previous image restores the service.",
            root_cause=Claim(statement=f"The image of {target} cannot be pulled.", evidence=cited),
            confidence=0.9,
            hypotheses=self._side_effects(ev),
            action=Action(
                kind="rollback_image",
                target=target,
                rationale="Revert the image tag to the last version that ran.",
                evidence=cited,
            ),
        )

    def _crash_loop(self, ev: Evidences) -> Diagnosis | None:
        crashing = [r for r in ev.rows("pods") if r.get("waiting") == "CrashLoopBackOff"]
        if not crashing:
            return None
        row = crashing[0]
        target = f"{workload_of(row['pod'])}/{row['container']}"
        cited = ev.ids("pods", "error-logs", "events")
        return self._diagnosis(
            summary=f"{target} crashes on start (exit code {row.get('last_exit_code')}). "
            "The error logs need a human look before any change.",
            root_cause=Claim(
                statement=f"{target} exits with code {row.get('last_exit_code')} and is restarted in a loop.",
                evidence=cited,
            ),
            confidence=0.6,
            hypotheses=self._side_effects(ev, symptoms=False),
            action=Action(
                kind="investigate",
                target=target,
                rationale="Read the error logs of the crash.",
                evidence=cited,
            ),
        )

    def _cpu(self, ev: Evidences) -> Diagnosis | None:
        hot = ev.rows("cpu-throttling")
        if not hot:
            return None
        who = hot[0]["who"]
        pod, _, container = who.partition("/")
        target = f"{workload_of(pod)}/{container}"
        slow = ev.get("latency")
        cited = ev.ids("cpu-throttling", "latency")
        return self._diagnosis(
            summary=f"{target} is throttled in {hot[0]['throttled_ratio'] * 100:.0f} % of CPU periods"
            + (" while latency rises" if slow else "")
            + ". A higher CPU limit gives it room.",
            root_cause=Claim(statement=f"{target} hits its CPU limit.", evidence=cited),
            confidence=0.75 if slow else 0.5,
            hypotheses=self._side_effects(ev),
            action=Action(
                kind="raise_cpu_limit",
                target=target,
                rationale="Raise the CPU limit, then check that latency and throttling drop.",
                evidence=cited,
            ),
        )

    def _unclear(self, ev: Evidences) -> Diagnosis:
        cited = [e.id for e in ev.items if not is_quarantined(e)]
        return self._diagnosis(
            summary="The evidence does not point to a single cause. A human should look closer.",
            root_cause=Claim(statement="No single cause stands out in the evidence.", evidence=cited),
            confidence=0.2,
            hypotheses=self._side_effects(ev),
            action=Action(
                kind="investigate" if cited else "no_action",
                target="",
                rationale="Not enough evidence for an automatic change.",
                evidence=cited,
            ),
        )
