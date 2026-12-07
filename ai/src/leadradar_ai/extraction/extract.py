"""Signal extraction for a single service.

Questions without prefiltered candidate snippets are marked "no" locally without calling the LLM.
Remaining questions are sent together in one structured LLM call whenever they fit inside the input
token budget; oversized prompts are recursively split into smaller batches, each carrying only the
snippets linked to its own questions. Blocked responses (SAFETY / RECITATION) degrade to "unclear".
"""

import json
from functools import cache
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from leadradar_ai.contracts import CompanyProfile, QuestionConfig, ServiceBundle, Snippet
from leadradar_ai.extraction.schema import Answer, ExtractionOutput
from leadradar_ai.llm.cache_key import estimate_tokens
from leadradar_ai.llm.types import LLMClient, LLMRequest
from leadradar_ai.prompts.loader import Prompt, load_prompt
from leadradar_ai.retrieval.prefilter import PrefilterResult
from leadradar_ai.temperature import TEMPERATURE_NAMES, temperature_guide

# v2: every question carries its cold / medium / hot guide for `strength` (leadradar_ai.temperature)
PROMPT_NAME, PROMPT_VERSION_TAG = "extract_signals", "v2"
PROMPT_VERSION = f"{PROMPT_NAME}@{PROMPT_VERSION_TAG}"

NO_CANDIDATES_RATIONALE = "No relevant snippets were found for this question."
_BLOCKED_RATIONALE = "The model declined to answer."
_MISSING_ANSWER_RATIONALE = "The model returned no answer for this question."


def extraction_prompt() -> Prompt:
    """Load the versioned signal-extraction prompt template and few-shot examples."""
    return load_prompt(PROMPT_NAME, PROMPT_VERSION_TAG)


def company_context(company: CompanyProfile) -> dict:
    """Serialize company metadata for the extraction user prompt."""
    return {
        "name": company.name,
        "domain": company.domain,
        "aliases": company.aliases,
        "country": company.country_code,
        "industries": company.industry_ids,
        "employees": company.employees,
    }


def snippet_context(snippet: Snippet) -> dict:
    """Serialize one prefiltered snippet for the extraction user prompt."""
    published = snippet.published_at.date().isoformat() if snippet.published_at else None
    return {
        "id": snippet.id,
        "source_type": snippet.source_type,
        "source": snippet.source_name,
        "published": published,
        "title": snippet.title,
        "text": snippet.text,
    }


def question_context(prompt_id: str, question: QuestionConfig) -> dict:
    """Serialize one question together with its cold / medium / hot strength guide."""
    guide = temperature_guide(question)
    return {
        "id": prompt_id,
        "polarity": question.polarity,
        "category": question.category,
        "text": question.text,
        "temperature": {TEMPERATURE_NAMES[level]: text for level, text in guide.items()},
    }


@cache
def render_system() -> str:
    """Render and cache the system prompt with formatted few-shot examples."""
    prompt = extraction_prompt()
    examples = [
        {
            "input": prompt.render_user(**example["input"]),
            "output": json.dumps(example["output"], ensure_ascii=False, indent=1),
        }
        for example in prompt.examples
    ]
    return prompt.render_system(examples=examples)


def render_user(
    company: CompanyProfile,
    bundle: ServiceBundle,
    snippets: list[Snippet],
    questions: list[tuple[str, QuestionConfig]],
) -> str:
    """Render the user prompt for one extraction batch."""
    return extraction_prompt().render_user(
        company=company_context(company),
        service={"name": bundle.name, "description": bundle.description},
        snippets=[snippet_context(snippet) for snippet in snippets],
        questions=[question_context(prompt_id, question) for prompt_id, question in questions],
    )


class ServiceExtraction(BaseModel):
    """Aggregated answers and LLM accounting for one service's extraction step."""

    answers: dict[str, Answer] = Field(default_factory=dict)  # str(question.id) -> Answer
    auto_no: list[str] = Field(default_factory=list)  # questions answered "no" without calling the LLM
    llm_calls: int = 0
    cache_hits: int = 0
    model: str | None = None
    blocked: bool = False


