# brief-graph-diagrid

An A2A agent that writes a short research brief on any topic in seven durable steps:

1. plan a web search
2. run it
3. shortlist three sources and ask you which one to read in full (human-in-the-loop)
4. read the chosen source
5. write the brief
6. add it to a Relate (Neo4j) graph file in your workspace (`briefs/graph.rl`)
7. save the brief there as markdown

Each step costs 2 of the job's 14 credits, and the reply ends with the credit ledger, so a step that ran twice shows up at once.

It is built to test durable execution with [Diagrid Catalyst](https://www.diagrid.io/) / Dapr workflows: kill the agent mid-job and it resumes without repeating finished steps. The graph and save steps are retry-safe, because workflow activities are at-least-once.

Version: **1.1.5** (see `AgentCard.json`).

## Running

```sh
docker build -t brief-graph-diagrid .
docker run -p 8000:8000 -e OPENAI_API_KEY=... brief-graph-diagrid
```

The agent serves A2A (JSON-RPC, streaming) on port 8000.

### Configuration

| Variable | Purpose |
| --- | --- |
| `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL` / `MODEL` | Model access |
| `MCP_GATEWAY_URL`, `MCP_GATEWAY_TOKEN`, `MCP_GATEWAY_TIMEOUT_SECS` | MCP tools (web search, page reading, workspace files) |
| `NASIKO_STATE_URL`, `NASIKO_AGENT_TOKEN` | Durable task and key-value state |
| `DAPR_*` | Turns on durable mode (Diagrid Catalyst / Dapr workflow); without it the graph runs in-process |
| `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`, `OTEL_LOGS_EXPORTER` | Telemetry |
| `CRASH_AT_STEP` | Testing only: crash the process at the named step to exercise recovery |

On the Nasiko platform these are injected at deploy time.

## Tests

```sh
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

## Licences of notable dependencies

`diagrid` is BUSL-1.1; `relate-db` is Apache-2.0.
