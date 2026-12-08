import hashlib
import hmac
import time


def verify_github_signature(secret: str, payload: bytes, signature: str | None) -> bool:
    if not secret or not signature or not signature.startswith("sha256="):
        return False
    supplied = signature.removeprefix("sha256=")
    if len(supplied) != 64:
        return False
    expected = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(supplied, expected)


def verify_timestamp(value: str | None, *, now: float | None = None, max_age_seconds: int = 300) -> bool:
    if not value:
        return False
    try:
        timestamp = int(value)
    except (TypeError, ValueError):
        return False
    current = time.time() if now is None else now
    return abs(current - timestamp) <= max_age_seconds


def payload_digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()
