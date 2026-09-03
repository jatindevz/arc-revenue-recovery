"""Message rendering, normalisation, and inbound reply understanding.

The rendering tests exist because DLT registration means the body of a
commercial SMS in India is not free text. It must match a template already
registered against a registered sender header, which is precisely why no model
writes copy in this system.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from arc.enums import Channel, LossKind, Method, MsgCategory
from arc.execute.outbox import TemplateError, choose_language, render
from arc.llm.reply_parser import ReplyIntent, analyze_reply, detect_optout
from arc.llm.client import StubLLMClient

NOW = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)


def a_template(settings):
    templates = settings.templates["templates"]
    return next(iter(templates.items()))


# -- registered templates -----------------------------------------------------
def test_every_shipped_template_declares_its_dlt_metadata(settings):
    """A message with no registered header and template id cannot lawfully be sent."""
    for tid, spec in settings.templates["templates"].items():
        assert spec.get("dlt_header"), f"{tid} has no registered sender header"
        assert spec.get("dlt_template_id"), f"{tid} has no DLT template id"
        assert spec.get("category") in {c.value for c in MsgCategory}, tid
        assert spec.get("body_en"), f"{tid} has no English body"


def test_adding_a_variable_at_send_time_is_refused(settings):
    """Substituting an undeclared variable breaks the registered template match.

    That is the failure that gets a sender header blocked, so it raises rather
    than warning.
    """
    tid, spec = a_template(settings)
    declared = set(spec.get("variables") or [])
    values = {name: "x" for name in declared}
    values["surprise_discount"] = "50"
    with pytest.raises(TemplateError) as exc:
        render(spec, values, template_id=tid, defaults=settings.templates.get("defaults"))
    assert "does not declare" in str(exc.value)


def test_a_missing_value_is_refused_rather_than_rendered_as_a_blank(settings):
    tid, spec = a_template(settings)
    declared = list(spec.get("variables") or [])
    if not declared:
        pytest.skip("template has no variables")
    partial = {name: "x" for name in declared[1:]}
    with pytest.raises(TemplateError):
        render(spec, partial, template_id=tid, defaults=settings.templates.get("defaults"))


def test_no_placeholder_can_survive_into_a_sent_body(settings):
    for tid, spec in settings.templates["templates"].items():
        values = {name: "1" for name in (spec.get("variables") or [])}
        message = render(spec, values, template_id=tid,
                         defaults=settings.templates.get("defaults"))
        assert "{" not in message.body and "}" not in message.body


def test_length_overflow_is_refused(settings):
    tid, spec = a_template(settings)
    declared = list(spec.get("variables") or [])
    if not declared:
        pytest.skip("template has no variables")
    values = {name: "x" for name in declared}
    values[declared[0]] = "y" * 2000
    with pytest.raises(TemplateError) as exc:
        render(spec, values, template_id=tid, defaults=settings.templates.get("defaults"))
    assert "over the" in str(exc.value)


def test_category_is_pinned_by_the_template_not_chosen_at_send_time(settings):
    """If the code could pick the category, quiet-hours rules would be gameable:
    label a promotion "transactional" and send it at 3am."""
    for tid, spec in settings.templates["templates"].items():
        values = {name: "1" for name in (spec.get("variables") or [])}
        message = render(spec, values, template_id=tid,
                         defaults=settings.templates.get("defaults"))
        assert message.category.value == spec["category"]


def test_language_selection_is_a_rule_not_a_model_call():
    """Two variants and one input. A model call here would add latency to an ``if``."""
    assert choose_language(None) == "hi_en"
    assert choose_language("en-GB") == "en"
    assert choose_language("en-IN") == "hi_en"
    assert choose_language("hi") == "hi_en"


def test_the_outbox_is_a_terminal_sink(settings, store, make_event):
    """Nothing in this repo is wired to a transport.

    Compliance is enforced before the boundary; there is no boundary to cross.
    """
    import arc.execute.outbox as outbox_module
    import inspect

    source = inspect.getsource(outbox_module)
    for forbidden in ("twilio", "gupshup", "msg91", "requests.post", "httpx.post"):
        assert forbidden not in source.lower(), f"{forbidden} appears in the outbox"


def test_a_queued_message_records_the_compliance_metadata_that_authorised_it(
    settings, store, make_event
):
    from arc.execute.outbox import SimulatedOutbox
    from arc.store.repo import save_event

    event = make_event(event_id="pay_msg_1")
    save_event(store, event)
    tid, spec = a_template(settings)
    message = render(spec, {n: "1" for n in (spec.get("variables") or [])},
                     template_id=tid, defaults=settings.templates.get("defaults"))
    SimulatedOutbox(store).send(
        event_id=event.event_id,
        idempotency_key="arc_msg_1",
        message=message,
        contact_hash=event.customer.contact_hash,
        send_after=NOW,
        now=NOW,
    )
    row = store.one("SELECT * FROM outbox WHERE event_id = ?", (event.event_id,))
    assert row["dlt_header"] == spec["dlt_header"]
    assert row["dlt_template_id"] == spec["dlt_template_id"]
    assert row["category"] == spec["category"]
    assert row["contact_hash"] == event.customer.contact_hash
    assert "+91" not in row["contact_hash"]


# -- normalisation ------------------------------------------------------------
def test_money_is_integer_paise_and_a_fraction_is_an_error_not_a_rounding(settings):
    """Silently rounding would turn a loud failure into a quiet accounting drift."""
    from arc.detect.normalize import _paise

    assert _paise(1999) == 1999
    assert _paise("1999") == 1999
    with pytest.raises(ValueError):
        _paise(19.99)


def test_raw_phone_numbers_never_enter_the_database(settings):
    from arc.detect.normalize import hash_contact

    digest = hash_contact("+919876543210")
    assert "9876543210" not in digest
    assert len(digest) == 32
    assert hash_contact("+919876543210") == digest
    assert hash_contact(None) != digest


def test_nullish_gateway_strings_are_treated_as_absent(settings):
    """Gateways send "NA", "null" and "None" as strings. Storing them as values
    means every downstream comparison silently misses."""
    from arc.detect.normalize import _s

    for value in (None, "", "NA", "na", "null", "None"):
        assert _s(value) is None
    assert _s("  card_expired  ") == "card_expired"


def test_recurring_and_one_off_failures_are_distinguished(settings):
    """It changes which regulations apply, so it cannot be inferred later."""
    from arc.detect.normalize import classify_loss_kind

    assert classify_loss_kind("payment.failed", {}) is LossKind.PAYMENT_FAILED
    recurring = classify_loss_kind("payment.failed", {"recurring": True, "token_id": "t"})
    assert recurring is LossKind.MANDATE_DEBIT_FAILED


def test_a_real_razorpay_envelope_normalises_end_to_end(settings):
    from arc.detect.normalize import normalize
    from arc.simulate.generator import GeneratorConfig, generate_batch

    webhooks, customers = generate_batch(GeneratorConfig(), n_events=25, now=NOW)
    profiles = {c["customer_id"]: c for c in customers}
    for webhook in webhooks:
        entity = webhook["payload"]["payment"]["entity"]
        event = normalize(webhook, merchant_id=webhook["account_id"],
                          profile=profiles.get(entity["customer_id"]))
        assert event.amount_paise == entity["amount"]
        assert isinstance(event.amount_paise, int)
        assert event.currency == "INR"
        assert event.occurred_at.tzinfo is not None, "timestamps must be tz-aware"


# -- inbound replies ----------------------------------------------------------
@pytest.mark.parametrize(
    "text",
    [
        "STOP",
        "stop sending me messages",
        "band karo ye message",
        "unsubscribe",
        "mujhe message nahi chahiye",
        "बंद करो",
    ],
)
def test_optout_is_detected_deterministically_in_both_scripts(text):
    """Honouring a withdrawal of consent is a legal obligation.

    It cannot be contingent on a model API being reachable, so the rule runs
    first and wins outright.
    """
    assert detect_optout(text) is True


def test_optout_wins_before_any_model_is_consulted():
    analysis = analyze_reply(StubLLMClient(), "STOP", now=NOW)
    assert analysis.intent is ReplyIntent.OPT_OUT
    assert analysis.source == "rule"
    assert analysis.confidence == 1.0
    assert analysis.needs_human is False


def test_an_ordinary_reply_with_no_model_available_goes_to_a_human():
    analysis = analyze_reply(StubLLMClient(), "salary aayegi tab karunga", now=NOW)
    assert analysis.intent is ReplyIntent.UNCLEAR
    assert analysis.needs_human is True
    assert analysis.source == "llm_unavailable"


def test_a_promised_date_is_re_derived_locally_and_bounded():
    """The model supplies a relative day count, never a date.

    Letting it emit a date invites a hallucinated calendar; re-deriving locally and
    capping the horizon means the worst case is a wrong-but-bounded schedule.
    """
    import json

    from arc.llm.client import LLMClient
    from arc.llm.reply_parser import MAX_PROMISE_DAYS

    class Scripted(LLMClient):
        def __init__(self, body):
            super().__init__(api_key="k", base_url="", model="scripted")
            self.body = body

        @property
        def available(self):
            return True

        def complete(self, messages, **kwargs):
            return self.body

    ok = analyze_reply(
        Scripted(json.dumps({"intent": "promise_to_pay", "days_from_now": 5,
                             "confidence": 0.9, "rationale": "salary"})),
        "5 tarikh ko karunga", now=NOW,
    )
    assert ok.intent is ReplyIntent.PROMISE_TO_PAY
    assert ok.promised_at is not None
    assert ok.promised_at.date() == (NOW + timedelta(days=5)).date()
    assert (ok.promised_at.minute, ok.promised_at.second) == (0, 0), (
        "the promised time is normalised to a sane local hour rather than "
        "inheriting the minute the reply happened to arrive"
    )

    absurd = analyze_reply(
        Scripted(json.dumps({"intent": "promise_to_pay", "days_from_now": 9999,
                             "confidence": 0.95, "rationale": "x"})),
        "kabhi nahi", now=NOW,
    )
    assert absurd.promised_at is None or absurd.promised_at <= NOW + timedelta(
        days=MAX_PROMISE_DAYS
    )


def test_a_promise_with_no_usable_date_is_downgraded_to_human_review():
    import json

    from arc.llm.client import LLMClient

    class Scripted(LLMClient):
        def __init__(self, body):
            super().__init__(api_key="k", base_url="", model="scripted")
            self.body = body

        @property
        def available(self):
            return True

        def complete(self, messages, **kwargs):
            return self.body

    analysis = analyze_reply(
        Scripted(json.dumps({"intent": "promise_to_pay", "days_from_now": None,
                             "confidence": 0.9, "rationale": "vague"})),
        "kar dunga", now=NOW,
    )
    assert analysis.needs_human is True


def test_off_enum_intent_is_rejected():
    import json

    from arc.llm.client import LLMClient

    class Scripted(LLMClient):
        def __init__(self, body):
            super().__init__(api_key="k", base_url="", model="scripted")
            self.body = body

        @property
        def available(self):
            return True

        def complete(self, messages, **kwargs):
            return self.body

    analysis = analyze_reply(
        Scripted(json.dumps({"intent": "pay_them_double", "days_from_now": 1,
                             "confidence": 0.99, "rationale": "x"})),
        "whatever", now=NOW,
    )
    assert analysis.intent is ReplyIntent.UNCLEAR
    assert analysis.needs_human is True
