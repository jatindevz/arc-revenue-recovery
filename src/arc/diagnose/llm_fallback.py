"""DIAGNOSE, layer 4: constrained LLM fallback for unrecognised errors.

This is the first place in the pipeline where a model is allowed to run, and it
runs on a narrow question: the deterministic taxonomy did not recognise this
error signature, so what root-cause class does the free text most plausibly
describe?

That is a genuine language problem. Acquirer descriptions arrive as things like
"RC 51 - insuff bal, retry post 1400hrs" — unstructured, abbreviated, bank
specific, and endlessly variable. Writing a regex for each is a treadmill; a
model generalises. But the model's freedom is deliberately tiny:

* Output must be a member of the existing ``FailureClass`` enum. Anything else is
  discarded, not adopted.
* ``retryability`` is **not** taken from the model. It is derived from the class
  by a fixed table below. The model may say "this is an expired card"; it may not
  say "and therefore it is safe to auto-retry", because that conclusion decides
  whether money moves.
* Below a confidence floor the verdict is dropped and the event goes to human
  review.
* An accepted verdict is written to ``taxonomy_proposals`` for a human to fold
  into ``taxonomy.yaml``. It never edits the config itself. The rules that gate
  money movement change under human review, not model output.
"""

from __future__ import annotations

import logging
from dataclasses import replace
from typing import Any

from arc.diagnose.taxonomy import error_signature
from arc.domain import Diagnosis, FailureEvent
from arc.enums import FailureClass, Retryability
from arc.llm.client import LLMClient

logger = logging.getLogger("arc.diagnose.llm")

MIN_CONFIDENCE = 0.60

# Class -> retryability. Owned by engineering, not by the model. Changing this
# table changes what ARC is willing to do with money, so it is source-controlled
# code with tests rather than a prompt or a config value.
CLASS_TO_RETRYABILITY: dict[FailureClass, Retryability] = {
    FailureClass.INSUFFICIENT_FUNDS: Retryability.RETRY_AFTER_WINDOW,
    FailureClass.ISSUER_DECLINED_SOFT: Retryability.AUTO_RETRYABLE,
    FailureClass.ISSUER_DECLINED_HARD: Retryability.CUSTOMER_ACTION_REQUIRED,
    FailureClass.ISSUER_OR_PSP_DOWN: Retryability.RETRY_AFTER_WINDOW,
    FailureClass.GATEWAY_TECHNICAL: Retryability.AUTO_RETRYABLE,
    FailureClass.AUTH_NOT_COMPLETED: Retryability.CUSTOMER_ACTION_REQUIRED,
    FailureClass.CUSTOMER_ABANDONED: Retryability.CUSTOMER_ACTION_REQUIRED,
    FailureClass.INSTRUMENT_INVALID: Retryability.CUSTOMER_ACTION_REQUIRED,
    FailureClass.INSTRUMENT_EXPIRED: Retryability.CUSTOMER_ACTION_REQUIRED,
    FailureClass.INSTRUMENT_BLOCKED: Retryability.CUSTOMER_ACTION_REQUIRED,
    FailureClass.LIMIT_EXCEEDED: Retryability.RETRY_AFTER_WINDOW,
    FailureClass.MANDATE_INVALID: Retryability.TERMINAL,
    FailureClass.RECURRING_NOT_SUPPORTED: Retryability.CUSTOMER_ACTION_REQUIRED,
    FailureClass.RISK_BLOCKED: Retryability.CUSTOMER_ACTION_REQUIRED,
    FailureClass.MERCHANT_CONFIG: Retryability.TERMINAL,
    FailureClass.UNKNOWN: Retryability.UNKNOWN,
}

_ALLOWED = [c.value for c in FailureClass if c is not FailureClass.UNKNOWN]

SYSTEM_PROMPT = (
    "You classify Indian payment-gateway failures for a revenue recovery system. "
    "Given the error fields of one failed payment, choose the single best "
    "root-cause label from the allowed list. Reply with JSON only, no prose, "
    'using exactly these keys: {"label": str, "confidence": float, "rationale": str}. '
    "confidence is your calibrated probability that the label is correct, 0.0-1.0. "
    "rationale must be at most 20 words. "
    "If the evidence does not clearly indicate one label, return "
    '{"label": "unknown", "confidence": 0.0, "rationale": "insufficient evidence"}. '
    "Never invent a label outside the allowed list. "
    "Allowed labels: " + ", ".join(_ALLOWED)
)


