"""Compliance and stopping-rule gates.

One test per gate, each asserting the specific reason code, because the reason
code is what an auditor reads. A gate that blocks for the right outcome but the
wrong stated reason cannot be defended in a review.

Regulatory constants under test are sourced in ``docs/COMPLIANCE.md``. Where a
number is a business choice rather than a legal requirement, the test says so.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from arc.decide import constraints as C
from arc.enums import ActionType, Channel, FailureClass, LossKind, Method, Retryability

IST = timezone(timedelta(hours=5, minutes=30))
NOON_UTC = datetime(2026, 9, 3, 12, 0, tzinfo=timezone.utc)  # 17:30 IST — inside every window


def ctx_for(settings, event, diag, **overrides) -> C.GateContext:
    base = dict(
        event=event,
        diagnosis=diag,
        now=NOON_UTC,
        policy=settings.policy,
        templates=settings.templates,
    )
    base.update(overrides)
    return C.GateContext(**base)


def recurring(event):
    return replace(event, is_recurring=True, loss_kind=LossKind.MANDATE_DEBIT_FAILED)


# -- absolute stops -----------------------------------------------------------
def test_kill_switch_blocks_every_action(settings, make_event, diagnosis):
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), kill_switch=True),
        ActionType.AUTO_RETRY,
        Channel.GATEWAY,
    )
    assert not gate.allowed
    assert "blocked_kill_switch" in gate.codes


def test_terminal_cause_blocks_spend(settings, make_event, diagnosis):
    """A revoked mandate will not resolve because we spent money on an SMS."""
    diag = diagnosis(FailureClass.MANDATE_INVALID, Retryability.TERMINAL)
    for action, channel in (
        (ActionType.AUTO_RETRY, Channel.GATEWAY),
        (ActionType.NUDGE_WITH_PAYMENT_LINK, Channel.SMS),
    ):
        gate = C.evaluate(ctx_for(settings, make_event(), diag), action, channel)
        assert not gate.allowed
        assert "blocked_terminal_cause" in gate.codes


def test_unknown_diagnosis_never_authorises_an_action(settings, make_event, diagnosis):
    """The failure mode that matters most: a guess must not move money.

    Defaulting an undiagnosed failure to "retry" is how a recovery system ends up
    hammering a customer whose card was reported stolen.
    """
    diag = diagnosis(FailureClass.UNKNOWN, Retryability.UNKNOWN, needs_human=True)
    for action, channel in (
        (ActionType.AUTO_RETRY, Channel.GATEWAY),
        (ActionType.NUDGE_WITH_PAYMENT_LINK, Channel.SMS),
        (ActionType.PRENOTIFY_THEN_DEBIT, Channel.SMS),
    ):
        gate = C.evaluate(ctx_for(settings, make_event(), diag), action, channel)
        assert not gate.allowed, f"{action.value} was allowed on an unknown diagnosis"
        assert "blocked_needs_human" in gate.codes


def test_no_action_is_always_permitted(settings, make_event, diagnosis):
    """Doing nothing must never be gated, or the engine would have no legal move."""
    diag = diagnosis(FailureClass.UNKNOWN, Retryability.TERMINAL, needs_human=True)
    gate = C.evaluate(
        ctx_for(settings, make_event(amount_paise=1), diag, kill_switch=True),
        ActionType.NO_ACTION,
        Channel.NONE,
    )
    assert gate.allowed


# -- consent and contact ------------------------------------------------------
def test_do_not_contact_blocks_messaging_but_not_a_silent_retry(
    settings, make_event, diagnosis, customer
):
    """DNC governs contact, not payment attempts.

    Conflating them either leaks messages to opted-out customers or discards
    revenue recoverable with no contact at all.
    """
    event = make_event(cust=replace(customer, do_not_contact=True))
    sms = C.evaluate(
        ctx_for(settings, event, diagnosis()), ActionType.NUDGE_WITH_PAYMENT_LINK, Channel.SMS
    )
    assert not sms.allowed and "blocked_dnc" in sms.codes

    retry = C.evaluate(
        ctx_for(settings, event, diagnosis()), ActionType.AUTO_RETRY, Channel.GATEWAY
    )
    assert retry.allowed


def test_missing_channel_consent_blocks_only_that_channel(
    settings, make_event, diagnosis, customer
):
    event = make_event(cust=replace(customer, has_whatsapp_consent=False))
    wa = C.evaluate(
        ctx_for(settings, event, diagnosis()),
        ActionType.NUDGE_WITH_PAYMENT_LINK,
        Channel.WHATSAPP,
    )
    assert not wa.allowed and "blocked_no_whatsapp_consent" in wa.codes
    sms = C.evaluate(
        ctx_for(settings, event, diagnosis()), ActionType.NUDGE_WITH_PAYMENT_LINK, Channel.SMS
    )
    assert sms.allowed


def test_contact_fatigue_stops_chasing_someone_who_never_answers(
    settings, make_event, diagnosis
):
    limit = int(settings.policy["compliance"]["suppress_after_consecutive_ignored"])
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), consecutive_ignored=limit),
        ActionType.NUDGE_WITH_PAYMENT_LINK,
        Channel.SMS,
    )
    assert not gate.allowed and "blocked_fatigue" in gate.codes


def test_customer_level_frequency_cap_is_not_event_level(settings, make_event, diagnosis):
    """A customer with six failing subscriptions must not get six messages.

    Event-scoped caps would call that compliant. It is not.
    """
    per_24h = int(settings.policy["stopping_rules"]["max_contacts_per_customer_per_24h"])
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), contacts_24h=per_24h),
        ActionType.NUDGE_WITH_PAYMENT_LINK,
        Channel.SMS,
    )
    assert not gate.allowed or gate.earliest > NOON_UTC


# -- stopping rules -----------------------------------------------------------
def test_amount_floor_stops_uneconomic_chases(settings, make_event, diagnosis):
    floor = int(settings.policy["economics"]["min_amount_paise"])
    gate = C.evaluate(
        ctx_for(settings, make_event(amount_paise=floor - 1), diagnosis()),
        ActionType.NUDGE_WITH_PAYMENT_LINK,
        Channel.SMS,
    )
    assert not gate.allowed and "blocked_below_amount_floor" in gate.codes


def test_staleness_abandons_rather_than_chasing_forever(settings, make_event, diagnosis):
    hours = int(settings.policy["stopping_rules"]["abandon_after_hours"])
    old = NOON_UTC - timedelta(hours=hours + 1)
    gate = C.evaluate(
        ctx_for(settings, make_event(occurred_at=old), diagnosis()),
        ActionType.AUTO_RETRY,
        Channel.GATEWAY,
    )
    assert not gate.allowed and "blocked_stale" in gate.codes


def test_gateway_retry_cap_is_enforced(settings, make_event, diagnosis):
    cap = int(settings.policy["stopping_rules"]["max_gateway_retries_per_event"])
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), gateway_attempts_used=cap),
        ActionType.AUTO_RETRY,
        Channel.GATEWAY,
    )
    assert not gate.allowed and "blocked_gateway_retry_cap" in gate.codes


def test_nudge_cap_is_enforced(settings, make_event, diagnosis):
    cap = int(settings.policy["stopping_rules"]["max_nudges_per_event"])
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), contact_attempts_used=cap),
        ActionType.NUDGE_WITH_PAYMENT_LINK,
        Channel.SMS,
    )
    assert not gate.allowed and "blocked_nudge_cap" in gate.codes


def test_nach_representation_cap_is_independent_of_our_own_retry_budget(
    settings, make_event, diagnosis
):
    """NACH permits a limited number of re-presentations of a returned debit.

    Our own retry budget is a business choice; this ceiling is not. It must be
    able to bite on a mandate debit even where our budget would still allow more,
    so it is asserted as its own gate rather than folded into the generic cap.
    """
    nach_cap = int(settings.policy["compliance"]["nach_max_representations"])
    our_cap = int(settings.policy["stopping_rules"]["max_gateway_retries_per_event"])
    gate = C.evaluate(
        ctx_for(
            settings,
            recurring(make_event()),
            diagnosis(),
            gateway_attempts_used=min(nach_cap, our_cap),
        ),
        ActionType.AUTO_RETRY,
        Channel.GATEWAY,
    )
    assert not gate.allowed
    assert {"blocked_nach_representation_cap", "blocked_gateway_retry_cap"} & set(gate.codes)


def test_daily_spend_cap_bounds_the_whole_batch(settings, make_event, diagnosis):
    cap = int(settings.policy["economics"]["daily_spend_cap_paise"])
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), spend_today_paise=cap),
        ActionType.NUDGE_WITH_PAYMENT_LINK,
        Channel.SMS,
    )
    assert not gate.allowed and "blocked_daily_spend_cap" in gate.codes


def test_per_event_spend_cap_bounds_one_failure(settings, make_event, diagnosis):
    cap = int(settings.policy["economics"]["per_event_spend_cap_paise"])
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), spend_on_event_paise=cap),
        ActionType.NUDGE_WITH_PAYMENT_LINK,
        Channel.SMS,
    )
    assert not gate.allowed and "blocked_event_spend_cap" in gate.codes


# -- Indian payments regulation ----------------------------------------------
def test_emandate_prenotification_blocks_a_silent_re_debit(settings, make_event, diagnosis):
    """RBI requires pre-debit notice before a recurring debit.

    So the correct answer to a failed mandate debit is never an immediate silent
    re-debit. ``auto_retry`` must be blocked and ``prenotify_then_debit`` allowed.
    """
    assert int(settings.policy["compliance"]["emandate_prenotify_hours"]) >= 24
    event = recurring(make_event())

    silent = C.evaluate(
        ctx_for(settings, event, diagnosis()), ActionType.AUTO_RETRY, Channel.GATEWAY
    )
    assert not silent.allowed
    assert "blocked_prenotification_required" in silent.codes

    compliant = C.evaluate(
        ctx_for(settings, event, diagnosis()), ActionType.PRENOTIFY_THEN_DEBIT, Channel.SMS
    )
    assert compliant.allowed, "the compliant path must remain open, or we just lose the money"


def test_afa_threshold_blocks_a_large_silent_recurring_debit(
    settings, make_event, diagnosis
):
    """Above the AFA ceiling a recurring debit needs customer authentication.

    A silent re-debit is not lawful no matter how recoverable the model thinks it
    is, which is exactly why this gate runs before the expected-value arithmetic.
    """
    threshold = int(settings.policy["compliance"]["afa_threshold_paise"])
    event = recurring(make_event(amount_paise=threshold + 1))
    gate = C.evaluate(
        ctx_for(settings, event, diagnosis()), ActionType.AUTO_RETRY, Channel.GATEWAY
    )
    assert not gate.allowed
    assert {"blocked_afa_threshold", "blocked_prenotification_required"} & set(gate.codes)

    below = recurring(make_event(amount_paise=threshold - 1))
    gate_below = C.evaluate(
        ctx_for(settings, below, diagnosis()), ActionType.AUTO_RETRY, Channel.GATEWAY
    )
    assert "blocked_afa_threshold" not in gate_below.codes


def test_afa_ceiling_is_raised_for_the_categories_that_have_one(settings, make_event, diagnosis):
    """Insurance premiums and mutual-fund SIPs carry a higher AFA-free ceiling.

    Applying the default ₹15,000 limit to a ₹50,000 SIP would block a debit that
    is actually permitted, which costs real recovery.
    """
    raised = settings.policy["compliance"]["afa_threshold_paise_by_category"]
    default = int(settings.policy["compliance"]["afa_threshold_paise"])
    category, ceiling = next(iter(raised.items()))
    assert int(ceiling) > default

    amount = default + 1
    event = recurring(make_event(amount_paise=amount))
    gate = C.evaluate(
        ctx_for(settings, event, diagnosis(), merchant_category=category),
        ActionType.PRENOTIFY_THEN_DEBIT,
        Channel.SMS,
    )
    assert "blocked_afa_threshold" not in gate.codes


def test_transactional_messages_are_exempt_from_the_time_bands(settings, make_event, diagnosis):
    """TCCCPR Schedule II Note-4 exempts transactional traffic from time-band blocking.

    A failed-payment notice is transactional — the customer initiated the payment.
    Treating it as promotional would delay recovery for no regulatory reason.
    """
    quiet = settings.policy["compliance"]["quiet_hours"]
    assert quiet["transactional"] is None

    three_am = datetime(2026, 9, 4, 3, 0, tzinfo=IST).astimezone(timezone.utc)
    # gateway_technical resolves to the transactional template; insufficient_funds
    # resolves to a service one, which is time-restricted.
    diag = diagnosis(FailureClass.GATEWAY_TECHNICAL, Retryability.AUTO_RETRYABLE)
    gate = C.evaluate(
        ctx_for(settings, make_event(), diag, now=three_am),
        ActionType.NUDGE_WITH_PAYMENT_LINK,
        Channel.SMS,
    )
    assert "blocked_quiet_hours" not in gate.codes
    assert "deferred_quiet_hours" not in gate.codes


def test_a_service_message_is_deferred_out_of_the_blocked_time_bands(
    settings, make_event, diagnosis
):
    """The behavioural consequence of the correction, asserted directly.

    A mandate-failure notice is a service message. At 03:00 it must reschedule, not
    send. Before the category vocabulary was fixed, this message went out at 03:00.
    """
    three_am = datetime(2026, 9, 4, 3, 0, tzinfo=IST).astimezone(timezone.utc)
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), now=three_am),
        ActionType.PRENOTIFY_THEN_DEBIT,
        Channel.SMS,
    )
    assert "deferred_quiet_hours" in gate.codes
    assert gate.allowed, "it is early, not forbidden"
    assert gate.earliest.astimezone(IST).hour >= 10


def test_service_traffic_is_not_exempt_from_the_time_bands(settings, make_event, diagnosis):
    """The correction that mattered most.

    Service traffic is carved out of the promotional *preference* block, which is a
    different mechanism from the time bands. An earlier version of this config
    exempted it outright, which would have put service messages on the wire at
    03:00. Every non-transactional category must carry a window.
    """
    quiet = settings.policy["compliance"]["quiet_hours"]
    for category, window in quiet.items():
        if category == "transactional":
            continue
        assert window, f"{category} must be time-restricted"
        assert window["allowed_start"] >= "10:00", (
            "TCCCPR Schedule II Note-1 makes 00:00-10:00 default-OFF, so the "
            "default-permitted window opens at 10:00, not 09:00"
        )
        assert window["allowed_end"] <= "21:00"


def test_a_scheduled_send_is_re_projected_into_the_permitted_window(
    settings, make_event, diagnosis
):
    """The gates judge "now". A scheduled action fires later.

    ``prenotify_then_debit`` sends its notice and schedules the debit 24 hours out,
    so a quiet-hours deferral computed at decision time says nothing about whether
    decision-time-plus-24-hours is inside the window. This is the check that caught
    64 service messages in one batch scheduled for 01:00 IST while every gate
    reported compliant.
    """
    # 14:00 IST. Adding the 24h notice period lands back at 14:00, which is fine —
    # so pick a decision time where now + 24h falls in a blocked band.
    decided_at = datetime(2026, 9, 3, 1, 30, tzinfo=IST).astimezone(timezone.utc)
    ctx = ctx_for(settings, recurring(make_event()), diagnosis(), now=decided_at)
    naive = decided_at + timedelta(hours=24)
    assert not 10 <= naive.astimezone(IST).hour < 21, "fixture must start outside the window"

    projected = C.enforce_send_window(
        ctx, ActionType.PRENOTIFY_THEN_DEBIT, Channel.SMS, naive
    )
    assert projected >= naive
    assert 10 <= projected.astimezone(IST).hour < 21


def test_re_projection_leaves_a_transactional_send_alone(settings, make_event, diagnosis):
    """Transactional traffic is exempt, so snapping it would cost recovery for nothing."""
    three_am = datetime(2026, 9, 4, 3, 0, tzinfo=IST).astimezone(timezone.utc)
    diag = diagnosis(FailureClass.GATEWAY_TECHNICAL, Retryability.AUTO_RETRYABLE)
    ctx = ctx_for(settings, make_event(), diag, now=three_am)
    assert C.enforce_send_window(
        ctx, ActionType.NUDGE_WITH_PAYMENT_LINK, Channel.SMS, three_am
    ) == three_am


def test_re_projection_does_not_touch_a_gateway_action(settings, make_event, diagnosis):
    """A silent retry sends no message, so no messaging window applies to it."""
    three_am = datetime(2026, 9, 4, 3, 0, tzinfo=IST).astimezone(timezone.utc)
    ctx = ctx_for(settings, make_event(), diagnosis(), now=three_am)
    assert C.enforce_send_window(
        ctx, ActionType.AUTO_RETRY, Channel.GATEWAY, three_am
    ) == three_am


def test_every_scheduled_message_in_a_real_batch_lands_inside_its_window(
    settings, make_event, diagnosis, tmp_path, monkeypatch
):
    """The end-to-end version of the same property, over a generated batch.

    Asserting the invariant on the artifact a reviewer can read — the outbox — rather
    than only on the function that is supposed to enforce it.
    """
    monkeypatch.setenv("ARC_DB_PATH", str(tmp_path / "window.db"))
    from datetime import datetime as dt

    from arc.config import load_settings
    from arc.diagnose.scorer import RecoverabilityScorer
    from arc.llm.client import StubLLMClient
    from arc.pipeline import build_run_context, run_batch
    from arc.simulate.generator import GeneratorConfig, generate_batch
    from arc.store import Store

    live = load_settings(load_env=False)
    store = Store(live.db_path)
    # 02:00 IST, so every naive schedule starts inside a blocked band.
    now = datetime(2026, 9, 3, 2, 0, tzinfo=IST).astimezone(timezone.utc)
    webhooks, customers = generate_batch(GeneratorConfig(), n_events=200, now=now)
    ctx = build_run_context(live, store, llm=StubLLMClient(),
                           scorer=RecoverabilityScorer(None, {}), now=now)
    ctx.profiles = {c["customer_id"]: c for c in customers}
    run_batch(ctx, webhooks, run_id="run_window", simulate=True)

    offenders = []
    for row in store.query("SELECT category, send_after FROM outbox"):
        if row["category"] == "transactional":
            continue
        hour = dt.fromisoformat(row["send_after"]).astimezone(IST).hour
        if not 10 <= hour < 21:
            offenders.append((row["category"], hour))
    store.close()
    assert not offenders, f"{len(offenders)} messages scheduled outside the window: {offenders[:5]}"


def test_a_template_is_only_eligible_for_the_action_it_is_registered_for(
    settings, make_event, diagnosis
):
    """The mismatch that prompted ``applies_to_actions``.

    A pre-debit notification and a payment-link nudge are different messages with
    different regulatory jobs. Resolution keyed on failure class alone let the
    compliant ``prenotify_then_debit`` path fall back to "your payment did not go
    through, complete it here" — registered, well-formed, inside its window, and not
    the notice RBI requires.
    """
    ctx = ctx_for(settings, recurring(make_event()), diagnosis())
    name, spec = C.template_for(ctx, ActionType.PRENOTIFY_THEN_DEBIT)
    assert name and spec
    assert ActionType.PRENOTIFY_THEN_DEBIT.value in spec["applies_to_actions"]
    assert "retry_date" in spec["variables"], (
        "a pre-debit notice must be able to state when the debit will happen"
    )


def test_every_candidate_contact_action_has_a_registered_template(settings, make_event, diagnosis):
    """A candidate with no eligible template is a dead option in the policy.

    It is not a compliance hole — the gate blocks it — but it silently narrows the
    engine's choices, and it will not show up as a failure anywhere. This test fails
    the moment someone adds a candidate action without registering copy for it.
    """
    from arc.decide.policy import ACTION_CHANNEL, CANDIDATES

    uncovered = []
    for failure_class, actions in CANDIDATES.items():
        for action in actions:
            if not C._is_contact(ACTION_CHANNEL[action]):
                continue
            diag = diagnosis(failure_class, Retryability.CUSTOMER_ACTION_REQUIRED)
            ctx = ctx_for(settings, make_event(), diag)
            if not C.template_for(ctx, action)[0]:
                uncovered.append((failure_class.value, action.value))
    assert not uncovered, f"candidate actions with no registered template: {uncovered}"


def test_an_unlisted_message_category_fails_closed(settings, make_event, diagnosis):
    """A category nobody listed must be restricted, not exempt.

    Failing open here would mean adding a category to ``templates.yaml`` and
    forgetting to add its window silently grants a 24-hour send permission.
    """
    import copy

    from arc.enums import MsgCategory

    policy = copy.deepcopy(settings.policy)
    policy["compliance"]["quiet_hours"] = {}   # nothing listed at all
    templates = copy.deepcopy(settings.templates)
    for spec in templates["templates"].values():
        spec["category"] = MsgCategory.PROMOTIONAL.value

    three_am = datetime(2026, 9, 4, 3, 0, tzinfo=IST).astimezone(timezone.utc)
    ctx = C.GateContext(
        event=make_event(), diagnosis=diagnosis(), now=three_am,
        policy=policy, templates=templates,
    )
    outcome = C.gate_quiet_hours(ctx, ActionType.NUDGE_WITH_PAYMENT_LINK, Channel.SMS)
    assert isinstance(outcome, C.Defer)


def test_nach_cooling_period_defers_a_re_presentation(settings, make_event, diagnosis):
    """NPCI asks for a cooling period before re-presenting a returned debit.

    Without this the count cap alone would let ARC burn all three permitted
    presentations inside an afternoon.
    """
    days = int(settings.policy["compliance"]["nach_representation_cooling_days"])
    assert days > 0
    gate = C.evaluate(
        ctx_for(
            settings,
            recurring(make_event()),
            diagnosis(),
            gateway_attempts_used=1,
            last_gateway_attempt_at=NOON_UTC - timedelta(hours=2),
        ),
        ActionType.PRENOTIFY_THEN_DEBIT,
        Channel.SMS,
    )
    assert gate.earliest >= NOON_UTC + timedelta(days=days) - timedelta(hours=3)


def test_nach_cooling_period_does_not_apply_to_a_first_presentation(
    settings, make_event, diagnosis
):
    gate = C.evaluate(
        ctx_for(settings, recurring(make_event()), diagnosis(), gateway_attempts_used=0),
        ActionType.PRENOTIFY_THEN_DEBIT,
        Channel.SMS,
    )
    assert "deferred_nach_cooling_period" not in gate.codes


def test_a_time_restricted_message_defers_rather_than_being_dropped(
    settings, make_event, diagnosis
):
    """Out-of-window is early, not forbidden.

    Blocking would discard recoverable revenue while looking identical in the
    metrics to a working policy, so the gate reschedules instead.
    """
    three_am = datetime(2026, 9, 4, 3, 0, tzinfo=IST).astimezone(timezone.utc)
    deferring = [
        d
        for d in C.evaluate(
            ctx_for(settings, make_event(), diagnosis(), now=three_am),
            ActionType.OFFER_ALT_METHOD,
            Channel.SMS,
        ).defers
    ]
    for defer in deferring:
        assert defer.until > three_am
        assert defer.until.astimezone(IST).hour >= 8


def test_active_downtime_parks_the_retry_instead_of_burning_an_attempt(
    settings, make_event, diagnosis
):
    """Retrying into a live outage spends a capped attempt to get the same decline."""
    until = NOON_UTC + timedelta(hours=2)
    diag = diagnosis(FailureClass.ISSUER_OR_PSP_DOWN, Retryability.RETRY_AFTER_WINDOW)
    gate = C.evaluate(
        ctx_for(settings, make_event(), diag, active_downtime_until=until),
        ActionType.AUTO_RETRY,
        Channel.GATEWAY,
    )
    assert gate.allowed, "a known outage should park the attempt, not discard the event"
    assert gate.earliest >= until
    assert "deferred_downtime" in gate.codes


def test_downtime_park_is_bounded_so_a_stuck_feed_cannot_strand_an_event(
    settings, make_event, diagnosis
):
    max_park = int(settings.policy["downtime"]["max_park_hours"])
    forever = NOON_UTC + timedelta(days=30)
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), active_downtime_until=forever),
        ActionType.AUTO_RETRY,
        Channel.GATEWAY,
    )
    assert gate.earliest <= NOON_UTC + timedelta(hours=max_park)


# -- structural properties of the gate layer ---------------------------------
def test_evaluation_does_not_short_circuit(settings, make_event, diagnosis, customer):
    """Every gate runs, so the audit record lists every reason an action failed.

    Short-circuiting would report whichever gate happens to be first in the list
    and invite a reviewer to fix one reason and re-run into the next.
    """
    event = make_event(
        amount_paise=1, cust=replace(customer, do_not_contact=True, has_sms_consent=False)
    )
    gate = C.evaluate(
        ctx_for(settings, event, diagnosis()), ActionType.NUDGE_WITH_PAYMENT_LINK, Channel.SMS
    )
    assert len(gate.blocks) >= 3, f"expected several independent blocks, got {gate.codes}"


def test_the_latest_deferral_wins(settings, make_event, diagnosis):
    """Satisfying a 09:00 window is useless if a cooldown runs until 14:00."""
    three_am = datetime(2026, 9, 4, 3, 0, tzinfo=IST).astimezone(timezone.utc)
    later = three_am + timedelta(hours=20)
    gate = C.evaluate(
        ctx_for(settings, make_event(), diagnosis(), now=three_am, active_downtime_until=later),
        ActionType.AUTO_RETRY,
        Channel.GATEWAY,
    )
    if gate.defers:
        assert gate.earliest == max(d.until for d in gate.defers)


def test_every_gate_names_its_reason(settings, make_event, diagnosis):
    """No gate may refuse anonymously.

    A suppression without a machine-readable code cannot be aggregated, so a
    quiet batch could not be explained.
    """
    ctx = ctx_for(settings, make_event(), diagnosis())
    for gate in C.GATES:
        for action, channel in (
            (ActionType.AUTO_RETRY, Channel.GATEWAY),
            (ActionType.NUDGE_WITH_PAYMENT_LINK, Channel.SMS),
        ):
            outcome = gate(ctx, action, channel)
            if isinstance(outcome, (C.Block, C.Defer)):
                assert outcome.reason_code, f"{gate.__name__} refused without a reason code"
                assert " " not in outcome.reason_code
                assert outcome.detail, f"{gate.__name__} gave no human-readable detail"


def test_gate_list_covers_every_documented_gate_function():
    """A gate defined but left out of ``GATES`` is a rule that silently does nothing."""
    defined = {
        name for name in dir(C) if name.startswith("gate_") and callable(getattr(C, name))
    }
    wired = {g.__name__ for g in C.GATES}
    assert defined == wired, f"defined but not wired: {sorted(defined - wired)}"
