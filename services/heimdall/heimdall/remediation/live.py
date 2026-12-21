"""What the cluster runs right now, read with Heimdall's read-only access: the value a
change sets, whether the workload finished rolling out, and its pods' restarts."""

from heimdall.diagnosis.rules import workload_of
from heimdall.remediation.quantity import parse_cpu, parse_memory


def _container(obj: dict, name: str) -> dict:
    containers = obj.get("spec", {}).get("template", {}).get("spec", {}).get("containers", [])
    return next((c for c in containers if c.get("name") == name), {})


def live_value(kind: str, obj: dict, container: str, hpa: dict | None = None) -> str | None:
    if kind == "scale_out":
        if hpa is not None:
            return str(hpa.get("spec", {}).get("maxReplicas"))
        return str(obj.get("spec", {}).get("replicas"))
    spec = _container(obj, container)
    limits = spec.get("resources", {}).get("limits", {})
    if kind == "raise_memory_limit":
        return limits.get("memory")
    if kind == "raise_cpu_limit":
        return limits.get("cpu")
    if kind == "rollback_image":
        image = spec.get("image", "")
        return image.rsplit(":", 1)[1] if ":" in image.rsplit("/", 1)[-1] else None
    return None


def same_value(kind: str, a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return False
    try:
        if kind == "raise_memory_limit":
            return parse_memory(a) == parse_memory(b)
        if kind == "raise_cpu_limit":
            return parse_cpu(a) == parse_cpu(b)
    except ValueError:
        return False
    return str(a) == str(b)


def rolled_out(workload_kind: str, obj: dict) -> bool:
    """Every replica runs the current spec and is ready."""
    meta, spec, status = obj.get("metadata", {}), obj.get("spec", {}), obj.get("status", {})
    if status.get("observedGeneration", 0) < meta.get("generation", 0):
        return False
    replicas = spec.get("replicas", 1)
    if workload_kind == "statefulset":
        return (
            status.get("updateRevision") == status.get("currentRevision")
            and status.get("updatedReplicas", 0) == replicas
            and status.get("readyReplicas", 0) == replicas
        )
    return (
        status.get("updatedReplicas", 0) == replicas
        and status.get("availableReplicas", 0) == replicas
        and status.get("replicas", 0) == replicas
    )


def container_restarts(pods: list[dict], workload: str, container: str) -> dict[str, dict]:
    """pod name -> {restarts, ready, last_reason} for the container in the workload's pods."""
    found = {}
    for pod in pods:
        name = pod.get("metadata", {}).get("name", "")
        if workload_of(name) != workload:
            continue
        for cs in pod.get("status", {}).get("containerStatuses", []):
            if cs.get("name") == container:
                terminated = cs.get("lastState", {}).get("terminated") or {}
                found[name] = {
                    "restarts": cs.get("restartCount", 0),
                    "ready": bool(cs.get("ready")),
                    "last_reason": terminated.get("reason"),
                }
    return found
