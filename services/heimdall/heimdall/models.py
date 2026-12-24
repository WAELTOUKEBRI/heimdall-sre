"""Data models: the Alertmanager webhook payload, and Heimdall's incidents and evidence."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from heimdall.diagnosis.models import Diagnosis
from heimdall.remediation.models import Remediation

SEVERITY_RANK = {"none": 0, "info": 1, "warning": 2, "critical": 3}


# ---------- Alertmanager webhook (payload version 4) ----------


class AlertmanagerAlert(BaseModel):
    status: Literal["firing", "resolved"]
    labels: dict[str, str]
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: datetime
    endsAt: datetime | None = None
    generatorURL: str = ""
    fingerprint: str


class AlertmanagerPayload(BaseModel):
    version: str
    groupKey: str
    status: Literal["firing", "resolved"]
    receiver: str
    groupLabels: dict[str, str] = Field(default_factory=dict)
    commonLabels: dict[str, str] = Field(default_factory=dict)
    commonAnnotations: dict[str, str] = Field(default_factory=dict)
    externalURL: str = ""
    alerts: list[AlertmanagerAlert] = Field(max_length=500)
    truncatedAlerts: int = 0


# ---------- Heimdall ----------

EvidenceKind = Literal["metric", "log", "event", "resource"]
EvidenceSource = Literal["prometheus", "loki", "kubernetes"]


class Evidence(BaseModel):
    """One fact the diagnosis may cite, as E1, E2... Every claim must point to one."""

    id: str
    check: str = ""  # name of the check that produced it, e.g. "terminations"
    kind: EvidenceKind
    source: EvidenceSource
    title: str
    query: str
    summary: str
    data: Any = None
    suspicious: bool = False
    collected_at: datetime


class IncidentAlert(BaseModel):
    fingerprint: str
    alertname: str
    severity: str
    status: Literal["firing", "resolved"]
    summary: str = ""
    description: str = ""
    labels: dict[str, str]
    starts_at: datetime
    ends_at: datetime | None = None


class TimelineEntry(BaseModel):
    at: datetime
    kind: Literal["alert", "evidence", "diagnosis", "remediation", "status"]
    message: str


class Incident(BaseModel):
    id: int | None = None
    namespace: str
    title: str
    severity: str
    status: Literal["open", "resolved"] = "open"
    opened_at: datetime
    resolved_at: datetime | None = None
    alerts: list[IncidentAlert] = Field(default_factory=list)
    evidence: list[Evidence] = Field(default_factory=list)
    evidence_status: Literal["pending", "complete", "partial", "failed"] = "pending"
    evidence_errors: list[str] = Field(default_factory=list)
    # Evidence ids stay attached to their check for the life of the incident, so a
    # diagnosis keeps pointing at the right finding after a refresh adds new ones.
    evidence_ids: dict[str, str] = Field(default_factory=dict)
    diagnosis: Diagnosis | None = None
    diagnosis_status: Literal["pending", "running", "complete", "skipped", "failed"] = "pending"
    # At most one remediation per incident; the note says why none was proposed.
    remediation: Remediation | None = None
    remediation_note: str | None = None
    timeline: list[TimelineEntry] = Field(default_factory=list)

    @property
    def ref(self) -> str:
        return f"INC-{self.id:04d}" if self.id is not None else "INC-new"

    def firing_alerts(self) -> list[IncidentAlert]:
        return [a for a in self.alerts if a.status == "firing"]


class IncidentSummary(BaseModel):
    ref: str
    namespace: str
    title: str
    severity: str
    status: str
    opened_at: datetime
    resolved_at: datetime | None
    alerts_firing: int
    alerts_total: int
    evidence_count: int
    evidence_status: str
    suspicious_evidence: int
    diagnosis_status: str
    diagnosis_source: str | None
    diagnosis_action: str | None
    diagnosis_confidence: float | None
    remediation_status: str | None
    pull_request: str | None
    pull_request_number: int | None = None
    change: str | None = None  # "key: old -> new"
    # From the incident's opening: to its first diagnosis, and to a verified fix.
    diagnosed_after_seconds: float | None = None
    fixed_after_seconds: float | None = None

    @classmethod
    def of(cls, incident: Incident) -> "IncidentSummary":
        remediation = incident.remediation
        first_diagnosis = next((t.at for t in incident.timeline if t.kind == "diagnosis"), None)
        return cls(
            ref=incident.ref,
            namespace=incident.namespace,
            title=incident.title,
            severity=incident.severity,
            status=incident.status,
            opened_at=incident.opened_at,
            resolved_at=incident.resolved_at,
            alerts_firing=len(incident.firing_alerts()),
            alerts_total=len(incident.alerts),
            evidence_count=len(incident.evidence),
            evidence_status=incident.evidence_status,
            suspicious_evidence=sum(1 for e in incident.evidence if e.suspicious),
            diagnosis_status=incident.diagnosis_status,
            diagnosis_source=incident.diagnosis.source if incident.diagnosis else None,
            diagnosis_action=incident.diagnosis.action_label() if incident.diagnosis else None,
            diagnosis_confidence=incident.diagnosis.confidence if incident.diagnosis else None,
            remediation_status=remediation.status if remediation else None,
            pull_request=remediation.pull_request.url if remediation else None,
            pull_request_number=remediation.pull_request.number if remediation else None,
            change=(
                f"{remediation.change.key}: {remediation.change.old} -> {remediation.change.new}"
                if remediation
                else None
            ),
            diagnosed_after_seconds=_seconds_after(incident.opened_at, first_diagnosis),
            fixed_after_seconds=(
                _seconds_after(incident.opened_at, remediation.concluded_at)
                if remediation and remediation.status == "verified"
                else None
            ),
        )


def _seconds_after(start: datetime, end: datetime | None) -> float | None:
    return round((end - start).total_seconds(), 1) if end else None
