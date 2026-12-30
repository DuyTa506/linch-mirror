"""The seam that lets another kernel decide a run's control flow.

The loop does the work of a turn (request, provider call, tools, hooks,
session, finalization). What comes next is a decision: whether another turn
may start, which calls of a batch run now, and whether the run is stuck. An
agent whose ``_open_loop_driver`` returns a :class:`LoopDriver` hands those
decisions over; without one the loop decides as it always did.
``linch_rust.compat`` drives a run with the Rust kernel this way.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Callable
from typing import Protocol

from ..events import Event
from ..loop_guard import LoopGuardDecision
from ..types import ToolUseBlock

RunCall = Callable[[ToolUseBlock], AsyncGenerator[Event, None]]


class LoopDriver(Protocol):
    """Decides the control flow of one run; opened after the run's prompt is accepted."""

    async def next_turn(self) -> bool:
        """Whether another turn may start; ``False`` ends the run at its turn limit."""
        ...

    def run_tools(self, blocks: list[ToolUseBlock], run: RunCall) -> AsyncGenerator[Event, None]:
        """Run every call of *blocks* through *run*, in the order and parallelism it decides."""
        ...

    async def batch_done(self) -> LoopGuardDecision:
        """What the loop guard decides once the batch's results are appended."""
        ...

    async def close(self) -> None:
        """Release the run; called once however it ended."""
        ...
