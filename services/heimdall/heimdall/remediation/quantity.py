"""Kubernetes quantities, for the two kinds Heimdall changes: memory and CPU."""

import math
import re

_MEMORY_UNITS = {
    "": 1,
    "k": 10**3,
    "M": 10**6,
    "G": 10**9,
    "Ki": 2**10,
    "Mi": 2**20,
    "Gi": 2**30,
}
_MEMORY = re.compile(r"^(\d+(?:\.\d+)?)(Ki|Mi|Gi|k|M|G)?$")
_CPU = re.compile(r"^(\d+(?:\.\d+)?)(m)?$")


def parse_memory(text: str) -> int:
    """'256Mi' -> 268435456 bytes."""
    match = _MEMORY.match(str(text).strip())
    if not match:
        raise ValueError(f"not a memory quantity: {text!r}")
    return int(float(match.group(1)) * _MEMORY_UNITS[match.group(2) or ""])


def format_memory(value: int) -> str:
    """268435456 -> '256Mi'; whole Gi when it divides evenly."""
    if value % 2**30 == 0:
        return f"{value // 2**30}Gi"
    return f"{math.ceil(value / 2**20)}Mi"


def parse_cpu(text: str) -> int:
    """'250m' -> 250, '1' -> 1000, '0.5' -> 500 millicores."""
    match = _CPU.match(str(text).strip())
    if not match:
        raise ValueError(f"not a CPU quantity: {text!r}")
    number = float(match.group(1))
    return round(number if match.group(2) else number * 1000)


def format_cpu(millicores: int) -> str:
    return f"{millicores // 1000}" if millicores % 1000 == 0 else f"{millicores}m"


def round_up(value: int, step: int) -> int:
    return -(-value // step) * step
