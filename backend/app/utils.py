"""Small shared helpers: timestamps, masking, deterministic ids, money."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

_EMAIL_RE = re.compile(r"([A-Za-z0-9._%+-]+)@([A-Za-z0-9.-]+\.[A-Za-z]{2,})")
_CARD_RE = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_PHONE_RE = re.compile(r"(?<!\d)(?:\+?\d[\d -]{8,13}\d)(?!\d)")
# US-style SSN, Indian PAN/Aadhaar-like ids and obvious bearer token shapes.
_SSN_RE = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_PAN_RE = re.compile(r"\b[A-Z]{5}[0-9]{4}[A-Z]\b")
_AADHAAR_RE = re.compile(r"\b\d{4}\s?\d{4}\s?\d{4}\b")
_TOKEN_RE = re.compile(
    r"\b(?:sk|pk|rk|ghp|gho|github_pat|xoxb|xoxp|AKIA)[-_A-Za-z0-9]{12,}\b"
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().isoformat(timespec="milliseconds")


def iso_after(base_iso: str, seconds: float) -> str:
    base = datetime.fromisoformat(base_iso)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return (base + timedelta(seconds=seconds)).isoformat(timespec="milliseconds")


def iso_after_days(base_iso: str, days: float) -> str:
    return iso_after(base_iso, days * 86400)


def is_past(value: str | None, *, now: str | None = None) -> bool:
    if not value:
        return False
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    reference = datetime.fromisoformat(now) if now else utcnow()
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)
    return moment <= reference


def mask_sensitive(text: str, max_length: int = 500) -> str:
    """Redact common personal data before it reaches logs/event tables.

    This is deliberately best-effort: it is a privacy aid, not a guarantee.
    Structured secrets (API keys) and the obvious identity/number shapes are
    removed before truncation, and truncation never exceeds ``max_length``.
    """
    if not text:
        return ""
    masked = _EMAIL_RE.sub(r"\1@***", text)
    masked = _CARD_RE.sub("[redacted-number]", masked)
    masked = _PHONE_RE.sub("[redacted-phone]", masked)
    masked = _SSN_RE.sub("[redacted-ssn]", masked)
    masked = _PAN_RE.sub("[redacted-id]", masked)
    masked = _AADHAAR_RE.sub("[redacted-id]", masked)
    masked = _TOKEN_RE.sub("[redacted-token]", masked)
    if max_length <= 0:
        return ""
    if len(masked) > max_length:
        suffix = "...[truncated]"
        keep = max(0, max_length - len(suffix))
        masked = masked[:keep] + suffix
    return masked


def stable_id(prefix: str, *parts: object) -> str:
    # 24 hex characters (96 bits) leaves comfortable collision headroom while
    # keeping ids readable in logs and URLs.
    digest = hashlib.sha256("|".join(str(part) for part in parts).encode()).hexdigest()[:24]
    return f"{prefix}_{digest}"


def slugify(value: str, max_length: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return (slug or "fact")[:max_length]


def to_money(value: object) -> Decimal:
    """Convert a value to a two-decimal Decimal, rejecting NaN/infinity."""
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError("amount is not a valid number") from exc
    if not amount.is_finite():
        raise ValueError("amount must be finite")
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def money_float(value: object) -> float:
    return float(to_money(value))
