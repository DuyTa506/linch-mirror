"""A `host` provider: the model calls of an agent made in this process."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from scripted import MODEL, config, text_turn, tool_turn

from linch_rust import (
    ErrorEvent,
    HostProviderError,
    PartialAssistantEvent,
    ResultEvent,
    Server,
    tool,
)


def _host(**spec: Any) -> Any:
    found = config([], spec={"model": MODEL, **spec})
    found["provider"] = {"id": "host"}
    return found


class Replies:
    """Answers each call with the next item: a scripted turn, or an error to raise."""

    def __init__(self, *turns: dict[str, Any] | Exception) -> None:
        self.turns = list(turns)
        self.requests: list[dict[str, Any]] = []

    async def stream(self, request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
        self.requests.append(request)
        turn = self.turns.pop(0)
        if isinstance(turn, Exception):
            raise turn
        for event in turn["events"]:
            yield event


async def test_the_model_calls_of_a_run_are_made_here() -> None:
    @tool(scope="read")
    async def lookup(q: str) -> str:
        return f"found {q}"

    provider = Replies(tool_turn("call_1", "lookup", {"q": "x"}), text_turn("It is x."))
    async with Server() as server:
        agent = await server.open_agent(_host(), tools=[lookup], provider=provider)
        envelopes = [e async for e in await agent.run("s1", "Look up x")]

    first, second = provider.requests
    assert first["model"] == MODEL and [t["name"] for t in first["tools"]] == ["lookup"]
    assert "found x" in str(second["messages"][-1])
    assert any(isinstance(e.event, PartialAssistantEvent) for e in envelopes)
    result = envelopes[-1].event
    assert isinstance(result, ResultEvent) and result.final_text == "It is x."


async def test_an_error_by_class_is_retried_and_another_exception_is_not() -> None:
    busy = HostProviderError("busy", "status", status=503, retry_after=0.0)
    retried = Replies(busy, text_turn("done"))
    broken = Replies(RuntimeError("no such key"), text_turn("never"))
    async with Server() as server:
        spec = {"provider_retry": {"base_delay_ms": 1, "max_delay_ms": 1}}
        agent = await server.open_agent(_host(**spec), provider=retried)
        result = await (await agent.run("s1", "go")).result()
        assert isinstance(result, ResultEvent) and result.final_text == "done"

        agent = await server.open_agent(_host(**spec), provider=broken)
        envelopes = [e async for e in await agent.run("s1", "go")]
    assert len(retried.requests) == 2 and len(broken.requests) == 1
    [error] = [e.event for e in envelopes if isinstance(e.event, ErrorEvent)]
    assert "no such key" in str(error.error)


async def test_a_cancelled_run_closes_the_stream() -> None:
    started, closed = asyncio.Event(), asyncio.Event()

    class Waits:
        async def stream(self, request: dict[str, Any]) -> AsyncIterator[dict[str, Any]]:
            try:
                yield {"type": "message_start", "model": MODEL}
                started.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

    async with Server() as server:
        agent = await server.open_agent(_host(), provider=Waits())
        run = await agent.run("s1", "go")
        await asyncio.wait_for(started.wait(), 5)
        assert await run.cancel()
        result = await run.result()
        await asyncio.wait_for(closed.wait(), 5)
    assert isinstance(result, ResultEvent) and result.subtype == "aborted"


async def test_a_host_provider_config_needs_one() -> None:
    async with Server() as server:
        with pytest.raises(ValueError, match="provider="):
            await server.open_agent(_host())
