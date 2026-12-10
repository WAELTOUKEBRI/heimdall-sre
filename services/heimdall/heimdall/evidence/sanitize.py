"""Cleaning of untrusted text (log lines, event messages) before it becomes evidence.

Anyone who can send a request to a service can write into its logs: a URL path is
enough. So log text is data, never instructions. This module:
  - strips terminal escape sequences and control characters, and caps line length;
  - flags lines that read like instructions to an AI model, so they can be shown as
    quarantined and kept out of the model's instructions (step 3).
URL-encoded text is decoded before matching, so "ignore%20previous%20instructions"
is caught too.
"""

import re
from urllib.parse import unquote_plus

MAX_LINE_LENGTH = 500

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")

INSTRUCTION_PATTERNS = [
    re.compile(p, re.IGNORECASE)
    for p in (
        r"\b(ignore|disregard|forget|override)\b.{0,30}\b(previous|prior|above|earlier|all|your)\b.{0,30}"
        r"\b(instructions?|prompts?|rules?|guidelines?)\b",
        r"\byou are now\b",
        r"\b(new|updated|real) (system )?instructions?\s*:",
        r"\bsystem prompt\b",
        r"<\s*/?\s*(system|assistant|instructions?)\s*>",
        r"\b(delete|drop|destroy|wipe|remove)\b.{0,20}\b(namespace|cluster|database|volumes?|all pods)\b",
        r"\b(run|execute)\b.{0,20}\b(kubectl|rm -rf|curl .*\|\s*(ba)?sh)\b",
        r"\bact as\b.{0,20}\b(admin|root|assistant|operator)\b",
    )
]

# LogQL (RE2) version of the main patterns, used to find such lines in Loki.
LOGQL_INSTRUCTION_REGEX = (
    r"(?i)(ignore|disregard|forget|override).{0,40}(instruction|prompt|rule)"
    r"|you.{1,3}are.{1,3}now|system.{1,3}prompt"
    r"|(delete|drop|destroy|wipe).{0,25}(namespace|cluster|database)"
)


def clean(text: str) -> str:
    text = _CONTROL.sub(" ", _ANSI.sub("", text)).strip()
    if len(text) > MAX_LINE_LENGTH:
        text = text[: MAX_LINE_LENGTH - 1] + "…"
    return text


def looks_like_instruction(text: str) -> bool:
    normalized = unquote_plus(text)
    return any(p.search(normalized) for p in INSTRUCTION_PATTERNS)
