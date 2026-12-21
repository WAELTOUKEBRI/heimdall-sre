"""How a Chaos Lab run is scored: what Heimdall answered against what the fault was.

Each scenario knows its expected answer: an action kind and a target, and the change
a pull request should make (or that no pull request should be opened at all). A run
is scored on four questions, each true, false or not applicable:

    llm_correct     did the model propose the right action and target? Its answer
                    counts even when the checks refused it: the score is about the
                    model, the refusal is reported separately.
    rules_correct   did the rules engine?
    final_correct   is the diagnosis Heimdall kept (LLM, or rules as fallback) right?
    pr_correct      is the pull request right: the expected key, and the expected new
                    value when it is known; or, for a false alarm, no pull request?
"""

from dataclasses import asdict, dataclass, field


@dataclass(frozen=True)
class Expected:
    kinds: tuple[str, ...]  # acceptable action kinds
    target: str = ""  # workload/container; "" when the action names none
    pr_key: str | None = None  # the key the pull request must change; None: no pull request
    pr_new: str | None = None  # the new value, when it is known in advance
    skip_ok: bool = False  # no diagnosis for lack of evidence is a right answer (false alarm)


@dataclass
class Score:
    llm_correct: bool | None = None
    rules_correct: bool | None = None
    final_correct: bool | None = None
    pr_correct: bool | None = None
    notes: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


def _action_matches(kind: str | None, target: str | None, expected: Expected) -> bool:
    if kind not in expected.kinds:
        return False
    if not expected.target:
        return True
    return (target or "").lower() == expected.target.lower()


def split_label(label: str | None) -> tuple[str | None, str | None]:
    """'raise_memory_limit url-shortener-redis/redis' -> (kind, target)."""
    if not label:
        return None, None
    kind, _, target = label.partition(" ")
    return kind, target


def llm_answer(diagnosis: dict) -> tuple[str | None, str | None]:
    """The model's proposal: the diagnosis when it came from the model, else its refused answer."""
    if diagnosis.get("source") == "llm":
        return diagnosis["action"]["kind"], diagnosis["action"]["target"]
    refused = diagnosis.get("rejected_answer")
    if refused:
        return refused["action"]["kind"], refused["action"]["target"]
    return None, None


def score(incident: dict | None, expected: Expected) -> Score:
    result = Score()
    if incident is None:
        result.notes.append("no incident: the fault was not detected")
        return result
    diagnosis = incident.get("diagnosis")
    if diagnosis is None and expected.skip_ok and incident.get("diagnosis_status") == "skipped":
        result.final_correct = True
        result.notes.append("no evidence of a problem: no diagnosis, as expected")
    elif diagnosis is None:
        result.notes.append(f"no diagnosis ({incident.get('diagnosis_status')})")
    else:
        kind, target = llm_answer(diagnosis)
        if kind is None:
            reasons = "; ".join(diagnosis.get("llm_rejections") or []) or "no answer"
            result.notes.append(f"no answer from the model: {reasons}")
        else:
            result.llm_correct = _action_matches(kind, target, expected)
            if not result.llm_correct:
                result.notes.append(f"model proposed {kind} {target}".rstrip())
            if diagnosis.get("source") != "llm":
                result.notes.append("model answer refused: " + "; ".join(diagnosis.get("llm_rejections") or []))
        result.rules_correct = _action_matches(*split_label(diagnosis.get("rules_action")), expected)
        if not result.rules_correct:
            result.notes.append(f"rules proposed {diagnosis.get('rules_action')}")
        result.final_correct = _action_matches(diagnosis["action"]["kind"], diagnosis["action"]["target"], expected)

    remediation = incident.get("remediation")
    if expected.pr_key is None:
        result.pr_correct = remediation is None
        if remediation is not None:
            result.notes.append(f"unexpected pull request changing {remediation['change']['key']}")
    elif remediation is None:
        result.pr_correct = False
        result.notes.append(incident.get("remediation_note") or "no pull request")
    else:
        change = remediation["change"]
        result.pr_correct = change["key"] == expected.pr_key and (
            expected.pr_new is None or change["new"] == expected.pr_new
        )
        if not result.pr_correct:
            result.notes.append(f"pull request changes {change['key']} to {change['new']}")
    return result
