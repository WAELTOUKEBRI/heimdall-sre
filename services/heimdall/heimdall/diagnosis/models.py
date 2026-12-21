"""The shape of a diagnosis.

The same schema is sent to the LLM as the required output format (Ollama turns it
into a grammar, so the reply is always parseable JSON). It holds no regex or range
constraints on purpose: small models follow those poorly, so every rule is checked
after parsing instead (see validate.py), where a failure can be explained.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

ActionKind = Literal[
    "raise_memory_limit",
    "raise_cpu_limit",
    "scale_out",
    "rollback_image",
    "investigate",
    "no_action",
]
# Actions that change a workload and therefore must name one.
TARGETED_ACTIONS = {"raise_memory_limit", "raise_cpu_limit", "scale_out", "rollback_image"}


class Claim(BaseModel):
    statement: str = Field(description="One sentence, stating only what the cited evidence shows.")
    evidence: list[str] = Field(description="Evidence ids supporting the statement, such as E2.")


class Hypothesis(BaseModel):
    statement: str = Field(description="A possible cause that was considered.")
    verdict: Literal["supported", "rejected"]
    reason: str = Field(description="Why the evidence supports or rules out this hypothesis.")
    evidence: list[str] = Field(description="Evidence ids the verdict rests on.")


class Action(BaseModel):
    kind: ActionKind
    target: str = Field(description="workload/container to change, e.g. url-shortener-redis/redis.")
    rationale: str
    evidence: list[str]


class Proposal(BaseModel):
    """What the LLM must return."""

    summary: str = Field(description="Two sentences at most, for an on-call engineer.")
    root_cause: Claim
    confidence: float = Field(description="Between 0 and 1.")
    hypotheses: list[Hypothesis]
    action: Action

    def action_label(self) -> str:
        """raise_memory_limit url-shortener-redis/redis"""
        return f"{self.action.kind} {self.action.target}".strip()


class Diagnosis(Proposal):
    """A validated diagnosis, as stored on the incident."""

    source: Literal["llm", "rules"]
    rule: str | None = None  # rules engine: which rule matched ("oom", ...), "none" if none did
    model: str | None = None
    duration_seconds: float = 0.0
    prompt_tokens: int | None = None
    output_tokens: int | None = None
    created_at: datetime
    # What the rules engine proposes (action and target), on every diagnosis; on an LLM
    # diagnosis, whether it is the same action.
    rules_action: str | None = None
    rules_agree: bool | None = None
    second_opinion: str | None = None
    # Set when the LLM answer was refused and the rules diagnosis replaced it: why, and
    # what the model said, so a refusal can be checked by a human.
    llm_rejections: list[str] = Field(default_factory=list)
    rejected_answer: Proposal | None = None
