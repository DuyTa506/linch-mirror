# Switch from Python Linch

[Tiếng Việt](../vi/usage/compat.md)

An application written against `linch` runs on the Rust kernel by changing one
import:

```python
from linch_rust.compat import Agent  # was: from linch import Agent
```

```bash
pip install 'linch-rust[compat]'
```

`compat` needs a `linch` newer than 3.2.0; an older one fails the import with
a message that says so.

## What runs where

| In your process, by `linch` | In `linch-server`, by the Rust kernel |
|---|---|
| Providers, tools, hooks, permissions, sessions and their stores, options, structured output, retries, events | How many turns a run may take, the order and parallelism of each batch's tool calls, the loop guard |

`Agent` is a subclass of `linch.Agent` and takes the same arguments. Your
provider objects, tools, hooks and event `isinstance` checks stay as they are,
and a run sees the context variables of its caller.

This is a way to move, not a way to go faster: each decision is a few messages
over a pipe, about 2 ms a turn with a debug build of the server. For the
kernel's own durable runs, tools and stores, write the agent as a
[config](./agent.md) instead.

## What differs

- `run_store` is refused with a `ConfigError`: these runs are not durable.
- `PreToolUse` hooks and the permission check of a call run when the kernel
  starts that call, not for the whole batch first. Each call that asks sends
  its own `PermissionRequestEvent`.
- Only calls of a tool with `scope="read"` and `parallel=True` run together. A
  tool whose `parallel` is a function runs alone.
- The loop guard counts identical calls among the latest 50, and a write or
  exec call that succeeds with a new input starts the count of the others
  again.
- A subagent's own loop stays the Python one.

## The server process

The runs going on in one event loop share a `linch-server` child process. It
starts with the first of them and exits when the last one ends. To keep one,
pass a started [`Server`](./server.md); you close it:

```python
async with Server() as server:
    agent = Agent(model="...", provider=provider, server=server)
```
