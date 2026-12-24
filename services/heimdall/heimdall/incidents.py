"""From alerts to incidents.

One open incident per watched namespace: every warning or critical alert of that
namespace joins it until all its alerts are resolved. New firing alerts trigger a
fresh evidence collection, and while the incident is open its evidence is refreshed
every few minutes: metrics lag behind events (scrape intervals, rate windows), and
a symptom that was not visible at the first collection can be by the next one.

Each collection that brings new findings is followed by a diagnosis (step 3): the
first one as soon as the evidence is in, then an update whenever a refresh adds a
finding. Evidence ids are kept per check for the whole incident, so what a diagnosis
cites does not shift when a refresh adds or drops a finding.

The first diagnosis the policy accepts becomes a pull request (step 4), and a
background loop follows it until the change is verified or turned down.
"""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from heimdall import metrics
from heimdall.diagnosis.service import Diagnoser, describe
from heimdall.evidence.collector import EvidenceCollector
from heimdall.models import (
    SEVERITY_RANK,
    AlertmanagerAlert,
    AlertmanagerPayload,
    Evidence,
    Incident,
    IncidentAlert,
    TimelineEntry,
)
from heimdall.remediation.policy import PolicyRefusal
from heimdall.remediation.service import FOLLOW_ERRORS, Remediator
from heimdall.store import IncidentStore

