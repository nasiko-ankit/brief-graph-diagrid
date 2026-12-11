"""The seven steps. Each makes the same fixed calls every time, so a repeat is easy to spot:

    plan       LLM ×1           the search query and the topic
    search     firecrawl_search  ×1
    shortlist  LLM ×1           three sources for the human to choose from
    read       firecrawl_scrape  ×1   the source the human chose
    write      LLM ×1           the brief, from that page only
    graph      read_file + save_file   the brief added to briefs/brief-graph/graph.rl (Relate)
    save       save_file ×1     the brief as markdown in the workspace (read_file first on a repeat)

`run_step` wraps every step: it refuses to start without credits, runs the step, then charges it
(ledger.py). A failure (no credits, a tool refused, nothing found) becomes `{"error": ...}` in the
state, which ends the run with that message instead of a crash Catalyst would retry. A tool under a
Nasiko `ask` rule (for example `read_file` called for a user who does not own this agent) becomes
`{"pause": ...}`: the step is NOT charged, the job waits for the approval, and the next message runs
the job again from that step (graph.py).

`graph` and `save` are safe to run twice. Dapr runs an activity at least once, so a pod that dies
after the write but before the step completes runs the step again; the repeat finds its own write
(graphdb.record; `save` reads the file back when an earlier attempt was started), writes nothing,
and marks its result `replayed` so the reply still shows the step ran again.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

import graphdb
import ledger
import prompts
import sources
from crash import maybe_crash
from nasiko_mcp import NasikoMcpClient
from store import Kv, KvConflict
from tool_loop import run_tool_loop
from toolbox import ApprovalNeeded, Toolbox, ToolProblem

log = logging.getLogger("brief_graph.steps")

SEARCH_LIMIT = 6
SHORTLIST_SIZE = 3


@dataclass(frozen=True)
class Deps:
    llm: Any
    model: str
    gateway: NasikoMcpClient | None
    kv: Kv
    traceparent: str | None
    today: str


class StepFailed(Exception):
    """The step cannot produce its result; the message is shown to the user."""


Body = Callable[[dict, Deps, list[str]], Awaitable[dict]]


async def run_step(name: str, state: dict, deps: Deps, body: Body) -> dict:
    if state.get("error") or state.get("pause"):
        return {}
    job_id = state["job_id"]
    calls: list[str] = []
    try:
        await ledger.ensure_funds(deps.kv, job_id, name)
        await maybe_crash(deps.kv, job_id, name)
        update = await body(state, deps, calls)
        await ledger.charge(deps.kv, job_id, name, calls)
    except ApprovalNeeded as e:
        return _pause(name, job_id, e)
    except (ledger.OutOfBudget, StepFailed, ToolProblem) as e:
        log.warning("step %s of job %s stopped: %s", name, job_id, e)
        return {"error": f"Step '{name}' stopped: {e}"}
    log.info("step %s of job %s done (%s)", name, job_id, ", ".join(calls))
    return update


def _pause(name: str, job_id: str, e: ApprovalNeeded) -> dict:
    request_id = e.pending.hitl_request_id
    log.info("step %s of job %s paused: %s awaits approval (request %s)", name, job_id, e.tool, request_id)
    return {"pause": {"step": name, "tool": e.tool, "hitl_request_id": request_id}}


async def first_attempt(kv: Kv, job_id: str, step: str) -> bool:
    """True the first time a job's step gets here; False on a repeat (an earlier attempt started)."""
    try:
        await kv.put(f"attempt/{job_id}/{step}", {"boot": ledger.BOOT}, if_match=0)
    except KvConflict:
        return False
    return True


class _NoTools:
    async def call_tool(self, name: str, arguments: Mapping[str, Any], traceparent: str):
        raise AssertionError(f"a tool-less model call tried to use {name!r}")


async def ask(deps: Deps, system: str, user: str, calls: list[str]) -> str:
    """One model call through the platform's LLM router, carrying the request's traceparent."""
    calls.append("llm")
    messages = ({"role": "system", "content": system}, {"role": "user", "content": user})
    result = await run_tool_loop(deps.llm, deps.model, messages, (), _NoTools(), deps.traceparent or "",
                                 max_iterations=1)
    return result.text.strip()


async def plan(state: dict, deps: Deps, calls: list[str]) -> dict:
    data = sources.model_json(await ask(deps, prompts.PLAN_SYSTEM, state["query"], calls)) or {}
    query = str(data.get("query") or state["query"]).strip()[:300]
    topic = str(data.get("topic") or state["query"]).strip()[:60]
    return {"plan": {"query": query, "topic": topic}}


