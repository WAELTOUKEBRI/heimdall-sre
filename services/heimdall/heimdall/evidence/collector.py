"""Evidence collection: a fixed set of read-only checks run against a namespace.

Each check asks one question (did a container restart? is memory near its limit?
are there error lines?) and returns a finding only when the answer shows a problem.
Findings are numbered E1, E2... in a stable order, so a diagnosis can cite them.
A backend that is down costs its own checks only: the others still run.
"""

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from heimdall import metrics
from heimdall.evidence.clients import KubernetesClient, LokiClient, PrometheusClient, SourceError
from heimdall.evidence.sanitize import LOGQL_INSTRUCTION_REGEX, clean, looks_like_instruction
from heimdall.models import Evidence

MEMORY_RATIO_THRESHOLD = 0.8
THROTTLING_THRESHOLD = 0.25
ERROR_RATIO_THRESHOLD = 0.01
LATENCY_THRESHOLD_SECONDS = 0.25
MAX_SERIES = 5
MAX_EVENTS = 10
# Loki pre-filter (RE2): broad on purpose, is_error_line() makes the final call.
ERROR_LINE_REGEX = (
    r"(?i)(error|exception|traceback|refused|timed out|out of memory|oomkill|killed|fatal|panic)"
)
LOKI_PREFETCH_LINES = 100

# Error words as whole words: "ConnectionError" and "exceptions" count, but not
# "bf-error-rate" (a Redis setting), and "timed out" but not "timeout: 0ms".
_ERROR_WORD = re.compile(
    r"(?<![\w-])\w*(error|exception)s?(?![\w-])"
    r"|(?<![\w-])(traceback|refused|timed out|out of memory|oomkilled|killed|fatal|panic)(?![\w-])",
    re.IGNORECASE,
)
# Lines whose own log level says they are not errors, whatever words they contain.
_LOW_LEVEL = (
    re.compile(r"^\s*(INFO|DEBUG|TRACE)\b"),  # uvicorn, Python logging
    re.compile(r"\blevel=(info|debug|trace)\b", re.IGNORECASE),  # logfmt
    re.compile(r"^\d+:[A-Z] \d{1,2} \w{3} \d{4} [\d:.]+ [*.-] "),  # Redis notice, verbose, debug
)


def is_error_line(line: str) -> bool:
    if any(p.search(line) for p in _LOW_LEVEL):
        return False
    return bool(_ERROR_WORD.search(line))


@dataclass
class Finding:
    kind: str
    source: str
    title: str
    query: str
    summary: str
    data: Any = None
    suspicious: bool = False


@dataclass
class CollectionResult:
    evidence: list[Evidence] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    checks_run: int = 0
    duration_seconds: float = 0.0


Check = Callable[[str], Awaitable[Finding | None]]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def fmt_bytes(value: float) -> str:
    for unit in ("B", "KiB", "MiB"):
        if abs(value) < 1024:
            return f"{value:.0f} {unit}"
        value /= 1024
    return f"{value:.1f} GiB"


def fmt_pct(ratio: float) -> str:
    return f"{ratio * 100:.0f} %"


def fmt_seconds(value: float) -> str:
    return f"{value * 1000:.0f} ms" if value < 1 else f"{value:.1f} s"


def _who(metric: dict) -> str:
    pod, container = metric.get("pod", "?"), metric.get("container")
    return f"{pod}/{container}" if container else pod


def restart_steps(values: list[float]) -> int:
    """Restarts in a series of counter values: the sum of its rises. A drop is a new
    container (counter back to 0): what it shows then counts in full."""
    total = 0.0
    for prev, cur in zip(values, values[1:], strict=False):
        total += cur - prev if cur >= prev else cur
    return round(total)


def _revision(rs: dict) -> int | None:
    value = rs["metadata"].get("annotations", {}).get("deployment.kubernetes.io/revision")
    return int(value) if value and value.isdigit() else None


def _parse_time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


