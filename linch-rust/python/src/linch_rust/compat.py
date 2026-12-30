"""Python Linch's `Agent`, with the Rust kernel deciding each run's control flow.

For an application written against `linch`: change the import of `Agent` and
nothing else::

    from linch_rust.compat import Agent  # was: from linch import Agent

Providers, tools, hooks, sessions, stores, options and events stay the
objects of `linch`, run in this process by `linch`'s own code. The Rust
kernel (`linch-server`) counts the turns, orders each batch's tool calls
(only read calls run together) and watches for a stuck run. Every decision is
a few messages over a pipe, so a run is not faster than on `linch` alone.

It needs the `compat` extra: `pip install 'linch-rust[compat]'`.
"""

# `linch` ships no type marker.
# pyright: reportMissingTypeStubs=false

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, Literal, cast
from weakref import WeakKeyDictionary

import linch
from linch.errors import ConfigError
from linch.events import Event, ToolCallEndEvent
from linch.loop_guard import LoopGuard, LoopGuardDecision
from linch.loop_guard.guard import _call_digest  # pyright: ignore[reportPrivateUsage]
from linch.session import Session
from linch.types import ToolUseBlock

try:
    from linch.loop.driver import LoopDriver, RunCall
except ImportError as error:
    raise ImportError(
        "linch_rust.compat needs a linch newer than 3.2.0: pip install -U 'linch-rust[compat]'"
    ) from error

from .agent import Agent as RustAgent
from .callbacks import callback
from .config import AgentConfig
from .errors import LinchError
from .events import LoopGuardEvent
from .run import Run
from .server import Server
from .tools import HostTool, ToolContext, ToolError

__all__ = ["Agent"]

JsonObject = dict[str, Any]
_MODEL = "host"
# Stands for a tool the agent does not have, or whose name Rust refuses.
_OTHER = "other_tool"
_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
# No limit of the kernel's own on a call: `linch` applies the tool's.
_NO_TIMEOUT_MS = 7 * 24 * 3600 * 1000
_MAX_TURNS = 2**32 - 1


class Agent(linch.Agent):
    """`linch.Agent` whose runs the Rust kernel drives; it takes the same arguments.

    What differs from `linch.Agent`:

    - `run_store` is refused: a run is not durable yet. Use `linch.Agent`, or
      the `linch_rust` client with Postgres stores.
    - Each call's `PreToolUse` hooks and permission check run when the kernel
      starts the call, not for the whole batch first, and each call that asks
      sends its own `PermissionRequestEvent`.
    - Only calls of a tool with `scope="read"` and `parallel=True` run
      together; a tool whose `parallel` is a function runs alone.
    - The loop guard counts identical calls among the latest 50, and a write
      or exec call that succeeds with a new input starts the count of the
      others again.

    Args:
        server: A started `Server` to drive the runs with. When absent, the
            runs going on in one event loop share a `linch-server` child
            process, which starts with the first and exits with the last.
    """

    def __init__(self, *args: Any, server: Server | None = None, **kwargs: Any) -> None:
        if kwargs.get("run_store") is not None:
            raise ConfigError(
                "linch_rust.compat.Agent does not take a run_store: its runs are not durable. "
                "Use linch.Agent, or linch_rust with Postgres stores"
            )
        super().__init__(*args, **kwargs)
        self._rust_server = server

    async def _open_loop_driver(self, session: Session, *, max_turns: int) -> LoopDriver | None:
        return await _Driver.open(self, session, max_turns, self._rust_server)


@dataclass
class _Shared:
    """The server the runs of one event loop share, while there are any."""

    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    server: Server | None = None
    runs: int = 0


_shared: WeakKeyDictionary[asyncio.AbstractEventLoop, _Shared] = WeakKeyDictionary()


async def _acquire() -> Server:
    shared = _shared.setdefault(asyncio.get_running_loop(), _Shared())
    async with shared.lock:
        if shared.server is None:
            server = Server()
            await server.start()
            shared.server = server
        shared.runs += 1
        return shared.server


async def _release() -> None:
    shared = _shared[asyncio.get_running_loop()]
    async with shared.lock:
        shared.runs -= 1
        if shared.runs == 0 and shared.server is not None:
            server, shared.server = shared.server, None
            await server.close()


@dataclass
class _Asked:
    """What the kernel does next, and where its answer goes."""

    kind: Literal["model", "tool", "stop", "ended"]
    answer: asyncio.Future[Any] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    call_id: str = ""
    # Whether a model call offers no tool: the guard wants the final answer.
    forced: bool = False
    error: BaseException | None = None


