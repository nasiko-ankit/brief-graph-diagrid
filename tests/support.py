"""Hermetic fakes: a respx-mocked MCP gateway (with an in-memory workspace and `ask` rules) and a respx-mocked
OpenAI endpoint, driven through the real NasikoMcpClient and AsyncOpenAI so headers are on the wire."""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
from openai import AsyncOpenAI

import nasiko_mcp as m
import steps
from graph import COMPLETED, PORTABLE_KEY, Recovery
from store import MEMORY

LLM_BASE = "http://llm.test/v1"
LLM_URL = f"{LLM_BASE}/chat/completions"
GATEWAY_URL = "http://gateway.test/api/mcp"
DOWNLOAD_BASE = "http://files.test/download/"
TP = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"
TODAY = "2026-12-06"
FIRECRAWL, WORKSPACE = "abcd1234", "9f8e7d6c"

URL_A = "https://news.example.com/nvidia-blackwell"
URL_B = "https://wire.example.org/nvidia-earnings"
URL_C = "https://blog.example.net/nvidia-roadmap"
SEARCH_RESULT = json.dumps({"web": [
    {"title": "Nvidia ships Blackwell Ultra", "url": URL_A, "description": "Shipping now."},
    {"title": "Nvidia earnings beat", "url": URL_B, "description": "Record quarter."},
    {"title": "Nvidia roadmap 2027", "url": URL_C, "description": "Rubin next."},
]})
PAGE = "# Blackwell Ultra\n\nNvidia began shipping Blackwell Ultra to cloud providers this week. " * 3

PLAN = json.dumps({"query": "Nvidia AI chip news this week", "topic": "Nvidia AI chips"})
SHORTLIST = json.dumps({"picks": [{"n": 1, "why": "Primary news"}, {"n": 2, "why": "Numbers"},
                                  {"n": 3, "why": "What is next"}]})
BRIEF = "# Nvidia ships Blackwell Ultra\n\n- Shipping to cloud providers this week.\n\nSource: " + URL_A