def _rollout_started(rs: dict, events: list[dict]) -> datetime | None:
    """The last time the Deployment scaled this ReplicaSet up, else when it was created."""
    name = rs["metadata"]["name"]
    times = [
        _parse_time(e.get("lastTimestamp") or e.get("eventTime") or e["metadata"].get("creationTimestamp"))
        for e in events
        if f"replica set {name} " in e.get("message", "") and "Scaled up" in e.get("message", "")
    ]
    times = [t for t in times if t is not None]
    return max(times) if times else _parse_time(rs["metadata"].get("creationTimestamp"))


def _template_changes(before: dict, after: dict) -> list[str]:
    def containers(rs: dict) -> dict[str, dict]:
        spec = rs.get("spec", {}).get("template", {}).get("spec", {})
        return {c["name"]: c for c in spec.get("containers", [])}

    old, new = containers(before), containers(after)
    changes = []
    for name in sorted(set(old) & set(new)):
        a, b = old[name], new[name]
        if a.get("image") != b.get("image"):
            changes.append(f"container {name}: image {a.get('image')} -> {b.get('image')}")
        for kind in ("limits", "requests"):
            for resource in ("memory", "cpu"):
                x = a.get("resources", {}).get(kind, {}).get(resource)
                y = b.get("resources", {}).get(kind, {}).get(resource)
                if x != y:
                    changes.append(f"container {name}: {resource} {kind[:-1]} {x} -> {y}")
    for name in sorted(set(new) - set(old)):
        changes.append(f"container {name} added")
    for name in sorted(set(old) - set(new)):
        changes.append(f"container {name} removed")
    return changes


def _ago(minutes: float) -> str:
    return "less than a minute ago" if minutes < 1 else f"{minutes:.0f} min ago"


def _points(values: list) -> list[list[float]]:
    return [[float(ts), float(v)] for ts, v in values if v not in ("NaN", "+Inf", "-Inf")]


