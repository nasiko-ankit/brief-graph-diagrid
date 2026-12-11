"""The brief-graph LangGraph and the conversation around it.

One job takes two runs, with a human choice between them:

    run 1   START → route → plan → search → shortlist → END     then ask: which source?
    run 2   START → route → read → write → graph → save → END

START has a plain edge (the Diagrid Catalyst runner only follows a plain entry edge); `route`
does nothing but pick the branch. Any step that sets `error` ends the run.

The graph runs one of two ways:
- in process (no Catalyst settings): plain `ainvoke`, the turn's clients ride in the config.
- durably (durable.py): every node is a Dapr workflow activity in a worker thread with its own
  event loop, so the config carries only JSON (model, traceparent, today) and each node builds its
  own LLM, MCP gateway and state-store clients from the environment the platform injects.

Per conversation (A2A contextId) a job record in the platform store says where the job stands:
`awaiting_choice` (with what run 2 needs), `awaiting_approval` (a step's tool is under a Nasiko `ask`
rule: the next message runs the job again from that step, Cancel stops it), or `pending` (a run that
started and has not delivered). A pending record means the pod died mid-run: the next message
delivers what Catalyst finished on the new pod and starts nothing new, whatever the message says.
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from itertools import pairwise
from typing import Any, Protocol, TypedDict

from langchain_core.runnables import RunnableConfig
from langgraph.graph import END, START, StateGraph

import ledger
import prompts
import steps
from nasiko_hitl import question_metadata
from nasiko_mcp import NasikoMcpClient
from store import Kv

log = logging.getLogger("brief_graph.graph")

PART_ONE = ("plan", "search", "shortlist")
PART_TWO = ("read", "write", "graph", "save")
START_PHASE, CHOSEN_PHASE = "start", "chosen"
AWAITING, AWAITING_APPROVAL, DONE = "awaiting_choice", "awaiting_approval", "done"

DEPS_KEY = "brief_graph_deps"      # in-process run: the steps.Deps object itself
PORTABLE_KEY = "brief_graph_turn"  # durable run: JSON only, the node rebuilds its clients

COMPLETED, RUNNING, GONE = "completed", "running", "gone"
_PLATFORM_LINE = re.compile(r"^\s*current date and time:.*$", re.IGNORECASE | re.MULTILINE)
_CURRENT_MESSAGE = "Current message:"


class BriefState(TypedDict, total=False):
    phase: str
    job_id: str
    query: str
    plan: dict
    results: list[dict]
    choices: list[dict]
    chosen: dict
    page: str
    brief: str
    graph: dict
    saved: dict
    error: str
    pause: dict | None
    resume_from: str  # after an approval: the step the run starts at


@dataclass(frozen=True)
class Recovery:
    status: str
    output: dict | None = None


class DurableRunner(Protocol):
    def new_run_id(self, thread_id: str) -> str: ...

    async def run(self, values: dict, thread_id: str, turn: dict, run_id: str) -> dict: ...

    async def recover(self, run_id: str) -> Recovery: ...

    def shutdown(self) -> None: ...


@dataclass(frozen=True)
class Outcome:
    """What the turn sends back: a reply, or a question that pauses the task."""

    reply: str
    question: dict | None = None


# Builds a fresh (llm, gateway, kv) for a durable node, inside that node's own event loop.
ClientFactory = Callable[[], tuple[Any, NasikoMcpClient | None, Kv]]


class BriefAgent:
    def __init__(self, *, clients: ClientFactory | None = None,
                 durable: Callable[[Any], DurableRunner] | None = None):
        builder = build_graph(self._turn_deps)
        self._graph = builder.compile()
        self._clients = clients
        self._durable = durable(builder.compile()) if durable is not None else None

    @property
    def is_durable(self) -> bool:
        return self._durable is not None

    def close(self) -> None:
        if self._durable is not None:
            self._durable.shutdown()

    async def answer(self, text: str, context_id: str, deps: steps.Deps) -> Outcome:
        row = await deps.kv.get(_job_key(context_id))
        record = row[0] if row else {}
        if record.get("pending"):
            return await self._deliver_pending(context_id, deps)
        if record.get("phase") == AWAITING:
            return await self._resume(record, user_words(text), context_id, deps)
        if record.get("phase") == AWAITING_APPROVAL:
            return await self._after_approval(record["state"], user_words(text), context_id, deps)
        job_id = uuid.uuid4().hex
        await ledger.open_job(deps.kv, job_id)
        values = {"phase": START_PHASE, "job_id": job_id, "query": user_words(text)}
        return await self._run(context_id, values, deps)

    async def _resume(self, record: dict, text: str, context_id: str, deps: steps.Deps) -> Outcome:
        saved = record["state"]
        choice = pick(text, saved["choices"])
        if choice == prompts.CANCEL:
            return await self._cancel(saved["job_id"], context_id, deps.kv)
        if choice is None:
            text_, metadata = question(saved["choices"])
            return Outcome(f"{prompts.NOT_A_CHOICE}\n\n{text_}", metadata)
        return await self._run(context_id, {**saved, "phase": CHOSEN_PHASE, "chosen": choice}, deps)

    async def _after_approval(self, saved: dict, text: str, context_id: str, deps: steps.Deps) -> Outcome:
        """Run the paused run again from the step that paused (its tool call is made again), or stop
        on Cancel. Steps that finished before the pause are not run or charged again."""
        if text.strip().lower().startswith(prompts.CANCEL.lower()):
            return await self._cancel(saved["job_id"], context_id, deps.kv)
        values = {**saved, "pause": None, "resume_from": saved["pause"]["step"]}
        return await self._run(context_id, values, deps)

    async def _cancel(self, job_id: str, context_id: str, kv: Kv) -> Outcome:
        await kv.put(_job_key(context_id), {"phase": DONE, "job_id": job_id})
        return Outcome(f"{prompts.CANCELLED}\n\n{ledger.render(await ledger.read(kv, job_id))}")

    async def _run(self, context_id: str, values: dict, deps: steps.Deps) -> Outcome:
        """Record the run as pending, run it, and deliver it. A pod that dies in between leaves
        the pending record for the next message to collect."""
        run_id = self._durable.new_run_id(context_id) if self._durable is not None else "in-process"
        pending = {"phase": values["phase"], "job_id": values["job_id"], "pending": {"run_id": run_id}}
        await deps.kv.put(_job_key(context_id), pending)
        if self._durable is None:
            final = await self._graph.ainvoke(values, {"configurable": {DEPS_KEY: deps}})
        else:
            final = await self._durable.run(values, context_id, _portable(deps), run_id)
        return await self._finish(context_id, final, deps.kv)

    async def _deliver_pending(self, context_id: str, deps: steps.Deps) -> Outcome:
        return await self.collect(context_id, deps.kv) or Outcome(prompts.STILL_FINISHING)

    async def collect(self, context_id: str, kv: Kv) -> Outcome | None:
        """Collect a run that started and never delivered: what Catalyst finished on the new pod.

        None when there is nothing to collect (no pending run) or the run is still going, so the
        caller keeps the task working. Moves the job record on, so each run is delivered once."""
        row = await kv.get(_job_key(context_id))
        record = row[0] if row else {}
        if not record.get("pending"):
            return None
        run_id = record["pending"]["run_id"]
        recovery = await self._durable.recover(run_id) if self._durable is not None else Recovery(GONE)
        if recovery.status == RUNNING:
            return None
        if recovery.status != COMPLETED or not recovery.output:
            await kv.put(_job_key(context_id), {"phase": DONE, "job_id": record.get("job_id", "")})
            return Outcome(prompts.LOST_RUN)
        log.info("delivering run %s, finished after a restart", run_id)
        outcome = await self._finish(context_id, recovery.output, kv)
        note = prompts.recovered_note(ledger.resumed_split(await ledger.read(kv, record["job_id"])))
        return replace(outcome, reply=note + outcome.reply)

    async def _finish(self, context_id: str, final: Mapping[str, Any], kv: Kv) -> Outcome:
        """Turn a run's final state into the reply, and record where the job now stands."""
        job_id = final["job_id"]
        key = _job_key(context_id)
        if final.get("error"):
            await kv.put(key, {"phase": DONE, "job_id": job_id})
            return Outcome(f"{final['error']}\n\n{ledger.render(await ledger.read(kv, job_id))}")
        if final.get("pause"):
            await kv.put(key, {"phase": AWAITING_APPROVAL, "job_id": job_id, "state": dict(final)})
            pause = final["pause"]
            request_id = pause.get("hitl_request_id")
            return Outcome(prompts.approval_needed(pause), {"hitl_request_id": request_id} if request_id else None)
        if final.get("phase") == START_PHASE:
            keep = {k: final[k] for k in ("job_id", "query", "plan", "choices")}
            await kv.put(key, {"phase": AWAITING, "job_id": job_id, "state": keep})
            text, metadata = question(final["choices"])
            return Outcome(text, metadata)
        await kv.put(key, {"phase": DONE, "job_id": job_id})
        return Outcome(final_reply(final, await ledger.read(kv, job_id)))

    @asynccontextmanager
    async def _turn_deps(self, config: RunnableConfig) -> AsyncIterator[steps.Deps]:
        conf = config.get("configurable") or {}
        if conf.get(DEPS_KEY) is not None:
            yield conf[DEPS_KEY]
            return
        if PORTABLE_KEY not in conf or self._clients is None:
            raise RuntimeError("node ran without turn dependencies (no in-process deps, no durable turn)")
        turn = conf[PORTABLE_KEY]
        llm, gateway, kv = self._clients()
        try:
            yield steps.Deps(llm=llm, model=turn["model"], gateway=gateway, kv=kv,
                             traceparent=turn.get("traceparent"), today=turn["today"])
        finally:
            await llm.close()
            if gateway is not None:
                await gateway.aclose()
            await kv.aclose()


