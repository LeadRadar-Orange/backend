"""Outreach message generation module (AI-19, SPEC §1.4.2).

Generates tailored cold emails, LinkedIn InMail, and call scripts grounded in
verified company signals and service value propositions.

referenced_signals holds signal ids (StoredSignal.id) — never question ids. Ids come only from the signals
passed in: ids the model returns are filtered against them. Plain VerifiedSignal inputs have no id, so
callers should pass StoredSignal to get references.
"""

from uuid import UUID

from leadradar_ai.contracts import (
    CompanyProfile,
    OutreachDraft,
    OutreachRequest,
    ServiceBundle,
    StoredSignal,
    VerifiedSignal,
)
from leadradar_ai.llm.types import LLMClient, LLMRequest

PROMPT_VERSION = "outreach@v3"  # v3: human writing rules, recipient greeting, no invented sender details

SYSTEM_PROMPT = """You write first-touch B2B messages (cold email, LinkedIn InMail, call script) on behalf of a real
salesperson. The reader is a busy senior person who gets dozens of vendor pitches a week and deletes anything that
reads like a template. Your message must read like one competent person wrote it to another in two minutes.

WHAT A GOOD MESSAGE DOES
- Opens with one concrete, specific observation about the company taken from the signals, stated plainly in one
  sentence. Pick the single strongest signal; mention a second one only if it clearly strengthens the point.
  Never list signals or recap the company's situation back to them — they know it better than you.
- Connects that observation to one problem the offered service solves, in plain words, in one or two sentences.
- Ends with one low-friction question the reader can answer in a word (e.g. "Worth a short call?",
  "Is this on your team's radar?", "Who owns this at <company>?").
- Is short. Email body: 50-110 words. InMail: 40-80 words. Short paragraphs of 1-2 sentences, blank line between.

GREETING AND SIGN-OFF
- If a recipient name is given, greet them by it in the form natural for the language ("Hi Anna," in English;
  "Guten Tag Frau/Herr <surname>," only if gender is obvious from the title, otherwise "Guten Tag <full name>,";
  "Bonjour <first name>,"). Use formal address (Sie, vous) in German and French.
- If no recipient name is given, use a plain neutral greeting: "Hello," / "Guten Tag," / "Bonjour,".
  NEVER use "Hi there", "Hi team", "Dear Sir or Madam", "To whom it may concern", "Hello <Company> team".
- Sign off with a short closing ("Best," / "Viele Grüße" / "Cordialement,") followed by the sender name, then the
  sender title only if it was given, then the sender company. Never invent a name, title or phone number.
  If the sender name is missing, write "[Your name]".

HARD RULES
- Use only facts from the signals and the service description. Never invent statistics, customer names, case
  studies, certifications, dates or meeting times. Do not propose a specific day ("next Tuesday") or duration.
- Sensitive events (cyberattacks, outages, layoffs, accidents, lawsuits, insolvency): mention them factually and
  briefly, without drama, fear or implying they failed. Never say or suggest you know their internal situation.
- Do not explain regulations, trends or their own industry to them. Do not tell them what their priorities are
  ("X has clearly become an urgent priority") or how their team feels ("your team is under immense pressure").
- No flattery, no hype, no exclamation marks, no emojis, no markdown, no bullet lists in email or InMail.
- Refer to the company by the name people actually use; do not shorten it to initials unless the company does.
- Banned words and phrases (and their equivalents in other languages): "I hope this email finds you well",
  "I came across", "I noticed", "Following the recent", "reach out", "touch base", "circle back", "leverage",
  "synergy", "seamless", "robust", "cutting-edge", "world-class", "best-in-class", "empower", "unlock",
  "elevate", "reinforce", "posture", "navigate", "landscape", "journey", "game-changer", "holistic",
  "rapidly", "immense", "clearly", "at the end of the day", "quick question".
- Subject line (email only): 2-6 words, sentence case, specific to them, no clickbait, no "Re:" / "Fwd:",
  no company-name + "initiatives" formula. Good: "Signal failures in Leipzig", "Your NIS 2 reporting".
- Write natively in the requested language — as a native speaker would write it, not as a translation.

TONE
- professional: courteous and precise, still plain and short.
- conversational: warmer, contractions, as if to a peer you have met once.
- direct: shortest version; observation, offer, question — nothing else.

CHANNELS
- email: subject + body as above.
- linkedin_inmail: no subject needed (set it to null); even shorter; no formal sign-off block, just the first name.
- call_script: plain text for the caller: a one-line opener with name and reason for calling tied to the signal,
  one sentence of value, two open discovery questions, a one-line answer to "we already have a provider",
  and a closing ask for a follow-up meeting. Mark each part with a short label line (e.g. "Opener:").

OUTPUT
- Fill the OutreachDraft JSON schema exactly. body is the full message text including greeting and sign-off.
- hook: the one observation the message opens with. call_to_action: the closing question as written.
- referenced_signals: only the "Signal id" values of the signals you actually used (never question names)."""