class EvidenceCollector:
    def __init__(
        self,
        prometheus: PrometheusClient,
        loki: LokiClient,
        kubernetes: KubernetesClient,
        window_minutes: int = 15,
        max_log_lines: int = 20,
        clock: Callable[[], datetime] = _utcnow,
    ):
        self.prometheus = prometheus
        self.loki = loki
        self.kubernetes = kubernetes
        self.window = timedelta(minutes=window_minutes)
        self.max_log_lines = max_log_lines
        self.clock = clock

    def checks(self) -> list[tuple[str, Check]]:
        """The checks, in the order their findings are numbered."""
        return [
            ("changes", self.check_changes),
            ("restarts", self.check_restarts),
            ("terminations", self.check_terminations),
            ("memory", self.check_memory),
            ("cpu-throttling", self.check_throttling),
            ("unavailable-replicas", self.check_unavailable_replicas),
            ("error-ratio", self.check_error_ratio),
            ("latency", self.check_latency),
            ("pods", self.check_pods),
            ("events", self.check_events),
            ("error-logs", self.check_error_logs),
            ("instruction-scan", self.check_instruction_text),
        ]

    async def collect(self, namespace: str) -> CollectionResult:
        started = time.monotonic()
        checks = self.checks()
        outcomes = await asyncio.gather(*(check(namespace) for _, check in checks), return_exceptions=True)
        result = CollectionResult(checks_run=len(checks))
        now = self.clock()
        for (name, _), outcome in zip(checks, outcomes, strict=True):
            if isinstance(outcome, SourceError):
                metrics.SOURCE_ERRORS.labels(outcome.source).inc()
                result.errors.append(f"{name}: {outcome}")
            elif isinstance(outcome, Exception):
                metrics.SOURCE_ERRORS.labels("internal").inc()
                result.errors.append(f"{name}: {type(outcome).__name__}")
            elif outcome is not None:
                evidence = Evidence(
                    id=f"E{len(result.evidence) + 1}", check=name, collected_at=now, **outcome.__dict__
                )
                metrics.EVIDENCE_ITEMS.labels(evidence.kind).inc()
                result.evidence.append(evidence)
        result.duration_seconds = time.monotonic() - started
        metrics.COLLECTION_SECONDS.observe(result.duration_seconds)
        return result

    # ---------- Prometheus ----------

    async def _limits(self, namespace: str, resource: str) -> dict[tuple[str, str], float]:
        expr = f'kube_pod_container_resource_limits{{namespace="{namespace}", resource="{resource}"}}'
        series = await self.prometheus.instant(expr, self.clock())
        return {(s["metric"].get("pod"), s["metric"].get("container")): float(s["value"][1]) for s in series}

    async def check_restarts(self, ns: str) -> Finding | None:
        minutes = int(self.window.total_seconds() // 60)
        # The counter's steps are added up from its points: an exact count that also
        # survives a pod recreated under the same name (a StatefulSet's), whose counter
        # starts again from 0. max - min would read that drop as restarts, and
        # increase() extrapolates.
        expr = f'kube_pod_container_status_restarts_total{{namespace="{ns}"}}'
        end = self.clock()
        series = await self.prometheus.range(expr, end - self.window, end, step_seconds=15)
        rows = []
        for s in series:
            count = restart_steps([v for _, v in _points(s["values"])])
            if count > 0:
                rows.append(
                    {
                        "pod": s["metric"].get("pod"),
                        "container": s["metric"].get("container"),
                        "restarts": count,
                    }
                )
        if not rows:
            return None
        rows = sorted(rows, key=lambda r: -r["restarts"])[:MAX_SERIES]
        parts = [f"{r['pod']}/{r['container']} restarted {r['restarts']} time(s)" for r in rows]
        return Finding(
            "metric",
            "prometheus",
            "Container restarts",
            f"{expr} over {minutes}m, steps of the counter added up",
            f"{'; '.join(parts)} in the last {minutes} min.",
            rows,
        )

    async def check_terminations(self, ns: str) -> Finding | None:
        expr = f'kube_pod_container_status_last_terminated_reason{{namespace="{ns}"}} == 1'
        series = await self.prometheus.instant(expr, self.clock())
        rows = [
            {
                "pod": s["metric"].get("pod"),
                "container": s["metric"].get("container"),
                "reason": s["metric"].get("reason"),
            }
            for s in series
        ]
        rows = [r for r in rows if r["reason"] != "Completed"][:MAX_SERIES]
        if not rows:
            return None
        parts = [f"{r['pod']}/{r['container']}: {r['reason']}" for r in rows]
        return Finding(
            "metric",
            "prometheus",
            "Last container termination reason",
            expr,
            "Last termination: " + "; ".join(parts) + ".",
            rows,
        )

    async def check_memory(self, ns: str) -> Finding | None:
        expr = (
            # max_over_time keeps short peaks that a 30 s query step would miss.
            "max by (pod, container) (max_over_time(container_memory_working_set_bytes"
            f'{{namespace="{ns}", container!=""}}[1m]))'
            f" / on (pod, container) max by (pod, container) "
            f'(kube_pod_container_resource_limits{{namespace="{ns}", resource="memory"}})'
        )
        end = self.clock()
        series, limits = await asyncio.gather(
            self.prometheus.range(expr, end - self.window, end), self._limits(ns, "memory")
        )
        hot = []
        for s in series:
            points = _points(s["values"])
            peak = max((v for _, v in points), default=0.0)
            if peak >= MEMORY_RATIO_THRESHOLD:
                key = (s["metric"].get("pod"), s["metric"].get("container"))
                hot.append(
                    {
                        "who": _who(s["metric"]),
                        "peak_ratio": round(peak, 3),
                        "limit_bytes": limits.get(key),
                        "points": points,
                    }
                )
        if not hot:
            return None
        hot.sort(key=lambda h: -h["peak_ratio"])
        parts = [
            f"{h['who']} peaked at {fmt_pct(h['peak_ratio'])} of its memory limit"
            + (f" ({fmt_bytes(h['limit_bytes'])})" if h["limit_bytes"] else "")
            for h in hot[:MAX_SERIES]
        ]
        return Finding(
            "metric", "prometheus", "Memory use against limit", expr, "; ".join(parts) + ".", hot[:MAX_SERIES]
        )

    async def check_throttling(self, ns: str) -> Finding | None:
        sel = f'namespace="{ns}", container!=""'
        expr = (
            f"sum by (pod, container) (increase(container_cpu_cfs_throttled_periods_total{{{sel}}}[5m]))"
            f" / sum by (pod, container) (increase(container_cpu_cfs_periods_total{{{sel}}}[5m]))"
        )
        series, limits = await asyncio.gather(
            self.prometheus.instant(expr, self.clock()), self._limits(ns, "cpu")
        )
        hot = []
        for s in series:
            ratio = float(s["value"][1])
            if ratio >= THROTTLING_THRESHOLD:
                key = (s["metric"].get("pod"), s["metric"].get("container"))
                hot.append(
                    {
                        "who": _who(s["metric"]),
                        "throttled_ratio": round(ratio, 3),
                        "limit_cores": limits.get(key),
                    }
                )
        if not hot:
            return None
        hot.sort(key=lambda h: -h["throttled_ratio"])
        parts = [
            f"{h['who']} throttled in {fmt_pct(h['throttled_ratio'])} of CPU periods"
            + (f" (limit {h['limit_cores'] * 1000:.0f}m)" if h["limit_cores"] else "")
            for h in hot[:MAX_SERIES]
        ]
        return Finding(
            "metric",
            "prometheus",
            "CPU throttling",
            expr,
            "; ".join(parts) + " over 5 min.",
            hot[:MAX_SERIES],
        )

    async def check_unavailable_replicas(self, ns: str) -> Finding | None:
        expr = f'kube_deployment_status_replicas_unavailable{{namespace="{ns}"}} > 0'
        series = await self.prometheus.instant(expr, self.clock())
        if not series:
            return None
        rows = [
            {"deployment": s["metric"].get("deployment"), "unavailable": round(float(s["value"][1]))}
            for s in series
        ]
        parts = [f"{r['deployment']}: {r['unavailable']} replica(s) unavailable" for r in rows]
        return Finding("metric", "prometheus", "Unavailable replicas", expr, "; ".join(parts) + ".", rows)

    async def _range_peak(
        self, expr: str, step_seconds: int = 30
    ) -> tuple[list[list[float]], float, float] | None:
        end = self.clock()
        series = await self.prometheus.range(expr, end - self.window, end, step_seconds)
        if not series:
            return None
        points = _points(series[0]["values"])
        if not points:
            return None
        return points, max(v for _, v in points), points[-1][1]

    async def check_error_ratio(self, ns: str) -> Finding | None:
        errors = f'http_requests_total{{namespace="{ns}", status=~"5.."}}'
        expr = f'sum(rate({errors}[1m])) / sum(rate(http_requests_total{{namespace="{ns}"}}[1m]))'
        minutes = int(self.window.total_seconds() // 60)
        count_expr = f"sum(increase({errors}[{minutes}m]))"
        # A 15 s step: error bursts during a restart last seconds, a coarser step averages them away.
        peak, count = await asyncio.gather(
            self._range_peak(expr, step_seconds=15), self.prometheus.instant(count_expr, self.clock())
        )
        if not peak or peak[1] < ERROR_RATIO_THRESHOLD:
            return None
        points, top, last = peak
        summary = f"The share of 5xx responses peaked at {fmt_pct(top)} (now {fmt_pct(last)})"
        if count:
            summary += (
                f", about {round(float(count[0]['value'][1]))} 5xx response(s) in the last {minutes} min"
            )
        return Finding("metric", "prometheus", "HTTP 5xx ratio", expr, summary + ".", points)

    async def check_latency(self, ns: str) -> Finding | None:
        expr = (
            "histogram_quantile(0.95, sum by (le) "
            f'(rate(http_request_duration_seconds_bucket{{namespace="{ns}"}}[5m])))'
        )
        peak = await self._range_peak(expr)
        if not peak or peak[1] < LATENCY_THRESHOLD_SECONDS:
            return None
        points, top, last = peak
        return Finding(
            "metric",
            "prometheus",
            "p95 latency",
            expr,
            f"p95 latency peaked at {fmt_seconds(top)} (now {fmt_seconds(last)}).",
            points,
        )

    # ---------- Kubernetes API ----------

    async def check_pods(self, ns: str) -> Finding | None:
        pods = await self.kubernetes.pods(ns)
        rows = []
        for pod in pods:
            name = pod["metadata"]["name"]
            statuses = pod.get("status", {}).get("containerStatuses", [])
            for cs in statuses:
                waiting = cs.get("state", {}).get("waiting", {}).get("reason")
                terminated = cs.get("lastState", {}).get("terminated") or {}
                if cs.get("ready") and not cs.get("restartCount") and not waiting:
                    continue
                rows.append(
                    {
                        "pod": name,
                        "container": cs.get("name"),
                        "ready": bool(cs.get("ready")),
                        "restarts": cs.get("restartCount", 0),
                        "waiting": waiting,
                        "last_terminated_reason": terminated.get("reason"),
                        "last_exit_code": terminated.get("exitCode"),
                        "last_terminated_at": terminated.get("finishedAt"),
                    }
                )
        if not rows:
            return None
        parts = []
        for r in rows[:MAX_SERIES]:
            text = f"{r['pod']}/{r['container']}: {'ready' if r['ready'] else 'not ready'}"
            if r["waiting"]:
                text += f", {r['waiting']}"
            if r["restarts"]:
                text += f", {r['restarts']} restart(s) since the pod started"
            if r["last_terminated_reason"]:
                text += f", last terminated {r['last_terminated_reason']} (exit {r['last_exit_code']})"
            parts.append(text)
        return Finding(
            "resource",
            "kubernetes",
            "Pods not ready or restarting",
            f"GET /api/v1/namespaces/{ns}/pods",
            "; ".join(parts) + ".",
            rows,
        )

    async def check_changes(self, ns: str) -> Finding | None:
        """What a Deployment changed in its last rollout, when it started within the
        window: image, memory and CPU limits and requests, container by container. It is
        read from the ReplicaSets (the revision before and the current one), and timed by
        the rollout's ScalingReplicaSet event, so a version deployed again is seen too."""
        replicasets, events = await asyncio.gather(
            self.kubernetes.replicasets(ns), self.kubernetes.rollout_events(ns)
        )
        since = self.clock() - self.window
        by_deployment: dict[str, list[dict]] = {}
        for rs in replicasets:
            owner = next(
                (
                    o["name"]
                    for o in rs["metadata"].get("ownerReferences", [])
                    if o.get("kind") == "Deployment"
                ),
                None,
            )
            if owner and _revision(rs) is not None:
                by_deployment.setdefault(owner, []).append(rs)
        rows = []
        for deployment, sets in sorted(by_deployment.items()):
            sets.sort(key=_revision, reverse=True)
            if len(sets) < 2:
                continue
            current, previous = sets[0], sets[1]
            started = _rollout_started(current, events)
            if started is None or started < since:
                continue
            changes = _template_changes(previous, current)
            if changes:
                rows.append(
                    {
                        "deployment": deployment,
                        "revision": _revision(current),
                        "previous_revision": _revision(previous),
                        "started_at": started.isoformat(),
                        "minutes_ago": round((self.clock() - started).total_seconds() / 60, 1),
                        "changes": changes,
                    }
                )
        if not rows:
            return None
        parts = [
            f"{r['deployment']} rolled out revision {r['revision']} {_ago(r['minutes_ago'])} "
            f"(was {r['previous_revision']}): {'; '.join(r['changes'])}"
            for r in rows
        ]
        return Finding(
            "resource",
            "kubernetes",
            "Recent changes",
            f"GET /apis/apps/v1/namespaces/{ns}/replicasets, ScalingReplicaSet events",
            ". ".join(parts) + ".",
            rows,
        )

    async def check_events(self, ns: str) -> Finding | None:
        events = await self.kubernetes.warning_events(ns)
        since = self.clock() - self.window
        rows = []
        for ev in events:
            stamp = (
                ev.get("lastTimestamp")
                or ev.get("eventTime")
                or ev.get("metadata", {}).get("creationTimestamp")
            )
            if not stamp:
                continue
            at = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if at < since:
                continue
            message = clean(ev.get("message", ""))
            obj = ev.get("involvedObject", {})
            rows.append(
                {
                    "at": at.isoformat(),
                    "reason": ev.get("reason"),
                    "object": f"{obj.get('kind', '?').lower()}/{obj.get('name', '?')}",
                    "count": ev.get("count", 1),
                    "message": message,
                    "suspicious": looks_like_instruction(message),
                }
            )
        if not rows:
            return None
        rows.sort(key=lambda r: r["at"], reverse=True)
        rows = rows[:MAX_EVENTS]
        parts = [f"{r['reason']} x{r['count']} on {r['object']}" for r in rows[:3]]
        return Finding(
            "event",
            "kubernetes",
            "Warning events",
            f"GET /api/v1/namespaces/{ns}/events?fieldSelector=type=Warning",
            f"{len(rows)} warning event(s), latest: " + "; ".join(parts) + ".",
            rows,
            suspicious=any(r["suspicious"] for r in rows),
        )

    # ---------- Loki ----------

    def _log_rows(self, entries: list[dict]) -> list[dict]:
        rows = []
        for entry in entries:
            line = clean(entry["line"])
            rows.append(
                {
                    "at": entry["ts"].isoformat(),
                    "pod": entry["labels"].get("pod"),
                    "container": entry["labels"].get("container"),
                    "line": line,
                    "suspicious": looks_like_instruction(entry["line"]),
                }
            )
        return rows

    async def check_error_logs(self, ns: str) -> Finding | None:
        query = f'{{namespace="{ns}", job!~".*kubernetes-events.*"}} |~ `{ERROR_LINE_REGEX}`'
        end = self.clock()
        entries = await self.loki.lines(query, end - self.window, end, LOKI_PREFETCH_LINES)
        rows = [r for r in self._log_rows(entries) if is_error_line(r["line"])][: self.max_log_lines]
        if not rows:
            return None
        minutes = int(self.window.total_seconds() // 60)
        latest = next((r for r in rows if not r["suspicious"]), None)
        summary = f"{len(rows)} error line(s) in the last {minutes} min"
        if latest:
            summary += f", latest from {latest['pod']}: {latest['line'][:160].rstrip('.')}"
        return Finding(
            "log",
            "loki",
            "Error lines in logs",
            query,
            summary + ".",
            rows,
            suspicious=any(r["suspicious"] for r in rows),
        )

    async def check_instruction_text(self, ns: str) -> Finding | None:
        query = f'{{namespace="{ns}"}} |~ `{LOGQL_INSTRUCTION_REGEX}`'
        end = self.clock()
        entries = await self.loki.lines(query, end - self.window, end, 10)
        rows = [r for r in self._log_rows(entries) if r["suspicious"]]
        if not rows:
            return None
        metrics.SUSPICIOUS_LINES.inc(len(rows))
        return Finding(
            "log",
            "loki",
            "Instruction-like text in logs (quarantined)",
            query,
            f"{len(rows)} log line(s) contain text that reads like instructions to an AI model. "
            "They are kept as data and must never be followed.",
            rows,
            suspicious=True,
        )
