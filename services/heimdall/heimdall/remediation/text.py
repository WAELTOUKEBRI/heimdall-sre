"""The words of a remediation: pull request title and body, and the comments Heimdall
posts on it. Text taken from the cluster (evidence summaries, which may quote log
lines) goes inside code spans, so it is shown and never rendered as Markdown."""

from heimdall.models import Evidence, Incident

KIND_PHRASES = {
    "raise_memory_limit": "raise the memory limit of {target} from {old} to {new}",
    "raise_cpu_limit": "raise the CPU limit of {target} from {old} to {new}",
    "scale_out": "let {workload} scale out to {new} replicas (was {old})",
    "rollback_image": "roll {workload} back to image tag {new} (was {old})",
}


def describe_change(kind: str, target: str, old: str, new: str) -> str:
    workload = target.split("/")[0]
    return KIND_PHRASES[kind].format(target=target, workload=workload, old=old, new=new)


def _code(text: str) -> str:
    return "`" + text.replace("`", "'").replace("\n", " ") + "`"


def _evidence_lines(incident: Incident, ids: list[str]) -> list[str]:
    by_id: dict[str, Evidence] = {e.id: e for e in incident.evidence}
    lines = []
    for eid in dict.fromkeys(ids):
        item = by_id.get(eid)
        if item is not None and not item.suspicious:
            lines.append(f"- **{eid}** {item.title} ({item.source}): {_code(item.summary)}")
    return lines


def pull_request_body(
    incident: Incident,
    change_text: str,
    file: str,
    key: str,
    rule: str,
    diff: str,
    verify_minutes: int,
    rollout_minutes: int,
    console_url: str,
) -> str:
    d = incident.diagnosis
    if d is None:
        raise ValueError("a pull request needs a diagnosis")
    if d.source == "llm":
        source = f"{d.model}, cross-checked by the rules engine"
    else:
        source = f"rules engine, {d.rule} rule"
    cited = d.root_cause.evidence + d.action.evidence
    lines = [
        f"## {incident.ref}: {incident.title}",
        "",
        f"**Proposed change:** {change_text}.",
        "",
        "| | |",
        "|---|---|",
        f"| File | `{file}` |",
        f"| Key | `{key}` |",
        f"| Rule | {rule} |",
        f"| Diagnosis | {source}, confidence {d.confidence:.2f} |",
        "",
        "### Why",
        "",
        f"> {d.summary}",
        "",
        f"**Root cause:** {d.root_cause.statement} ({', '.join(d.root_cause.evidence)})",
        "",
        f"**Action:** {d.action.rationale} ({', '.join(d.action.evidence)})",
        "",
        "### Evidence cited",
        "",
        *_evidence_lines(incident, cited),
        "",
        "### The change",
        "",
        "```diff",
        diff.rstrip("\n"),
        "```",
        "",
        "### After you merge",
        "",
        f"Argo CD applies the change. Heimdall then checks that the new value is live and the "
        f"rollout complete, and watches the workload for {verify_minutes} minutes: no restart "
        f"means verified. If the rollout does not complete within {rollout_minutes} minutes, "
        "Heimdall opens a pull request that reverts this one.",
        "",
        f"Incident: {console_url}/api/v1/incidents/{incident.ref}",
        "",
        "---",
        "_Opened by Heimdall, which cannot merge: a human decides._",
    ]
    return "\n".join(lines)


def revert_body(pr_number: int, target: str, key: str, old: str, new: str, minutes: int) -> str:
    return "\n".join(
        [
            f"After #{pr_number} was merged, `{target}` did not finish rolling out with "
            f"`{key}: {new}` within {minutes} minutes: pods are not ready.",
            "",
            f"This pull request restores `{key}: {old}`.",
            "",
            "---",
            "_Opened by Heimdall, which cannot merge: a human decides._",
        ]
    )
