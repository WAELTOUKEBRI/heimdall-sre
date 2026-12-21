"""A remediation: one change to the GitOps repository, proposed by pull request, then
followed until it is verified in the cluster or turned down.

    proposed -> merged -> applied -> verified
             \\-> declined          \\-> not_fixed (the symptom came back)
                        \\-> rollout_failed -> revert_proposed -> reverted
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

RemediationStatus = Literal[
    "proposed",  # pull request open, waiting for a human
    "declined",  # pull request closed without merging
    "merged",  # merged, waiting for Argo CD to apply it
    "applied",  # the new value is live and rolled out: watching the symptom
    "verified",  # no recurrence during the watch window
    "not_fixed",  # the symptom came back after the change
    "rollout_failed",  # the change did not roll out: a revert is proposed
    "revert_proposed",  # revert pull request open
    "reverted",  # revert merged
]
ACTIVE = {"proposed", "merged", "applied", "rollout_failed", "revert_proposed"}


class Change(BaseModel):
    file: str  # path in the GitOps repository
    key: str  # dotted path in that YAML file, e.g. redis.resources.limits.memory
    old: str
    new: str
    diff: str  # unified diff of the file


class PullRequest(BaseModel):
    number: int
    url: str
    branch: str


class Remediation(BaseModel):
    kind: str  # the diagnosis action: raise_memory_limit...
    target: str  # workload/container
    workload: str
    container: str
    change: Change
    rationale: str  # the policy rule that chose the new value
    status: RemediationStatus = "proposed"
    pull_request: PullRequest
    revert: PullRequest | None = None
    proposed_at: datetime
    merged_at: datetime | None = None
    merged_by: str | None = None
    applied_at: datetime | None = None
    # Restart count of each pod of the workload when the change went live.
    baseline_restarts: dict[str, int] = Field(default_factory=dict)
    concluded_at: datetime | None = None
    verdict: str | None = None  # one sentence, also posted on the pull request

    @property
    def active(self) -> bool:
        return self.status in ACTIVE
