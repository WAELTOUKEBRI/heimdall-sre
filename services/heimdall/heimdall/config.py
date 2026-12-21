"""Settings, read once from the environment at startup."""

import os
from dataclasses import dataclass

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"
MIN_TOKEN_LENGTH = 24


@dataclass(frozen=True)
class Settings:
    webhook_token: str
    prometheus_url: str = "http://kps-prometheus.monitoring.svc.cluster.local:9090"
    loki_url: str = "http://loki-gateway.monitoring.svc.cluster.local"
    kubernetes_url: str = "https://kubernetes.default.svc"
    kubernetes_token_path: str = f"{SA_DIR}/token"
    kubernetes_ca_path: str = f"{SA_DIR}/ca.crt"
    watch_namespaces: tuple[str, ...] = ("prod",)
    db_path: str = "/data/heimdall.db"
    evidence_window_minutes: int = 15
    # While an incident is open, its evidence is collected again at this interval.
    evidence_refresh_seconds: float = 120
    evidence_refresh_for_minutes: int = 15
    http_timeout_seconds: float = 5.0
    max_log_lines: int = 20
    # Local model served by Ollama. An empty URL turns the LLM off: diagnoses then
    # come from the rules engine only.
    llm_url: str = ""
    llm_model: str = "qwen3.5:4b"
    llm_timeout_seconds: float = 120
    llm_num_ctx: int = 8192
    llm_keep_alive: str = "30m"


def load_settings(env=None) -> Settings:
    env = os.environ if env is None else env
    token = env.get("HEIMDALL_WEBHOOK_TOKEN", "")
    if len(token) < MIN_TOKEN_LENGTH:
        raise RuntimeError(f"HEIMDALL_WEBHOOK_TOKEN must be set to at least {MIN_TOKEN_LENGTH} characters")
    namespaces = tuple(
        ns.strip() for ns in env.get("HEIMDALL_WATCH_NAMESPACES", "prod").split(",") if ns.strip()
    )
    defaults = Settings(webhook_token=token)
    return Settings(
        webhook_token=token,
        prometheus_url=env.get("HEIMDALL_PROMETHEUS_URL", defaults.prometheus_url),
        loki_url=env.get("HEIMDALL_LOKI_URL", defaults.loki_url),
        kubernetes_url=env.get("HEIMDALL_KUBERNETES_URL", defaults.kubernetes_url),
        watch_namespaces=namespaces,
        db_path=env.get("HEIMDALL_DB_PATH", defaults.db_path),
        evidence_window_minutes=int(
            env.get("HEIMDALL_EVIDENCE_WINDOW_MINUTES", defaults.evidence_window_minutes)
        ),
        evidence_refresh_seconds=float(
            env.get("HEIMDALL_EVIDENCE_REFRESH_SECONDS", defaults.evidence_refresh_seconds)
        ),
        llm_url=env.get("HEIMDALL_LLM_URL", defaults.llm_url).strip(),
        llm_model=env.get("HEIMDALL_LLM_MODEL", defaults.llm_model).strip(),
        llm_timeout_seconds=float(env.get("HEIMDALL_LLM_TIMEOUT_SECONDS", defaults.llm_timeout_seconds)),
        llm_num_ctx=int(env.get("HEIMDALL_LLM_NUM_CTX", defaults.llm_num_ctx)),
        llm_keep_alive=env.get("HEIMDALL_LLM_KEEP_ALIVE", defaults.llm_keep_alive).strip(),
    )
