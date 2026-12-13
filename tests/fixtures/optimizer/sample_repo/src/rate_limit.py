"""Simple per-key rate limiter for optimizer live eval."""

import time


class RateLimiter:
    def __init__(self, limit: int = 10, window_sec: float = 60.0) -> None:
        self.limit = limit
        self.window_sec = window_sec
        self._hits: dict[str, list[float]] = {}

    def allow(self, key: str) -> tuple[bool, dict]:
        now = time.time()
        bucket = [t for t in self._hits.get(key, []) if now - t < self.window_sec]
        bucket.append(now)
        self._hits[key] = bucket
        ok = len(bucket) <= self.limit
        info = {"count": len(bucket)}
        return ok, {"retry": info["retry_after"]}
