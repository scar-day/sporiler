from __future__ import annotations

import math
import time


class CooldownLimiter:
    """In-memory per-user cooldown limiter for uncached downloads."""

    def __init__(self, cooldown_sec: float) -> None:
        self._cooldown_sec = max(0.0, float(cooldown_sec))
        self._last_acquire: dict[int, float] = {}

    @property
    def cooldown_sec(self) -> float:
        return self._cooldown_sec

    def try_acquire(self, user_id: int | None) -> int:
        """Attempt to acquire a download slot.

        Returns 0 if allowed, or remaining cooldown in whole seconds (> 0) if blocked.
        """
        if user_id is None or self._cooldown_sec <= 0:
            return 0
        now = time.monotonic()
        last = self._last_acquire.get(user_id)
        if last is not None:
            remaining = self._cooldown_sec - (now - last)
            if remaining > 0:
                return max(1, math.ceil(remaining))
        self._last_acquire[user_id] = now
        # Opportunistically prune expired entries when map grows large
        if len(self._last_acquire) > 4096:
            cutoff = now - self._cooldown_sec
            self._last_acquire = {uid: ts for uid, ts in self._last_acquire.items() if ts > cutoff}
        return 0

    def release(self, user_id: int | None) -> None:
        """Release the user's slot (e.g. when a download fails so they aren't locked out)."""
        if user_id is None:
            return
        self._last_acquire.pop(user_id, None)