def build_graph(turn_deps: Callable[[RunnableConfig], Any]) -> StateGraph:
    graph = StateGraph(BriefState)
    graph.add_node("route", _route_node)
    for name in (*PART_ONE, *PART_TWO):
        graph.add_node(name, _step_node(name, turn_deps))
    graph.add_edge(START, "route")
    graph.add_conditional_edges("route", _branch, [*PART_ONE, *PART_TWO])
    for part in (PART_ONE, PART_TWO):
        for current, following in pairwise(part):
            graph.add_conditional_edges(current, _next_or_end(following), [following, END])
        graph.add_edge(part[-1], END)
    return graph


async def _route_node(state: BriefState) -> dict:
    return {}


def _branch(state: BriefState) -> str:
    if state.get("resume_from"):
        return state["resume_from"]
    return PART_TWO[0] if state.get("phase") == CHOSEN_PHASE else PART_ONE[0]


def _next_or_end(following: str) -> Callable[[BriefState], str]:
    def route(state: BriefState) -> str:
        return END if state.get("error") or state.get("pause") else following
    return route


def _step_node(name: str, turn_deps: Callable[[RunnableConfig], Any]):
    async def node(state: BriefState, config: RunnableConfig) -> dict:
        async with turn_deps(config) as deps:
            return await steps.run_step(name, dict(state), deps, steps.STEP_BODIES[name])
    node.__name__ = name
    return node


