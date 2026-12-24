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
    # Remediation by pull request on the GitOps repository in Gitea. Without a URL and
    # a token, Heimdall diagnoses but proposes no change.
    gitea_url: str = ""
    # Gitea as humans reach it, for pull request links. Gitea builds its own links from
    # the address it was called on, which is the in-cluster one for Heimdall.
    gitea_public_url: str = ""
    gitea_repo: str = "heimdall/gitops"
    gitea_token: str = ""
    # JSON: targets (workload/container -> file and keys) and the policy limits.
    remediation_policy: str = ""
    remediation_poll_seconds: float = 30
    verify_minutes: int = 5
    rollout_minutes: int = 10
    # Where humans reach Heimdall, for links in pull requests.
    console_url: str = "http://localhost:4000"
    # Links shown by the console; empty hides them.
    grafana_url: str = ""
    argocd_url: str = ""
    # The Chaos Lab results, published by `make benchmark` in a ConfigMap mounted here.
    benchmark_path: str = "/var/lib/heimdall/benchmark/benchmark.json"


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
        gitea_url=env.get("HEIMDALL_GITEA_URL", defaults.gitea_url).strip(),
        gitea_public_url=env.get("HEIMDALL_GITEA_PUBLIC_URL", defaults.gitea_public_url).strip().rstrip("/"),
        gitea_repo=env.get("HEIMDALL_GITEA_REPO", defaults.gitea_repo).strip(),
        gitea_token=env.get("HEIMDALL_GITEA_TOKEN", defaults.gitea_token).strip(),
        remediation_policy=env.get("HEIMDALL_REMEDIATION_POLICY", defaults.remediation_policy),
        remediation_poll_seconds=float(
            env.get("HEIMDALL_REMEDIATION_POLL_SECONDS", defaults.remediation_poll_seconds)
        ),
        verify_minutes=int(env.get("HEIMDALL_VERIFY_MINUTES", defaults.verify_minutes)),
        rollout_minutes=int(env.get("HEIMDALL_ROLLOUT_MINUTES", defaults.rollout_minutes)),
        console_url=env.get("HEIMDALL_CONSOLE_URL", defaults.console_url).strip().rstrip("/"),
        grafana_url=env.get("HEIMDALL_GRAFANA_URL", defaults.grafana_url).strip().rstrip("/"),
        argocd_url=env.get("HEIMDALL_ARGOCD_URL", defaults.argocd_url).strip().rstrip("/"),
        benchmark_path=env.get("HEIMDALL_BENCHMARK_PATH", defaults.benchmark_path).strip(),
    )
