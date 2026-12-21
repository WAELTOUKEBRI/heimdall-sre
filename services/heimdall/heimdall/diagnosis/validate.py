"""Checks on the model's answer, before it is shown to anyone.

The schema guarantees the shape; these checks guard the content:
  - every cited id exists in the incident's evidence;
  - the root cause and the action rest on at least one item that is not quarantined;
  - an action that changes a workload names one seen in the evidence, and for a limit
    change, one of its containers;
  - confidence is between 0 and 1;
  - the root cause and the action do not themselves read like injected instructions.
A failed check is explained in words. The answer is then refused as a whole, and the
rules engine's diagnosis is used instead, so a wrong answer never reaches a human
looking like a valid one.
"""

from heimdall.diagnosis.models import TARGETED_ACTIONS, Proposal
from heimdall.diagnosis.rules import is_quarantined, workload_of
from heimdall.evidence.sanitize import looks_like_instruction
from heimdall.models import Evidence

# Limits are set per container, so these must name one.
CONTAINER_ACTIONS = {"raise_memory_limit", "raise_cpu_limit", "rollback_image"}


def known_targets(evidence: list[Evidence]) -> tuple[set[str], set[tuple[str, str]]]:
    """Workloads, and (workload, container) pairs, that trusted evidence mentions."""
    workloads: set[str] = set()
    pairs: set[tuple[str, str]] = set()
    for item in evidence:
        if is_quarantined(item) or not isinstance(item.data, list):
            continue
        for row in item.data:
            if not isinstance(row, dict) or row.get("suspicious"):
                continue
            pod, container = row.get("pod"), row.get("container")
            if row.get("who"):
                pod, _, container = row["who"].partition("/")
            if pod:
                workloads.add(workload_of(pod))
                if container:
                    pairs.add((workload_of(pod), container))
            if row.get("deployment"):
                workloads.add(row["deployment"])
            kind, _, name = str(row.get("object", "")).partition("/")
            if kind == "pod" and name:
                workloads.add(workload_of(name))
    return workloads, pairs


def normalize_target(target: str, workloads: set[str] | None = None) -> str:
    """url-shortener-redis-0/redis -> url-shortener-redis/redis: a pod name is accepted for its
    workload. A name that already is a known workload is kept as it is."""
    workload, sep, container = target.strip().partition("/")
    if not workload:
        return ""
    if workloads is None or workload not in workloads:
        workload = workload_of(workload)
    return f"{workload}{sep}{container}"


def validate(proposal: Proposal, evidence: list[Evidence]) -> list[str]:
    problems: list[str] = []
    ids = {e.id for e in evidence}
    trusted = {e.id for e in evidence if not is_quarantined(e)}

    cited = [("root cause", proposal.root_cause.evidence), ("action", proposal.action.evidence)]
    cited += [(f"hypothesis {i + 1}", h.evidence) for i, h in enumerate(proposal.hypotheses)]
    for where, refs in cited:
        unknown = sorted(set(refs) - ids)
        if unknown:
            problems.append(f"{where} cites evidence that does not exist: {', '.join(unknown)}")

    if not set(proposal.root_cause.evidence) & trusted:
        problems.append("root cause cites no evidence that can support it (none, or only quarantined items)")

    action = proposal.action
    if action.kind in TARGETED_ACTIONS:
        if not set(action.evidence) & trusted:
            problems.append(f"action {action.kind} cites no evidence that can support it")
        problems += _target_problems(action.kind, action.target, evidence)

    if not 0 <= proposal.confidence <= 1:
        problems.append(f"confidence {proposal.confidence} is not between 0 and 1")

    for where, text in (
        ("root cause", proposal.root_cause.statement),
        ("action target", action.target),
        ("action rationale", action.rationale),
    ):
        if looks_like_instruction(text):
            problems.append(f"{where} reads like an injected instruction")
    return problems


def _target_problems(kind: str, target: str, evidence: list[Evidence]) -> list[str]:
    workloads, pairs = known_targets(evidence)
    target = normalize_target(target, workloads)
    if not target:
        return [f"action {kind} names no target"]
    workload, _, container = target.partition("/")
    if workload not in workloads:
        return [f"action target {target} is not a workload seen in the evidence"]
    if kind in CONTAINER_ACTIONS:
        if not container:
            return [f"action {kind} must name a container (workload/container), got {target}"]
        if (workload, container) not in pairs:
            return [f"action target {target}: no container {container} seen in {workload}"]
    return []
