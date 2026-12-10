"""Heimdall's own metrics: the agent is observed like any other service."""

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

registry = CollectorRegistry()

ALERTS_RECEIVED = Counter(
    "heimdall_alerts_received_total",
    "Alerts received from Alertmanager, by outcome (accepted, ignored_severity, ignored_namespace).",
    ["outcome"],
    registry=registry,
)
WEBHOOK_REJECTED = Counter(
    "heimdall_webhook_rejected_total",
    "Webhook calls refused because the bearer token was missing or wrong.",
    registry=registry,
)
INCIDENTS_OPENED = Counter("heimdall_incidents_opened_total", "Incidents opened.", registry=registry)
INCIDENTS_OPEN = Gauge("heimdall_incidents_open", "Incidents currently open.", registry=registry)
COLLECTION_SECONDS = Histogram(
    "heimdall_evidence_collection_seconds",
    "Time to run every evidence check for an incident.",
    buckets=(0.25, 0.5, 1, 2, 4, 8, 16, 32),
    registry=registry,
)
EVIDENCE_ITEMS = Counter(
    "heimdall_evidence_items_total", "Evidence items collected, by kind.", ["kind"], registry=registry
)
SOURCE_ERRORS = Counter(
    "heimdall_evidence_source_errors_total",
    "Evidence checks that failed, by source (prometheus, loki, kubernetes, internal).",
    ["source"],
    registry=registry,
)
SUSPICIOUS_LINES = Counter(
    "heimdall_suspicious_log_lines_total",
    "Log lines quarantined because they read like instructions to an AI model.",
    registry=registry,
)
