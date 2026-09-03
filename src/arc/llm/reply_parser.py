"""Inbound reply understanding — the second place an LLM is load-bearing.

A customer who receives a recovery SMS replies in free-form Hinglish:

    "bhai kal salary aayegi tab kar dunga"
    "already paid kar diya hai check karo"
    "mujhe ye nahi chahiye band karo"
    "paise cut gaye but order nahi aaya"

Those four need four different responses — schedule a retry for tomorrow, stop and
reconcile, opt the customer out permanently, escalate to a human dispute queue.
There is no schema to parse and no realistic regex set: it is transliterated,
code-mixed, unpunctuated, and endlessly varied. This is the shape of problem a
language model is actually good at, and it is why the LLM is here rather than in
the decision engine.

Three deliberate constraints:

**Opt-out is decided by rule, never by the model.** ``detect_optout`` runs first
and is authoritative. Honouring a withdrawal of consent is a regulatory obligation,
so it cannot be contingent on a model API being reachable, in-budget, or correct.
If the rule fires, the LLM is not consulted at all.

**Dates are bounded and re-derived locally.** The model returns a relative offset
in days; ARC computes the actual date. Asking a model for an absolute date invites
a wrong year, and a promise date is used to schedule a real debit.

**Low confidence routes to a human, not to a default.** "Unclear" is a valid and
common answer, and the failure mode of guessing is debiting someone who was
disputing a charge.
"""

from __future__ import annotations

import enum
import logging
import re
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from arc.llm.client import LLMClient

logger = logging.getLogger("arc.reply")

MIN_CONFIDENCE = 0.65
MAX_PROMISE_DAYS = 30


class ReplyIntent(str, enum.Enum):
    PROMISE_TO_PAY = "promise_to_pay"
    ALREADY_PAID = "already_paid"
    CANNOT_PAY = "cannot_pay"
    DISPUTE = "dispute"
    OPT_OUT = "opt_out"
    UNCLEAR = "unclear"


# Actions each intent authorises. Owned by code, not by the model: the model says
# what the customer meant, this table says what ARC is then allowed to do.
INTENT_EFFECTS: dict[ReplyIntent, str] = {
    ReplyIntent.PROMISE_TO_PAY: "schedule_retry_on_promised_date",
    ReplyIntent.ALREADY_PAID: "pause_and_reconcile",
    ReplyIntent.CANNOT_PAY: "suppress_and_extend_cooldown",
    ReplyIntent.DISPUTE: "halt_all_automation_escalate_human",
    ReplyIntent.OPT_OUT: "set_do_not_contact",
    ReplyIntent.UNCLEAR: "human_review",
}

# Deterministic opt-out vocabulary: English, Hinglish and Devanagari. Word
# boundaries on the short English tokens so "stopped" does not opt someone out.
#
# This list is deliberately over-inclusive, which is the opposite of how the
# taxonomy is tuned. The errors are not symmetric: stopping contact with someone
# who did not quite ask costs one recovery, while missing a genuine opt-out is a
# regulatory breach and a complaint. When in doubt, stop.
_OPTOUT_PATTERNS = [
    r"\bstop\b", r"\bunsub\b", r"\bunsubscribe\b", r"\bopt\s*out\b",
    r"\bdo\s*not\s*(call|msg|message|contact)\b", r"\bremove\s*me\b",
    r"\bband\s*kar", r"\bbandh\s*kar", r"\bmat\s*bhej", r"\bmessage\s*mat\b",
    r"\bpareshan\s*mat\b", r"\bmat\s*karo?\b", r"\bnahi+\s*chah?i(ye|e)\b",
    r"\bnahi+\s*chah?ta\b", r"\bbas\s*karo?\b", r"\bcall\s*mat\b",
    r"\bmessage\s*(band|bandh)\b", r"\bblock\s*(me|karo)\b",
    r"बंद\s*कर", r"मत\s*भेज", r"नहीं\s*चाहिए", r"मत\s*कर",
]
_OPTOUT = [re.compile(p, re.IGNORECASE) for p in _OPTOUT_PATTERNS]


def detect_optout(text: str) -> bool:
    """Authoritative, model-independent opt-out check."""
    if not text:
        return False
    return any(pattern.search(text) for pattern in _OPTOUT)


@dataclass(frozen=True)
class ReplyAnalysis:
    intent: ReplyIntent
    confidence: float
    source: str
    """``rule`` | ``llm`` | ``llm_rejected`` | ``llm_unavailable``."""
    promised_at: datetime | None = None
    rationale: str = ""
    effect: str = "human_review"
    needs_human: bool = False
    llm_tokens: int = 0


_ALLOWED = [i.value for i in ReplyIntent]

