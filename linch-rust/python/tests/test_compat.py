"""`linch_rust.compat.Agent` against `linch.Agent`: the same script, the same events."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import AsyncIterator, Callable
from contextvars import ContextVar
from typing import Any

import pytest

linch = pytest.importorskip("linch")
pytest.importorskip("linch.loop.driver")

from linch import InMemorySessionStore, RunOptions  # noqa: E402
from linch.config import FeatureFlags  # noqa: E402
from linch.errors import ConfigError, ProviderError  # noqa: E402
from linch.events import LoopGuardEvent, ResultEvent, ToolCallStartEvent  # noqa: E402
from linch.hooks import HookResult  # noqa: E402
from linch.loop_guard import LoopGuard  # noqa: E402
from linch.tools import ToolRegistry, ToolResult  # noqa: E402
from linch.types import Usage  # noqa: E402

from linch_rust import Server, compat  # noqa: E402

VOLATILE = {
    "duration_ms", "run_id", "session_id", "timestamp", "trace_id", "call_id", "logical_call_id",
}  # fmt: skip
Turn = str | list[tuple[str, dict[str, Any]]] | Exception


class Scripted:
    """Plays its turns: a text, a list of tool calls, or an error; keeps each request."""

    id = "scripted"

    def __init__(self, turns: list[Turn]) -> None:
        self.turns = list(turns)
        self.requests: list[Any] = []
        self.ids = 0

    def context_window(self, model: str) -> int:
        return 128_000

    async def stream(self, req: Any) -> AsyncIterator[dict[str, Any]]:
        tools = [tool["name"] for tool in req.tools]
        self.requests.append((_plain(req.messages), tools, req.tool_choice))
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        yield {"type": "message_start", "model": req.model}
        if isinstance(turn, str):
            yield {"type": "text_delta", "text": turn}
        else:
            for name, input in turn:
                self.ids += 1
                id = f"t{self.ids}"
                yield {"type": "tool_use_start", "id": id, "name": name}
                yield {"type": "tool_use_input_delta", "id": id, "json_delta": json.dumps(input)}
                yield {"type": "tool_use_end", "id": id}
        reason = "end_turn" if isinstance(turn, str) else "tool_use"
        usage = Usage(input_tokens=3, output_tokens=2)
        yield {"type": "message_end", "stop_reason": reason, "usage": usage}


class Echo:
    description = "Echo."
    input_schema = {"type": "object", "properties": {"q": {"type": "string"}}}

    def __init__(self, name: str, scope: str = "read", fail: bool = False) -> None:
        self.name, self.scope, self.parallel, self.fail = name, scope, scope == "read", fail

    def permission_key(self, input: dict[str, Any]) -> str:
        return self.name

    def validate(self, raw: Any) -> dict[str, Any]:
        return dict(raw)

    def summarize(self, input: Any) -> str:
        return self.name

    async def execute(self, input: dict[str, Any], ctx: Any) -> Any:
        return ToolResult(content=f"{self.name}: {input.get('q')}", is_error=self.fail)


def _registry(*tools: Any) -> Any:
    registry = ToolRegistry()
    for tool in tools:
        registry.register(tool)
    return registry


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if k not in VOLATILE}
    if isinstance(value, list | tuple):
        return [_plain(item) for item in value]
    if hasattr(value, "__dataclass_fields__"):
        fields = {name: getattr(value, name) for name in value.__dataclass_fields__}
        return {"kind": type(value).__name__, **_plain(fields)}
    return value


async def _run(cls: Any, turns: list[Turn], opts: Any = None, **kwargs: Any) -> Any:
    provider = Scripted(turns)
    tools = [Echo("Look"), Echo("Seek"), Echo("Put", "write"), Echo("Broken", fail=True)]
    settings: dict[str, Any] = {
        "model": "m",
        "permissions": {"mode": "skip-dangerous"},
        "features": FeatureFlags(skills=False, subagents=False, mcp=False),
        "session_store": InMemorySessionStore(),
        "run_store": None,
        **kwargs,
    }
    agent = cls(provider=provider, tools=_registry(*tools), **settings)
    try:
        session = await agent.session("s1")
        events = [_plain(event) async for event in session.run("go", opts)]
        return events, provider.requests, _plain(session.full_history)
    finally:
        await agent.close()


class Hooks:
    """Rewrites one call, answers one itself, and sends the first answer back."""

    def __init__(self) -> None:
        self.sent_back = False

    async def on_pre_tool_use(self, ctx: Any) -> Any:
        if ctx.input.get("q") == "rewrite":
            return HookResult.mutate(input={"q": "rewritten"})
        if ctx.input.get("q") == "resolve":
            return HookResult.resolve(tool_result=ToolResult(content="from the hook"))
        if ctx.input.get("q") == "block":
            return HookResult.block("not that one")
        return HookResult.continue_()

    async def on_stop(self, ctx: Any) -> Any:
        if self.sent_back:
            return HookResult.continue_()
        self.sent_back = True
        return HookResult.force_continue("say more")


LOOK = [("Look", {"q": "a"})]
SCHEMA = {"name": "a", "schema": {"type": "object", "required": ["n"]}}
CASES: dict[str, tuple[list[Any], Callable[[], dict[str, Any]]]] = {
    "text": (["hello"], dict),
    "tools": ([LOOK, [("Put", {"q": "b"})], "done"], dict),
    "unknown tool": ([[("Nope", {})], "done"], dict),
    "max turns": ([[("Look", {"q": str(n)})] for n in range(5)], lambda: {"max_turns": 3}),
    "one turn": ([LOOK], lambda: {"max_turns": 1}),
    "guard stops": ([LOOK] * 5, dict),
    "guard off": ([LOOK] * 5 + ["done"], lambda: {"loop_guard": None}),
    "forced answer": (
        [LOOK] * 3 + ["what I know"],
        lambda: {"loop_guard": LoopGuard(force_final_answer=True)},
    ),
    "failures": ([[("Broken", {"q": str(n)})] for n in range(5)], dict),
    "failures forced": (
        [[("Broken", {"q": str(n)})] for n in range(3)] + ["sorry"],
        lambda: {"loop_guard": LoopGuard(force_final_answer=True)},
    ),
    "hooks": (
        [[("Look", {"q": q})] for q in ("rewrite", "resolve", "block")] + ["short", "longer"],
        lambda: {"hooks": [Hooks()]},
    ),
    "schema retry": (
        ["not json", '{"n": 1}'],
        lambda: {"output_schema": SCHEMA, "structured_output_retries": 1},
    ),
    "provider error": ([ProviderError("no", retryable=False)], dict),
    "provider retry": (
        [ProviderError("busy", retryable=True), "done"],
        lambda: {"max_retries": 1},
    ),
}


@pytest.mark.parametrize("name", CASES)
async def test_a_run_is_the_same_as_on_linch(name: str) -> None:
    turns, kwargs = CASES[name]
    want = await _run(linch.Agent, turns, **kwargs())
    got = await _run(compat.Agent, turns, **kwargs())
    assert got == want


async def test_calls_of_one_batch_give_the_same_results() -> None:
    calls = [("Look", {"q": "a"}), ("Seek", {"q": "b"}), ("Put", {"q": "c"}), ("Look", {"q": "d"})]
    turns: list[Turn] = [calls, "done"]
    want = await _run(linch.Agent, turns)
    got = await _run(compat.Agent, turns)
    assert got[1:] == want[1:]

    def by_text(events: list[Any]) -> list[str]:
        return sorted(json.dumps(event, sort_keys=True, default=str) for event in events)

    assert by_text(got[0]) == by_text(want[0])


async def test_read_calls_run_together_and_a_write_alone() -> None:
    running: set[str] = set()
    seen: list[frozenset[str]] = []

    class Slow(Echo):
        async def execute(self, input: dict[str, Any], ctx: Any) -> Any:
            running.add(self.name)
            await asyncio.sleep(0.05)
            seen.append(frozenset(running))
            running.discard(self.name)
            return ToolResult(content="ok")

    calls: list[Turn] = [[("A", {}), ("B", {}), ("W", {})], "done"]
    tools = _registry(Slow("A"), Slow("B"), Slow("W", "write"))
    agent = compat.Agent(
        model="m",
        provider=Scripted(calls),
        tools=tools,
        permissions={"mode": "skip-dangerous"},
        session_store=InMemorySessionStore(),
        run_store=None,
    )
    async for _ in (await agent.session()).run("go"):
        pass
    await agent.close()
    assert seen[0] == {"A", "B"} and seen[-1] == {"W"}


async def _aborted(cls: Any) -> Any:
    """Abort a run inside its tool, which gives up as a tool should; then run again."""
    entered = asyncio.Event()

    class Waits(Echo):
        async def execute(self, input: dict[str, Any], ctx: Any) -> Any:
            entered.set()
            while not ctx.signal.aborted:
                await asyncio.sleep(0.01)
            return ToolResult(content="gave up", is_error=True)

    agent = cls(
        model="m",
        provider=Scripted([[("Wait", {})], "after"]),
        tools=_registry(Waits("Wait")),
        permissions={"mode": "skip-dangerous"},
        session_store=InMemorySessionStore(),
        run_store=None,
    )
    session = await agent.session("s1")

    async def aborts() -> None:
        await entered.wait()
        session.abort()

    task = asyncio.create_task(aborts())
    first = [_plain(event) async for event in session.run("go")]
    await task
    second = [_plain(event) async for event in session.run("again")]
    await agent.close()
    return first, second, _plain(session.full_history)


async def test_an_aborted_run_is_the_same_as_on_linch() -> None:
    want = await _aborted(linch.Agent)
    assert await _aborted(compat.Agent) == want
    assert want[0][-1]["subtype"] == "aborted" and want[1][-1]["subtype"] == "success"


async def test_a_run_left_midway_frees_its_server() -> None:
    agent = compat.Agent(
        model="m",
        provider=Scripted([LOOK, "last"]),
        tools=_registry(Echo("Look")),
        permissions={"mode": "skip-dangerous"},
        session_store=InMemorySessionStore(),
        run_store=None,
    )
    stream = (await agent.session()).run("leave")
    async for event in stream:
        if isinstance(event, ToolCallStartEvent):
            break
    await stream.aclose()  # type: ignore[attr-defined]
    await agent.close()
    shared = compat._shared[asyncio.get_running_loop()]
    assert shared.runs == 0 and shared.server is None


async def test_hooks_and_tools_see_the_callers_context_and_deps() -> None:
    current: ContextVar[str] = ContextVar("current", default="unset")
    seen: list[Any] = []

    class Reads(Echo):
        async def execute(self, input: dict[str, Any], ctx: Any) -> Any:
            seen.append((current.get(), ctx.deps))
            return ToolResult(content="ok")

    current.set("caller")
    agent = compat.Agent(
        model="m",
        provider=Scripted([[("Read", {})], "done"]),
        tools=_registry(Reads("Read")),
        permissions={"mode": "skip-dangerous"},
        session_store=InMemorySessionStore(),
        run_store=None,
    )
    async for _ in (await agent.session()).run("go", RunOptions(deps="mine")):
        pass
    await agent.close()
    assert seen == [("caller", "mine")]


async def test_many_runs_share_one_server_and_leave_none() -> None:
    turns: list[Turn] = [LOOK, "done"]
    results = await asyncio.gather(*(_run(compat.Agent, turns) for _ in range(20)))
    assert all(events[-1]["subtype"] == "success" for events, _, _ in results)
    shared = compat._shared[asyncio.get_running_loop()]
    assert shared.runs == 0 and shared.server is None


@pytest.mark.parametrize("calls", [1, 2])
async def test_a_server_that_dies_midway_fails_the_run_and_the_next_gets_a_new_one(
    calls: int,
) -> None:
    class Kills(Echo):
        async def execute(self, input: dict[str, Any], ctx: Any) -> Any:
            server = compat._shared[asyncio.get_running_loop()].server
            if server is not None and input.get("q") == "0":
                os.kill(server.pid, signal.SIGKILL)
                await asyncio.sleep(0.1)
            return ToolResult(content="ok")

    agent = compat.Agent(
        model="m",
        provider=Scripted([[("Kill", {"q": str(n)}) for n in range(calls)], "after"]),
        tools=_registry(Kills("Kill")),
        permissions={"mode": "skip-dangerous"},
        session_store=InMemorySessionStore(),
        run_store=None,
    )
    session = await agent.session()
    async with asyncio.timeout(10):
        first = [event async for event in session.run("go")]
        second = [event async for event in session.run("again")]
    await agent.close()
    assert isinstance(first[-1], ResultEvent) and first[-1].subtype == "error"
    assert isinstance(second[-1], ResultEvent) and second[-1].final_text == "after"


async def test_a_server_of_the_callers_is_used_and_kept() -> None:
    async with Server() as server:
        for _ in range(2):
            events, _, _ = await _run(compat.Agent, ["hello"], server=server)
            assert events[-1]["subtype"] == "success"
        assert server.pid > 0


def test_a_run_store_is_refused() -> None:
    from linch import InMemoryRunStore

    with pytest.raises(ConfigError, match="run_store"):
        compat.Agent(model="m", provider=Scripted([]), run_store=InMemoryRunStore())


async def test_the_kernel_is_what_trips_the_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    def never(*_: Any) -> Any:
        raise AssertionError("linch's own guard ran")

    monkeypatch.setattr("linch.loop.tool_batch.evaluate_loop_guard", never)
    events, _, _ = await _run(compat.Agent, [LOOK] * 5)
    assert [e["reason"] for e in events if e["kind"] == LoopGuardEvent.__name__] == [
        "repeated_tool_call"
    ]