def build_prompt(event: FailureEvent) -> list[dict[str, str]]:
    """Assemble the classification prompt.

    Only failure metadata goes in. No contact details, no name, no card number,
    no amount-linked identifiers — the model does not need them to classify an
    error string, and sending them would put customer PII through a third-party
    endpoint for no benefit.
    """
    facts = {
        "method": event.method.value,
        "error_code": event.error_code,
        "error_source": event.error_source,
        "error_step": event.error_step,
        "error_reason": event.error_reason,
        "error_description": event.error_description,
        "is_recurring": event.is_recurring,
        "is_international": event.is_international,
        "card_type": event.card_type,
        "card_network": event.card_network,
    }
    lines = [f"{k}: {v}" for k, v in facts.items() if v not in (None, "")]
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": "Failed payment fields:\n" + "\n".join(lines)},
    ]


def classify_with_llm(
    client: LLMClient,
    event: FailureEvent,
    *,
    taxonomy_version: str,
    store: Any | None = None,
) -> Diagnosis:
    """Attempt an LLM diagnosis. Always returns a ``Diagnosis``.

    On any failure — provider down, budget exhausted, unparseable output, label
    off-enum, confidence too low — the result is ``UNKNOWN`` with
    ``needs_human=True``. There is no path where a doubtful model answer
    silently authorises a retry.
    """
    signature = error_signature(event)
    unresolved = Diagnosis(
        event_id=event.event_id,
        failure_class=FailureClass.UNKNOWN,
        retryability=Retryability.UNKNOWN,
        confidence=0.0,
        source="llm_unavailable" if not client.available else "llm_rejected",
        taxonomy_version=taxonomy_version,
        rationale=f"unresolved signature {signature}; escalated to human review",
        needs_human=True,
    )
    if not client.available:
        return unresolved

    before = client.usage.prompt_tokens + client.usage.completion_tokens
    errors_before = client.usage.errors
    denials_before = client.usage.budget_denials
    parsed = client.complete_json(build_prompt(event), temperature=0.0, max_tokens=200)
    spent = (client.usage.prompt_tokens + client.usage.completion_tokens) - before
    if not parsed:
        # "The call never completed" and "the model answered badly" are different
        # operational problems and must not share a label. An operator seeing a
        # wall of `llm_rejected` will go and tune the prompt; if the real cause is
        # an expired API key or an exhausted budget, that is wasted work on a
        # signal that was lying. The counters distinguish them, so the source
        # does too.
        if client.usage.errors > errors_before:
            return replace(unresolved, source="llm_unavailable", llm_tokens=spent)
        if client.usage.budget_denials > denials_before:
            return replace(unresolved, source="llm_budget_exhausted", llm_tokens=spent)
        return replace(unresolved, llm_tokens=spent)

    label = str(parsed.get("label", "")).strip().lower()
    try:
        confidence = float(parsed.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    rationale = str(parsed.get("rationale", ""))[:200]

    if label == FailureClass.UNKNOWN.value:
        # The prompt explicitly offers "unknown" as an abstention. A model that
        # takes it did the right thing, so it is logged as an abstention rather
        # than as an invalid label. The two are different monitoring signals: rising
        # abstentions mean the taxonomy has a genuine new gap, rising invalid labels
        # mean the model or the prompt has drifted.
        logger.info("llm abstained on %s", signature)
        return replace(
            unresolved,
            llm_tokens=spent,
            source="llm_abstained",
            rationale=f"llm abstained on {signature}: {rationale or 'insufficient evidence'}",
        )

    if label not in _ALLOWED:
        logger.warning("llm proposed off-enum label %r for %s; rejected", label, signature)
        return replace(
            unresolved,
            llm_tokens=spent,
            rationale=f"llm returned off-enum label {label!r}; rejected",
        )

    if not 0.0 <= confidence <= 1.0 or confidence < MIN_CONFIDENCE:
        return replace(
            unresolved,
            llm_tokens=spent,
            rationale=f"llm confidence {confidence:.2f} below floor {MIN_CONFIDENCE}",
        )

    failure_class = FailureClass(label)
    retryability = CLASS_TO_RETRYABILITY[failure_class]

    if store is not None:
        from arc.store.repo import propose_taxonomy_entry

        propose_taxonomy_entry(
            store, signature, failure_class.value, retryability.value, confidence, rationale
        )

    # The accepted confidence is capped below the deterministic layers' floor.
    # A model verdict must never outrank a matched rule when the policy engine
    # weighs how much to trust the diagnosis.
    return Diagnosis(
        event_id=event.event_id,
        failure_class=failure_class,
        retryability=retryability,
        confidence=min(confidence, 0.85),
        source="llm",
        taxonomy_version=taxonomy_version,
        rationale=f"llm: {rationale}",
        llm_tokens=spent,
        needs_human=False,
    )
