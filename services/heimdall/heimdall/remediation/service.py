"""From a diagnosis to a pull request, and from a merge to a verdict.

propose(): the policy decides whether the diagnosis may become a change, and what the
change is; the file is edited on a new branch and a pull request opened. Heimdall
cannot merge it.

follow(): called every few seconds for each active remediation. It reads Gitea (merged?
closed?), then the cluster with read-only access (is the new value live? did the
rollout complete? did the container restart since?) and moves the remediation on:

    proposed -> merged -> applied -> verified | not_fixed
    merged -> rollout_failed -> revert_proposed -> reverted
    proposed -> declined
Every step is noted on the incident timeline, and verdicts on the pull request.
"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from heimdall import metrics
from heimdall.evidence.clients import KubernetesClient, SourceError
from heimdall.models import Incident
from heimdall.remediation.gitea import GiteaClient, GiteaError
from heimdall.remediation.live import container_restarts, live_value, rolled_out, same_value
from heimdall.remediation.models import Change, PullRequest, Remediation
from heimdall.remediation.patch import read_key, set_key, unified_diff
from heimdall.remediation.policy import Policy, PolicyRefusal, new_value, refusal
from heimdall.remediation.text import describe_change, pull_request_body, revert_body


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _parse_time(text: str | None) -> datetime | None:
    return datetime.fromisoformat(text.replace("Z", "+00:00")) if text else None


class Remediator:
    def __init__(
        self,
        gitea: GiteaClient,
        kubernetes: KubernetesClient,
        policy: Policy,
        clock: Callable[[], datetime] = _utcnow,
        verify_minutes: int = 5,
        rollout_minutes: int = 10,
        console_url: str = "http://localhost:4000",
    ):
        self.gitea = gitea
        self.kubernetes = kubernetes
        self.policy = policy
        self.clock = clock
        self.verify = timedelta(minutes=verify_minutes)
        self.rollout_timeout = timedelta(minutes=rollout_minutes)
        self.console_url = console_url

    # ---------- proposal ----------

    async def propose(self, incident: Incident) -> Remediation:
        """Opens the pull request. Raises PolicyRefusal (not allowed) or GiteaError."""
        reason = refusal(incident.diagnosis, self.policy)
        if reason:
            raise PolicyRefusal(reason)
        action = incident.diagnosis.action
        name, target = self.policy.target_for(action.target)
        workload, _, container = name.partition("/")
        key = target.paths[action.kind]

        text, blob = await self.gitea.read_file(target.file)
        old = read_key(text, key)
        previous = (
            await self._previous_value(target.file, key, old) if action.kind == "rollback_image" else None
        )
        new, rule = new_value(action.kind, old, self.policy, previous)
        updated = set_key(text, key, new)
        diff = unified_diff(target.file, text, updated)
        change_text = describe_change(action.kind, name, old, new)

        now = self.clock()
        branch = f"heimdall/{incident.ref.lower()}-{action.kind.replace('_', '-')}-{now:%H%M%S}"
        await self.gitea.commit_on_new_branch(
            target.file, updated, blob, branch, f"{incident.ref}: {change_text}\n\nProposed by Heimdall."
        )
        body = pull_request_body(
            incident,
            change_text,
            target.file,
            key,
            rule,
            diff,
            int(self.verify.total_seconds() // 60),
            int(self.rollout_timeout.total_seconds() // 60),
            self.console_url,
        )
        pr = await self.gitea.open_pull_request(branch, f"{incident.ref}: {change_text}", body)
        metrics.REMEDIATIONS.labels("proposed").inc()
        return Remediation(
            kind=action.kind,
            target=name,
            workload=workload,
            container=container,
            change=Change(file=target.file, key=key, old=old, new=new, diff=diff),
            rationale=rule,
            pull_request=PullRequest(number=pr["number"], url=self.gitea.pull_request_url(pr), branch=branch),
            proposed_at=now,
        )

    async def _previous_value(self, path: str, key: str, current: str) -> str | None:
        for sha in await self.gitea.file_history(path):
            text, _ = await self.gitea.read_file(path, ref=sha)
            try:
                value = read_key(text, key)
            except PolicyRefusal:
                continue
            if value != current:
                return value
        return None

    # ---------- after the pull request ----------

    async def follow(self, rem: Remediation, namespace: str) -> list[str]:
        """Moves the remediation on as far as the facts allow. Returns timeline messages."""
        step = {
            "proposed": self._check_merge,
            "merged": self._check_applied,
            "applied": self._check_symptom,
            "revert_proposed": self._check_revert,
        }.get(rem.status)
        if step is None:
            return []
        return await step(rem, namespace)

    async def _check_merge(self, rem: Remediation, _namespace: str) -> list[str]:
        pr = await self.gitea.pull_request(rem.pull_request.number)
        number = rem.pull_request.number
        if pr.get("merged"):
            rem.status = "merged"
            rem.merged_at = _parse_time(pr.get("merged_at")) or self.clock()
            rem.merged_by = (pr.get("merged_by") or {}).get("login")
            metrics.REMEDIATIONS.labels("merged").inc()
            by = f" by {rem.merged_by}" if rem.merged_by else ""
            return [f"PR #{number} merged{by}: waiting for Argo CD to apply it"]
        if pr.get("state") == "closed":
            rem.status = "declined"
            rem.concluded_at = self.clock()
            rem.verdict = "The pull request was closed without merging: the change was declined."
            metrics.REMEDIATIONS.labels("declined").inc()
            return [f"PR #{number} closed without merging: change declined"]
        return []

    async def _check_applied(self, rem: Remediation, namespace: str) -> list[str]:
        found = await self.kubernetes.workload(namespace, rem.workload)
        if found is None:
            return []
        kind, obj = found
        hpa = await self.kubernetes.hpa(namespace, rem.workload) if rem.kind == "scale_out" else None
        value = live_value(rem.kind, obj, rem.container, hpa)
        if not same_value(rem.kind, value, rem.change.new):
            return []  # Argo CD has not synced the merge yet
        now = self.clock()
        if rem.kind == "scale_out" or rolled_out(kind, obj):
            pods = container_restarts(await self.kubernetes.pods(namespace), rem.workload, rem.container)
            rem.baseline_restarts = {pod: info["restarts"] for pod, info in pods.items()}
            rem.status = "applied"
            rem.applied_at = now
            metrics.REMEDIATIONS.labels("applied").inc()
            minutes = int(self.verify.total_seconds() // 60)
            return [
                f"Change live: {rem.change.key} is {rem.change.new} on {rem.workload}, rollout complete. "
                f"Watching {rem.target} for {minutes} min"
            ]
        if rem.merged_at and now - rem.merged_at > self.rollout_timeout:
            return await self._revert(rem, namespace)
        return []

    async def _check_symptom(self, rem: Remediation, namespace: str) -> list[str]:
        pods = container_restarts(await self.kubernetes.pods(namespace), rem.workload, rem.container)
        restarts = sum(
            max(0, info["restarts"] - rem.baseline_restarts.get(pod, 0)) for pod, info in pods.items()
        )
        now = self.clock()
        if restarts:
            reasons = sorted({info["last_reason"] for info in pods.values() if info["last_reason"]})
            why = f" ({', '.join(reasons)})" if reasons else ""
            rem.status = "not_fixed"
            rem.concluded_at = now
            rem.verdict = (
                f"Not fixed: {rem.target} restarted {restarts} time(s){why} after the change. "
                "The new value is not enough, or the cause is elsewhere: a human should look."
            )
            metrics.REMEDIATIONS.labels("not_fixed").inc()
            await self._comment(rem.pull_request.number, rem.verdict)
            return [rem.verdict]
        if rem.applied_at and now - rem.applied_at >= self.verify:
            if not pods or not all(info["ready"] for info in pods.values()):
                return []  # wait until the pods are back and ready before concluding
            minutes = int(self.verify.total_seconds() // 60)
            rem.status = "verified"
            rem.concluded_at = now
            rem.verdict = f"Verified: no restart of {rem.target} in the {minutes} min after the change."
            metrics.REMEDIATIONS.labels("verified").inc()
            await self._comment(rem.pull_request.number, rem.verdict)
            return [rem.verdict]
        return []

    async def _revert(self, rem: Remediation, namespace: str) -> list[str]:
        minutes = int(self.rollout_timeout.total_seconds() // 60)
        rem.status = "rollout_failed"
        metrics.REMEDIATIONS.labels("rollout_failed").inc()
        failed = f"{rem.workload} did not finish rolling out within {minutes} min after the merge"
        text, blob = await self.gitea.read_file(rem.change.file)
        if read_key(text, rem.change.key) != rem.change.new:
            rem.concluded_at = self.clock()
            rem.verdict = f"Rollout failed: {failed}. The file has changed since: a human decides."
            await self._comment(rem.pull_request.number, rem.verdict)
            return [rem.verdict]
        restored = set_key(text, rem.change.key, rem.change.old)
        now = self.clock()
        branch = f"heimdall/revert-{rem.pull_request.number}-{now:%H%M%S}"
        title = f"Revert #{rem.pull_request.number}: restore {rem.change.key} to {rem.change.old}"
        await self.gitea.commit_on_new_branch(rem.change.file, restored, blob, branch, title)
        body = revert_body(
            rem.pull_request.number, rem.target, rem.change.key, rem.change.old, rem.change.new, minutes
        )
        pr = await self.gitea.open_pull_request(branch, title, body)
        rem.revert = PullRequest(number=pr["number"], url=self.gitea.pull_request_url(pr), branch=branch)
        rem.status = "revert_proposed"
        rem.verdict = f"Rollout failed: {failed}. Revert proposed in #{pr['number']}."
        await self._comment(rem.pull_request.number, rem.verdict)
        return [rem.verdict]

    async def _check_revert(self, rem: Remediation, _namespace: str) -> list[str]:
        if rem.revert is None:
            return []
        pr = await self.gitea.pull_request(rem.revert.number)
        if pr.get("merged"):
            rem.status = "reverted"
            rem.concluded_at = self.clock()
            metrics.REMEDIATIONS.labels("reverted").inc()
            return [f"Revert #{rem.revert.number} merged: {rem.change.key} back to {rem.change.old}"]
        if pr.get("state") == "closed":
            rem.status = "rollout_failed"
            rem.concluded_at = self.clock()
            return [f"Revert #{rem.revert.number} closed without merging: a human decides"]
        return []

    async def _comment(self, number: int, text: str) -> None:
        try:
            await self.gitea.comment(number, f"**Heimdall:** {text}")
        except GiteaError:
            pass  # the verdict is on the incident either way

    # ---------- status ----------

    async def status(self) -> dict:
        status = {
            "enabled": True,
            "repo": self.gitea.repo,
            "targets": sorted(self.policy.targets),
            "min_confidence": self.policy.min_confidence,
        }
        try:
            user = await self.gitea.whoami()
            permissions = await self.gitea.repo_permissions()
        except GiteaError as err:
            return {**status, "reachable": False, "error": str(err)}
        return {
            **status,
            "reachable": True,
            "bot": user.get("login"),
            "can_push": bool(permissions.get("push")),
            "is_admin": bool(permissions.get("admin")),
        }


# Errors a follow() pass can hit; the next pass tries again.
FOLLOW_ERRORS = (GiteaError, SourceError)
