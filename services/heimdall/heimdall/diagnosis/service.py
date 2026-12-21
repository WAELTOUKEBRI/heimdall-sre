"""Diagnosis of an incident: the model proposes, the checks dispose, the rules cross-check.

    evidence -> prompt -> local LLM -> schema + content checks -> diagnosis
                                   \\-> refused or unreachable -> rules engine diagnosis
    every LLM diagnosis also gets a second opinion from the rules engine.

The rules engine is never skipped: when the model is down or wrong, the incident
still gets a diagnosis, labelled as coming from the rules.
"""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

from heimdall import metrics
from heimdall.diagnosis.llm import LLMError, OllamaClient
from heimdall.diagnosis.models import Diagnosis
from heimdall.diagnosis.prompt import build_messages, response_schema
from heimdall.diagnosis.rules import RulesEngine
from heimdall.diagnosis.validate import known_targets, normalize_target, validate
from heimdall.models import Incident


def _utcnow() -> datetime:
    return datetime.now(UTC)


def second_opinion(llm: Diagnosis, rules: Diagnosis) -> tuple[bool | None, str]:
    if rules.rule == "none":
        return None, "No rule matches this evidence: the rules engine cannot confirm or contradict it."
    same = llm.action.kind == rules.action.kind and llm.action.target.lower() == rules.action.target.lower()
    if same:
        return True, f"The rules engine reaches the same action ({rules.action_label()})."
    return False, (
        f"The rules engine proposes {rules.action_label()} instead ({rules.rule} rule): "
        "compare both before acting."
    )


class Diagnoser:
    def __init__(
        self,
        rules: RulesEngine,
        llm: OllamaClient | None = None,
        clock: Callable[[], datetime] = _utcnow,
    ):
        self.rules = rules
        self.llm = llm
        self.clock = clock
        # One model call at a time: a laptop GPU holds one small model, not two requests.
        self._llm_lock = asyncio.Lock()

    async def diagnose(self, incident: Incident) -> Diagnosis:
        evidence = incident.evidence
        by_rules = self.rules.diagnose(evidence)
        by_rules.rules_action = by_rules.action_label()
        if self.llm is None:
            by_rules.llm_rejections = ["no LLM configured"]
            return self._done(by_rules)

        async with self._llm_lock:
            try:
                with metrics.LLM_SECONDS.time():
                    answer = await self.llm.propose(build_messages(incident), response_schema(evidence))
            except LLMError as err:
                metrics.LLM_REQUESTS.labels("error").inc()
                by_rules.llm_rejections = [f"LLM unavailable: {err}"]
                return self._done(by_rules)

        for kind, count in (("prompt", answer.prompt_tokens), ("output", answer.output_tokens)):
            if count:
                metrics.LLM_TOKENS.labels(kind).inc(count)
        problems = validate(answer.proposal, evidence)
        if problems:
            metrics.LLM_REQUESTS.labels("rejected").inc()
            by_rules.llm_rejections = problems
            by_rules.rejected_answer = answer.proposal
            return self._done(by_rules)

        metrics.LLM_REQUESTS.labels("accepted").inc()
        proposal = answer.proposal.model_copy(deep=True)
        proposal.action.target = normalize_target(proposal.action.target, known_targets(evidence)[0])
        diagnosis = Diagnosis(
            **proposal.model_dump(),
            source="llm",
            model=answer.model,
            duration_seconds=answer.duration_seconds,
            prompt_tokens=answer.prompt_tokens,
            output_tokens=answer.output_tokens,
            created_at=self.clock(),
        )
        diagnosis.rules_action = by_rules.action_label()
        diagnosis.rules_agree, diagnosis.second_opinion = second_opinion(diagnosis, by_rules)
        agreement = {True: "yes", False: "no", None: "no_rule"}[diagnosis.rules_agree]
        metrics.RULES_AGREEMENT.labels(agreement).inc()
        return self._done(diagnosis)

    def _done(self, diagnosis: Diagnosis) -> Diagnosis:
        metrics.DIAGNOSES.labels(diagnosis.source).inc()
        return diagnosis

    async def status(self) -> dict:
        if self.llm is None:
            return {"enabled": False, "reachable": False, "model_present": False}
        return await self.llm.status()


def describe(diagnosis: Diagnosis) -> str:
    """One timeline line: who diagnosed, what to do, how sure, and the cross-check."""
    if diagnosis.source == "llm":
        who = f"{diagnosis.model} in {diagnosis.duration_seconds:.1f}s"
        check = {True: "rules engine agrees", False: "rules engine disagrees", None: "no rule to compare"}[
            diagnosis.rules_agree
        ]
    else:
        who = f"rules engine ({diagnosis.rule} rule)"
        reason = diagnosis.llm_rejections[0] if diagnosis.llm_rejections else ""
        check = f"LLM answer not used: {reason}" if reason else ""
    text = f"{who}: {diagnosis.action_label()}, confidence {diagnosis.confidence:.2f}"
    return f"{text}; {check}" if check else text