class _Driver:
    """One run of the Rust kernel, whose model and tools are the Python loop's.

    The kernel asks for a model call, a tool call or the end of the run
    through its own requests; each waits in `_asks` until the loop gets there.
    """

    def __init__(self, guard: LoopGuard | None) -> None:
        self._guard = guard
        self._asks: asyncio.Queue[_Asked] = asyncio.Queue()
        self._model: _Asked | None = None
        self._peeked: _Asked | None = None
        self._trip: LoopGuardEvent | None = None
        self._tripped = asyncio.Event()
        self._declared: set[str] = set()
        self._batches = 0
        self._server: Server | None = None
        self._shares = False
        self._agent: RustAgent | None = None
        self._run: Run | None = None
        self._pump: asyncio.Task[None] | None = None

    @classmethod
    async def open(
        cls, agent: Agent, session: Session, max_turns: int, server: Server | None
    ) -> _Driver:
        driver = cls(agent.loop_guard)
        try:
            await driver._start(agent, session, max_turns, server)
        except BaseException:
            await driver.close()
            raise
        return driver

    async def _start(
        self, agent: Agent, session: Session, max_turns: int, server: Server | None
    ) -> None:
        if server is None:
            server = await _acquire()
            self._shares = True
        self._server = server

        @callback("stop", "linch-compat", 1)
        async def stop(request: JsonObject) -> JsonObject:
            return await self._ask(_Asked("stop"))

        registry = session.tools_override or agent.tools
        tools = {
            tool.name: _parallel(tool) for tool in registry.list() if _NAME.fullmatch(tool.name)
        }
        tools[_OTHER] = False
        self._declared = set(tools)
        self._agent = await server.open_agent(
            _config(self._guard, max_turns, agent.max_tool_concurrency),
            tools=[self._tool(name, parallel) for name, parallel in tools.items()],
            callbacks=[stop],
            provider=self,
        )
        self._run = await self._agent.run("compat", "go")
        self._pump = asyncio.create_task(self._watch(self._run))

    def _tool(self, name: str, parallel: bool) -> HostTool:
        async def call(ctx: ToolContext, call: str) -> str:
            failed = await self._ask(_Asked("tool", call_id=ctx.tool_use_id))
            if failed:
                raise ToolError("failed", code="host_tool_error")
            return "ok"

        return HostTool(
            name=name,
            description="",
            input_schema={"type": "object"},
            scope="read" if parallel else "exec",
            timeout_ms=_NO_TIMEOUT_MS,
            fn=call,
            context_param="ctx",
        )

    async def _ask(self, asked: _Asked) -> Any:
        self._asks.put_nowait(asked)
        return await asked.answer

    async def _watch(self, run: Run) -> None:
        """Keep the guard's last event, and say when the run ended."""
        error: BaseException | None = None
        try:
            async for envelope in run:
                if isinstance(envelope.event, LoopGuardEvent):
                    self._trip = envelope.event
                    self._tripped.set()
        except LinchError as failure:
            error = failure
        self._asks.put_nowait(_Asked("ended", error=error))

    async def stream(self, request: JsonObject) -> AsyncIterator[JsonObject]:
        """The model call of the kernel (`HostProvider`): the loop's own response, reduced."""
        blocks: list[ToolUseBlock] = await self._ask(_Asked("model", forced=not request["tools"]))
        yield {"type": "message_start", "model": _MODEL}
        yield {"type": "text_delta", "text": "answer"}
        for index, block in enumerate(blocks):
            id = self._call_id(index)
            name = block.name if block.name in self._declared else _OTHER
            digest = _call_digest(block.name, block.input)
            yield {"type": "tool_use_start", "id": id, "name": name}
            yield {"type": "tool_use_input_delta", "id": id, "json_delta": f'{{"call":"{digest}"}}'}
            yield {"type": "tool_use_end", "id": id}
        usage = dict.fromkeys(
            ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens"), 0
        )
        reason = "tool_use" if blocks else "end_turn"
        yield {"type": "message_end", "stop_reason": reason, "usage": usage}

    def _call_id(self, index: int) -> str:
        return f"call_{self._batches}_{index}"

    async def next_turn(self) -> bool:
        if self._model is not None:
            # The last turn called no tool and the loop wants another: its
            # answer was sent back.
            self._model.answer.set_result([])
            self._model = None
            stop = await self._next("stop")
            if stop.kind == "stop":
                stop.answer.set_result({"action": "continue", "feedback": "again"})
            else:
                self._peeked = stop
        asked = await self._next("model")
        if asked.kind == "ended":
            return False
        self._model = asked
        return True

    async def _next(self, *kinds: str) -> _Asked:
        """What the kernel asks next: one of `kinds`, or the run's end at a limit."""
        asked, self._peeked = self._peeked or await self._asks.get(), None
        if asked.kind == "ended":
            if asked.error is not None:
                raise asked.error
            if self._trip is not None:
                return asked
        elif asked.kind in kinds:
            return asked
        raise LinchError(f"the Rust kernel went on with {asked.kind}, not {' or '.join(kinds)}")

    async def run_tools(
        self, blocks: list[ToolUseBlock], run: RunCall
    ) -> AsyncGenerator[Event, None]:
        assert self._model is not None
        self._batches += 1
        self._model.answer.set_result(blocks)
        self._model = None
        if len(blocks) == 1:
            # In the loop's own task, as `linch` runs a call that is alone.
            asked = await self._next("tool")
            async with aclosing(run(blocks[0])) as events:
                failed = True
                async for event in events:
                    failed = _failed(event, failed)
                    yield event
            asked.answer.set_result(failed)
            return
        out: asyncio.Queue[Event | _Asked | BaseException] = asyncio.Queue()
        by_id = {self._call_id(index): block for index, block in enumerate(blocks)}

        async def one(asked: _Asked) -> None:
            try:
                failed = True
                async with aclosing(run(by_id[asked.call_id])) as events:
                    async for event in events:
                        failed = _failed(event, failed)
                        out.put_nowait(event)
                out.put_nowait(asked)
                asked.answer.set_result(failed)
            except BaseException as error:
                out.put_nowait(error)
                if not isinstance(error, Exception):
                    raise

        async def start() -> None:
            try:
                for _ in blocks:
                    tasks.append(asyncio.create_task(one(await self._next("tool"))))
            except Exception as error:
                out.put_nowait(error)

        tasks: list[asyncio.Task[None]] = []
        tasks.append(asyncio.create_task(start()))
        left = len(blocks)
        try:
            while left:
                item = await out.get()
                if isinstance(item, BaseException):
                    raise item
                if isinstance(item, _Asked):
                    left -= 1
                else:
                    yield item
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    async def batch_done(self) -> LoopGuardDecision:
        self._peeked = asked = await self._next("model")
        if asked.kind == "model" and not asked.forced:
            return LoopGuardDecision(action="continue", reason="", detail="")
        await self._tripped.wait()
        trip = self._trip
        assert trip is not None
        if trip.reason == "max_turns":
            return LoopGuardDecision(action="continue", reason="", detail="")
        action = "force_final" if asked.kind == "model" else "stop"
        return LoopGuardDecision(action=action, reason=trip.reason, detail=self._detail(trip))

    def _detail(self, trip: LoopGuardEvent) -> str:
        """`trip`'s detail in the words of `linch`."""
        found = re.match(r"(Tool '.*' called with identical inputs \d+ time\(s\))", trip.detail)
        if found is None or self._guard is None:
            return trip.detail
        return f"{found[1]} (limit: {self._guard.max_identical_tool_calls})."

    async def close(self) -> None:
        """Drop the kernel's run where it stands; nothing of it is kept."""
        if self._pump is not None:
            self._pump.cancel()
            await asyncio.gather(self._pump, return_exceptions=True)
        try:
            if self._run is not None:
                await self._run.cancel()
                await self._run.result()
            if self._agent is not None:
                await self._agent.close()
        except LinchError:
            pass  # The server is gone, and the run with it.
        finally:
            if self._shares:
                self._shares = False
                await _release()


def _parallel(tool: Any) -> bool:
    return tool.scope == "read" and getattr(tool, "parallel", None) is True


def _failed(event: Event, failed: bool) -> bool:
    return event.is_error if isinstance(event, ToolCallEndEvent) else failed


def _config(guard: LoopGuard | None, max_turns: int, concurrency: int) -> AgentConfig:
    limits: Mapping[str, Any] = {
        # Only the input counts, as in `linch`; the kernel never sees a result.
        "max_identical_tool_calls": 0,
        "max_identical_inputs": guard.max_identical_tool_calls if guard else 0,
        "max_consecutive_failures": guard.max_consecutive_failures if guard else 0,
        "force_final_answer": guard.force_final_answer if guard else False,
    }
    spec: JsonObject = {
        "model": _MODEL,
        "max_tool_concurrency": concurrency,
        "loop_guard": limits,
    }
    if max_turns < _MAX_TURNS:
        spec["max_turns"] = max_turns
    config = {
        "namespace": "compat",
        "spec": spec,
        "provider": {"id": "host"},
        "permissions": {"mode": "skip_dangerous", "project_root": "/"},
    }
    return cast(AgentConfig, config)