def _portable(deps: steps.Deps) -> dict:
    return {"model": deps.model, "traceparent": deps.traceparent, "today": deps.today}


def _job_key(context_id: str) -> str:
    return f"job/{context_id}"


# --- the human's choice --------------------------------------------------------------------------

def question(choices: list[dict]) -> tuple[str, dict]:
    """(chat text, input-required metadata) for "which source should I read in full?"."""
    lines = [f"**{prompts.QUESTION_HEADER}**", ""]
    options = []
    for n, choice in enumerate(choices, 1):
        why = f" — {choice['why']}" if choice.get("why") else ""
        lines.append(f"{n}. [{choice['title']}]({choice['url']}){why}")
        options.append((f"{n}. {choice['title']}"[:190], (choice.get("why") or choice["url"])[:1900]))
    options.append((prompts.CANCEL, ""))
    return "\n".join(lines), question_metadata(prompts.QUESTION_HEADER, options)


def pick(text: str, choices: list[dict]) -> dict | str | None:
    """The chosen source, prompts.CANCEL, or None when the answer matches no option."""
    answer = text.strip()
    if answer.lower().startswith(prompts.CANCEL.lower()):
        return prompts.CANCEL
    number = re.match(r"^\s*(\d+)\b", answer)
    if number and 1 <= int(number.group(1)) <= len(choices):
        return choices[int(number.group(1)) - 1]
    lowered = answer.lower()
    for choice in choices:
        if choice["url"] in answer or choice["title"].lower() in lowered:
            return choice
    return None


def user_words(text: str) -> str:
    """The user's own message: the platform may wrap it with a date line and a history preamble."""
    if _CURRENT_MESSAGE in text:
        text = text.rsplit(_CURRENT_MESSAGE, 1)[1]
    return _PLATFORM_LINE.sub("", text).strip()


# --- the final reply -----------------------------------------------------------------------------

def final_reply(final: Mapping[str, Any], spent: dict) -> str:
    graph = final.get("graph") or {}
    saved = final.get("saved") or {}
    saved_line = f"**Saved** `{saved.get('path')}`" + (f" (version {saved['version']})" if saved.get("version") else "")
    graph_line = (f"**Graph** `{graph.get('path')}`" + (f" (version {graph['version']})" if graph.get("version") else "")
                  + f": {graph.get('briefs', 0)} briefs, {graph.get('topics', 0)} topics and "
                    f"{graph.get('sources', 0)} sources in total; this job's brief is in it "
                    f"{graph.get('briefs_for_job', 0)} time(s).")
    replayed = [name for name, result in (("graph", graph), ("save", saved)) if result.get("replayed")]
    replay_lines = [prompts.replayed_line(replayed)] if replayed else []
    return "\n".join([final["brief"], "", "---", saved_line, graph_line, *replay_lines, "", ledger.render(spent)])
