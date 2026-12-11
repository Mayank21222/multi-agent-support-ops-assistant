"""In-app accounts: password hashing and signed, expiring session tokens.

The demo deliberately needs no external identity provider. An account is a
local row with a scrypt password hash and a link to one synthetic customer
profile, and a session is a short-lived HMAC-signed token the browser keeps for
its tab. Nothing here contacts a payment or identity service.

Two rules shape the code:

* Passwords are never stored or logged, only a salted scrypt digest, and the
  comparison is constant-time.
* A token is only a claim. The API re-reads the account on every request, so
  deleting an account or changing its role takes effect immediately.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time

from .utils import sign_payload, verify_payload

# scrypt parameters: ~16 MiB, interactive-login cost. ``hashlib.scrypt`` is
# missing from some slim Python builds, so PBKDF2 is kept as a fallback.
_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_PBKDF2_ROUNDS = 240_000

MIN_PASSWORD_CHARS = 8
MAX_PASSWORD_CHARS = 200


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _scrypt_available() -> bool:
    return hasattr(hashlib, "scrypt")


def hash_password(password: str) -> str:
    """Return a self-describing, salted digest. Never store the password."""
    salt = secrets.token_bytes(16)
    if _scrypt_available():
        digest = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=_SCRYPT_N,
            r=_SCRYPT_R,
            p=_SCRYPT_P,
            dklen=_SCRYPT_DKLEN,
        )
        return f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}${_b64(salt)}${_b64(digest)}"
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ROUNDS)
    return f"pbkdf2${_PBKDF2_ROUNDS}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    """Check a password against a stored digest in constant time."""
    if not password or not stored:
        return False
    try:
        parts = stored.split("$")
        scheme = parts[0]
        if scheme == "scrypt" and len(parts) == 6 and _scrypt_available():
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt = _unb64(parts[4])
            expected = _unb64(parts[5])
            actual = hashlib.scrypt(
                password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=len(expected)
            )
        elif scheme == "pbkdf2" and len(parts) == 4:
            rounds = int(parts[1])
            salt = _unb64(parts[2])
            expected = _unb64(parts[3])
            actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
        else:
            return False
    except (ValueError, TypeError):
        # A corrupt or truncated digest fails closed instead of raising a 500.
        return False
    return hmac.compare_digest(actual, expected)


class SessionSigner:
    """Issue and verify short-lived bearer tokens for a signed-in account."""

    def __init__(self, secret: str, *, ttl_seconds: int = 12 * 3600):
        self._secret = secret
        self.ttl_seconds = max(300, int(ttl_seconds))

    def issue(self, *, user_id: str, role: str, now: float | None = None) -> tuple[str, int]:
        issued = int(now if now is not None else time.time())
        expires = issued + self.ttl_seconds
        token = sign_payload(
            {
                "sub": user_id,
                "role": role,
                "iat": issued,
                "exp": expires,
                # A version marker lets a later build invalidate old tokens.
                "v": 1,
            },
            self._secret,
        )
        return token, expires

    def verify(self, token: str, *, now: float | None = None) -> dict[str, object] | None:
        """Return the claim when the signature and expiry are both valid."""
        payload = verify_payload(token or "", self._secret)
        if payload is None:
            return None
        if payload.get("v") != 1:
            return None
        subject = payload.get("sub")
        exp = payload.get("exp")
        if not isinstance(subject, str) or not subject:
            return None
        if not isinstance(exp, (int, float)) or float(exp) <= (now if now is not None else time.time()):
            return None
        return payload


def normalize_email(value: str) -> str:
    return (value or "").strip().lower()
