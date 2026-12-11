"""Retry-safe writes (a step replayed after its write already happened) and approval-needed reads."""

from __future__ import annotations

import pytest
import respx
from support import BRIEF, PLAN, SHORTLIST, FakeGateway, FakeLlm, deps, mock_platform

import graphdb
import ledger
import prompts
import steps
from graph import AWAITING_APPROVAL, BriefAgent, final_reply
from store import MEMORY

CTX = "ctx-replay"
QUESTION = "Brief me on the latest Nvidia AI chip news."
MD_PATH = "briefs/nvidia-ai-chips-"  # + the job id's first 8 characters + ".md"


@pytest.fixture(autouse=True)
def clean_store():
    MEMORY.clear()
    yield
    MEMORY.clear()


def lost_then_replayed(step: str):
    """The step's body runs once and its activity is lost after the write (the pod died before the
    step was charged), then Dapr runs the step again: the replay is what the job sees."""
    body = steps.STEP_BODIES[step]

    async def run(state, deps_, calls):
        await body(state, deps_, [])
        return await body(state, deps_, calls)
    return run


async def run_job(gw: FakeGateway, *answers: str):
    agent = BriefAgent()
    replies = []
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, FakeLlm([PLAN, SHORTLIST, BRIEF]))
        replies.append(await agent.answer(QUESTION, CTX, deps()))
        for answer in answers:
            replies.append(await agent.answer(answer, CTX, deps()))
    return replies


async def charges() -> list[dict]:
    job_id = (await MEMORY.get(f"job/{CTX}"))[0]["job_id"]
    return (await ledger.read(MEMORY, job_id))["charges"]


async def test_a_replayed_graph_step_leaves_the_brief_in_the_graph_once_and_the_reply_shows_it(monkeypatch):
    monkeypatch.setitem(steps.STEP_BODIES, "graph", lost_then_replayed("graph"))
    gw = FakeGateway()
    *_, final = await run_job(gw, "1")

    assert "this job's brief is in it 1 time(s)" in final.reply
    assert f"**Graph** `{graphdb.GRAPH_PATH}` (version 1)" in final.reply
    assert len(gw.files[graphdb.GRAPH_PATH]) == 1  # the replay saved nothing
    assert f"{prompts.REPLAYED_STEPS} graph" in final.reply
    assert "Credits: 14/14 used" in final.reply and "Charged more than once" not in final.reply
    assert [c["calls"] for c in await charges()][5] == ["mcp:read_file"]


async def test_a_replayed_save_step_leaves_the_file_at_version_1(monkeypatch):
    monkeypatch.setitem(steps.STEP_BODIES, "save", lost_then_replayed("save"))
    gw = FakeGateway()
    *_, final = await run_job(gw, "1")

    (md,) = [path for path in gw.files if path.startswith(MD_PATH)]
    assert gw.files[md] == [BRIEF.encode()]
    assert f"**Saved** `{md}` (version 1)" in final.reply
    assert f"{prompts.REPLAYED_STEPS} save" in final.reply
    assert "Credits: 14/14 used" in final.reply and "Charged more than once" not in final.reply
    assert [c["calls"] for c in await charges()][6] == ["mcp:read_file"]


async def test_a_save_replayed_before_its_write_happened_saves_once():
    gw = FakeGateway()
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, FakeLlm([]))
        await ledger.open_job(MEMORY, "job-s")
        state = {"job_id": "job-s", "plan": {"topic": "Nvidia AI chips"}, "brief": BRIEF}
        await steps.first_attempt(MEMORY, "job-s", "save")  # an attempt died before its save_file
        update = await steps.run_step("save", state, deps(), steps.save)

    assert update["saved"] == {"path": "briefs/nvidia-ai-chips-job-s.md", "version": 1}
    assert gw.files["briefs/nvidia-ai-chips-job-s.md"] == [BRIEF.encode()]


def test_the_normal_reply_has_no_replay_line():
    final = {"brief": BRIEF, "graph": {"path": graphdb.GRAPH_PATH, "version": 1}, "saved": {"path": "x.md"}}
    assert prompts.REPLAYED_STEPS not in final_reply(final, ledger.empty())


async def test_a_read_that_needs_approval_pauses_with_a_clear_message_and_continues_without_recharging():
    gw = FakeGateway(ask=("read_file",))
    agent = BriefAgent()
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, FakeLlm([PLAN, SHORTLIST, BRIEF]))
        await agent.answer(QUESTION, CTX, deps())
        paused = await agent.answer("1", CTX, deps())

        assert paused.question == {"hitl_request_id": "hitl-1"}
        assert "step **graph**" in paused.reply and "`read_file`" in paused.reply
        assert "Approve it in Nasiko, then reply here to continue" in paused.reply
        record = (await MEMORY.get(f"job/{CTX}"))[0]
        assert record["phase"] == AWAITING_APPROVAL
        assert [c["step"] for c in await charges()] == ["plan", "search", "shortlist", "read", "write"]

        gw.approve()
        final = await agent.answer("approved", CTX, deps())

    assert "Credits: 14/14 used" in final.reply and "Charged more than once" not in final.reply
    assert "this job's brief is in it 1 time(s)" in final.reply
    assert gw.count("firecrawl_scrape") == 1 and gw.asked == ["read_file"]
    assert (await MEMORY.get(f"job/{CTX}"))[0]["phase"] == "done"


async def test_an_approval_with_no_request_id_still_says_what_to_do_and_can_continue():
    gw = FakeGateway(ask=("read_file",), hitl_id=None)
    agent = BriefAgent()
    with respx.mock(assert_all_called=False) as router:
        mock_platform(router, gw, FakeLlm([PLAN, SHORTLIST, BRIEF]))
        await agent.answer(QUESTION, CTX, deps())
        paused = await agent.answer("1", CTX, deps())

        assert paused.question is None
        assert "`read_file`" in paused.reply and "then reply here to continue" in paused.reply
        gw.approve()
        final = await agent.answer("done, go on", CTX, deps())

    assert "Credits: 14/14 used" in final.reply


async def test_cancel_while_waiting_for_an_approval_stops_the_job():
    gw = FakeGateway(ask=("read_file",))
    replies = await run_job(gw, "1", "Cancel")

    assert replies[-1].reply.startswith(prompts.CANCELLED)
    assert (await MEMORY.get(f"job/{CTX}"))[0]["phase"] == "done"
