"""Small shared helpers: timestamps, masking, deterministic ids."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d -]{8,13}\d)(?!\d)")


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().isoformat(timespec="milliseconds")


def iso_after(base_iso: str, seconds: float) -> str:
    base = datetime.fromisoformat(base_iso)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return (base + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def mask_sensitive(text: str, max_length: int = 500) -> str:
    """Redact common personal data before it reaches logs/event tables."""
    if not text:
        return ""
    masked = _EMAIL_RE.sub(r"\1@***", text)
    masked = _CARD_RE.sub("[redacted-number]", masked)
    masked = _PHONE_RE.sub("[redacted-phone]", masked)
    if len(masked) > max_length:
        masked = masked[:max_length] + "...[truncated]"
    return masked


def stable_id(prefix: str, *parts: object) -> str:
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).hexdigest()[:16]
    return f"{prefix}_{digest}"


def slugify(value: str, max_length: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return (slug or "fact")[:max_length]
