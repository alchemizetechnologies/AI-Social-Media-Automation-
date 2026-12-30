"""Process-local, identity-scoped request limits.

Limits deliberately do not trust forwarded IP headers. A shared store is needed
when these limits must hold across multiple API processes or hosts.
"""
from collections import deque
import os
from threading import Lock
import time

from fastapi import Depends, HTTPException, Request

from authentication import AuthenticatedUser, get_current_user


DEFAULT_LIMITS = {
    "upload": (5, 60),
    "media_inspection": (8, 60),
    "oauth": (10, 60),
    "publishing": (12, 60),
    "monitoring": (60, 60),
    "analytics": (60, 60),
    "upload_ingress": (8, 60),
}


def _rule(rule: str) -> tuple[int, int]:
    default_limit, default_window = DEFAULT_LIMITS[rule]
    prefix = "RATE_LIMIT_" + rule.upper()
    try:
        limit = int(os.getenv(prefix + "_MAX", str(default_limit)))
        window = int(os.getenv(prefix + "_WINDOW_SECONDS", str(default_window)))
    except ValueError:
        raise RuntimeError(f"Invalid rate-limit configuration for {rule}.") from None
    if limit < 1 or window < 1:
        raise RuntimeError(f"Invalid rate-limit configuration for {rule}.")
    return limit, window


class ProcessLocalRateLimiter:
    def __init__(self):
        self._lock = Lock()
        self._events: dict[tuple[str, str], deque[float]] = {}
        self._checks = 0

    def check(self, rule: str, identity: str, *, now: float | None = None) -> tuple[bool, int]:
        limit, window = _rule(rule)
        stamp = time.monotonic() if now is None else now
        key = (rule, identity)
        with self._lock:
            events = self._events.setdefault(key, deque())
            cutoff = stamp - window
            while events and events[0] <= cutoff:
                events.popleft()
            self._checks += 1
            if self._checks % 256 == 0:
                stale = [k for k, values in self._events.items()
                         if not values or values[-1] <= stamp - max(_rule(k[0])[1], window)]
                for old in stale:
                    self._events.pop(old, None)
            if len(events) >= limit:
                return False, max(1, int(events[0] + window - stamp + 0.999))
            events.append(stamp)
            return True, 0

    def reset(self) -> None:
        with self._lock:
            self._events.clear()
            self._checks = 0


limiter = ProcessLocalRateLimiter()


def enforce_rate_limit(rule: str, identity: str) -> None:
    allowed, retry_after = limiter.check(rule, identity)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Too many requests. Please try again later.",
            headers={"Retry-After": str(retry_after)},
        )


class UserRateLimit:
    def __init__(self, rule: str):
        self.rule = rule

    def __call__(
        self,
        current_user: AuthenticatedUser = Depends(get_current_user),
    ) -> None:
        enforce_rate_limit(self.rule, "user:" + current_user.internal_user_id)


class ClientRateLimit:
    def __init__(self, rule: str):
        self.rule = rule

    def __call__(self, request: Request) -> None:
        client = request.client
        identity = client.host if client and client.host else "unknown"
        enforce_rate_limit(self.rule, "ip:" + identity)


def user_limit(rule: str) -> UserRateLimit:
    return UserRateLimit(rule)


def client_limit(rule: str) -> ClientRateLimit:
    return ClientRateLimit(rule)