ACTIONABLE_SEVERITIES = {"warning", "critical"}
log = logging.getLogger("heimdall")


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
        refresh_seconds: float = 0,
        refresh_for_minutes: int = 15,
        diagnoser: Diagnoser | None = None,
        remediator: Remediator | None = None,
    ):
        self.store = store
        self.collector = collector
        self.diagnoser = diagnoser
        self.remediator = remediator
        self._follow_task: asyncio.Task | None = None
        self.watch_namespaces = set(watch_namespaces)
        self.clock = clock
        self.refresh_seconds = refresh_seconds
        self.refresh_for = timedelta(minutes=refresh_for_minutes)
        self._refresh_tasks: dict[int, asyncio.Task] = {}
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

    async def collect_evidence(self, incident_id: int, refresh: bool = False) -> None:
        incident = self.store.get(incident_id)
        if incident is None:
            return
        result = await self.collector.collect(incident.namespace)

        incident = self.store.get(incident_id)  # re-read: alerts may have changed meanwhile
        if incident is None:
            return
        previous = {_check_key(e): e for e in incident.evidence}
        fresh = _with_stable_ids(incident, result.evidence)
        fresh_keys = {_check_key(e) for e in fresh}
        # A finding that is gone stays on record, with the time it was collected: it was
        # true then, and the diagnosis and the pull request may cite it. After a fix
        # rolls out, the OOMKilled termination that caused it disappears from the pods.
        kept = [e for key, e in previous.items() if key not in fresh_keys]
        incident.evidence = sorted([*fresh, *kept], key=lambda e: int(e.id[1:]))
        incident.evidence_errors = result.errors
        if not result.errors:
            incident.evidence_status = "complete"
        else:
            incident.evidence_status = "partial" if result.evidence else "failed"
        new_items = [e for e in fresh if _check_key(e) not in previous]
        # Once a pull request rests on the diagnosis, the diagnosis stays as it was, whether
        # new evidence comes from a refresh or from an alert that joins the incident: the
        # incident has its one change, and later evidence shows the change at work.
        frozen = incident.remediation is not None
        kept_note = (
            f"; diagnosis kept, pull request #{incident.remediation.pull_request.number} rests on it"
            if frozen
            else ""
        )

        now = self.clock()
        if refresh:
            if new_items:
                message = "Evidence refreshed, new finding(s): " + ", ".join(e.title for e in new_items)
                incident.timeline.append(TimelineEntry(at=now, kind="evidence", message=message + kept_note))
        else:
            message = (
                f"Evidence collected: {len(result.evidence)} finding(s) from {result.checks_run} checks "
                f"in {result.duration_seconds:.1f}s"
            )
            if result.errors:
                message += f", {len(result.errors)} check(s) failed"
            incident.timeline.append(TimelineEntry(at=now, kind="evidence", message=message + kept_note))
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
        if not refresh:
            self._start_refresh(incident_id)
        if not frozen and (not refresh or new_items):
            await self.diagnose(incident_id, update=refresh)

    # ---------- diagnosis ----------

    async def diagnose(self, incident_id: int, update: bool = False) -> None:
        if self.diagnoser is None:
            return
        incident = self.store.get(incident_id)
        if incident is None:
            return
        if not incident.evidence:
            incident.diagnosis_status = "skipped"
            incident.timeline.append(
                TimelineEntry(at=self.clock(), kind="diagnosis", message="Diagnosis skipped: no evidence yet")
            )
            self.store.save(incident)
            return
        incident.diagnosis_status = "running"
        self.store.save(incident)
        try:
            diagnosis = await self.diagnoser.diagnose(incident)
        except Exception as err:  # a bug in the diagnosis must not take the incident down with it
            log.exception("diagnosis of incident %s failed", incident_id)
            diagnosis, failure = None, f"Diagnosis failed: {type(err).__name__}"

        incident = self.store.get(incident_id)  # re-read: a refresh may have saved meanwhile
        if incident is None:
            return
        if diagnosis is None:
            incident.diagnosis_status = "failed"
            incident.timeline.append(TimelineEntry(at=self.clock(), kind="diagnosis", message=failure))
        else:
            incident.diagnosis = diagnosis
            incident.diagnosis_status = "complete"
            label = "Diagnosis updated after new evidence" if update else "Diagnosis"
            incident.timeline.append(
                TimelineEntry(at=self.clock(), kind="diagnosis", message=f"{label} by {describe(diagnosis)}")
            )
        self.store.save(incident)
        if diagnosis is not None:
            await self.remediate(incident_id)

    # ---------- remediation ----------

    async def remediate(self, incident_id: int) -> None:
        """Opens a pull request for the incident's diagnosis, once, when the policy allows it."""
        if self.remediator is None:
            return
        incident = self.store.get(incident_id)
        if incident is None or incident.remediation is not None or incident.status != "open":
            return
        remediation, note = None, None
        try:
            remediation = await self.remediator.propose(incident)
        except PolicyRefusal as reason:
            metrics.REMEDIATIONS.labels("skipped").inc()
            note = f"No pull request: {reason}"
        except FOLLOW_ERRORS as err:
            metrics.REMEDIATIONS.labels("error").inc()
            note = f"Pull request not opened: {err}"

        incident = self.store.get(incident_id)
        if incident is None:
            return
        now = self.clock()
        if remediation is not None:
            incident.remediation = remediation
            pr = remediation.pull_request
            incident.timeline.append(
                TimelineEntry(
                    at=now,
                    kind="remediation",
                    message=f"Pull request #{pr.number} opened: {remediation.change.key} "
                    f"{remediation.change.old} -> {remediation.change.new} ({pr.url})",
                )
            )
        elif note != incident.remediation_note:  # say it once, not at every diagnosis update
            incident.remediation_note = note
            incident.timeline.append(TimelineEntry(at=now, kind="remediation", message=note))
        self.store.save(incident)

    async def follow_remediations(self) -> None:
        """One pass over the active remediations."""
        if self.remediator is None:
            return
        for incident in self.store.list(limit=200):
            remediation = incident.remediation
            if remediation is None or not remediation.active:
                continue
            try:
                messages = await self.remediator.follow(remediation, incident.namespace)
            except FOLLOW_ERRORS:
                continue  # Gitea or the API server is unreachable: try again next pass
            current = self.store.get(incident.id)
            if current is None:
                continue
            current.remediation = remediation
            now = self.clock()
            current.timeline += [TimelineEntry(at=now, kind="remediation", message=m) for m in messages]
            self.store.save(current)

    def start_following(self, every_seconds: float) -> None:
        if self.remediator is None or every_seconds <= 0 or self._follow_task is not None:
            return
        self._follow_task = asyncio.get_running_loop().create_task(self._follow_loop(every_seconds))

    async def _follow_loop(self, every_seconds: float) -> None:
        while True:
            await asyncio.sleep(every_seconds)
            try:
                await self.follow_remediations()
            except Exception:  # never let the loop die: log and carry on
                log.exception("remediation follow-up failed")

    def close(self, incident_id: int, reason: str) -> Incident | None:
        """Closes an open incident by hand, for instance at the end of a Chaos Lab run."""
        incident = self.store.get(incident_id)
        if incident is None or incident.status != "open":
            return incident
        now = self.clock()
        incident.status = "resolved"
        incident.resolved_at = now
        incident.timeline.append(TimelineEntry(at=now, kind="status", message=f"Closed by hand: {reason}"))
        self.store.save(incident)
        metrics.INCIDENTS_OPEN.set(self.store.count_open())
        return incident

    # ---------- periodic refresh while the incident is open ----------

    def _start_refresh(self, incident_id: int) -> None:
        if self.refresh_seconds <= 0 or incident_id in self._refresh_tasks:
            return
        task = asyncio.get_running_loop().create_task(self._refresh_loop(incident_id))
        self._refresh_tasks[incident_id] = task

    async def _refresh_loop(self, incident_id: int) -> None:
        try:
            while True:
                await asyncio.sleep(self.refresh_seconds)
                if not await self.refresh(incident_id):
                    return
        finally:
            self._refresh_tasks.pop(incident_id, None)

    async def refresh(self, incident_id: int) -> bool:
        """One refresh pass. Returns False once the incident is closed or old enough."""
        incident = self.store.get(incident_id)
        if incident is None or incident.status != "open":
            return False
        if self.clock() - incident.opened_at > self.refresh_for:
            return False
        await self.collect_evidence(incident_id, refresh=True)
        return True

    async def shutdown(self) -> None:
        tasks = list(self._refresh_tasks.values())
        if self._follow_task is not None:
            tasks.append(self._follow_task)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _check_key(evidence: Evidence) -> str:
    return evidence.check or evidence.title


def _with_stable_ids(incident: Incident, evidence: list[Evidence]) -> list[Evidence]:
    """E-numbers by check, kept for the whole incident: a new finding gets the next free
    number instead of shifting the ones a diagnosis may already cite."""
    ids = incident.evidence_ids
    last = max((int(v[1:]) for v in ids.values()), default=0)
    numbered = []
    for item in evidence:
        key = _check_key(item)
        if key not in ids:
            last += 1
            ids[key] = f"E{last}"
        numbered.append(item.model_copy(update={"id": ids[key]}))
    return sorted(numbered, key=lambda e: int(e.id[1:]))
