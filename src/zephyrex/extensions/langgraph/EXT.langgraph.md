# LangGraph agents

Runs agents that live on LangGraph servers, and lets those agents use this server.

## Calling their agents

Add a provider instance of `langgraph_server` per server: its `url`, and its API key if it wants one. A server on a private network must be named in `EGRESS_ALLOWED_HOSTS`. The abilities, each acting for one user and reaching only the servers that user can see:

| Ability | What it does |
|---|---|
| `list_langgraph_servers` | The servers the user can see |
| `list_langgraph_agents` | A server's agents |
| `start_langgraph_thread` | Starts a thread, whose runs remember one another; only the user who started it can use it from here |
| `run_langgraph_agent` | Runs an agent to its end: a `message`, or the graph's own `input` |
| `read_langgraph_thread` | A thread's state now |

An agent that stops to ask something returns its `questions`. Run it again on the same thread with an `answer`.

A run is sent once: it may have acted before it failed, so it is never retried. It may take up to 5 minutes, and is cancelled when the caller stops waiting. A thread started here is marked with who started it (a keyed hash, in its metadata; changing `JWT_SECRET` makes earlier threads "not found" to all), and is "not found" to anyone else. A thread started some other way has no mark: anyone who may use the server and knows its id can read it and go on from it. Whoever holds the server's own API key can read every thread.

## Their agents using this server

Set `MCP=true`. Every route is then a tool at `/mcp`, which LangGraph reads with its own `langchain-mcp-adapters` package:

```python
from langchain_mcp_adapters.client import MultiServerMCPClient

tools = await MultiServerMCPClient(
    {
        "zephyrex": {
            "transport": "streamable_http",
            "url": "https://api.example.com/mcp",
            "headers": {"Authorization": f"Bearer {token}"},
        }
    }
).get_tools()
```

A tool does what the token's user may do, and no more. An ability that has no route is not among them; an agent here that holds it can be asked instead.

## Not included

This server does not run a LangGraph server of its own. LangGraph's server is under the Elastic License, and runs beside this one like any other.
