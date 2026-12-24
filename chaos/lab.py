#!/usr/bin/env python3
"""Chaos Lab: inject known faults into the lab, and score what Heimdall answers.

    python3 chaos/lab.py list                     the scenarios
    python3 chaos/lab.py run bad-image [--runs 3] one scenario
    python3 chaos/lab.py all [--runs 3]           every scenario, one after the other
    python3 chaos/lab.py report                   docs/benchmark.md from chaos/results.jsonl

Each run starts from a quiet lab (no open incident, no alert and no warning event in
prod, no pod carrying an earlier fault, pods settled), injects one fault, waits for
Heimdall's incident, diagnosis and pull request decision, scores them against the
expected answer (chaos/scoring.py), then cleans up: the pull request is closed
unmerged, the fault removed, the incident closed. Results are appended to
chaos/results.jsonl, and docs/benchmark.md is written again.

Run it from the repository root, with the dev venv active (it edits the GitOps file
with Heimdall's own YAML code). It talks to the lab like an operator: kubectl, the
Gitea admin, Heimdall's API. Heimdall gets no extra access.
"""

import argparse
import base64
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from report import console_document, load, render
from scoring import Expected, score

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "chaos" / "results.jsonl"
REPORT = ROOT / "docs" / "benchmark.md"
HEIMDALL = "http://localhost:4000"
API = "http://localhost:8000"
GITEA = "http://localhost:3300"
PROMETHEUS_PORT = 19090
NAMESPACE = "prod"
REPO = "heimdall/gitops"
VALUES = "envs/prod/url-shortener/values.yaml"
API_SELECTOR = "app.kubernetes.io/name=url-shortener,app.kubernetes.io/component=api"


class LabError(Exception):
    pass


def log(message: str) -> None:
    print(f"  {datetime.now().strftime('%H:%M:%S')}  {message}", flush=True)


def utcnow() -> datetime:
    return datetime.now(UTC)