class FakeGateway:
    """Answers tools/list and tools/call; keeps workspace files (with versions) in memory.

    `ask` names tools under an `ask` rule: a call to one answers TOOL_ASK (nothing runs) until
    `approve()` (the next call of each runs) or `reject()` (the next call is refused by the user)."""

    def __init__(self, listed: tuple[str, ...] | None = None, ask: tuple[str, ...] = (),
                 hitl_id: str | None = "hitl-1"):
        self.listed = listed or (f"{FIRECRAWL}__firecrawl_search", f"{FIRECRAWL}__firecrawl_scrape",
                                 f"{WORKSPACE}__read_file", f"{WORKSPACE}__save_file")
        self.calls: list[tuple[str, dict]] = []
        self.traceparents: list[str | None] = []
        self.files: dict[str, list[bytes]] = {}
        self.ask = set(ask)
        self.hitl_id = hitl_id
        self.decision: str | None = None
        self.asked: list[str] = []
        self.foreign: set[str] = set()  # paths another agent wrote: this agent may read, not overwrite

    def approve(self) -> None:
        self.decision = "approve"

    def reject(self) -> None:
        self.decision = "reject"

    def respond(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        self.traceparents.append(request.headers.get("traceparent"))
        if body["method"] == "tools/list":
            return _rpc({"tools": [{"name": n, "description": n, "inputSchema": {"type": "object"}}
                                   for n in self.listed]})
        name, args = body["params"]["name"], body["params"].get("arguments") or {}
        self.calls.append((name, args))
        plain = name.split("__")[-1]
        if plain in self.ask:
            if self.decision is None:
                self.asked.append(plain)
                data = {"hitl_request_id": self.hitl_id} if self.hitl_id else {}
                return _rpc_error(-32001, f"Tool '{plain}' requires approval", data)
            decision, self.decision = self.decision, None
            if decision == "reject":
                return _rpc_error(-32000, f"Tool '{plain}' was denied by the user", {})
        return _rpc(self._call(name, args))

    def _call(self, name: str, args: dict) -> dict:
        plain = name.split("__")[-1]
        if plain == "nasiko_search_tools":
            return _text(" ".join(f"{WORKSPACE}__{t}" for t in ("read_file", "save_file")))
        if plain == "nasiko_call_tool":
            return self._call(args["name"], args.get("arguments") or {})
        if plain == "firecrawl_search":
            return _text(SEARCH_RESULT)
        if plain == "firecrawl_scrape":
            return _text(json.dumps({"markdown": PAGE}))
        if plain == "read_file":
            versions = self.files.get(args["path"])
            if not versions:
                return {"content": [{"type": "text", "text": "no such file"}], "isError": True}
            n = len(versions)
            if args["path"].endswith(".md"):  # small text comes back inline, as the platform does
                body = versions[-1].decode()
                return {"content": [{"type": "text", "text": body}], "isError": False,
                        "structuredContent": {"path": args["path"], "version": n, "content": body}}
            return {"content": [{"type": "text", "text": "too large to inline"}], "isError": False,
                    "structuredContent": {"path": args["path"], "url": f"{DOWNLOAD_BASE}{args['path']}?v={n}",
                                          "version": n}}
        if plain == "save_file":
            if args["path"] in self.foreign:
                return {"content": [{"type": "text", "text": "permission denied: this file was written by "
                                     "another agent"}], "isError": True}
            data = (base64.b64decode(args["content"]) if args.get("encoding") == "base64"
                    else args["content"].encode())
            self.files.setdefault(args["path"], []).append(data)
            return {"content": [{"type": "text", "text": "saved"}], "isError": False,
                    "structuredContent": {"path": args["path"], "version": len(self.files[args["path"]])}}
        raise AssertionError(f"unexpected tool {name}")

    def download(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/download/")
        return httpx.Response(200, content=self.files[path][-1])

    def count(self, plain: str) -> int:
        return sum(1 for name, args in self.calls
                   if name.split("__")[-1] == plain
                   or (name.split("__")[-1] == "nasiko_call_tool" and args["name"].split("__")[-1] == plain))


class FakeLlm:
    """Answers each chat completion from a queue, records every request."""

    def __init__(self, replies: list[str]):
        self.replies = list(replies)
        self.requests: list[httpx.Request] = []

    def respond(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return completion(self.replies.pop(0))


def _rpc(result: dict) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": "x", "result": result})


def _rpc_error(code: int, message: str, data: dict) -> httpx.Response:
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": "x",
                                     "error": {"code": code, "message": message, "data": data}})


def _text(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": False}


def completion(content: str) -> httpx.Response:
    return httpx.Response(200, json={
        "id": "c", "object": "chat.completion", "created": 0, "model": "m",
        "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
    })


def llm() -> AsyncOpenAI:
    return AsyncOpenAI(base_url=LLM_BASE, api_key="test-key", max_retries=0, http_client=httpx.AsyncClient())


def gateway() -> m.NasikoMcpClient:
    return m.NasikoMcpClient(m.GatewayConfig(url=GATEWAY_URL, token="gw-token"), http=httpx.AsyncClient())


def deps(traceparent: str | None = TP) -> steps.Deps:
    return steps.Deps(llm=llm(), model="test-model", gateway=gateway(), kv=MEMORY, traceparent=traceparent,
                      today=TODAY)


def mock_platform(router, fake_gateway: FakeGateway, fake_llm: FakeLlm) -> None:
    router.post(GATEWAY_URL).mock(side_effect=fake_gateway.respond)
    router.post(LLM_URL).mock(side_effect=fake_llm.respond)
    router.get(url__startswith=DOWNLOAD_BASE).mock(side_effect=fake_gateway.download)


class LostReplyRunner:
    """A durable runner that runs each node the way a workflow activity does (JSON-only config,
    another thread, a fresh event loop). With `lose_reply` the run finishes but its caller never
    hears back, as when the pod is killed and Catalyst completes the run on the replacement pod."""

    def __init__(self, graph, lose_reply: bool = True):
        self._graph = graph
        self.outputs: dict[str, dict] = {}
        self.lose_reply = lose_reply

    def new_run_id(self, thread_id: str) -> str:
        return f"graph-{thread_id}-{len(self.outputs)}"

    async def run(self, values, thread_id, turn, run_id):
        config = json.loads(json.dumps({"configurable": {PORTABLE_KEY: turn}}))
        output = await asyncio.to_thread(asyncio.run, self._graph.ainvoke(values, config))
        self.outputs[run_id] = output
        if self.lose_reply:
            raise ConnectionError("the pod was killed before it could answer")
        return output

    async def recover(self, run_id):
        return Recovery(COMPLETED, self.outputs[run_id])

    def shutdown(self):
        pass


def make_clients():
    return llm(), gateway(), MEMORY
