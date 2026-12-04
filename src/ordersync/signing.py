"""Sign and verify mock payment webhooks over the raw request body."""

import hashlib
import hmac
import re


class InvalidSignature(Exception):
    pass


def _digest(secret: str, body: bytes, timestamp: str) -> str:
    payload = f"{timestamp}.".encode() + body
    return hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()


def sign(secret: str, body: bytes, timestamp: int) -> str:
    digest = _digest(secret, body, str(timestamp))
    return f"t={timestamp},v1={digest}"


def verify(secret: str, body: bytes, header: str | None, now: int, tolerance: int = 300) -> None:
    if not header:
        raise InvalidSignature("missing signature header")

    match = re.fullmatch(r"t=(-?[0-9]+),v1=([0-9a-f]{64})", header)
    if match is None:
        raise InvalidSignature("malformed signature header")

    timestamp, digest = match.groups()
    # Python can reject digit strings that exceed its integer conversion limit.
    try:
        signed_at = int(timestamp)
    except ValueError as exc:
        raise InvalidSignature("invalid timestamp") from exc
    if abs(now - signed_at) > tolerance:
        raise InvalidSignature("timestamp outside tolerance")
    if not hmac.compare_digest(_digest(secret, body, timestamp), digest):
        raise InvalidSignature("signature mismatch")
