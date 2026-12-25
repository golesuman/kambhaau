"""PII/PAN redaction and immediate raw upload deletion."""

from __future__ import annotations

import logging
import re
from pathlib import Path

logger = logging.getLogger(__name__)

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


def purge_upload(path: str | Path) -> None:
    """Delete a raw voice/image file as soon as extraction has finished."""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        logger.warning("could not purge raw upload %s", path, exc_info=True)
