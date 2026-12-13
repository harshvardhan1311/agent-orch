"""Sample auth module for optimizer live eval."""

import hashlib
import time


def make_token(user_id: str, secret: str) -> str:
    ts = int(time.time())
    sig = hashlib.sha256(f"{user_id}:{ts}:{secret}".encode("utf-8")).hexdigest()[:16]
    return f"{user_id}.{ts}.{sig}"


def verify_token(token: str, secret: str, ttl_sec: int = 3600) -> bool:
    parts = token.split(".")
    if len(parts) != 3:
        return False
    user_id, ts_s, sig = parts
    expected = hashlib.sha256(f"{user_id}:{ts_s}:{secret}".encode("utf-8")).hexdigest()[:16]
    return sig == expected
