"""Per-target exponential backoff and circuit breaker for CWA Alert deliveries."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from . import china_service as service

DEFAULT_FAILURE_THRESHOLD = 5
DEFAULT_BASE_BACKOFF_SECONDS = 30.0
DEFAULT_MAX_BACKOFF_SECONDS = 600.0
DEFAULT_RECOVERY_COOLDOWN_SECONDS = 1800.0


@dataclass
class TargetBreakerState:
    """Delivery failure and circuit-breaker state for one ``target_umo``."""

    target_umo: str
    consecutive_failures: int = 0
    next_retry_at: float = 0.0
    opened_at: float | None = None
    open_until: float | None = None
    alerted_open: bool = False
    state: str = "closed"  # closed | open | half_open
    last_error: str = ""
    last_failure_at: str = ""


class TargetCircuitBreaker:
    """Track per-target delivery failures with exponential backoff and circuit breaking."""

    def __init__(
        self,
        *,
        failure_threshold: int = DEFAULT_FAILURE_THRESHOLD,
        base_backoff_seconds: float = DEFAULT_BASE_BACKOFF_SECONDS,
        max_backoff_seconds: float = DEFAULT_MAX_BACKOFF_SECONDS,
        recovery_cooldown_seconds: float = DEFAULT_RECOVERY_COOLDOWN_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.failure_threshold = max(1, int(failure_threshold))
        self.base_backoff_seconds = max(1.0, float(base_backoff_seconds))
        self.max_backoff_seconds = max(
            self.base_backoff_seconds, float(max_backoff_seconds)
        )
        self.recovery_cooldown_seconds = max(1.0, float(recovery_cooldown_seconds))
        self._clock = clock
        self._targets: dict[str, TargetBreakerState] = {}

    def allow_send(self, target_umo: str) -> tuple[bool, str]:
        """Return ``(allowed, reason)`` for sending to ``target_umo`` right now."""
        key = str(target_umo or "").strip()
        if not key:
            return False, "invalid_target"
        entry = self._targets.get(key)
        if entry is None:
            return True, ""

        now = self._clock()
        if entry.consecutive_failures >= self.failure_threshold:
            if entry.open_until is not None and now < entry.open_until:
                return False, "circuit_open"
            # Cooldown elapsed: allow a single half-open probe while pushing open_until
            # forward so concurrent messages in the same tick don't stampede.
            entry.state = "half_open"
            entry.open_until = now + self.recovery_cooldown_seconds
            return True, "half_open_probe"

        if now < entry.next_retry_at:
            return False, "backoff"
        return True, ""

    def record_success(self, target_umo: str) -> None:
        """Reset failure tracking after a successful delivery."""
        key = str(target_umo or "").strip()
        if key:
            self._targets.pop(key, None)

    def record_failure(self, target_umo: str, error: str = "") -> bool:
        """Record one delivery failure.

        Returns:
            True on the transition that opens the circuit breaker and requires a
            one-time admin alert; False otherwise.
        """
        key = str(target_umo or "").strip()
        if not key:
            return False
        now = self._clock()
        entry = self._targets.get(key)
        if entry is None:
            entry = TargetBreakerState(target_umo=key)
            self._targets[key] = entry

        entry.consecutive_failures += 1
        entry.last_error = str(error or "未知错误")[:500]
        entry.last_failure_at = datetime.now(service.CHINA_TIMEZONE).isoformat(
            timespec="seconds"
        )

        if entry.consecutive_failures >= self.failure_threshold:
            entry.state = "open"
            if entry.opened_at is None:
                entry.opened_at = now
            entry.open_until = now + self.recovery_cooldown_seconds
            entry.next_retry_at = entry.open_until
            if not entry.alerted_open:
                entry.alerted_open = True
                return True
            return False

        backoff = min(
            self.base_backoff_seconds * (2 ** (entry.consecutive_failures - 1)),
            self.max_backoff_seconds,
        )
        entry.state = "closed"
        entry.next_retry_at = now + backoff
        return False

    def reset(self, target_umo: str | None = None) -> int:
        """Manually reset one target or all targets (when ``target_umo`` is None or 'all')."""
        if target_umo is None or str(target_umo).strip().lower() in {"", "all", "*"}:
            count = len(self._targets)
            self._targets.clear()
            return count
        key = str(target_umo).strip()
        return 1 if self._targets.pop(key, None) is not None else 0

    def get_state(self, target_umo: str) -> TargetBreakerState | None:
        return self._targets.get(str(target_umo or "").strip())

    def snapshot(self) -> list[dict[str, Any]]:
        """Return a JSON-serializable summary of tracked target states."""
        now = self._clock()
        items: list[dict[str, Any]] = []
        for entry in self._targets.values():
            remaining = 0.0
            if entry.state == "open" and entry.open_until is not None:
                remaining = max(0.0, entry.open_until - now)
            elif entry.next_retry_at > now:
                remaining = max(0.0, entry.next_retry_at - now)
            items.append(
                {
                    "target_umo": entry.target_umo,
                    "state": entry.state,
                    "consecutive_failures": entry.consecutive_failures,
                    "retry_in_seconds": round(remaining, 1),
                    "last_error": entry.last_error,
                    "last_failure_at": entry.last_failure_at,
                }
            )
        return items


__all__ = [
    "DEFAULT_BASE_BACKOFF_SECONDS",
    "DEFAULT_FAILURE_THRESHOLD",
    "DEFAULT_MAX_BACKOFF_SECONDS",
    "DEFAULT_RECOVERY_COOLDOWN_SECONDS",
    "TargetBreakerState",
    "TargetCircuitBreaker",
]
