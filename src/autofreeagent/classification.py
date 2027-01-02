"""Conservative local message classification before external model routing."""

from __future__ import annotations

import re

from autofreeagent.data_policy import Classification

_CREDENTIAL_PATTERNS = (
    re.compile(r"(?i)\b(?:api[_ -]?key|password|secret|access[_ -]?token)\s*[:=]\s*\S+"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{20,}\b"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~-]{16,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
)
_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.IGNORECASE)
_LONG_NUMBER = re.compile(r"(?<!\d)(?:\+?\d[\d\s().-]{6,}\d)(?!\d)")
_SENSITIVE_CONTEXT = re.compile(
    r"(?i)\b(?:my address|my phone|my bank|my account|medical record|health record|passport|social security)\b"
)


def classify_text(text: str) -> Classification:
    if any(pattern.search(text) for pattern in _CREDENTIAL_PATTERNS):
        return Classification.L3_CREDENTIAL
    if _EMAIL.search(text) or _LONG_NUMBER.search(text) or _SENSITIVE_CONTEXT.search(text):
        return Classification.L2_SENSITIVE
    return Classification.L0_PUBLIC
