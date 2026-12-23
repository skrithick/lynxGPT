"""scrypt password hashes. Both hashing and checking are slow on purpose: run them off the loop."""

from __future__ import annotations

import base64
import functools
import hashlib
import hmac
import secrets
import threading

from lynxlib.core.errors import ValidationFailed

MIN_PASSWORD = 8
MAX_PASSWORD = 256
SCRYPT_R = 8
SCRYPT_P = 1


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


def _scrypt(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=r, p=p, maxmem=256 * n * r + (1 << 20), dklen=32
    )


def storable(value: str) -> bool:
    """Whether Postgres can hold the text: no NUL and no lone surrogate."""
    try:
        value.encode()
    except UnicodeEncodeError:
        return False
    return "\x00" not in value


def check_password(password: str) -> None:
    """Refuse a password that may not be set."""
    if not MIN_PASSWORD <= len(password) <= MAX_PASSWORD:
        raise ValidationFailed(
            f"password must be {MIN_PASSWORD} to {MAX_PASSWORD} characters", code="weak_password"
        )
    if not storable(password):
        raise ValidationFailed("password holds a character that cannot be used")


def hash_password(password: str, n: int) -> str:
    salt = secrets.token_bytes(16)
    digest = _scrypt(password, salt, n, SCRYPT_R, SCRYPT_P)
    return f"scrypt${n}${SCRYPT_R}${SCRYPT_P}${_b64(salt)}${_b64(digest)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        scheme, n, r, p, salt, want = stored.split("$")
        got = _scrypt(password, base64.b64decode(salt), int(n), int(r), int(p))
        return scheme == "scrypt" and hmac.compare_digest(got, base64.b64decode(want))
    except ValueError:  # an unreadable hash, or a password that is not valid text
        return False


@functools.cache
def _dummy(n: int) -> str:
    return hash_password(secrets.token_urlsafe(32), n)


_dummy_lock = threading.Lock()


def dummy_hash(n: int) -> str:
    """A hash that no password matches, made once per cost.

    Checking a login for an unknown email against it takes as long as a wrong password does.
    """
    with _dummy_lock:
        return _dummy(n)
