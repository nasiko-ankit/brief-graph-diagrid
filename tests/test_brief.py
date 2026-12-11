"""The whole job, the credit ledger and crash recovery, against the fake platform in support.py."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import respx
from support import (
    BRIEF,
    PLAN,
    SHORTLIST,
    TP,
    URL_A,
    URL_B,
    FakeGateway,
    FakeLlm,
    LostReplyRunner,
    deps,
    make_clients,
    mock_platform,
)

import card
import graphdb
import ledger
import prompts
import steps
from graph import BriefAgent, pick, user_words
from store import MEMORY

CTX = "ctx-1"
QUESTION = "Brief me on the latest Nvidia AI chip news."


@pytest.fixture(autouse=True)
def clean_store():
    MEMORY.clear()
    yield
    MEMORY.clear()


async def current_job() -> str:
    row = await MEMORY.get(f"job/{CTX}")
    return row[0]["job_id"]


async def test_full_job_asks_then_writes_saves_and_charges_each_step_once():
    gw, model = FakeGateway(), FakeLlm([PLAN, SHORTLIST, BRIEF])
    agent = BriefAgent()
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, model)
        first = await agent.answer(QUESTION, CTX, deps())
        assert first.question is not None
        assert [o["label"] for o in first.question["options"]] == [
            "1. Nvidia ships Blackwell Ultra", "2. Nvidia earnings beat", "3. Nvidia roadmap 2027", "Cancel"]
        assert URL_A in first.reply

        final = await agent.answer("1. Nvidia ships Blackwell Ultra", CTX, deps())

    assert final.question is None
    assert "# Nvidia ships Blackwell Ultra" in final.reply
    assert "Credits: 14/14 used" in final.reply
    assert "Charged more than once" not in final.reply
    assert "this job's brief is in it 1 time(s)" in final.reply
    spent = await ledger.read(MEMORY, await current_job())
    assert [c["step"] for c in spent["charges"]] == list(ledger.STEPS)
    assert [c["calls"] for c in spent["charges"]] == [
        ["llm"], ["mcp:firecrawl_search"], ["llm"], ["mcp:firecrawl_scrape"], ["llm"],
        ["mcp:read_file", "mcp:save_file"], ["mcp:save_file"]]
    assert len(model.requests) == 3
    assert (gw.count("firecrawl_search"), gw.count("firecrawl_scrape"), gw.count("read_file"),
            gw.count("save_file")) == (1, 1, 1, 2)
    assert len(gw.files[graphdb.GRAPH_PATH]) == 1
    assert gw.calls[1][1]["url"] == URL_A  # the scrape read the source the human chose
    assert all(request.headers.get("traceparent") for request in model.requests)
    assert set(gw.traceparents) == {TP}


async def test_a_finished_step_that_runs_again_leaves_the_job_out_of_budget():
    gw, model = FakeGateway(), FakeLlm([PLAN, SHORTLIST, BRIEF])
    agent = BriefAgent()
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, model)
        await agent.answer(QUESTION, CTX, deps())
        state = (await MEMORY.get(f"job/{CTX}"))[0]["state"]
        # Catalyst replaying a step that had already finished: it runs and charges again.
        await steps.run_step("search", {**state}, deps(), steps.search)
        final = await agent.answer("1", CTX, deps())

    assert "Out of budget: step 'save'" in final.reply
    assert "Charged more than once: search" in final.reply
    assert gw.count("firecrawl_search") == 2
    assert all(not path.endswith(".md") for path in gw.files)  # the refused step saved nothing


async def test_a_step_that_dies_half_way_is_charged_once_when_it_runs_again():
    attempts = []

    async def dies_first_time(state, deps_, calls):
        calls.append("llm")
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("pod killed")
        return {"plan": {"query": "q", "topic": "t"}}

    await ledger.open_job(MEMORY, "job-x")
    with pytest.raises(ConnectionError):
        await steps.run_step("plan", {"job_id": "job-x"}, deps(), dies_first_time)
    await steps.run_step("plan", {"job_id": "job-x"}, deps(), dies_first_time)

    spent = await ledger.read(MEMORY, "job-x")
    assert spent["spent"] == ledger.CREDITS_PER_STEP
    assert [c["step"] for c in spent["charges"]] == ["plan"]


async def test_a_run_finished_after_a_crash_is_delivered_by_the_next_message_without_new_work():
    gw, model = FakeGateway(), FakeLlm([PLAN, SHORTLIST, BRIEF])
    runners: list[LostReplyRunner] = []

    def runner(graph):
        runners.append(LostReplyRunner(graph))
        return runners[-1]

    agent = BriefAgent(clients=make_clients, durable=runner)
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, model)
        with pytest.raises(ConnectionError):
            await agent.answer(QUESTION, CTX, deps())
        calls_before = (len(model.requests), len(gw.calls))

        recovered = await agent.answer("latest Nvidia chip news please", CTX, deps())

        assert (len(model.requests), len(gw.calls)) == calls_before  # nothing ran again
        assert recovered.reply.startswith(prompts.RECOVERED_NOTE)
        assert recovered.question is not None

        runners[0].lose_reply = False
        final = await agent.answer("2", CTX, deps())

    assert "Credits: 14/14 used" in final.reply
    assert gw.calls[1][1]["url"] == URL_B
    assert len(model.requests) == 3


async def test_durable_nodes_rebuild_their_clients_from_json_only_config():
    gw, model = FakeGateway(), FakeLlm([PLAN, SHORTLIST, BRIEF])
    agent = BriefAgent(clients=make_clients, durable=lambda graph: LostReplyRunner(graph, lose_reply=False))
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, model)
        await agent.answer(QUESTION, CTX, deps())
        final = await agent.answer("1", CTX, deps())

    assert "Credits: 14/14 used" in final.reply
    assert set(gw.traceparents) == {TP}


async def test_workspace_tools_missing_from_the_listing_are_found_and_called_through_the_gateway():
    listed = ("abcd1234__firecrawl_search", "abcd1234__firecrawl_scrape", "nasiko_search_tools", "nasiko_call_tool")
    gw, model = FakeGateway(listed), FakeLlm([PLAN, SHORTLIST, BRIEF])
    agent = BriefAgent()
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, model)
        await agent.answer(QUESTION, CTX, deps())
        final = await agent.answer("1", CTX, deps())

    assert "Credits: 14/14 used" in final.reply
    assert gw.count("save_file") == 2
    graph_step = (await ledger.read(MEMORY, await current_job()))["charges"][5]
    assert graph_step["calls"] == ["mcp:nasiko_search_tools", "mcp:read_file", "mcp:save_file"]


async def test_an_answer_that_is_not_an_option_asks_again_without_charging():
    gw, model = FakeGateway(), FakeLlm([PLAN, SHORTLIST])
    agent = BriefAgent()
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, model)
        await agent.answer(QUESTION, CTX, deps())
        again = await agent.answer("something else entirely", CTX, deps())
        cancelled = await agent.answer("Cancel", CTX, deps())

    assert again.question is not None and again.reply.startswith(prompts.NOT_A_CHOICE)
    assert cancelled.reply.startswith(prompts.CANCELLED)
    assert "Credits: 6/14 used" in cancelled.reply


def test_the_graph_counts_a_brief_added_twice_for_one_job():
    brief = {"job_id": "job-1", "title": "T", "topic": "Nvidia", "created": "2026-12-06",
             "sources": [{"url": URL_A, "title": "A"}, {"url": URL_B, "title": "B"}], "chosen_url": URL_A}
    data, counts = graphdb.add_brief(None, **brief)
    assert counts == {"briefs_for_job": 1, "briefs": 1, "topics": 1, "sources": 2}
    _, again = graphdb.add_brief(data, **brief)
    assert again == {"briefs_for_job": 2, "briefs": 2, "topics": 1, "sources": 2}


def test_choices_and_the_users_own_words():
    choices = [{"title": "Nvidia ships Blackwell Ultra", "url": URL_A}, {"title": "Earnings", "url": URL_B}]
    assert pick("2. Earnings", choices) == choices[1]
    assert pick(URL_A, choices) == choices[0]
    assert pick("cancel please", choices) == prompts.CANCEL
    assert pick("the third one", choices) is None
    wrapped = "Current date and time: 2026-12-06 10:00 UTC\nBrief me on Nvidia"
    assert user_words(wrapped) == "Brief me on Nvidia"


def test_card_json_matches_the_served_card():
    doc = json.loads((Path(__file__).resolve().parent.parent / "AgentCard.json").read_text())
    assert (doc["name"], doc["version"], doc["description"]) == (card.AGENT_NAME, card.AGENT_VERSION,
                                                                 card.AGENT_DESCRIPTION)
    assert doc["skills"][0]["id"] == card.SKILL_ID
    (extension,) = doc["capabilities"]["extensions"]
    assert extension["uri"] == card.RESUMABLE_EXTENSION_URI


def test_the_recovered_note_says_what_ran_before_and_after_the_restart():
    charges = [{"step": s, "boot": b} for s, b in
               (("plan", "aaa111"), ("search", "aaa111"), ("shortlist", "bbb222"), ("read", "bbb222"))]
    resumed = ledger.resumed_split({"charges": charges})
    assert resumed == ledger.Resumed(("plan", "search"), ("shortlist", "read"), "aaa111", "bbb222")
    note = prompts.recovered_note(resumed)
    assert "restarted during **shortlist**" in note
    assert "Diagrid resumed the workflow from its last checkpoint" in note
    assert "**plan**, **search** had already finished on the old process (`aaa111`)" in note
    assert "ran on the new process (`bbb222`)" in note


def test_one_process_or_no_steps_keeps_the_generic_note():
    one = {"charges": [{"step": "plan", "boot": "aaa111"}, {"step": "search", "boot": "aaa111"}]}
    assert ledger.resumed_split(one) is None
    assert ledger.resumed_split({"charges": []}) is None
    assert prompts.recovered_note(None) == prompts.RECOVERED_NOTE
    first_step = ledger.resumed_split({"charges": [{"step": "plan", "boot": "aaa111"},
                                                    {"step": "search", "boot": "bbb222"}]})
    assert "**plan** had already finished" in prompts.recovered_note(first_step)
