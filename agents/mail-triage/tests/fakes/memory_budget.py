"""The daily model budget in memory, for tests of its users; the real one is ``app.db.pg_budget`` (ADR-0062)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.core.budget_pace import CallsLeft

if TYPE_CHECKING:
    from collections.abc import Callable


class MemoryBudget:
    """``CallBudget`` for one purpose that must leave ``floor`` calls; ``left`` counts the floor too."""

    def __init__(self, limit: int, *, floor: int = 0, today: Callable[[], str] = lambda: "2026-12-01") -> None:
        self._limit = limit
        self._floor = floor
        self._today = today
        self._used: dict[str, int] = {}

    @property
    def left(self) -> int:
        """Calls left today, the floor included."""
        return self._limit - self._used.get(self._today(), 0)

    async def remaining(self) -> CallsLeft:
        """What this purpose may still spend."""
        return CallsLeft(max(self.left - self._floor, 0), by_pace=False)

    async def try_spend(self) -> bool:
        """Take one call when it leaves the floor."""
        if self.left <= self._floor:
            return False
        day = self._today()
        self._used[day] = self._used.get(day, 0) + 1
        return True
