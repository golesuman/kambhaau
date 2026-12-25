"""PII/PAN redaction for extracted text.

The request process decodes upload bytes in memory and redacts candidate
strings before staging them on the pending job; raw bytes are never written to
disk or the database, so there is no temp upload file to purge. The worker
redacts again (idempotently) before persisting final items.
"""

from __future__ import annotations

import re

_PHONE = re.compile(r"(?:\+?977[-\s]?)?9[0-9]{9}")
_PAN = re.compile(r"\b[0-9]{9}\b")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.]+\b")
_CARD = re.compile(r"\b(?:\d[ -]*?){13,19}\b")


def redact_pii(text: str) -> str:
    """Strip phone/PAN/card/email-like tokens from extracted text before storage."""
    cleaned = _EMAIL.sub("[EMAIL_REDACTED]", text)
    cleaned = _CARD.sub("[NUMBER_REDACTED]", cleaned)
    cleaned = _PHONE.sub("[PHONE_REDACTED]", cleaned)
    return _PAN.sub("[PAN_REDACTED]", cleaned)