SYSTEM_PROMPT = (
    "You read short replies from Indian customers to a payment-failure SMS. The "
    "text is often Hinglish (Hindi written in Latin script, mixed with English), "
    "unpunctuated and misspelt. Identify the customer's intent.\n"
    "Reply with JSON only, exactly these keys: "
    '{"intent": str, "days_from_now": int|null, "confidence": float, "rationale": str}\n'
    f"intent must be one of: {', '.join(_ALLOWED)}\n"
    "days_from_now: if and only if the customer promises to pay at a future time, "
    "the number of days from today (today=0, tomorrow=1, 'next week'=7, "
    "'salary aayegi'/'pehli tarikh'=days until the 1st). Otherwise null.\n"
    "confidence: your calibrated probability that the intent is right, 0.0-1.0.\n"
    "rationale: at most 15 words.\n"
    "Use 'dispute' when the customer says money was taken but goods/service were "
    "not received, or alleges a wrong charge. Use 'unclear' when the text is "
    "ambiguous, empty or unrelated. Never invent an intent outside the list."
)


def analyze_reply(
    client: LLMClient,
    text: str,
    *,
    now: datetime,
) -> ReplyAnalysis:
    """Classify one inbound reply. Never raises."""
    cleaned = (text or "").strip()

    if detect_optout(cleaned):
        # Rule wins outright. No model call, no confidence threshold, no budget
        # dependency — consent withdrawal must work when everything else is down.
        return ReplyAnalysis(
            intent=ReplyIntent.OPT_OUT,
            confidence=1.0,
            source="rule",
            rationale="matched deterministic opt-out vocabulary",
            effect=INTENT_EFFECTS[ReplyIntent.OPT_OUT],
        )

    unclear = ReplyAnalysis(
        intent=ReplyIntent.UNCLEAR,
        confidence=0.0,
        source="llm_unavailable" if not client.available else "llm_rejected",
        rationale="no reliable intent extracted; routed to human review",
        effect=INTENT_EFFECTS[ReplyIntent.UNCLEAR],
        needs_human=True,
    )
    if not cleaned or not client.available:
        return unclear

    before = client.usage.prompt_tokens + client.usage.completion_tokens
    parsed = client.complete_json(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            # Delimited so a reply containing instruction-like text is read as
            # data. The system prompt fixes the output schema, and any intent
            # outside the enum is discarded below regardless of what the text asks.
            {"role": "user", "content": f"Customer reply:\n<<<{cleaned[:500]}>>>"},
        ],
        temperature=0.0,
        max_tokens=200,
    )
    spent = (client.usage.prompt_tokens + client.usage.completion_tokens) - before
    if not parsed:
        return replace(unclear, llm_tokens=spent)

    raw_intent = str(parsed.get("intent", "")).strip().lower()
    if raw_intent not in _ALLOWED:
        logger.info("reply parser returned off-enum intent %r; rejected", raw_intent)
        return replace(
            unclear, llm_tokens=spent,
            rationale=f"off-enum intent {raw_intent!r} rejected",
        )

    try:
        confidence = float(parsed.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    if not 0.0 <= confidence <= 1.0 or confidence < MIN_CONFIDENCE:
        return replace(
            unclear, llm_tokens=spent,
            rationale=f"confidence {confidence:.2f} below floor",
        )

    intent = ReplyIntent(raw_intent)
    rationale = str(parsed.get("rationale", ""))[:200]

    promised_at: datetime | None = None
    if intent is ReplyIntent.PROMISE_TO_PAY:
        days = parsed.get("days_from_now")
        try:
            offset = int(days) if days is not None else None
        except (TypeError, ValueError):
            offset = None
        if offset is None or offset < 0 or offset > MAX_PROMISE_DAYS:
            # A promise with no usable date is not actionable as a scheduled
            # debit. Downgraded rather than silently defaulted to "tomorrow".
            return ReplyAnalysis(
                intent=ReplyIntent.PROMISE_TO_PAY,
                confidence=confidence,
                source="llm",
                promised_at=None,
                rationale=f"{rationale} (no usable date; not scheduled)",
                effect="human_review",
                needs_human=True,
                llm_tokens=spent,
            )
        promised_at = (now + timedelta(days=offset)).replace(
            hour=11, minute=0, second=0, microsecond=0
        )

    return ReplyAnalysis(
        intent=intent,
        confidence=min(confidence, 0.9),
        source="llm",
        promised_at=promised_at,
        rationale=rationale,
        effect=INTENT_EFFECTS[intent],
        needs_human=intent in {ReplyIntent.DISPUTE, ReplyIntent.UNCLEAR},
        llm_tokens=spent,
    )
