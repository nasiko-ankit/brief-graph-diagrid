# brief-graph-diagrid

A research-brief agent for [Nasiko](https://nasiko.io) that survives crashes. Ask it about any
topic. It searches the web, lets you pick the best source, reads it, and writes a short brief.
It records the brief in a graph and saves it to your workspace. Kill the agent halfway through
and it carries on where it stopped, without redoing or re-charging finished steps.

Version **1.1.5** · A2A agent · LangGraph · optional durable mode on Diagrid Catalyst (hosted Dapr)

---

## What the agent does

One job is **seven steps in two runs**. Between the runs it asks you a question:

```
You: "Write a brief on solid-state batteries"

Run 1   plan ─► search ─► shortlist          then asks: "Which source should I read in full? 1, 2 or 3"
                                             (the job waits here; nothing else runs)
You: "2"

Run 2   read ─► write ─► graph ─► save        then replies with the brief and the credit ledger
```

| Step | What happens | Tool it calls |
|---|---|---|
| **plan** | The LLM turns your request into a topic and a search query | LLM |
| **search** | Runs a web search | `firecrawl_search` (MCP) |
| **shortlist** | Picks three sources and asks you to choose one (human-in-the-loop) | LLM |
| **read** | Reads the chosen page in full as markdown | `firecrawl_scrape` (MCP) |
| **write** | Writes the brief from that page | LLM |
| **graph** | Adds the topic, the brief and its sources to a Relate (Neo4j's embedded graph database) file, `briefs/graph.rl`, in your workspace | `read_file`, `save_file` (MCP) |
| **save** | Saves the brief as `briefs/<topic>-<job>.md` in your workspace | `save_file` (MCP) |

### The credit ledger

Each step costs **2 of the job's 14 credits**. Every reply ends with a ledger of the steps that
ran, which process ran each one (a new id on every start), and what each step called. If a step
ever ran twice, for example because a restart repeated it, the ledger shows it at once. A step
that would go over the budget is refused.

### What "durable" means here

Without Catalyst, the graph runs inside the agent process. If the pod dies mid-job, that run is
lost.

With Catalyst settings present (see [step 4](#4-optional-turn-on-durable-mode-diagrid-catalyst)),
**every run is a Dapr workflow** and every step is a durable activity:

- **Crash recovery.** Kill the pod mid-job. On the new pod the workflow continues from the last
  finished step. Finished steps are not run or charged again. If your chat connection broke,
  Nasiko asks the agent for the task (A2A `GetTask`) and delivers the finished result. The card
  advertises this with the `urn:nasiko:a2a:resumable-tasks:v1` extension.
- **Retry-safe writes.** Workflow activities are *at least once*: a step can be repeated after a
  crash. The `graph` and `save` steps check whether their earlier attempt already wrote the file
  before writing again. If so, the reply lists the step under "Replayed after a restart" and no
  duplicate is written.
- **Where the job stands.** The agent keeps a small job record per conversation in Nasiko's agent
  state store: waiting for your choice, waiting for an approval, or running. A new message after
  a crash delivers what Catalyst finished. It does not start a second job.

### Approvals

If a tool the agent needs is set to **Ask** on Nasiko (for example `save_file`), the step pauses
and Nasiko shows an approval request. Approve it and send any message: the job continues from
that step, and steps that already finished are not re-run. Reply **Cancel** to stop the job.

---

## Run it on Nasiko

You need a Nasiko account that can deploy agents.

### 1. Deploy the agent (UI)

1. Open **Agents → Deploy an agent**.
2. Choose how to deploy:
   - **From GitHub**: connect GitHub, pick this repository and branch `main`. Nasiko clones and
     builds it.
   - **Upload a zip**: zip this folder (`AgentCard.json` and `Dockerfile` at the top level) and drop
     it on the page.
3. **Name**: `brief-graph-diagrid`. Leave **Version** empty: Nasiko reads `1.1.5` from
   `AgentCard.json`. Leave **Ports** at `8000`.
4. Click **Deploy** and wait for the build to finish. The agent shows as **Running** under
   **Agents**.

Prefer the terminal? Run this from inside this folder:

```sh
nasiko upload . --name brief-graph-diagrid --port 8000
```

You don't set an LLM key, an MCP token or a state URL yourself. Nasiko injects them when it
deploys the agent (see below).

### 2. LLM configuration

The agent calls an OpenAI-compatible chat API using `OPENAI_BASE_URL`, `OPENAI_API_KEY` and
`OPENAI_MODEL`. **Nasiko sets all three at deploy time** and points them at its LLM router. Every
model call is then traced, costed and counted against your budgets, and the agent holds no real
provider key.

To choose which model the agent uses:

1. Open **LLM router → Configs** and create a config: provider, model, optional fallback models,
   and optionally your own provider key (stored as a secret).
2. Under **LLM router → Agents**, attach the config to `brief-graph-diagrid`. Alternatively, mark
   a config as **your default** and it applies to all your agents that have none attached.

With no config attached, the router uses the platform's default model and key. If the platform
sets no model, the agent asks for `gpt-4o-mini`. Any capable chat model with JSON output works:
the plan and shortlist steps ask for structured JSON.

CLI equivalent: `nasiko llm-config --help`.

### 3. MCP gateway (web search and workspace tools)

The agent reaches every tool through **Nasiko's MCP gateway**. Nasiko injects `MCP_GATEWAY_URL`
and `MCP_GATEWAY_TOKEN` at deploy time. The agent needs two kinds of tools:

**a) Web search and reading: Firecrawl.** The agent looks the tools up by name
(`firecrawl_search`, `firecrawl_scrape`). Any MCP server that exposes those two names works.

1. Open **MCP servers → Register server**.
2. Enter Firecrawl's remote MCP URL (from Firecrawl's docs) and your Firecrawl API key, using the
   auth type Firecrawl's docs give.
3. Open the server, go to **Agents**, and enable it for `brief-graph-diagrid`. You can also do
   this from the agent's own **MCP** tab. Access is deny-by-default: until you enable a server for
   the agent, the agent cannot see its tools. The search step then fails with "the platform did
   not grant this agent the 'firecrawl_search' tool".

**b) Your workspace: `read_file` and `save_file`.** These come from Nasiko's built-in
**workspace** server, which is on for every agent on Nasiko Enterprise. Nothing to set up. The
brief and the graph file then appear in your workspace under `briefs/`.

**Tool rules.** For each tool you can choose **Allow** (runs without asking), **Ask** (pauses for
your approval each call; see [Approvals](#approvals)) or **Block**. Set `save_file` to **Ask** to
see the approval flow.

If the gateway's tool search is on and a tool isn't in the agent's first listing, the agent
finds it with `nasiko_search_tools` and calls it through `nasiko_call_tool`. No setup needed.

### 4. (Optional) Turn on durable mode: Diagrid Catalyst

Without this step the agent works fully but runs in process (no crash recovery).

1. In [Diagrid Catalyst](https://www.diagrid.io/catalyst), create a project and an **App ID for
   this agent alone**. Two agents sharing one App ID would take each other's workflow work.
2. Set these three as **agent secrets** on Nasiko. On the CLI:

   ```sh
   nasiko secrets set DAPR_HTTP_ENDPOINT <project HTTP endpoint> --agent brief-graph-diagrid
   nasiko secrets set DAPR_GRPC_ENDPOINT <project gRPC endpoint> --agent brief-graph-diagrid
   nasiko secrets set DAPR_API_TOKEN     <this App ID's API token> --agent brief-graph-diagrid
   nasiko restart brief-graph-diagrid
   ```

   You can also add them as **Environment variables** under **Advanced** when you deploy.

3. Check the logs (`nasiko logs brief-graph-diagrid`). You should see
   `durable mode: each run is a Catalyst workflow`. If only some of the three are set, the agent
   logs which ones are missing and runs in process.

No Dapr sidecar is needed: the agent connects out to Catalyst; Catalyst never calls in.

The job record and the "already written?" checks use Nasiko's agent state store
(`NASIKO_STATE_URL`, `NASIKO_AGENT_TOKEN`). Nasiko injects both when it deploys the agent.

### 5. Chat with it

1. Open **Chat**, pick `brief-graph-diagrid` (or let Nasiko route to it), and ask something like
   *"Write a brief on solid-state batteries."*
2. It replies with three sources and asks which to read. Answer `1`, `2` or `3`.
3. It replies with the brief, where it saved it, and the credit ledger.
4. Open **Sessions** to see the trace: each step, every LLM call with its tokens and cost, and
   every MCP tool call.

**Try a crash.** With durable mode on, delete the agent's pod (or restart the agent) while run 2 is
going. Nasiko recovers the reply, and the ledger shows each step once. To crash at a precise step
on purpose, set the agent secret `CRASH_AT_STEP` to a step name (for example `write`). The process
then exits the first time a job reaches that step, once per job; the restarted pod carries on
normally.

---

## Run it locally

```sh
docker build -t brief-graph-diagrid .
docker run -p 8000:8000 \
  -e OPENAI_API_KEY=sk-... \
  -e MCP_GATEWAY_URL=... -e MCP_GATEWAY_TOKEN=... \
  brief-graph-diagrid
```

It serves A2A (JSON-RPC, streaming) on port 8000. Outside Nasiko there is no gateway or state
store unless you provide them. Without an MCP gateway, the search step reports that the tool
isn't available.

### All settings

| Variable | Set by Nasiko? | Purpose |
|---|---|---|
| `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `OPENAI_MODEL` (or `MODEL`) | yes | LLM access (default model `gpt-4o-mini`) |
| `MCP_GATEWAY_URL`, `MCP_GATEWAY_TOKEN` | yes | MCP tools |
| `MCP_GATEWAY_TIMEOUT_SECS` | no | Per-call gateway timeout |
| `NASIKO_STATE_URL`, `NASIKO_AGENT_TOKEN` | yes | Durable job records and key-value state |
| `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`, `OTEL_LOGS_EXPORTER` | yes | Traces and logs |
| `DAPR_HTTP_ENDPOINT`, `DAPR_GRPC_ENDPOINT`, `DAPR_API_TOKEN` | no, you set them | Durable mode on Catalyst |
| `CRASH_AT_STEP` | no | Testing only: exit at the named step |

## Code map

| File | What it holds |
|---|---|
| `src/__main__.py` | Start-up: A2A server, clients from the environment, in-process vs durable |
| `src/graph.py` | The LangGraph, the two runs, and the per-conversation job record |
| `src/steps.py` | The seven steps |
| `src/durable.py` | Diagrid Catalyst runner and crash recovery |
| `src/ledger.py` | The credit ledger |
| `src/toolbox.py`, `src/nasiko_mcp.py` | MCP gateway client, tool lookup, approvals |
| `src/graphdb.py` | The Relate graph file |
| `src/nasiko_state.py`, `src/store.py` | Nasiko agent state store client |
| `src/nasiko_hitl.py` | The "which source?" question |
| `src/telemetry.py`, `src/nasiko_trace.py` | OpenTelemetry |

## Tests

```sh
pip install -r requirements.txt -r requirements-dev.txt
pytest
```

## Licences of notable dependencies

`diagrid` is BUSL-1.1; `relate-db` is Apache-2.0.
