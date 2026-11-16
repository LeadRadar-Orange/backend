"""lead_hook@v1: grounding check (signal ids, numbers, length), one retry, the input hash, the template."""

import asyncio
from datetime import date
from uuid import UUID, uuid4

import leadradar_ai as ai
import pytest
from leadradar_ai.hook import HookOutput, check
from leadradar_ai.testing import BLOCKED, FakeLLM

SIGNAL = ai.HookSignal(
    id=uuid4(),
    summary="Nordbank named a new CIO and announced a 15% IT cost cut.",
    quote="The bank will cut IT costs by 15% by 2027.",
    polarity="positive",
    strength="strong",
    event_date=date(2026, 8, 12),
    source_name="Reuters",
)


def hook_input(**kw) -> ai.HookInput:
    return ai.HookInput(
        company="Nordbank",
        country_code="DE",
        employees=12000,
        service="Managed services",
        tier="hot",
        priority=83.4,
        fit=90.0,
        intent=76.25,
        risk=10.0,
        signals=[SIGNAL],
        data_gaps=["revenue_eur"],
        **kw,
    )


GOOD = (
    "Nordbank named a new CIO and plans a 15% IT cost cut by 2027. Scored 83, not higher: revenue is unknown."
)


def test_grounded_hook_passes() -> None:
    assert check(HookOutput(hook=GOOD, signal_ids=[SIGNAL.id]), hook_input()) is None


@pytest.mark.parametrize(
    ("hook", "reason"),
    [
        ("Nordbank cuts IT costs by 20%.", "numbers not in the input: 20"),
        ("Nordbank has 1,500 open roles.", "numbers not in the input: 1500"),
        ("A" * 281, "281 characters"),
        ("One. Two. Three.", "more than 2 sentences"),
        ("", "empty"),
    ],
)
def test_ungrounded_hook_is_rejected(hook: str, reason: str) -> None:
    assert reason in (check(HookOutput(hook=hook), hook_input()) or "")


def test_digits_of_signal_ids_are_not_facts() -> None:
    signal = SIGNAL.model_copy(update={"id": UUID("12345678-1234-4234-9234-123456789012")})
    inp = hook_input().model_copy(update={"signals": [signal]})
    assert "numbers not in the input: 12345678" in (check(HookOutput(hook="Cut 12345678 jobs."), inp) or "")


def test_foreign_signal_id_is_rejected() -> None:
    assert "signal_ids not in the input" in (
        check(HookOutput(hook="Nordbank named a new CIO.", signal_ids=[uuid4()]), hook_input()) or ""
    )


def test_thousands_and_rounded_scores_are_known() -> None:
    out = HookOutput(hook="Nordbank (12,000 staff) scored 83 with intent 76.25.", signal_ids=[])
    assert check(out, hook_input()) is None


def test_retry_once_with_the_reason_then_keep() -> None:
    llm = FakeLLM(
        [
            {"hook": "Nordbank cuts 40% of IT.", "signal_ids": []},
            {"hook": GOOD, "signal_ids": [str(SIGNAL.id)]},
        ]
    )
    hook = asyncio.run(ai.generate_hook(llm, hook_input()))
    assert hook.hook == GOOD and hook.signal_ids == [SIGNAL.id]
    calls = llm.calls_for("lead_hook")
    assert len(calls) == 2
    assert calls[0].pool == "cheap"
    assert "rejected: numbers not in the input: 40" in calls[1].user  # a new prompt: no cache hit


def test_two_failures_give_no_hook() -> None:
    bad = {"hook": "Nordbank cuts 40% of IT.", "signal_ids": []}
    hook = asyncio.run(ai.generate_hook(FakeLLM([bad, bad]), hook_input()))
    assert hook.hook is None and hook.signal_ids == []
    assert "40" in (hook.rejected or "")


def test_blocked_gives_no_hook() -> None:
    hook = asyncio.run(ai.generate_hook(FakeLLM([BLOCKED]), hook_input()))
    assert hook.hook is None


def test_input_hash_follows_the_input() -> None:
    assert ai.hook_input_hash(hook_input()) == ai.hook_input_hash(hook_input())
    assert ai.hook_input_hash(hook_input()) != ai.hook_input_hash(hook_input(rule_hits=[{"name": "x"}]))


def test_disqualified_template() -> None:
    hook = ai.disqualified_hook("Existing provider")
    assert hook.hook == "Ruled out by your rule “Existing provider”." and not hook.from_llm
