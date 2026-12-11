"""Durable execution through Diagrid Catalyst (hosted Dapr), switched on by environment only.

Set these three as agent secrets and every run of the graph is a Dapr workflow, each node a
durable activity:

    DAPR_HTTP_ENDPOINT   the Catalyst project's HTTP endpoint
    DAPR_GRPC_ENDPOINT   the Catalyst project's gRPC endpoint
    DAPR_API_TOKEN       the API token of THIS agent's own Catalyst App ID

Use an App ID of its own: two agents sharing one would pull each other's workflow work.

None set → the agent runs in process. Some but not all → it logs which are missing and runs in
process. There is no Dapr sidecar: the SDK reaches Catalyst outbound only, and the workflow worker
pulls its work over that stream, so Catalyst never calls into the agent.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Mapping
from typing import Any

from graph import COMPLETED, GONE, PORTABLE_KEY, RUNNING, Recovery

log = logging.getLogger("brief_graph.durable")

CATALYST_ENV = ("DAPR_HTTP_ENDPOINT", "DAPR_GRPC_ENDPOINT", "DAPR_API_TOKEN")
WORKFLOW_NAME = "brief-graph"
# The longer run is route + four steps; the headroom is for the runner's own bookkeeping.
MAX_STEPS = 10
# A turn waits up to RECOVER_WAIT_SECONDS for an interrupted run, or up to TURN_TIMEOUT_SECONDS for
# its own; both stay below Nasiko's per-hop agent call budget (AGENT_CALL_TIMEOUT_SECS, 600).
RECOVER_WAIT_SECONDS = 60
TURN_TIMEOUT_SECONDS = 500


def missing_settings(env: Mapping[str, str] | None = None) -> list[str]:
    env = os.environ if env is None else env
    return [name for name in CATALYST_ENV if not env.get(name, "").strip()]


def catalyst_requested(env: Mapping[str, str] | None = None) -> bool:
    return len(missing_settings(env)) < len(CATALYST_ENV)


class CatalystRunner:
    """Diagrid's DaprWorkflowGraphRunner: one workflow instance per run."""

    def __init__(self, graph: Any):
        from dapr.ext.workflow import DaprWorkflowClient
        from diagrid.agent.langgraph import DaprWorkflowGraphRunner

        self._runner = DaprWorkflowGraphRunner(graph, name=WORKFLOW_NAME, max_steps=MAX_STEPS)
        self._runner.start()
        self._client = DaprWorkflowClient()
        log.info("durable mode: each run is a Catalyst workflow (name %r)", WORKFLOW_NAME)

    def new_run_id(self, thread_id: str) -> str:
        return f"graph-{thread_id}-{uuid.uuid4().hex[:8]}"

    async def run(self, values: dict, thread_id: str, turn: dict, run_id: str) -> dict:
        # invoke() schedules the workflow, then polls with blocking gRPC calls: keep it off the loop.
        return await asyncio.to_thread(
            self._runner.invoke, values, thread_id=thread_id,
            config={"configurable": {PORTABLE_KEY: turn}}, workflow_id=run_id, timeout=TURN_TIMEOUT_SECONDS)

    async def recover(self, run_id: str) -> Recovery:
        return await asyncio.to_thread(self._wait, run_id)

    def _wait(self, run_id: str) -> Recovery:
        from dapr.ext.workflow import WorkflowStatus
        from diagrid.agent.langgraph.models import GraphWorkflowOutput

        try:
            state = self._client.wait_for_workflow_completion(run_id, timeout_in_seconds=RECOVER_WAIT_SECONDS)
        except TimeoutError:
            return Recovery(RUNNING)
        if state is None or state.runtime_status != WorkflowStatus.COMPLETED or not state.serialized_output:
            log.info("run %s has nothing to deliver (%s)", run_id, state.runtime_status.name if state else "not found")
            return Recovery(GONE)
        raw = state.serialized_output
        output = GraphWorkflowOutput.from_dict(json.loads(raw) if isinstance(raw, str) else raw)
        return Recovery(COMPLETED, output.output)

    def shutdown(self) -> None:
        self._runner.shutdown()
