"""The seam through which another kernel decides a run's control flow."""

from __future__ import annotations

from typing import Any

import pytest

from linch.events import LoopGuardEvent, ResultEvent
from linch.loop_guard import LoopGuardDecision
from tests.loop.test_loop_guard import LoopingProvider, _collect, _make_agent


class RecordingDriver:
    """Allows `turns` turns and trips the guard after batch `trip_at`."""

    def __init__(self, turns: int = 100, trip_at: int = 100) -> None:
        self.turns, self.trip_at = turns, trip_at
        self.calls: list[str] = []

    async def next_turn(self) -> bool:
        self.calls.append("turn")
        self.turns -= 1
        return self.turns >= 0

    async def run_tools(self, blocks: Any, run: Any) -> Any:
        for block in blocks:
            self.calls.append(block.name)
            async for event in run(block):
                yield event

    async def batch_done(self) -> LoopGuardDecision:
        self.trip_at -= 1
        action = "continue" if self.trip_at else "stop"
        return LoopGuardDecision(action=action, reason="repeated_tool_call", detail="stuck")

    async def close(self) -> None:
        self.calls.append("close")


async def _drive(driver: RecordingDriver) -> list[Any]:
    agent: Any = _make_agent(LoopingProvider(), max_turns=50)

    async def opened(session: Any, *, max_turns: int) -> RecordingDriver:
        assert max_turns == 50
        return driver

    agent._open_loop_driver = opened
    return await _collect(await agent.session())


@pytest.mark.asyncio
async def test_the_driver_decides_the_turns() -> None:
    driver = RecordingDriver(turns=2)
    events = await _drive(driver)
    assert driver.calls == ["turn", "FakeTool", "turn", "FakeTool", "turn", "close"]
    assert [e.reason for e in events if isinstance(e, LoopGuardEvent)] == ["max_turns"]


@pytest.mark.asyncio
async def test_the_driver_replaces_the_loop_guard() -> None:
    driver = RecordingDriver(trip_at=5)
    events = await _drive(driver)
    assert driver.calls.count("FakeTool") == 5 and driver.calls[-1] == "close"
    assert [e.detail for e in events if isinstance(e, LoopGuardEvent)] == ["stuck"]
    assert isinstance(events[-1], ResultEvent) and events[-1].subtype != "success"
