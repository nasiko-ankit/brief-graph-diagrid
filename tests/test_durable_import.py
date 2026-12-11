"""Durable mode's imports load. They run only when the DAPR_* settings are present, so without this a
dependency break (an OpenTelemetry release removing a name dapr-agents imports) shows up only as a
crash loop after deploy."""


def test_the_catalyst_runner_imports():
    from diagrid.agent.langgraph import DaprWorkflowGraphRunner

    assert DaprWorkflowGraphRunner is not None


def test_the_card_declares_streaming():
    """The platform recovers a reply cut by a restart only from an open stream: without streaming it
    falls back to a blocking call, and a crash then fails the turn before any task id is seen."""
    import json
    from pathlib import Path

    doc = json.loads((Path(__file__).resolve().parent.parent / "AgentCard.json").read_text())
    assert doc["capabilities"]["streaming"] is True
