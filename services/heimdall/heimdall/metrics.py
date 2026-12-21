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
DIAGNOSES = Counter(
    "heimdall_diagnoses_total",
    "Diagnoses stored on incidents, by source (llm, or rules when the LLM was down or refused).",
    ["source"],
    registry=registry,
)
LLM_REQUESTS = Counter(
    "heimdall_llm_requests_total",
    "Calls to the LLM, by outcome (accepted, rejected by the checks, error).",
    ["outcome"],
    registry=registry,
)
LLM_SECONDS = Histogram(
    "heimdall_llm_request_seconds",
    "Time the LLM takes to answer, model loading included.",
    buckets=(1, 2, 5, 10, 20, 40, 80, 160),
    registry=registry,
)
LLM_TOKENS = Counter(
    "heimdall_llm_tokens_total", "Tokens read and written by the LLM, by kind.", ["kind"], registry=registry
)
RULES_AGREEMENT = Counter(
    "heimdall_diagnosis_rules_agreement_total",
    "LLM diagnoses cross-checked by the rules engine: yes, no, or no_rule (no rule matched).",
    ["agree"],
    registry=registry,
)
REMEDIATIONS = Counter(
    "heimdall_remediations_total",
    "Remediation steps, by event (proposed, skipped, error, merged, declined, applied, verified, "
    "not_fixed, rollout_failed, reverted).",
    ["event"],
    registry=registry,
)