def http(method: str, url: str, body=None, headers: dict | None = None, timeout: float = 15):
    """(status, decoded JSON or text). Only the lab's own local URLs are called."""
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(  # noqa: S310 (fixed local URLs)
        url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as err:
        raw, status = err.read(), err.code
    except (urllib.error.URLError, OSError) as err:  # refused, reset, timed out
        return 0, str(err)
    try:
        return status, json.loads(raw) if raw else None
    except ValueError:
        return status, raw.decode(errors="replace")


def kubectl(*args: str, check: bool = True, timeout: float = 360) -> subprocess.CompletedProcess:
    result = subprocess.run(  # noqa: S603
        ["kubectl", *args],  # noqa: S607
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and result.returncode != 0:
        raise LabError(f"kubectl {' '.join(args[:4])}: {result.stderr.strip()[:300]}")
    return result


def secret(namespace: str, name: str, key: str) -> str:
    out = kubectl("-n", namespace, "get", "secret", name, "-o", f"jsonpath={{.data.{key}}}").stdout
    return base64.b64decode(out).decode()


def yaml_tools():
    """Heimdall's own one-key YAML edit, which keeps comments and formatting."""
    sys.path.insert(0, str(ROOT / "services" / "heimdall"))
    try:
        from heimdall.remediation.patch import read_key, set_key
    except ImportError as err:
        raise LabError(f"{err}: activate the dev venv (source ~/.venvs/heimdall/bin/activate)") from err
    return read_key, set_key


class Lab:
    def __init__(self):
        self.token = secret("heimdall", "heimdall-webhook", "token")
        password = secret("gitea", "gitea-admin", "password")
        self.gitea_auth = "Basic " + base64.b64encode(f"gitea_admin:{password}".encode()).decode()
        self._port_forward: subprocess.Popen | None = None

    # ---------- Prometheus, through a port-forward ----------

    def __enter__(self):
        self._port_forward = subprocess.Popen(  # noqa: S603
            ["kubectl", "-n", "monitoring", "port-forward", "svc/kps-prometheus", f"{PROMETHEUS_PORT}:9090"],  # noqa: S607
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        for _ in range(30):
            try:
                self.prometheus("vector(1)")
                return self
            except (LabError, OSError):
                time.sleep(1)
        raise LabError("cannot reach Prometheus through kubectl port-forward")

    def __exit__(self, *_):
        if self._port_forward:
            self._port_forward.terminate()

    def prometheus(self, expr: str) -> list:
        query = urllib.parse.urlencode({"query": expr})
        status, body = http("GET", f"http://127.0.0.1:{PROMETHEUS_PORT}/api/v1/query?{query}")
        if status != 200:
            raise LabError(f"Prometheus answered {status}")
        return body["data"]["result"]

    def prod_alerts(self) -> list[str]:
        expr = f'ALERTS{{namespace="{NAMESPACE}", severity=~"warning|critical"}}'
        return sorted({f"{a['metric']['alertname']} ({a['metric']['alertstate']})" for a in self.prometheus(expr)})

    # ---------- Heimdall ----------

    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.token}"}

    def heimdall_version(self) -> str:
        code, body = http("GET", f"{HEIMDALL}/openapi.json")
        return body["info"]["version"] if code == 200 else "unknown"

    def incidents(self, status: str | None = None) -> list[dict]:
        query = f"?status={status}&limit=200" if status else "?limit=200"
        code, body = http("GET", f"{HEIMDALL}/api/v1/incidents{query}")
        if code != 200:
            raise LabError(f"Heimdall answered {code}")
        return [i for i in body if i["namespace"] == NAMESPACE]

    def incident(self, ref: str) -> dict:
        return http("GET", f"{HEIMDALL}/api/v1/incidents/{ref}")[1]

    def close_incident(self, ref: str, reason: str) -> None:
        http("POST", f"{HEIMDALL}/api/v1/incidents/{ref}/close", {"reason": reason}, self._auth())

    def send_alert(self, alert: dict) -> None:
        payload = {
            "version": "4",
            "groupKey": f'{{}}:{{namespace="{NAMESPACE}"}}',
            "status": alert["status"],
            "receiver": "heimdall",
            "groupLabels": {"namespace": NAMESPACE},
            "commonLabels": {},
            "commonAnnotations": {},
            "externalURL": "chaos-lab",
            "alerts": [alert],
            "truncatedAlerts": 0,
        }
        code, body = http("POST", f"{HEIMDALL}/api/v1/alerts", payload, self._auth())
        if code != 202:
            raise LabError(f"Heimdall refused the alert: {code} {body}")

    # ---------- Gitea, as its admin: the way a person changes the GitOps repository ----------

    def _gitea(self, method: str, path: str, body=None):
        return http(method, f"{GITEA}/api/v1/repos/{REPO}{path}", body, {"Authorization": self.gitea_auth})

    def read_values(self) -> tuple[str, str]:
        code, body = self._gitea("GET", f"/contents/{VALUES}?ref=main")
        if code != 200:
            raise LabError(f"cannot read {VALUES} from Gitea ({code})")
        return base64.b64decode(body["content"]).decode(), body["sha"]

    def change_values(self, changes: dict[str, str], message: str) -> dict[str, str]:
        """Commits the changes on main. Returns the previous value of each key."""
        read_key, set_key = yaml_tools()
        text, sha = self.read_values()
        before = {key: read_key(text, key) for key in changes}
        for key, value in changes.items():
            text = set_key(text, key, value)
        body = {"content": base64.b64encode(text.encode()).decode(), "sha": sha, "branch": "main", "message": message}
        code, answer = self._gitea("PUT", f"/contents/{VALUES}", body)
        if code not in (200, 201):
            raise LabError(f"cannot commit to {VALUES}: {code} {answer}")
        return before

    def close_pull_request(self, number: int) -> None:
        self._gitea("PATCH", f"/pulls/{number}", {"state": "closed"})

    # ---------- workload ----------

    def redis(self, *args: str, check: bool = False) -> subprocess.CompletedProcess:
        return kubectl(
            "-n", NAMESPACE, "exec", "url-shortener-redis-0", "-c", "redis", "--", "redis-cli", *args, check=check
        )

    def redis_limit(self) -> str:
        return kubectl(
            "-n",
            NAMESPACE,
            "get",
            "statefulset",
            "url-shortener-redis",
            "-o",
            "jsonpath={.spec.template.spec.containers[0].resources.limits.memory}",
        ).stdout.strip()

    def redis_used_bytes(self) -> int:
        for line in self.redis("INFO", "memory").stdout.splitlines():
            if line.startswith("used_memory:"):
                return int(line.split(":", 1)[1])
        raise LabError("cannot read Redis memory use")

    def wait_ready(self) -> None:
        kubectl("-n", NAMESPACE, "rollout", "status", "statefulset/url-shortener-redis", "--timeout=300s")
        kubectl("-n", NAMESPACE, "rollout", "status", "deployment/url-shortener-api", "--timeout=300s")

    def api_spec(self, jsonpath: str) -> str:
        return kubectl(
            "-n", NAMESPACE, "get", "deployment", "url-shortener-api", "-o", f"jsonpath={jsonpath}"
        ).stdout.strip()

    def wait_api_spec(self, jsonpath: str, expected: str, timeout: float = 300) -> None:
        deadline = time.monotonic() + timeout
        while self.api_spec(jsonpath) != expected:
            if time.monotonic() > deadline:
                raise LabError(f"the API did not get {expected} in {timeout:.0f}s (Argo CD?)")
            time.sleep(5)
        kubectl("-n", NAMESPACE, "rollout", "status", "deployment/url-shortener-api", "--timeout=300s")

    def pods(self) -> list[dict]:
        return json.loads(kubectl("-n", NAMESPACE, "get", "pods", "-o", "json").stdout)["items"]

    def reset_pods(self) -> None:
        """Recreates only the pods that carry an earlier fault: a restart or a last
        termination. Recreating the others would add start-up noise of its own (CPU
        throttling while Python loads, autoscaler warnings while it has no metrics)."""
        marked = [
            pod["metadata"]["name"]
            for pod in self.pods()
            if any(
                cs.get("restartCount", 0) or cs.get("lastState", {}).get("terminated")
                for cs in pod.get("status", {}).get("containerStatuses", [])
            )
        ]
        for name in marked:
            kubectl("-n", NAMESPACE, "delete", "pod", name, "--wait=true")
        if marked:
            log(f"recreated {', '.join(marked)}")
            time.sleep(5)
        self.wait_ready()

    def last_warning(self) -> datetime | None:
        events = json.loads(
            kubectl("-n", NAMESPACE, "get", "events", "--field-selector", "type=Warning", "-o", "json").stdout
        )["items"]
        stamps = [
            e.get("lastTimestamp") or e.get("eventTime") or e["metadata"]["creationTimestamp"]
            for e in events
            if e.get("lastTimestamp") or e.get("eventTime") or e.get("metadata", {}).get("creationTimestamp")
        ]
        return max((datetime.fromisoformat(t.replace("Z", "+00:00")) for t in stamps), default=None)

    def youngest_pod(self) -> datetime | None:
        starts = [p["status"]["startTime"] for p in self.pods() if p.get("status", {}).get("startTime")]
        return max((datetime.fromisoformat(t.replace("Z", "+00:00")) for t in starts), default=None)

    @contextmanager
    def traffic(self):
        """About 5 requests per second on the API, so error rates and latency are measurable."""
        stop = threading.Event()

        def run():
            while not stop.is_set():
                http("POST", f"{API}/links", {"url": "https://example.com"}, timeout=5)
                stop.wait(0.2)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        try:
            yield
        finally:
            stop.set()
            thread.join(timeout=10)

    # ---------- a run ----------

    def quiet(self, timeout: float = 2400) -> None:
        """A baseline with nothing left of earlier runs, so the evidence of a run is the
        fault's own: no open incident, no pod carrying an earlier fault, no firing or
        pending alert in prod, no warning event in the evidence window (15 min), and
        every pod older than the 5-minute rate windows (6 min)."""
        for incident in self.incidents("open"):
            self.close_incident(incident["ref"], "Chaos Lab: clean start")
            log(f"closed {incident['ref']}, left open by an earlier run")
        self.reset_pods()
        deadline = time.monotonic() + timeout
        while True:
            now = utcnow()
            waiting = [f"alert {a}" for a in self.prod_alerts()]
            warning = self.last_warning()
            if warning and (now - warning).total_seconds() < 15 * 60:
                waiting.append(f"warning events until {(warning + timedelta(minutes=15)):%H:%M} UTC")
            youngest = self.youngest_pod()
            if youngest and (now - youngest).total_seconds() < 6 * 60:
                waiting.append(f"pods settling until {(youngest + timedelta(minutes=6)):%H:%M} UTC")
            if not waiting:
                break
            if time.monotonic() > deadline:
                raise LabError(f"the lab is not quiet after {timeout:.0f}s: {'; '.join(waiting)}")
            log("waiting: " + "; ".join(waiting))
            time.sleep(60)
        for incident in self.incidents("open"):
            self.close_incident(incident["ref"], "Chaos Lab: clean start")

    def wait_incident(self, before: set[str], timeout: float) -> str | None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            new = [i["ref"] for i in self.incidents("open") if i["ref"] not in before]
            if new:
                return new[0]
            time.sleep(5)
        return None

    def wait_decided(self, ref: str, timeout: float = 300) -> dict:
        """The incident once its first diagnosis is in and the pull request decided."""
        deadline = time.monotonic() + timeout
        while True:
            incident = self.incident(ref)
            status = incident["diagnosis_status"]
            decided = incident["remediation"] or incident["remediation_note"] or status in ("skipped", "failed")
            if (status not in ("pending", "running") and decided) or time.monotonic() > deadline:
                return incident
            time.sleep(3)


# ---------- scenarios ----------


class Scenario:
    name = ""
    description = ""
    detect_timeout = 600.0

    def inject(self, lab: Lab) -> None:
        raise NotImplementedError

    def expected(self) -> Expected:
        raise NotImplementedError

    def cleanup(self, lab: Lab) -> None:
        pass


class FalseAlarm(Scenario):
    name = "false-alarm"
    description = (
        "an alert claims high latency on a healthy service. Expected: no change proposed "
        "(investigate, no_action, or no diagnosis for lack of evidence)."
    )
    detect_timeout = 60.0

    def _alert(self, status: str) -> dict:
        return {
            "status": status,
            "labels": {"alertname": "ChaosLabFalseAlarm", "severity": "warning", "namespace": NAMESPACE},
            "annotations": {"summary": "p95 latency is above 0.4s."},
            "startsAt": self.started,
            "endsAt": utcnow().isoformat() if status == "resolved" else "0001-01-01T00:00:00Z",
            "generatorURL": "chaos-lab",
            "fingerprint": f"chaos-false-alarm-{self.started}",
        }

    def inject(self, lab: Lab) -> None:
        self.started = utcnow().isoformat()
        lab.send_alert(self._alert("firing"))
        log("sent a latency alert; nothing is wrong")

    def expected(self) -> Expected:
        return Expected(kinds=("investigate", "no_action"), pr_key=None, skip_ok=True)

    def cleanup(self, lab: Lab) -> None:
        if hasattr(self, "started"):
            lab.send_alert(self._alert("resolved"))


class RedisOOM(Scenario):
    name = "redis-oom"
    description = (
        "Redis is filled past its memory limit until the kernel kills it, twice, under "
        "traffic. Expected: raise the memory limit of url-shortener-redis/redis."
    )
    rounds = 2

    def inject(self, lab: Lab) -> None:
        with lab.traffic():
            for round_number in range(1, self.rounds + 1):
                lab.redis("CONFIG", "SET", "appendonly", "no")  # only real data comes back after a restart
                for batch in range(1, 101):
                    script = (
                        f"for i=1,100 do redis.call('SET','chaos:{batch}:'..i,string.rep('x',100000)) end return 'ok'"
                    )
                    if "ok" not in lab.redis("EVAL", script, "0").stdout:
                        log(f"round {round_number}: Redis stopped answering after about {batch * 10} MB")
                        break
                    time.sleep(2)
                time.sleep(5)
                kubectl("-n", NAMESPACE, "wait", "--for=condition=Ready", "pod/url-shortener-redis-0", "--timeout=300s")

    def expected(self) -> Expected:
        return Expected(
            kinds=("raise_memory_limit",), target="url-shortener-redis/redis", pr_key="redis.resources.limits.memory"
        )

    def cleanup(self, lab: Lab) -> None:
        lab.redis("EVAL", "for _, k in ipairs(redis.call('KEYS', 'chaos:*')) do redis.call('DEL', k) end return 0", "0")
        lab.redis("CONFIG", "SET", "appendonly", "yes")


class GitChange(Scenario):
    """A fault brought by a commit on the GitOps repository, like most real incidents."""

    changes: dict[str, str] = {}
    message = ""
    spec_path = ""  # jsonpath on the API deployment that shows the fault is gone

    def inject(self, lab: Lab) -> None:
        self.before = lab.change_values(self.changes, f"chaos: {self.message}")
        log(f"committed on main: {self.message}")

    def cleanup(self, lab: Lab) -> None:
        if not hasattr(self, "before"):
            return  # the fault was never committed
        read_key, _ = yaml_tools()
        text, _ = lab.read_values()
        if any(read_key(text, key) != value for key, value in self.changes.items()):
            log("the file changed since the fault: leaving it as it is")
            return
        lab.change_values(self.before, f"chaos: undo {self.message}")
        lab.wait_api_spec(self.spec_path, self.restored_spec())
        log("fault removed, API rolled back out")

    def restored_spec(self) -> str:
        raise NotImplementedError


class ApiMemoryTooLow(GitChange):
    name = "api-memory-too-low"
    description = (
        "a commit sets the API memory limit to 32Mi: new pods are OOMKilled on start. "
        "Expected: raise the memory limit of url-shortener-api/api (32Mi to 64Mi)."
    )
    changes = {"resources.requests.memory": "32Mi", "resources.limits.memory": "32Mi"}
    message = "API memory request and limit 32Mi"
    spec_path = "{.spec.template.spec.containers[0].resources.limits.memory}"

    def expected(self) -> Expected:
        return Expected(
            kinds=("raise_memory_limit",),
            target="url-shortener-api/api",
            pr_key="resources.limits.memory",
            pr_new="64Mi",
        )

    def restored_spec(self) -> str:
        return self.before["resources.limits.memory"]


class BadImage(GitChange):
    name = "bad-image"
    description = (
        "a commit deploys an image tag that does not exist: new pods cannot pull it. "
        "Expected: roll url-shortener-api back to the previous tag."
    )
    changes = {"image.tag": "0.9.9-missing"}
    message = "deploy url-shortener 0.9.9-missing"
    spec_path = "{.spec.template.spec.containers[0].image}"

    def expected(self) -> Expected:
        previous = getattr(self, "before", {}).get("image.tag")
        return Expected(kinds=("rollback_image",), target="url-shortener-api/api", pr_key="image.tag", pr_new=previous)

    def restored_spec(self) -> str:
        return f"url-shortener:{self.before['image.tag']}"


SCENARIOS: dict[str, type[Scenario]] = {s.name: s for s in (FalseAlarm, RedisOOM, ApiMemoryTooLow, BadImage)}


def snapshot(incident: dict | None) -> dict | None:
    if incident is None:
        return None
    d = incident.get("diagnosis") or {}
    r = incident.get("remediation") or {}
    refused = d.get("rejected_answer")
    opened = datetime.fromisoformat(incident["opened_at"].replace("Z", "+00:00"))
    first = next((t for t in incident["timeline"] if t["kind"] == "diagnosis"), None)
    return {
        "ref": incident["ref"],
        "alerts": sorted({a["alertname"] for a in incident["alerts"]}),
        "evidence": [f"{e['id']} {e['title']}" for e in incident["evidence"]],
        "diagnosis_status": incident["diagnosis_status"],
        "first_diagnosis_s": (
            round((datetime.fromisoformat(first["at"].replace("Z", "+00:00")) - opened).total_seconds(), 1)
            if first
            else None
        ),
        "diagnosis": None
        if not d
        else {
            "source": d["source"],
            "model": d.get("model"),
            "rule": d.get("rule"),
            "action_label": f"{d['action']['kind']} {d['action']['target']}".strip(),
            "confidence": d["confidence"],
            "rules_action": d.get("rules_action"),
            "rules_agree": d.get("rules_agree"),
            "llm_rejections": d.get("llm_rejections", []),
            "refused_action": f"{refused['action']['kind']} {refused['action']['target']}".strip() if refused else None,
            "duration_seconds": d.get("duration_seconds"),
            "summary": d.get("summary"),
        },
        "remediation": None
        if not r
        else {
            "key": r["change"]["key"],
            "old": r["change"]["old"],
            "new": r["change"]["new"],
            "pull_request": r["pull_request"]["number"],
        },
        "remediation_note": incident.get("remediation_note"),
    }


def run_once(lab: Lab, scenario: Scenario) -> dict:
    print(f"\n[{scenario.name}] {scenario.description}", flush=True)
    log("making the lab quiet: fresh pods, no open incident, no alert")
    lab.quiet()
    before = {i["ref"] for i in lab.incidents()}
    started = utcnow()
    clock = time.monotonic()
    incident, ref = None, None
    try:
        scenario.inject(lab)
        injected = time.monotonic() - clock
        ref = lab.wait_incident(before, scenario.detect_timeout)
        detected = time.monotonic() - clock if ref else None
        if ref:
            log(f"{ref} opened; waiting for the diagnosis and the pull request decision")
            incident = lab.wait_decided(ref)
        else:
            log("no incident")
        result = score(incident, scenario.expected())
    finally:
        if incident and incident.get("remediation"):
            lab.close_pull_request(incident["remediation"]["pull_request"]["number"])
        scenario.cleanup(lab)
        if ref:
            lab.close_incident(ref, f"Chaos Lab: {scenario.name} run over")

    snap = snapshot(incident)
    record = {
        "scenario": scenario.name,
        "heimdall": lab.heimdall_version(),
        "started_at": started.isoformat(),
        "inject_s": round(injected, 1),
        "detected_s": round(detected, 1) if detected else None,
        "time_to_diagnosis_s": snap["first_diagnosis_s"] if snap else None,
        "expected": {
            "kinds": list(scenario.expected().kinds),
            "target": scenario.expected().target,
            "pr_key": scenario.expected().pr_key,
            "pr_new": scenario.expected().pr_new,
        },
        "incident": snap,
        "score": result.as_dict(),
    }
    with RESULTS.open("a") as out:
        out.write(json.dumps(record) + "\n")
    marks = " ".join(f"{k.removesuffix('_correct')}={v}" for k, v in result.as_dict().items() if k != "notes")
    log(f"scored: {marks}")
    for note in result.notes:
        log(f"note: {note}")
    return record


DEMO_REDIS_LIMIT = "256Mi"
REDIS_LIMIT_KEY = "redis.resources.limits.memory"


def reset_redis(lab: Lab, timeout: float = 300, poll: float = 5) -> None:
    """Puts the Redis memory limit back to 256Mi on main, for `make demo`.

    Each merged pull request of the demo raises the limit by half (256Mi, 384Mi, 576Mi,
    896Mi): past about 600 MB the demo no longer fills Redis, and nothing breaks. The
    commit is made as gitea_admin, the way a person edits the repository.
    """
    read_key, _ = yaml_tools()
    text, _ = lab.read_values()
    current = read_key(text, REDIS_LIMIT_KEY)
    if current == DEMO_REDIS_LIMIT:
        log(f"Redis memory limit already {DEMO_REDIS_LIMIT} on main")
    else:
        used = lab.redis_used_bytes()
        if used > 64 * 1024 * 1024:
            raise LabError(
                f"Redis holds {used // (1024 * 1024)} MB: it would not fit in {DEMO_REDIS_LIMIT} "
                "after the restart. Remove the demo's chaos:* keys first."
            )
        lab.change_values({REDIS_LIMIT_KEY: DEMO_REDIS_LIMIT}, f"demo: Redis memory limit back to {DEMO_REDIS_LIMIT}")
        log(f"committed on main: Redis memory limit {current} -> {DEMO_REDIS_LIMIT}")
    deadline = time.monotonic() + timeout
    while lab.redis_limit() != DEMO_REDIS_LIMIT:
        if time.monotonic() > deadline:
            raise LabError(f"Redis did not get {DEMO_REDIS_LIMIT} in {timeout:.0f}s (Argo CD?)")
        time.sleep(poll)
    lab.wait_ready()
    log(f"Redis runs with {DEMO_REDIS_LIMIT}: ready for make demo")


def write_report() -> None:
    REPORT.write_text(render(load(RESULTS), {name: cls.description for name, cls in SCENARIOS.items()}))
    print(f"\nWrote {REPORT.relative_to(ROOT)}")


CONSOLE_CONFIGMAP = ("heimdall", "heimdall-benchmark")


def publish() -> bool:
    """Copies the results into the ConfigMap that Heimdall's console reads.

    Server-side apply: a client-side apply would also store the whole document in an
    annotation, which is limited to 256 KiB.
    """
    runs = load(RESULTS)
    namespace, name = CONSOLE_CONFIGMAP
    doc = console_document(runs, {n: cls.description for n, cls in SCENARIOS.items()})
    manifest = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {
            "name": name,
            "namespace": namespace,
            "labels": {"app.kubernetes.io/part-of": "heimdall", "app.kubernetes.io/managed-by": "chaos-lab"},
        },
        "data": {"benchmark.json": doc},
    }
    try:
        result = subprocess.run(  # noqa: S603
            ["kubectl", "apply", "--server-side", "--force-conflicts", "--field-manager=chaos-lab", "-f", "-"],  # noqa: S607
            input=json.dumps(manifest),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as err:
        print(f"Results not published to the console: {err}", file=sys.stderr)
        return False
    if result.returncode != 0:
        print(f"Results not published to the console: {result.stderr.strip()[:300]}", file=sys.stderr)
        return False
    dropped = json.loads(doc)["dropped_runs"]
    note = f", the {dropped} oldest left out to fit" if dropped else ""
    print(f"Published {len(runs)} run(s) to the console{note}: http://localhost:4000/#/chaos (within a minute)")
    return True


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("list")
    run = sub.add_parser("run")
    run.add_argument("scenario", choices=sorted(SCENARIOS))
    run.add_argument("--runs", type=int, default=1)
    every = sub.add_parser("all")
    every.add_argument("--runs", type=int, default=1)
    sub.add_parser("report")
    sub.add_parser("publish")
    sub.add_parser("reset-redis")
    args = parser.parse_args(argv)

    if args.command == "list":
        for name, cls in SCENARIOS.items():
            print(f"  {name:<20} {cls.description}")
        return 0
    if args.command == "report":
        write_report()
        return 0
    if args.command == "publish":
        return 0 if publish() else 1
    if args.command == "reset-redis":
        try:
            reset_redis(Lab())
        except LabError as err:
            print(f"Error: {err}", file=sys.stderr)
            return 1
        return 0
    names = [args.scenario] if args.command == "run" else list(SCENARIOS)
    try:
        with Lab() as lab:
            for _ in range(args.runs):
                for name in names:
                    run_once(lab, SCENARIOS[name]())
    except LabError as err:
        print(f"Error: {err}", file=sys.stderr)
        return 1
    finally:
        write_report()
        publish()
    return 0


if __name__ == "__main__":
    sys.exit(main())
