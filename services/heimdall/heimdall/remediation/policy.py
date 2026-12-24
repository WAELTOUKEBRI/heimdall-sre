"""When Heimdall may propose a change, and what the change is.

Everything here is deterministic and bounded: the model picks an action kind and a
target, never a number. The new value comes from a fixed rule (x1.5 for a limit,
+1 replica, the previous image tag), rounded, and capped by a maximum that only a
human can raise, in Heimdall's own configuration.
A diagnosis turns into a pull request only when:
  - its action changes a workload (not investigate or no_action);
  - its confidence reaches the minimum;
  - an LLM diagnosis is confirmed by the rules engine;
  - the target and the action are in the catalog: which file and which key to edit.
"""

import json
from dataclasses import dataclass, field

from heimdall.diagnosis.models import TARGETED_ACTIONS, Diagnosis
from heimdall.remediation.quantity import format_cpu, format_memory, parse_cpu, parse_memory, round_up


class PolicyRefusal(Exception):
    """The change is not allowed: the reason is shown to humans."""


@dataclass(frozen=True)
class Target:
    file: str
    paths: dict[str, str]  # action kind -> dotted key in the file


@dataclass(frozen=True)
class Policy:
    targets: dict[str, Target] = field(default_factory=dict)
    min_confidence: float = 0.7
    memory_factor: float = 1.5
    memory_step_mib: int = 64
    max_memory: str = "1Gi"
    cpu_factor: float = 1.5
    cpu_step_millicores: int = 50
    max_cpu: str = "1"
    max_replicas: int = 10

    @classmethod
    def from_json(cls, text: str) -> "Policy":
        raw = json.loads(text) if text.strip() else {}
        targets = {
            name: Target(file=spec["file"], paths=dict(spec["paths"]))
            for name, spec in (raw.pop("targets", None) or {}).items()
        }
        known = set(cls.__dataclass_fields__) - {"targets"}
        options = {_snake(k): v for k, v in raw.items() if _snake(k) in known}
        return cls(targets=targets, **options)

    def describe(self) -> dict:
        """The policy as humans read it: what may change, and the bounds of a change."""
        return {
            "min_confidence": self.min_confidence,
            "memory": {
                "factor": self.memory_factor,
                "step_mib": self.memory_step_mib,
                "max": self.max_memory,
            },
            "cpu": {
                "factor": self.cpu_factor,
                "step_millicores": self.cpu_step_millicores,
                "max": self.max_cpu,
            },
            "max_replicas": self.max_replicas,
            "targets": {
                name: {"file": t.file, "actions": dict(sorted(t.paths.items()))}
                for name, t in sorted(self.targets.items())
            },
        }

    def target_for(self, target: str) -> tuple[str, Target] | None:
        """Exact match, or a workload alone when the catalog has one container for it."""
        if target in self.targets:
            return target, self.targets[target]
        if "/" not in target:
            matches = [k for k in self.targets if k.split("/")[0] == target]
            if len(matches) == 1:
                return matches[0], self.targets[matches[0]]
        return None


def _snake(name: str) -> str:
    return "".join(f"_{c.lower()}" if c.isupper() else c for c in name)


def refusal(diagnosis: Diagnosis | None, policy: Policy) -> str | None:
    """Why this diagnosis may not become a pull request, or None when it may."""
    if diagnosis is None:
        return "no diagnosis yet"
    action = diagnosis.action
    if action.kind not in TARGETED_ACTIONS:
        return f"the diagnosis proposes {action.kind}: nothing to change automatically"
    if diagnosis.confidence < policy.min_confidence:
        return f"confidence {diagnosis.confidence:.2f} is below the minimum of {policy.min_confidence:.2f}"
    if diagnosis.source == "llm" and diagnosis.rules_agree is not True:
        if diagnosis.rules_agree is False:
            return "the LLM and the rules engine disagree: a human decides"
        return "no rule confirms the LLM diagnosis: a human decides"
    found = policy.target_for(action.target)
    if found is None:
        return f"no GitOps mapping for {action.target}: add it to remediation.targets to allow changes"
    if action.kind not in found[1].paths:
        return f"{action.kind} is not allowed on {found[0]}"
    return None


def new_value(kind: str, current: str, policy: Policy, previous: str | None = None) -> tuple[str, str]:
    """(new value, the rule that produced it). Raises PolicyRefusal."""
    if kind == "raise_memory_limit":
        cur, cap = parse_memory(current), parse_memory(policy.max_memory)
        if cur >= cap:
            raise PolicyRefusal(f"the memory limit is already at the policy maximum ({policy.max_memory})")
        step = policy.memory_step_mib * 2**20
        new = min(round_up(int(cur * policy.memory_factor), step), cap)
        rule = (
            f"x{policy.memory_factor:g}, rounded up to {policy.memory_step_mib}Mi, "
            f"at most {policy.max_memory}"
        )
        return format_memory(new), rule
    if kind == "raise_cpu_limit":
        cur, cap = parse_cpu(current), parse_cpu(policy.max_cpu)
        if cur >= cap:
            raise PolicyRefusal(f"the CPU limit is already at the policy maximum ({policy.max_cpu})")
        new = min(round_up(int(cur * policy.cpu_factor), policy.cpu_step_millicores), cap)
        rule = (
            f"x{policy.cpu_factor:g}, rounded up to {policy.cpu_step_millicores}m, at most {policy.max_cpu}"
        )
        return format_cpu(new), rule
    if kind == "scale_out":
        cur = int(current)
        if cur >= policy.max_replicas:
            raise PolicyRefusal(f"already at the policy maximum of {policy.max_replicas} replicas")
        return str(cur + 1), f"+1 replica, at most {policy.max_replicas}"
    if kind == "rollback_image":
        if not previous or previous == current:
            raise PolicyRefusal("no earlier image tag in the history of the file")
        return previous, "the image tag the file had before the last change"
    raise PolicyRefusal(f"{kind} is not a change Heimdall can make")
