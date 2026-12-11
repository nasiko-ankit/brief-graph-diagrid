"""brief-graph-diagrid: a seven-step research brief with a human choice, a Relate graph in the
workspace and a per-step credit ledger, durable through Diagrid Catalyst when configured.

Nothing here calls a model, the gateway or the state store at startup.
"""

import logging
import os

logging.basicConfig(level=logging.INFO)

# Telemetry must initialize before a2a-sdk and Starlette are imported.
from telemetry import TraceparentMiddleware, init_telemetry

init_telemetry(os.environ.get("OTEL_SERVICE_NAME", "brief-graph"))

import click
import uvicorn
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentExtension,
    AgentInterface,
    AgentSkill,
)
from openai import AsyncOpenAI
from starlette.applications import Starlette

import card
import durable
from agent_executor import BriefExecutor
from graph import BriefAgent
from nasiko_mcp import NasikoMcpClient
from nasiko_state import install_shutdown_hooks, make_task_store
from request_handler import BriefRequestHandler
from store import Kv, kv_from_env

logger = logging.getLogger(__name__)

DEFAULT_BIND_PORT = 8000
DEFAULT_MODEL = "gpt-4o-mini"


def build_agent_card(host: str, port: int) -> AgentCard:
    return AgentCard(
        name=card.AGENT_NAME,
        description=card.AGENT_DESCRIPTION,
        supported_interfaces=[AgentInterface(protocol_binding="JSONRPC", url=f"http://{host}:{port}/")],
        version=card.AGENT_VERSION,
        default_input_modes=["text/plain"],
        default_output_modes=["text/plain"],
        capabilities=AgentCapabilities(
            streaming=True,  # the server recovers a cut reply only from an open stream
            extensions=[AgentExtension(uri=card.RESUMABLE_EXTENSION_URI,
                                       description=card.RESUMABLE_EXTENSION_DESCRIPTION, required=False)],
        ),
        skills=[AgentSkill(id=card.SKILL_ID, name=card.SKILL_NAME, description=card.SKILL_DESCRIPTION,
                           tags=card.SKILL_TAGS, examples=card.SKILL_EXAMPLES)],
    )


def build_app(executor: BriefExecutor, agent: BriefAgent, kv: Kv, host: str, port: int):
    agent_card = build_agent_card(host, port)
    handler = BriefRequestHandler(agent_executor=executor, task_store=make_task_store(), agent_card=agent_card,
                                  agent=agent, kv=kv)
    app = Starlette(routes=create_agent_card_routes(agent_card) + create_jsonrpc_routes(handler, rpc_url="/"))
    install_shutdown_hooks(app)
    return TraceparentMiddleware(app)


def make_clients() -> tuple[AsyncOpenAI, NasikoMcpClient | None, Kv]:
    """Fresh LLM, gateway and state-store clients from the platform's environment: the LLM router
    (OPENAI_BASE_URL / OPENAI_API_KEY), the MCP gateway (MCP_GATEWAY_URL / MCP_GATEWAY_TOKEN) and
    the agent-state store (NASIKO_STATE_URL / NASIKO_AGENT_TOKEN). None of them calls out on creation."""
    llm = AsyncOpenAI(api_key=os.environ.get("OPENAI_API_KEY"), base_url=os.environ.get("OPENAI_BASE_URL"))
    return llm, NasikoMcpClient.from_env(), kv_from_env()


def build_agent() -> BriefAgent:
    if not durable.catalyst_requested():
        logger.info("in-process mode: no Diagrid Catalyst settings found")
        return BriefAgent()
    missing = durable.missing_settings()
    if missing:
        logger.error("Catalyst settings incomplete, missing %s: running in process", ", ".join(missing))
        return BriefAgent()
    return BriefAgent(clients=make_clients, durable=durable.CatalystRunner)


@click.command()
@click.option("--host", default="0.0.0.0")
@click.option("--port", default=DEFAULT_BIND_PORT, type=int)
def main(host: str, port: int) -> None:
    llm, gateway, kv = make_clients()
    model = os.environ.get("OPENAI_MODEL") or os.environ.get("MODEL") or DEFAULT_MODEL
    if gateway is None:
        logger.warning("no MCP gateway injected: every brief will stop at the search step")
    agent = build_agent()
    executor = BriefExecutor(agent, llm, model, gateway, kv)
    logger.info("brief-graph agent listening on %s:%s", host, port)
    try:
        uvicorn.run(build_app(executor, agent, kv, host, port), host=host, port=port)
    finally:
        agent.close()


if __name__ == "__main__":
    main()
