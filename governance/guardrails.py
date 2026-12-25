"""governance/guardrails.py
PII redaction: replaces emails, phone numbers and SSNs with placeholders.

These are US-style patterns. Names, addresses and most non-US phone formats are
NOT detected. Any bare 9- or 10-digit number is treated as an SSN or phone.
"""

import re

# (?<!\d) and (?!\d) mean "not touching another digit", so a longer number
# is never partly redacted.
_PII_PATTERNS: list[tuple[str, re.Pattern]] = [
    ("EMAIL", re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")),
    ("SSN", re.compile(r"(?<!\d)\d{3}[-\s]?\d{2}[-\s]?\d{4}(?!\d)")),
    (
        "PHONE",
        re.compile(r"(?<!\d)(?:\+?1[-.\s]?)?(?:\(\d{3}\)|\d{3})[-.\s]?\d{3}[-.\s]?\d{4}(?!\d)"),
    ),
]


def redact_text(text: str) -> str:
    """'mail bob@x.com' -> 'mail [EMAIL-REDACTED]'"""
    for label, pattern in _PII_PATTERNS:
        text = pattern.sub(f"[{label}-REDACTED]", text)
    return text


def redact_fields(data: dict) -> dict:
    """Return a copy of data with every text value redacted."""
    return {k: redact_text(v) if isinstance(v, str) else v for k, v in data.items()}


def redact_messages(messages: list[dict]) -> list[dict]:
    """Return copies of chat messages with their text content redacted."""
    return [
        {**m, "content": redact_text(m["content"])} if isinstance(m.get("content"), str) else m
        for m in messages
    ]
