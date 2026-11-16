"""lead_hook@v1: one or two sentences on a company × service lead — why this company, why this score.

Input only from what is already computed (firmographics, fit details, the strongest signals, blockers, rule
hits, data gaps, the scores); the call has no web access. The output is checked in code before it is kept:
the cited signal ids must be among the input signals and every number of the text must appear in the input.
A failed check gets one retry with the reason, then the hook is None — an invented fact a salesperson sends
to a client is worse than no hook. Disqualified leads get a template, no LLM call.
"""

import hashlib
import json
import re
from datetime import date
from uuid import UUID

from pydantic import BaseModel, Field

from leadradar_ai.contracts import Contract
from leadradar_ai.llm.types import LLMClient, LLMRequest

PROMPT_VERSION = "lead_hook@v1"
MAX_CHARS = 280
MAX_SENTENCES = 2
MAX_SIGNALS = 3
MAX_BLOCKERS = 3

SYSTEM_PROMPT = f"""You write the hook of a B2B sales lead: at most {MAX_SENTENCES} sentences, at most {MAX_CHARS}
characters, in English. A salesperson reads it in a list of leads and may paste it into an e-mail.

- Sentence 1: why this company, now — the one or two strongest facts from the signals, stated plainly.
- Sentence 2: what pulls the score up or down — a blocker, a rule, a data gap or a weak fit, with the score if it
  helps ("Scored 83, not higher: no budget line found for 2027.").
- Use only facts and numbers that appear in the input. Never invent numbers, dates, names or events. Do not
  round, convert or add up numbers; copy them as written. No hype, no adjectives like "huge" or "clearly".
- signal_ids: the "id" values of the input signals the text relies on (only those given)."""


class HookSignal(Contract):
    id: UUID
    summary: str
    quote: str
    polarity: str
    strength: str
    event_date: date | None = None
    source_name: str


class HookInput(Contract):
    """Everything the hook may rely on; its hash decides whether the hook must be generated again."""

    company: str
    country_code: str | None = None
    industry_ids: list[str] = Field(default_factory=list)
    employees: int | None = None
    service: str
    tier: str
    priority: float
    fit: float
    intent: float
    risk: float
    fit_details: list[dict] = Field(default_factory=list)
    signals: list[HookSignal] = Field(
        default_factory=list, max_length=MAX_SIGNALS
    )  # strongest positive first
    blockers: list[HookSignal] = Field(default_factory=list, max_length=MAX_BLOCKERS)  # negative signals
    rule_hits: list[dict] = Field(default_factory=list)
    data_gaps: list[str] = Field(default_factory=list)


class HookOutput(BaseModel):
    hook: str
    signal_ids: list[UUID] = []


class LeadHook(BaseModel):
    hook: str | None  # None: the model failed the check twice, or was blocked / unavailable
    signal_ids: list[UUID] = []
    model: str | None = None
    from_llm: bool = True
    rejected: str | None = None  # why the last answer was not kept


def input_hash(inp: HookInput) -> str:
    """sha256 of the canonical input and the prompt version."""
    raw = json.dumps(
        {"v": PROMPT_VERSION, "input": inp.model_dump(mode="json")}, sort_keys=True, ensure_ascii=False
    )
    return hashlib.sha256(raw.encode()).hexdigest()


def disqualified_hook(rule_name: str | None) -> LeadHook:
    text = f"Ruled out by your rule “{rule_name}”." if rule_name else "Ruled out by your rules."
    return LeadHook(hook=text, signal_ids=[], model=None, from_llm=False)


# --- grounding check -------------------------------------------------------------------------------

_NUMBER = re.compile(r"\d+(?:[.,]\d+)*")
_SENTENCE_END = re.compile(r"[.!?](?:\s+(?=[A-Z\"“'])|\s*$)")


def _numbers(text: str) -> set[str]:
    """Numbers in canonical form: "1,200" and "1200" → "1200", "83.0" → "83", "08" → "8"."""
    found: set[str] = set()
    for raw in _NUMBER.findall(text):
        # a comma between groups of three digits is a thousands separator, otherwise a decimal comma
        if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?", raw):
            raw = raw.replace(",", "")
        raw = raw.replace(",", ".")
        if raw.count(".") > 1:  # a date or version like 2026.09.27: its parts
            found |= {_canonical(part) for part in raw.split(".")}
            continue
        found.add(_canonical(raw))
    return found


def _canonical(raw: str) -> str:
    value = float(raw)
    return str(int(value)) if value == int(value) else f"{value:g}"


def allowed_numbers(inp: HookInput) -> set[str]:
    """Every number written in the input (signal ids aside), and the scores also rounded to whole numbers."""
    no_ids = {"signals": {"__all__": {"id"}}, "blockers": {"__all__": {"id"}}}  # uuid digits are no facts
    numbers = _numbers(json.dumps(inp.model_dump(mode="json", exclude=no_ids), ensure_ascii=False))
    for score in (inp.priority, inp.fit, inp.intent, inp.risk):
        numbers.add(_canonical(str(round(score))))
    return numbers


def check(output: HookOutput, inp: HookInput) -> str | None:
    """The reason the output cannot be kept, None when it is grounded."""
    text = " ".join(output.hook.split())
    if not text:
        return "the hook is empty"
    if len(text) > MAX_CHARS:
        return f"the hook has {len(text)} characters, the limit is {MAX_CHARS}"
    if len(_SENTENCE_END.findall(text)) > MAX_SENTENCES:
        return f"the hook has more than {MAX_SENTENCES} sentences"
    known = {s.id for s in [*inp.signals, *inp.blockers]}
    if unknown := [str(i) for i in output.signal_ids if i not in known]:
        return f"signal_ids not in the input: {', '.join(unknown)}"
    if invented := sorted(_numbers(text) - allowed_numbers(inp)):
        return f"numbers not in the input: {', '.join(invented)}"
    return None


# --- generation ------------------------------------------------------------------------------------


def build_prompt(inp: HookInput, rejected: str | None = None) -> str:
    prompt = "LEAD (JSON):\n" + json.dumps(inp.model_dump(mode="json"), ensure_ascii=False, indent=1)
    if rejected:
        prompt += f"\n\nYour previous answer was rejected: {rejected}. Write it again following every rule."
    return prompt


async def generate_hook(llm: LLMClient, inp: HookInput) -> LeadHook:
    """The checked hook; one retry (with the rejection reason) when the first answer fails the check."""
    rejected: str | None = None
    model: str | None = None
    for _ in range(2):
        result = await llm.generate(
            LLMRequest(
                purpose="lead_hook",
                prompt_version=PROMPT_VERSION,
                system=SYSTEM_PROMPT,
                user=build_prompt(inp, rejected),
                output_model=HookOutput,
                pool="cheap",
                thinking="minimal",
            )
        )
        model = result.model
        if result.output is None:
            return LeadHook(hook=None, model=model, rejected="blocked")
        rejected = check(result.output, inp)
        if rejected is None:
            cited = list(dict.fromkeys(result.output.signal_ids))
            return LeadHook(hook=" ".join(result.output.hook.split()), signal_ids=cited, model=model)
    return LeadHook(hook=None, model=model, rejected=rejected)


__all__ = [
    "PROMPT_VERSION",
    "HookInput",
    "HookOutput",
    "HookSignal",
    "LeadHook",
    "allowed_numbers",
    "check",
    "disqualified_hook",
    "generate_hook",
    "input_hash",
]