async def search(state: dict, deps: Deps, calls: list[str]) -> dict:
    toolbox = Toolbox(deps.gateway, deps.traceparent)
    try:
        result = await toolbox.call("firecrawl_search", {"query": state["plan"]["query"], "limit": SEARCH_LIMIT},
                                    "search the web for pages")
    finally:
        calls.extend(toolbox.calls)
    if result.is_error:
        raise StepFailed(f"the search tool failed: {result.text[:200]}")
    found = sources.search_results(result.text)
    if not found:
        raise StepFailed("the search found no pages with a link")
    return {"results": found}


async def shortlist(state: dict, deps: Deps, calls: list[str]) -> dict:
    results = state["results"]
    system = f"{prompts.SHORTLIST_SYSTEM}\n\n{prompts.fence(prompts.numbered(results))}"
    data = sources.model_json(await ask(deps, system, state["query"], calls)) or {}
    picked: list[dict] = []
    for pick in data.get("picks") or []:
        n = pick.get("n") if isinstance(pick, dict) else None
        if isinstance(n, int | float) and 1 <= int(n) <= len(results):
            result = results[int(n) - 1]
            if all(p["url"] != result["url"] for p in picked):
                picked.append({**result, "why": str(pick.get("why") or "")[:300]})
    for result in results:  # fewer valid picks than asked: fill from the top results
        if len(picked) >= SHORTLIST_SIZE:
            break
        if all(p["url"] != result["url"] for p in picked):
            picked.append({**result, "why": ""})
    return {"choices": picked[:SHORTLIST_SIZE]}


async def read(state: dict, deps: Deps, calls: list[str]) -> dict:
    toolbox = Toolbox(deps.gateway, deps.traceparent)
    arguments = {"url": state["chosen"]["url"], "formats": ["markdown"], "onlyMainContent": True}
    try:
        result = await toolbox.call("firecrawl_scrape", arguments, "scrape one web page into markdown")
    finally:
        calls.extend(toolbox.calls)
    if result.is_error:
        raise StepFailed(f"the page could not be read: {result.text[:200]}")
    page = sources.page_text(result.text)
    if len(page.strip()) < 50:
        raise StepFailed("the page came back empty")
    return {"page": page}


async def write(state: dict, deps: Deps, calls: list[str]) -> dict:
    system = f"{prompts.WRITE_SYSTEM}\n\nSource URL: {state['chosen']['url']}\n\n{prompts.fence(state['page'])}"
    brief = await ask(deps, system, state["query"], calls)
    if not brief:
        raise StepFailed("the model returned an empty brief")
    return {"brief": brief}


async def graph(state: dict, deps: Deps, calls: list[str]) -> dict:
    toolbox = Toolbox(deps.gateway, deps.traceparent)
    try:
        result = await graphdb.record(toolbox, job_id=state["job_id"], title=_title(state),
                                      topic=state["plan"]["topic"], created=deps.today,
                                      sources=state["choices"], chosen_url=state["chosen"]["url"])
    finally:
        calls.extend(toolbox.calls)
    return {"graph": result}


async def save(state: dict, deps: Deps, calls: list[str]) -> dict:
    path = f"briefs/{sources.slug(state['plan']['topic'])}-{state['job_id'][:8]}.md"
    toolbox = Toolbox(deps.gateway, deps.traceparent)
    try:
        if not await first_attempt(deps.kv, state["job_id"], "save"):
            existing, version = await graphdb.read_file(toolbox, path)
            if existing == state["brief"].encode():  # the earlier attempt's save happened
                return {"saved": {"path": path, "version": version, "replayed": True}}
        result = await toolbox.call("save_file", {"path": path, "content": state["brief"]}, graphdb.FILE_HINT)
    finally:
        calls.extend(toolbox.calls)
    if result.is_error:
        raise StepFailed(f"the brief could not be saved: {result.text[:200]}")
    version = (result.raw.get("structuredContent") or {}).get("version")
    return {"saved": {"path": path, "version": version}}


def _title(state: dict) -> str:
    for line in state["brief"].splitlines():
        if line.startswith("# "):
            return line[2:].strip()[:200]
    return state["plan"]["topic"]


STEP_BODIES: dict[str, Body] = {"plan": plan, "search": search, "shortlist": shortlist, "read": read,
                                "write": write, "graph": graph, "save": save}
