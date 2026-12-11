"""The credit ledger: the visible proof that no finished step ran twice.

Every job gets exactly enough credits for its seven steps (2 each, 14 in all). A step checks the
balance before it starts and is charged once its work is done. A step that dies half-way is not
charged, so Catalyst re-running it is free; a step that finished and runs again pays a second
time, and the last step then finds the job out of credits and refuses.

The ledger lives in the platform's agent-state store (store.py), outside the pod and outside the
workflow history, and every charge is a versioned write, so two charges never overwrite each
other. Each charge records which process made it (`boot`, new on every start; the pod name alone
is not enough, Kubernetes reuses it), when, and which LLM and MCP calls the step made.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from store import Kv, KvConflict

STEPS = ("plan", "search", "shortlist", "read", "write", "graph", "save")
CREDITS_PER_STEP = 2
LIMIT = CREDITS_PER_STEP * len(STEPS)
BOOT = uuid.uuid4().hex[:6]
MAX_WRITE_ATTEMPTS = 5


class OutOfBudget(Exception):
    """The job has no credits left for this step."""


def key(job_id: str) -> str:
    return f"ledger/{job_id}"


def empty() -> dict:
    return {"limit": LIMIT, "spent": 0, "charges": []}


async def open_job(kv: Kv, job_id: str) -> None:
    """Create the job's ledger; a ledger that already exists is left alone."""
    try:
        await kv.put(key(job_id), empty(), if_match=0)
    except KvConflict:
        pass


async def read(kv: Kv, job_id: str) -> dict:
    row = await kv.get(key(job_id))
    return row[0] if row else empty()


async def ensure_funds(kv: Kv, job_id: str, step: str) -> None:
    _require_funds(await read(kv, job_id), step)


async def charge(kv: Kv, job_id: str, step: str, calls: Sequence[str]) -> dict:
    """Charge one step, retrying when another writer got there first. Returns the new ledger."""
    for _ in range(MAX_WRITE_ATTEMPTS):
        row = await kv.get(key(job_id))
        ledger, version = (row[0], row[1]) if row else (empty(), 0)
        _require_funds(ledger, step)
        entry = {"step": step, "boot": BOOT, "host": os.environ.get("HOSTNAME", ""),
                 "at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "calls": list(calls)}
        updated = {**ledger, "spent": ledger["spent"] + CREDITS_PER_STEP,
                   "charges": [*ledger["charges"], entry]}
        try:
            await kv.put(key(job_id), updated, if_match=version)
            return updated
        except KvConflict:
            continue
    raise RuntimeError(f"could not record the charge for {step!r} after {MAX_WRITE_ATTEMPTS} attempts")


def _require_funds(ledger: dict, step: str) -> None:
    if ledger["spent"] + CREDITS_PER_STEP > ledger["limit"]:
        ran = ", ".join(c["step"] for c in ledger["charges"])
        raise OutOfBudget(
            f"Out of budget: step '{step}' needs {CREDITS_PER_STEP} credits but "
            f"{ledger['spent']}/{ledger['limit']} are already spent (charged: {ran}). "
            "A step that had already finished ran again.")


def repeated_steps(ledger: dict) -> list[str]:
    steps = [c["step"] for c in ledger["charges"]]
    return sorted({s for s in steps if steps.count(s) > 1})


def render(ledger: dict) -> str:
    """The ledger as a short table for the chat."""
    lines = [f"**Credits: {ledger['spent']}/{ledger['limit']} used**", "",
             "| # | Step | Process | Calls |", "|---|---|---|---|"]
    for n, entry in enumerate(ledger["charges"], 1):
        calls = ", ".join(entry["calls"]) or "none"
        lines.append(f"| {n} | {entry['step']} | {entry['boot']} | {calls} |")
    repeated = repeated_steps(ledger)
    if repeated:
        lines.append(f"\nCharged more than once: {', '.join(repeated)}")
    return "\n".join(lines)


@dataclass(frozen=True)
class Resumed:
    """How a job's steps split across a restart: what the first process finished, what ran after."""

    before: tuple[str, ...]
    after: tuple[str, ...]
    old_process: str
    new_process: str


def resumed_split(ledger: dict) -> Resumed | None:
    """The split of the job's charged steps by process, or None when one process ran them all."""
    charges = ledger["charges"]
    if not charges:
        return None
    first = charges[0]["boot"]
    later = [c for c in charges if c["boot"] != first]
    if not later:
        return None
    before = tuple(c["step"] for c in charges if c["boot"] == first)
    return Resumed(before, tuple(c["step"] for c in later), first, later[0]["boot"])
