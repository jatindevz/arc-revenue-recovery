"""Diagnosis: the layered taxonomy and the constrained model fallback.

The property under test is the ordering. Deterministic rules must resolve
everything they can before a model is consulted, and when a model is consulted
its output must be narrowed until it cannot authorise anything by itself.
"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from arc.diagnose.llm_fallback import (
    CLASS_TO_RETRYABILITY,
    MIN_CONFIDENCE,
    build_prompt,
    classify_with_llm,
)
from arc.diagnose.taxonomy import (
    TaxonomyMatcher,
    diagnose_deterministic,
    error_signature,
    validate_taxonomy,
)
from arc.enums import FailureClass, Retryability
from arc.llm.client import LLMClient, StubLLMClient, extract_json


class ScriptedLLM(LLMClient):
    """Returns a fixed body. Lets the acceptance rules be tested without a network."""

    def __init__(self, body: str | None) -> None:
        super().__init__(api_key="test-key", base_url="http://unused", model="scripted")
        self.body = body
        self.prompts: list[list[dict[str, str]]] = []

    @property
    def available(self) -> bool:
        return True

    def complete(self, messages, **kwargs):
        self.prompts.append(messages)
        return self.body


# -- the shipped taxonomy -----------------------------------------------------
def test_shipped_taxonomy_validates(settings):
    problems = validate_taxonomy(settings.taxonomy)
    assert problems == [], problems


def test_taxonomy_resolves_a_documented_reason_without_a_model(settings, make_event):
    matcher = TaxonomyMatcher(settings.taxonomy)
    diag = diagnose_deterministic(matcher, make_event(error_reason="card_expired"))
    assert diag.failure_class is FailureClass.INSTRUMENT_EXPIRED
    assert diag.source == "reason_exact"
    assert diag.llm_tokens == 0


def test_razorpays_uninformative_catch_all_falls_through_to_a_coarser_layer(
    settings, make_event
):
    """``payment_failed`` is Razorpay's generic reason and carries no root cause.

    Mapping it to a class would be worse than not matching it: it would look
    resolved and silently authorise the wrong action.
    """
    matcher = TaxonomyMatcher(settings.taxonomy)
    event = make_event(
        error_reason="payment_failed",
        error_code="GATEWAY_ERROR",
    )
    event = replace(event, error_source="issuer", error_step="payment_authorization")
    diag = diagnose_deterministic(matcher, event)
    assert diag.source != "reason_exact"


def test_confidence_decreases_as_the_matching_layer_gets_coarser(settings, make_event):
    matcher = TaxonomyMatcher(settings.taxonomy)
    exact = diagnose_deterministic(matcher, make_event(error_reason="card_expired"))
    event = make_event(error_reason="totally_unmapped_string", error_code="SERVER_ERROR")
    coarse = diagnose_deterministic(matcher, replace(event, error_source="internal"))
    assert exact.confidence > coarse.confidence


def test_a_total_miss_is_unknown_and_needs_a_human_not_a_guess(settings, make_event):
    matcher = TaxonomyMatcher(settings.taxonomy)
    event = make_event(error_reason="zzz_unseen", error_code="MANDATE_RETURN")
    event = replace(
        event,
        error_source="sponsor_bank",
        error_step="mandate_debit",
        error_description="ARN 09 refer to remitter branch",
    )
    diag = diagnose_deterministic(matcher, event)
    assert diag.failure_class is FailureClass.UNKNOWN
    assert diag.needs_human is True


def test_error_signature_is_stable_and_carries_no_customer_data(settings, make_event):
    sig = error_signature(make_event())
    assert sig == error_signature(make_event())
    assert "cust_" not in sig
    assert "250000" not in sig, "the amount must not be part of the caching key"


# -- the model's freedom is bounded -------------------------------------------
def test_prompt_carries_no_pii(make_event, customer):
    prompt = json.dumps(build_prompt(make_event()))
    for forbidden in (
        customer.contact_hash,
        customer.email_hash,
        customer.customer_id,
        "250000",
    ):
        assert forbidden not in prompt, f"{forbidden!r} leaked into the model prompt"


def test_off_enum_label_is_discarded_not_adopted(make_event, store):
    llm = ScriptedLLM(json.dumps({"label": "bank_being_annoying", "confidence": 0.99,
                                  "rationale": "invented"}))
    diag = classify_with_llm(llm, make_event(), taxonomy_version="t", store=store)
    assert diag.failure_class is FailureClass.UNKNOWN
    assert diag.needs_human is True
    assert "off-enum" in diag.rationale


def test_abstention_is_recorded_differently_from_an_invalid_label(make_event, store):
    """Two different monitoring signals.

    Rising abstentions mean the taxonomy has a real new gap. Rising invalid labels
    mean the model or the prompt has drifted. Collapsing them hides both.
    """
    llm = ScriptedLLM(json.dumps({"label": "unknown", "confidence": 0.0,
                                  "rationale": "insufficient evidence"}))
    diag = classify_with_llm(llm, make_event(), taxonomy_version="t", store=store)
    assert diag.source == "llm_abstained"
    assert diag.needs_human is True


def test_confidence_below_the_floor_is_refused(make_event, store):
    llm = ScriptedLLM(json.dumps({"label": "insufficient_funds",
                                  "confidence": MIN_CONFIDENCE - 0.01,
                                  "rationale": "guessing"}))
    diag = classify_with_llm(llm, make_event(), taxonomy_version="t", store=store)
    assert diag.failure_class is FailureClass.UNKNOWN
    assert diag.needs_human is True
    assert "below floor" in diag.rationale


def test_retryability_comes_from_the_code_table_not_the_model(make_event, store):
    """The model may say "this is an expired card".

    It may not say "and therefore it is safe to auto-retry", because that
    conclusion decides whether money moves.
    """
    llm = ScriptedLLM(json.dumps({
        "label": "instrument_expired",
        "confidence": 0.95,
        "retryability": "auto_retryable",   # the model tries to grant itself a retry
        "rationale": "expired",
    }))
    diag = classify_with_llm(llm, make_event(), taxonomy_version="t", store=store)
    assert diag.failure_class is FailureClass.INSTRUMENT_EXPIRED
    assert diag.retryability is CLASS_TO_RETRYABILITY[FailureClass.INSTRUMENT_EXPIRED]
    assert diag.retryability is not Retryability.AUTO_RETRYABLE


def test_every_class_has_a_retryability_so_no_label_can_arrive_unmapped():
    for cls in FailureClass:
        assert cls in CLASS_TO_RETRYABILITY, f"{cls} has no retryability mapping"


def test_an_accepted_model_verdict_never_outranks_a_matched_rule(make_event, store, settings):
    llm = ScriptedLLM(json.dumps({"label": "insufficient_funds", "confidence": 1.0,
                                  "rationale": "certain"}))
    from arc.diagnose.taxonomy import CONF_DESCRIPTION

    diag = classify_with_llm(llm, make_event(), taxonomy_version="t", store=store)
    assert diag.confidence <= 0.85
    matcher = TaxonomyMatcher(settings.taxonomy)
    rule = diagnose_deterministic(matcher, make_event(error_reason="card_expired"))
    assert rule.confidence > diag.confidence


def test_an_accepted_verdict_is_filed_for_human_review_not_written_into_config(
    make_event, store
):
    """The rules that gate money movement change under human review, not model output."""
    llm = ScriptedLLM(json.dumps({"label": "mandate_invalid", "confidence": 0.9,
                                  "rationale": "UMRN unregistered"}))
    classify_with_llm(llm, make_event(), taxonomy_version="t", store=store)
    rows = store.query("SELECT * FROM taxonomy_proposals")
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert rows[0]["proposed_class"] == "mandate_invalid"


def test_repeated_signatures_increment_one_proposal_rather_than_flooding_the_queue(
    make_event, store
):
    llm = ScriptedLLM(json.dumps({"label": "mandate_invalid", "confidence": 0.9,
                                  "rationale": "r"}))
    for i in range(5):
        classify_with_llm(
            llm, make_event(event_id=f"pay_{i}"), taxonomy_version="t", store=store
        )
    rows = store.query("SELECT occurrences FROM taxonomy_proposals")
    assert len(rows) == 1
    assert rows[0]["occurrences"] == 5


# -- degradation --------------------------------------------------------------
def test_an_unreachable_model_degrades_to_human_review(make_event, store):
    """The state the system will be in during any provider incident.

    A batch that would have recovered money must not be lost to a 503 from a model
    API, so the pipeline has to be correct with the model absent.
    """
    diag = classify_with_llm(StubLLMClient(), make_event(), taxonomy_version="t", store=store)
    assert diag.failure_class is FailureClass.UNKNOWN
    assert diag.needs_human is True
    assert diag.source == "llm_unavailable"


def test_unparseable_output_degrades_rather_than_raising(make_event, store):
    diag = classify_with_llm(
        ScriptedLLM("I'm afraid I can't help with that."),
        make_event(),
        taxonomy_version="t",
        store=store,
    )
    assert diag.failure_class is FailureClass.UNKNOWN
    assert diag.needs_human is True


def test_json_is_extracted_from_the_three_shapes_models_actually_emit():
    assert extract_json('{"a":1}') == {"a": 1}
    assert extract_json('```json\n{"a":1}\n```') == {"a": 1}
    assert extract_json('Sure! Here it is:\n{"a":1}\nHope that helps.') == {"a": 1}
    assert extract_json("no json here") is None
    assert extract_json("") is None


def test_call_budget_is_enforced_in_process():
    """Without it, one pathological fixture file becomes an unbounded bill."""
    llm = ScriptedLLM('{"label":"insufficient_funds","confidence":0.9,"rationale":"r"}')
    llm.max_calls = 2
    llm.usage.calls = 2
    real = LLMClient.complete
    assert real is not None
    out = LLMClient.complete(llm, [{"role": "user", "content": "x"}], use_cache=False)
    assert out is None
    assert llm.usage.budget_denials == 1


# -- the three ways a model answer can be missing are three different signals --
class FailingLLM(ScriptedLLM):
    """A provider that will not answer: expired key, 429, 5xx."""

    def __init__(self) -> None:
        super().__init__(None)

    def complete_json(self, *args, **kwargs):
        self.usage.errors += 1
        return None


class BudgetDeniedLLM(ScriptedLLM):
    """The in-process call budget refusing the call."""

    def __init__(self) -> None:
        super().__init__(None)

    def complete_json(self, *args, **kwargs):
        self.usage.budget_denials += 1
        return None


def test_a_provider_failure_is_labelled_unavailable_not_rejected(make_event, store):
    """`llm_rejected` should mean the model answered and we refused the answer.

    Labelling a transport failure the same way sends an operator to tune a prompt
    when the real problem is an expired key. Found by running a real export
    through `arc ingest` against a provider that had run out of quota.
    """
    diag = classify_with_llm(
        FailingLLM(),
        make_event(error_reason="nach_return_arn_09"),
        taxonomy_version="t",
        store=store,
    )
    assert diag.source == "llm_unavailable"
    assert diag.needs_human is True


def test_an_exhausted_budget_has_its_own_label(make_event, store):
    diag = classify_with_llm(
        BudgetDeniedLLM(),
        make_event(error_reason="nach_return_arn_09"),
        taxonomy_version="t",
        store=store,
    )
    assert diag.source == "llm_budget_exhausted"
    assert diag.needs_human is True


def test_an_unparseable_answer_is_still_a_rejection(make_event, store):
    """The call completed and the model produced something unusable. That *is* a
    rejection, and must stay distinguishable from the two cases above."""
    diag = classify_with_llm(
        ScriptedLLM("this is not json"),
        make_event(error_reason="nach_return_arn_09"),
        taxonomy_version="t",
        store=store,
    )
    assert diag.source == "llm_rejected"
    assert diag.needs_human is True


def test_no_model_is_called_when_there_is_no_error_signal_at_all(settings, store, make_event):
    """A real export contains rows where every error field is blank.

    Asking a model to infer a root cause from four empty strings spends money to
    produce a guess. The event goes to a human without a call being made.
    """
    from arc.pipeline import build_run_context, diagnose

    llm = ScriptedLLM('{"label":"insufficient_funds","confidence":0.99,"rationale":"r"}')
    ctx = build_run_context(settings, store, llm=llm)
    blank = replace(
        make_event(error_reason="", error_code=""),
        error_description="",
        error_source="",
        error_step="",
    )

    diag = diagnose(ctx, blank)
    assert diag.source == "no_error_signal"
    assert diag.needs_human is True
    assert llm.prompts == [], "the model must not be consulted with nothing to classify"