async def extract_service(
    llm: LLMClient,
    company: CompanyProfile,
    bundle: ServiceBundle,
    pre: PrefilterResult,
    *,
    max_input_tokens: int = 30_000,
    run_id: UUID | None = None,
) -> ServiceExtraction:
    """Extract structured answers for every question in `bundle` using prefiltered snippets."""
    result = ServiceExtraction()
    asked, without_candidates = _partition_questions(bundle, pre)
    for question in without_candidates:
        qid = str(question.id)
        result.answers[qid] = _synthetic_answer(qid, "no", NO_CANDIDATES_RATIONALE)
        result.auto_no.append(qid)

    if not asked:
        return result

    system_prompt = render_system()
    batches = _plan_batches(company, bundle, pre, asked, max_input_tokens, system_prompt)
    for questions, snippets in batches:
        await _run_batch(
            llm=llm,
            company=company,
            bundle=bundle,
            system_prompt=system_prompt,
            questions=questions,
            snippets=snippets,
            run_id=run_id,
            out=result,
        )
    return result


def _partition_questions(
    bundle: ServiceBundle,
    pre: PrefilterResult,
) -> tuple[list[QuestionConfig], list[QuestionConfig]]:
    asked: list[QuestionConfig] = []
    skipped: list[QuestionConfig] = []
    for question in bundle.questions:
        if pre.candidates.get(str(question.id)):
            asked.append(question)
        else:
            skipped.append(question)
    return asked, skipped


def _synthetic_answer(
    question_id: str,
    answer: Literal["no", "unclear"],
    rationale: str,
) -> Answer:
    return Answer(
        question_id=question_id,
        answer=answer,
        confidence=1.0 if answer == "no" else 0.0,
        evidence=[],
        rationale=rationale,
    )


def _plan_batches(
    company: CompanyProfile,
    bundle: ServiceBundle,
    pre: PrefilterResult,
    questions: list[QuestionConfig],
    max_input_tokens: int,
    system_prompt: str,
) -> list[tuple[list[QuestionConfig], list[Snippet]]]:
    """Keep all questions in one prompt when possible; otherwise bisect until each batch fits."""
    known_ids = {snippet.id for snippet in pre.snippets}
    system_tokens = estimate_tokens(system_prompt)

    def snippets_for(batch_questions: list[QuestionConfig]) -> list[Snippet]:
        wanted = {sid for question in batch_questions for sid in pre.candidates[str(question.id)]}
        return [snippet for snippet in pre.snippets if snippet.id in wanted and snippet.id in known_ids]

    def fits_budget(batch_questions: list[QuestionConfig], batch_snippets: list[Snippet]) -> bool:
        prompt_pairs = [(f"Q{index}", question) for index, question in enumerate(batch_questions, 1)]
        user_prompt = render_user(company, bundle, batch_snippets, prompt_pairs)
        return system_tokens + estimate_tokens(user_prompt) <= max_input_tokens

    def split(batch_questions: list[QuestionConfig]) -> list[tuple[list[QuestionConfig], list[Snippet]]]:
        batch_snippets = snippets_for(batch_questions)
        if len(batch_questions) == 1 or fits_budget(batch_questions, batch_snippets):
            return [(batch_questions, batch_snippets)]
        midpoint = len(batch_questions) // 2
        return split(batch_questions[:midpoint]) + split(batch_questions[midpoint:])

    return split(questions)


async def _run_batch(
    *,
    llm: LLMClient,
    company: CompanyProfile,
    bundle: ServiceBundle,
    system_prompt: str,
    questions: list[QuestionConfig],
    snippets: list[Snippet],
    run_id: UUID | None,
    out: ServiceExtraction,
) -> None:
    prompt_map = {f"Q{index}": question for index, question in enumerate(questions, 1)}
    response = await llm.generate(
        LLMRequest(
            purpose="extract_signals",
            prompt_version=PROMPT_VERSION,
            system=system_prompt,
            user=render_user(company, bundle, snippets, list(prompt_map.items())),
            output_model=ExtractionOutput,
            pool="main",
            run_id=run_id,
        )
    )
    if response.cache_hit:
        out.cache_hits += 1
    else:
        out.llm_calls += 1
    out.model = response.model

    if response.blocked or response.output is None:
        out.blocked = True
        for question in questions:
            qid = str(question.id)
            out.answers[qid] = _synthetic_answer(qid, "unclear", _BLOCKED_RATIONALE)
        return

    returned: dict[str, Answer] = {}
    for item in response.output.answers:
        returned.setdefault(item.question_id.strip(), item)

    for prompt_id, question in prompt_map.items():
        qid = str(question.id)
        answer = returned.get(prompt_id)
        if answer is None:
            out.answers[qid] = _synthetic_answer(qid, "unclear", _MISSING_ANSWER_RATIONALE)
        else:
            out.answers[qid] = answer.model_copy(update={"question_id": qid})
