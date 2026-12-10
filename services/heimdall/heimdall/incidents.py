"""From alerts to incidents.

One open incident per watched namespace: every warning or critical alert of that
namespace joins it until all its alerts are resolved. New firing alerts trigger a
fresh evidence collection, so the evidence always matches the latest symptoms.
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime

from heimdall import metrics
from heimdall.evidence.collector import EvidenceCollector
from heimdall.models import (
    SEVERITY_RANK,
    AlertmanagerAlert,
    AlertmanagerPayload,
    Incident,
    IncidentAlert,
    TimelineEntry,
)
from heimdall.store import IncidentStore

ACTIONABLE_SEVERITIES = {"warning", "critical"}


@dataclass
class IngestResult:
    accepted: int = 0
    ignored: int = 0
    incidents: list[str] = field(default_factory=list)
    to_collect: list[int] = field(default_factory=list)


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _describe(alert: AlertmanagerAlert) -> str:
    return alert.annotations.get("summary") or alert.labels.get("alertname", "unnamed alert")


class IncidentService:
    def __init__(
        self,
        store: IncidentStore,
        collector: EvidenceCollector,
        watch_namespaces: tuple[str, ...],
        clock: Callable[[], datetime] = _utcnow,
    ):
        self.store = store
        self.collector = collector
        self.watch_namespaces = set(watch_namespaces)
        self.clock = clock
        metrics.INCIDENTS_OPEN.set(store.count_open())

    def ingest(self, payload: AlertmanagerPayload) -> IngestResult:
        result = IngestResult()
        touched: dict[str, Incident] = {}
        needs_collection: set[str] = set()
        now = self.clock()

        for alert in payload.alerts:
            severity = alert.labels.get("severity", "none")
            namespace = alert.labels.get("namespace", "")
            if severity not in ACTIONABLE_SEVERITIES:
                metrics.ALERTS_RECEIVED.labels("ignored_severity").inc()
                result.ignored += 1
                continue
            if namespace not in self.watch_namespaces:
                metrics.ALERTS_RECEIVED.labels("ignored_namespace").inc()
                result.ignored += 1
                continue

            incident = touched.get(namespace) or self.store.find_open(namespace)
            if incident is None:
                if alert.status == "resolved":
                    # A resolved alert with no open incident: nothing to do.
                    metrics.ALERTS_RECEIVED.labels("accepted").inc()
                    result.accepted += 1
                    continue
                incident = Incident(
                    namespace=namespace, title=_describe(alert), severity=severity, opened_at=now
                )
                incident.timeline.append(TimelineEntry(at=now, kind="status", message="Incident opened"))
                metrics.INCIDENTS_OPENED.inc()
            touched[namespace] = incident
            metrics.ALERTS_RECEIVED.labels("accepted").inc()
            result.accepted += 1

            if self._apply(incident, alert, now):
                needs_collection.add(namespace)

        for namespace, incident in touched.items():
            if incident.alerts and not incident.firing_alerts() and incident.status == "open":
                incident.status = "resolved"
                incident.resolved_at = now
                incident.timeline.append(
                    TimelineEntry(at=now, kind="status", message="All alerts resolved: incident closed")
                )
            self.store.save(incident)
            result.incidents.append(incident.ref)
            if namespace in needs_collection and incident.status == "open":
                result.to_collect.append(incident.id)

        metrics.INCIDENTS_OPEN.set(self.store.count_open())
        return result

    def _apply(self, incident: Incident, alert: AlertmanagerAlert, now: datetime) -> bool:
        """Adds or updates one alert. Returns True when a new symptom appeared."""
        name = alert.labels.get("alertname", "unnamed")
        severity = alert.labels.get("severity", "none")
        known = next((a for a in incident.alerts if a.fingerprint == alert.fingerprint), None)

        if known is None:
            if alert.status == "resolved":
                return False
            incident.alerts.append(
                IncidentAlert(
                    fingerprint=alert.fingerprint,
                    alertname=name,
                    severity=severity,
                    status="firing",
                    summary=alert.annotations.get("summary", ""),
                    description=alert.annotations.get("description", ""),
                    labels=alert.labels,
                    starts_at=alert.startsAt,
                )
            )
            incident.timeline.append(
                TimelineEntry(at=now, kind="alert", message=f"{name} firing: {_describe(alert)}")
            )
            if SEVERITY_RANK[severity] > SEVERITY_RANK.get(incident.severity, 0):
                incident.severity = severity
                incident.title = _describe(alert)
            return True

        if known.status == alert.status:
            return False
        known.status = alert.status
        if alert.status == "resolved":
            known.ends_at = alert.endsAt
            incident.timeline.append(TimelineEntry(at=now, kind="alert", message=f"{name} resolved"))
            return False
        known.ends_at = None
        incident.timeline.append(TimelineEntry(at=now, kind="alert", message=f"{name} firing again"))
        return True

    async def collect_evidence(self, incident_id: int) -> None:
        incident = self.store.get(incident_id)
        if incident is None:
            return
        result = await self.collector.collect(incident.namespace)

        incident = self.store.get(incident_id)  # re-read: alerts may have changed meanwhile
        if incident is None:
            return
        incident.evidence = result.evidence
        incident.evidence_errors = result.errors
        if not result.errors:
            incident.evidence_status = "complete"
        else:
            incident.evidence_status = "partial" if result.evidence else "failed"

        now = self.clock()
        message = (
            f"Evidence collected: {len(result.evidence)} finding(s) from {result.checks_run} checks "
            f"in {result.duration_seconds:.1f}s"
        )
        if result.errors:
            message += f", {len(result.errors)} check(s) failed"
        incident.timeline.append(TimelineEntry(at=now, kind="evidence", message=message))
        quarantined = sum(1 for e in result.evidence if e.suspicious)
        if quarantined:
            incident.timeline.append(
                TimelineEntry(
                    at=now,
                    kind="evidence",
                    message=f"{quarantined} item(s) with instruction-like text quarantined, kept as data",
                )
            )
        self.store.save(incident)