def build_outreach_prompt(
    company: CompanyProfile,
    service: ServiceBundle,
    signals: list[VerifiedSignal],
    request: OutreachRequest,
    lead_hook: str | None = None,
) -> str:
    signals_summary = []
    for s in signals:
        quote_str = f' | Quote: "{s.quote}"' if s.quote else ""
        signal_id = f"  Signal id: {s.id}\n" if isinstance(s, StoredSignal) else ""
        signals_summary.append(
            f"- Signal Question: {s.question_key}\n"
            f"{signal_id}"
            f"  Summary: {s.summary}\n"
            f"  Confidence: {s.confidence:.2f}{quote_str}\n"
            f"  Source: {s.source_name} ({s.url})"
        )

    signals_text = "\n".join(signals_summary) if signals_summary else "No specific triggers found."
    recipient = request.recipient_name or "unknown (use a neutral greeting)"
    if request.recipient_name and request.recipient_title:
        recipient += f", {request.recipient_title}"

    hook = (
        f"LEAD HOOK (what the salesperson already knows about this lead; the message must not contradict it):\n"
        f"{lead_hook}\n\n"
        if lead_hook
        else ""
    )
    return (
        f"TARGET COMPANY:\n"
        f"Name: {company.name}\n"
        f"Domain: {company.domain}\n"
        f"Industry: {', '.join(company.industry_ids) if company.industry_ids else 'unknown'}\n"
        f"Employees: {company.employees or 'unknown'}\n\n"
        f"RECIPIENT: {recipient}\n\n"
        f"OFFERED SERVICE:\n"
        f"Name: {service.name}\n"
        f"Description: {service.description}\n"
        f"Value Proposition: {service.value_proposition}\n\n"
        f"DETECTED VERIFIED SIGNALS & TIMING TRIGGERS (strongest first):\n"
        f"{signals_text}\n\n"
        f"{hook}"
        f"SENDER:\n"
        f"Name: {request.sender_name or 'missing'}\n"
        f"Title: {request.sender_title or 'missing (omit it)'}\n"
        f"Company: {request.sender_company}\n\n"
        f"Channel: {request.channel}\n"
        f"Tone: {request.tone}\n"
        f"Language: {request.language}\n\n"
        f"Write the {request.channel} following every rule in the instructions."
    )


def signal_ids(signals: list[VerifiedSignal]) -> list[UUID]:
    return [s.id for s in signals if isinstance(s, StoredSignal)]


def _grounded(draft: OutreachDraft, signals: list[VerifiedSignal]) -> OutreachDraft:
    """Keep only references to the given signals; without valid ones, cite the top three."""
    known = signal_ids(signals)
    cited = [i for i in dict.fromkeys(draft.referenced_signals) if i in set(known)]
    return draft.model_copy(update={"referenced_signals": cited or known[:3]})


_GREETINGS = {"de": ("Guten Tag", "Viele Grüße"), "fr": ("Bonjour", "Cordialement,")}


def fallback_draft(
    company: CompanyProfile,
    service: ServiceBundle,
    signals: list[VerifiedSignal],
    request: OutreachRequest,
) -> OutreachDraft:
    top_signal = signals[0] if signals else None
    hook = top_signal.summary.rstrip(".") if top_signal else f"Recent developments at {company.name}"
    quotes = [s.quote for s in signals if s.quote][:2]

    hello, closing = _GREETINGS.get(request.language, ("Hello", "Best,"))
    greeting = f"{hello} {request.recipient_name}," if request.recipient_name else f"{hello},"
    signature = "\n".join(
        part
        for part in (request.sender_name or "[Your name]", request.sender_title, request.sender_company)
        if part
    )
    cta = "Would a short call make sense?"

    if request.channel == "linkedin_inmail":
        subject = None
        body = (
            f"{greeting}\n\n"
            f"{hook} — that caught my attention.\n\n"
            f"We help companies like {company.name} with {service.name}: {service.value_proposition}\n\n"
            f"{cta}\n\n"
            f"{request.sender_name or '[Your name]'}"
        )
    else:
        subject = f"{service.name} at {company.name}"
        body = (
            f"{greeting}\n\n"
            f"{hook}.\n\n"
            f"That is usually where {service.name} helps: {service.value_proposition}\n\n"
            f"{cta}\n\n"
            f"{closing}\n{signature}"
        )

    return OutreachDraft(
        channel=request.channel,
        subject=subject,
        body=body,
        referenced_signals=signal_ids(signals[:3]),
        referenced_quotes=quotes,
        hook=hook,
        call_to_action=cta,
        language=request.language,
    )


async def generate_outreach(
    llm: LLMClient,
    company: CompanyProfile,
    service: ServiceBundle,
    signals: list[VerifiedSignal],
    request: OutreachRequest | None = None,
    lead_hook: str | None = None,
) -> OutreachDraft:
    """`lead_hook`: the lead's hook, given as context so the draft does not contradict it."""
    request = request or OutreachRequest()
    prompt = build_outreach_prompt(company, service, signals, request, lead_hook)

    llm_req = LLMRequest(
        purpose="outreach",
        prompt_version=PROMPT_VERSION,
        system=SYSTEM_PROMPT,
        user=prompt,
        output_model=OutreachDraft,
        pool="main",
    )

    try:
        res = await llm.generate(llm_req)
        if res.output is not None:
            return _grounded(res.output, signals)
    except Exception:
        pass

    return fallback_draft(company, service, signals, request)
