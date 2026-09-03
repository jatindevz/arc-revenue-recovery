"""Hard compliance and safety gates.

These run **before** any expected-value arithmetic and cannot be outvoted by a
score. That ordering is the whole point: if a high predicted uplift could
override a quiet-hours rule or an attempt cap, then the model is effectively
setting regulatory policy. Money-movement limits belong in deterministic code
with unit tests, not in a probability.

Each gate returns one of three outcomes:

* ``Allow``   — no objection from this gate.
* ``Block``   — this action is impermissible for this event. Terminal.
* ``Defer``   — permissible, but not yet. Carries the earliest lawful time.

``Defer`` matters more than it looks. A promotional nudge at 03:00 IST is not
forbidden, it is merely early, and blocking it would discard recoverable revenue
while looking identical in the metrics to a working policy. Deferring reschedules
it to 09:00.

Every outcome carries a stable ``reason_code``, so a batch that took no action is
still fully explainable, and ``docs/COMPLIANCE.md`` maps each code to the rule it
enforces.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable

from arc.decide.windows import next_window_open, within_window
from arc.domain import Diagnosis, FailureEvent
from arc.enums import ActionType, Channel, FailureClass, MsgCategory, Retryability


@dataclass(frozen=True)
class Allow:
    pass


@dataclass(frozen=True)
class Block:
    reason_code: str
    detail: str = ""


@dataclass(frozen=True)
class Defer:
    until: datetime
    reason_code: str
    detail: str = ""


Outcome = Allow | Block | Defer


@dataclass
class GateContext:
    """Everything a gate may read. Assembled once per event by the policy engine.

    Passing a context object rather than reaching into a database from inside each
    gate keeps the gates pure functions, which is what makes them cheap to test
    exhaustively.
    """

    event: FailureEvent
    diagnosis: Diagnosis
    now: datetime
    policy: dict[str, Any]
    templates: dict[str, Any]

    gateway_attempts_used: int = 0
    contact_attempts_used: int = 0
    contacts_24h: int = 0
    contacts_7d: int = 0
    consecutive_ignored: int = 0
    spend_today_paise: int = 0
    spend_on_event_paise: int = 0
    last_nudge_at: datetime | None = None
    last_gateway_attempt_at: datetime | None = None
    active_downtime_until: datetime | None = None
    kill_switch: bool = False
    merchant_category: str | None = None

    @property
    def compliance(self) -> dict[str, Any]:
        return self.policy.get("compliance", {})

    @property
    def stopping(self) -> dict[str, Any]:
        return self.policy.get("stopping_rules", {})

    @property
    def economics(self) -> dict[str, Any]:
        return self.policy.get("economics", {})


def _is_contact(channel: Channel) -> bool:
    return channel in {Channel.SMS, Channel.WHATSAPP, Channel.EMAIL}


# Actions that end in a debit against the customer's instrument, whatever channel
# they start on. ``prenotify_then_debit`` sends its notice over SMS and then debits,
# so channel alone does not identify it.
DEBIT_PRODUCING_ACTIONS = {
    ActionType.AUTO_RETRY,
    ActionType.RETRY_AFTER_DOWNTIME,
    ActionType.PRENOTIFY_THEN_DEBIT,
}


def afa_threshold_paise(ctx: GateContext) -> int:
    """Applicable AFA ceiling, honouring the raised category limits."""
    compliance = ctx.compliance
    default = int(compliance.get("afa_threshold_paise", 1_500_000))
    by_category = compliance.get("afa_threshold_paise_by_category") or {}
    if ctx.merchant_category and ctx.merchant_category in by_category:
        return int(by_category[ctx.merchant_category])
    return default


# --- gates ------------------------------------------------------------------
# Ordered cheapest and most absolute first, so an event that is dead on arrival
# costs one comparison rather than a database round trip.


def gate_kill_switch(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    if ctx.kill_switch and action is not ActionType.NO_ACTION:
        return Block("blocked_kill_switch", "operator kill switch engaged")
    return Allow()


def gate_terminal(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """A terminal root cause cannot be bought back.

    A revoked mandate or a merchant misconfiguration will not resolve because we
    spent ₹25 on an SMS. Sending one anyway is the difference between a recovery
    system and a dunning system.
    """
    if ctx.diagnosis.retryability is Retryability.TERMINAL and action not in {
        ActionType.NO_ACTION,
        ActionType.HUMAN_REVIEW,
    }:
        return Block(
            "blocked_terminal_cause",
            f"{ctx.diagnosis.failure_class.value} is unrecoverable by intervention",
        )
    return Allow()


def gate_unknown_needs_human(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """An undiagnosed failure gets a human, not a guess.

    Defaulting an unknown cause to "retry" is how automated recovery systems end
    up hammering a customer whose card was reported stolen.
    """
    if ctx.diagnosis.needs_human and action not in {ActionType.NO_ACTION, ActionType.HUMAN_REVIEW}:
        return Block("blocked_needs_human", "diagnosis unresolved; queued for review")
    return Allow()


def gate_do_not_contact(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    if not ctx.compliance.get("respect_do_not_contact", True):
        return Allow()
    if ctx.event.customer.do_not_contact and _is_contact(channel):
        return Block("blocked_dnc", "customer on do-not-contact list")
    return Allow()


def gate_consent(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """Channel consent, checked per channel.

    Promotional consent is checked separately in ``gate_promotional_consent``
    because a customer who accepted service messages has not thereby accepted
    marketing.
    """
    customer = ctx.event.customer
    if channel is Channel.SMS and not customer.has_sms_consent:
        return Block("blocked_no_sms_consent", "no SMS consent on record")
    if channel is Channel.WHATSAPP and not customer.has_whatsapp_consent:
        return Block("blocked_no_whatsapp_consent", "no WhatsApp opt-in on record")
    return Allow()


def gate_fatigue(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """Stop chasing someone who has repeatedly ignored us.

    Past a few unanswered attempts, continuing is harassment rather than
    recovery, and it is also negative EV — the annoyance cost keeps accruing
    while the response probability has already gone to roughly zero.
    """
    limit = int(ctx.compliance.get("suppress_after_consecutive_ignored", 3))
    if _is_contact(channel) and ctx.consecutive_ignored >= limit:
        return Block(
            "blocked_fatigue", f"{ctx.consecutive_ignored} consecutive ignored contacts"
        )
    return Allow()


def gate_amount_floor(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    floor = int(ctx.economics.get("min_amount_paise", 0))
    if action is not ActionType.NO_ACTION and ctx.event.amount_paise < floor:
        return Block(
            "blocked_below_amount_floor",
            f"{ctx.event.amount_paise}p below floor {floor}p",
        )
    return Allow()


def gate_staleness(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    hours = int(ctx.stopping.get("abandon_after_hours", 168))
    age = ctx.now - ctx.event.occurred_at
    if action is not ActionType.NO_ACTION and age > timedelta(hours=hours):
        return Block("blocked_stale", f"event is {age.days}d old; past {hours}h abandon window")
    return Allow()


def gate_attempt_caps(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    stopping = ctx.stopping
    if channel is Channel.GATEWAY:
        cap = int(stopping.get("max_gateway_retries_per_event", 3))
        if ctx.gateway_attempts_used >= cap:
            return Block("blocked_gateway_retry_cap", f"{ctx.gateway_attempts_used}/{cap} used")
        # NACH re-presentation restraint, which is stricter than our own budget
        # and is a different kind of rule. NPCI asks participants to exercise
        # "utmost restraint (1 presentation + 2 representations)" and to leave a
        # cooling period before re-presenting a returned debit. It is an advisory
        # rather than a hard cap, but the enforceable NPCI lever is a
        # percentage-based bar on registering new mandates once a corporate's
        # return rate is too high — so staying inside the advisory is how you stay
        # under the thing that actually bites.
        if ctx.event.is_recurring:
            nach_cap = int(ctx.compliance.get("nach_max_representations", 3))
            if ctx.gateway_attempts_used >= nach_cap:
                return Block(
                    "blocked_nach_representation_cap",
                    f"{ctx.gateway_attempts_used}/{nach_cap} NACH presentations used "
                    "(1 presentation + 2 re-presentations, per NPCI restraint advisory)",
                )
    if _is_contact(channel):
        cap = int(stopping.get("max_nudges_per_event", 2))
        if ctx.contact_attempts_used >= cap:
            return Block("blocked_nudge_cap", f"{ctx.contact_attempts_used}/{cap} used")
    total_cap = int(stopping.get("max_total_actions_per_event", 4))
    if (
        action is not ActionType.NO_ACTION
        and ctx.gateway_attempts_used + ctx.contact_attempts_used >= total_cap
    ):
        return Block("blocked_total_action_cap", f"total actions at cap {total_cap}")
    return Allow()


def gate_contact_frequency(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """Customer-level frequency caps.

    Deliberately customer-scoped, not event-scoped. A customer with six failing
    subscriptions would otherwise receive six "compliant" messages in an hour,
    each one individually within its per-event cap.
    """
    if not _is_contact(channel):
        return Allow()
    stopping = ctx.stopping
    cap_24h = int(stopping.get("max_contacts_per_customer_per_24h", 1))
    cap_7d = int(stopping.get("max_contacts_per_customer_per_7d", 3))
    if ctx.contacts_7d >= cap_7d:
        return Block("blocked_contact_cap_7d", f"{ctx.contacts_7d}/{cap_7d} in 7 days")
    if ctx.contacts_24h >= cap_24h:
        return Defer(
            ctx.now + timedelta(hours=24),
            "deferred_contact_cap_24h",
            f"{ctx.contacts_24h}/{cap_24h} in 24h",
        )
    cooldown = int(stopping.get("cooldown_after_nudge_hours", 24))
    if ctx.last_nudge_at is not None:
        ready = ctx.last_nudge_at + timedelta(hours=cooldown)
        if ctx.now < ready:
            return Defer(ready, "deferred_nudge_cooldown", f"{cooldown}h cooldown active")
    return Allow()


def template_for(ctx: GateContext, action: ActionType) -> tuple[str | None, dict[str, Any] | None]:
    """Resolve the registered template for an action.

    Two independent conditions, both required. A template must declare the
    **action** it is registered for and the **failure class** it applies to.

    The action condition was added after finding a real mismatch: for a recurring
    ``issuer_declined_soft`` failure the engine chose ``prenotify_then_debit`` — the
    compliant path — and then fell back to a template whose body reads "your payment
    did not go through, complete it here". That is a payment-link nudge, not a
    pre-debit notification, and RBI's notification has to state the upcoming debit
    with its amount and date. The message would have been well-formed, registered,
    inside its time window, and not the notice the regulation requires.

    So a template is now only eligible for the purpose it was registered for, and an
    action with no eligible template is blocked by ``gate_registered_template``
    rather than sent with the wrong copy.
    """
    wanted_channel = {
        ActionType.NUDGE_WITH_PAYMENT_LINK: Channel.SMS,
        ActionType.NUDGE_UPDATE_INSTRUMENT: Channel.SMS,
        ActionType.OFFER_ALT_METHOD: Channel.WHATSAPP,
        ActionType.PRENOTIFY_THEN_DEBIT: Channel.SMS,
    }.get(action)
    if wanted_channel is None:
        return None, None

    def eligible(spec: dict[str, Any]) -> bool:
        actions = spec.get("applies_to_actions") or []
        classes = spec.get("applies_to_classes") or []
        return action.value in actions and ctx.diagnosis.failure_class.value in classes

    preferred = {
        ActionType.NUDGE_WITH_PAYMENT_LINK: "payment_failed_retry_link",
        ActionType.NUDGE_UPDATE_INSTRUMENT: "update_instrument",
        ActionType.OFFER_ALT_METHOD: "offer_alt_method",
        ActionType.PRENOTIFY_THEN_DEBIT: "mandate_debit_failed_notice",
    }[action]

    templates = ctx.templates.get("templates") or {}
    spec = templates.get(preferred)
    if spec and eligible(spec):
        return preferred, spec
    # Fall back only to another template registered for this same action and class.
    for name, candidate in templates.items():
        if candidate.get("channel") != wanted_channel.value:
            continue
        if eligible(candidate):
            return name, candidate
    return None, None


def gate_registered_template(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    if not _is_contact(channel):
        return Allow()
    if not ctx.compliance.get("require_registered_template", True):
        return Allow()
    name, spec = template_for(ctx, action)
    if not name or not spec:
        return Block(
            "blocked_no_registered_template",
            f"no registered template covers {ctx.diagnosis.failure_class.value} on {channel.value}",
        )
    if not spec.get("dlt_header") or not spec.get("dlt_template_id"):
        return Block("blocked_unregistered_header", f"template {name} lacks DLT registration")
    return Allow()


def gate_promotional_consent(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    _, spec = template_for(ctx, action)
    if not spec:
        return Allow()
    if spec.get("requires_promo_consent") and not ctx.event.customer.has_promo_consent:
        return Block("blocked_no_promo_consent", "template is promotional; no promo consent")
    return Allow()


def gate_quiet_hours(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """TRAI TCCCPR time-band restriction, by message category.

    Schedule II para 3 defines nine selectable time bands rather than one window.
    Note-1 makes 00:00-10:00 and 21:00-24:00 default-OFF for every customer
    regardless of registration status, so the default-permitted window is
    10:00-21:00. Note-4 exempts **transactional** traffic from time-band blocking.

    Service traffic is *not* exempt. It is carved out of the promotional
    preference block, which is a different mechanism, and conflating the two would
    put service messages on the wire at 03:00. An earlier version of this gate made
    exactly that mistake.

    The category comes from the template, which the code cannot override, so a
    marketing message cannot be relabelled to escape the window. An unrecognised
    category is treated as the most restricted one rather than the least.
    """
    if not _is_contact(channel):
        return Allow()
    _, spec = template_for(ctx, action)
    if not spec:
        return Allow()
    try:
        category = MsgCategory(spec.get("category", "transactional"))
    except ValueError:
        category = MsgCategory.PROMOTIONAL

    windows = ctx.compliance.get("quiet_hours") or {}
    if category.value not in windows:
        # Fail closed. An unlisted category is restricted, not exempt; the only
        # way to be exempt is to be listed with a null window.
        window = {"allowed_start": "10:00", "allowed_end": "21:00"}
    else:
        window = windows[category.value]
    if not window:
        return Allow()
    start, end = window["allowed_start"], window["allowed_end"]
    if within_window(ctx.now, start, end):
        return Allow()
    return Defer(
        next_window_open(ctx.now, start, end),
        "deferred_quiet_hours",
        f"{category.value} restricted to {start}-{end} IST",
    )


def gate_collections_window(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """Tighter window for dunning-flavoured contact.

    ARC's nudges are payment notifications rather than recovery-agent calls, so
    the Fair Practices Code hours are arguably not binding. They are applied
    anyway to liquidity and limit failures, which are the classes where a message
    reads as debt collection. The cost of being wrong is a regulatory finding; the
    cost of being conservative is a few hours of delay.
    """
    if not _is_contact(channel):
        return Allow()
    window = ctx.compliance.get("collections_window") or {}
    applies = set(window.get("applies_to_classes") or [])
    if ctx.diagnosis.failure_class.value not in applies:
        return Allow()
    start, end = window.get("allowed_start"), window.get("allowed_end")
    if not start or not end or within_window(ctx.now, start, end):
        return Allow()
    return Defer(
        next_window_open(ctx.now, start, end),
        "deferred_collections_window",
        f"collections contact restricted to {start}-{end} IST",
    )


def gate_afa_threshold(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """RBI additional-factor-of-authentication ceiling on recurring debits.

    Above the applicable threshold a recurring debit requires the customer to
    authenticate; a silent re-debit is not lawful regardless of how recoverable
    the model thinks it is. The action is blocked here and the policy engine's
    candidate set still contains the authenticated-link nudge, so a high-value
    failure is routed to re-authentication rather than dropped.
    """
    if channel is not Channel.GATEWAY or not ctx.event.is_recurring:
        return Allow()
    threshold = afa_threshold_paise(ctx)
    if ctx.event.amount_paise > threshold:
        return Block(
            "blocked_afa_threshold",
            f"{ctx.event.amount_paise}p exceeds AFA-free ceiling {threshold}p; "
            "customer authentication required",
        )
    return Allow()


def gate_prenotification(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """RBI e-mandate pre-debit notification.

    A recurring debit must be preceded by notice to the customer. So the correct
    response to a failed mandate debit is not an immediate silent re-debit; it is
    to notify, then debit after the window. ``AUTO_RETRY`` on a recurring event is
    therefore blocked, and ``PRENOTIFY_THEN_DEBIT`` — which sends the notice and
    schedules the debit past the window — is the compliant path.
    """
    compliance = ctx.compliance
    if not compliance.get("emandate_prenotify_required", True):
        return Allow()
    if not ctx.event.is_recurring:
        return Allow()
    if action is ActionType.AUTO_RETRY:
        return Block(
            "blocked_prenotification_required",
            f"recurring debit needs {compliance.get('emandate_prenotify_hours', 24)}h "
            "pre-debit notice; use prenotify_then_debit",
        )
    return Allow()


def gate_nach_cooling_period(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """Cooling period before re-presenting a returned mandate debit.

    The same NPCI advisory that asks for restraint on the number of
    re-presentations also asks for a cooling period before each one. This gate was
    added after verifying the source; the original implementation had the count and
    not the interval, which would have let ARC burn all three permitted
    presentations inside an afternoon.

    A deferral rather than a block: the re-presentation is permitted, just not yet.

    Scoped by *action* rather than by channel, which is the subtlety. The action
    that re-presents a mandate debit is ``prenotify_then_debit``, and its channel is
    SMS because it sends the notice first. Gating on ``Channel.GATEWAY`` would have
    let the compliant path skip the cooling period entirely.
    """
    if action not in DEBIT_PRODUCING_ACTIONS or not ctx.event.is_recurring:
        return Allow()
    days = int(ctx.compliance.get("nach_representation_cooling_days", 0))
    if not days or ctx.gateway_attempts_used == 0 or ctx.last_gateway_attempt_at is None:
        return Allow()
    ready = ctx.last_gateway_attempt_at + timedelta(days=days)
    if ready <= ctx.now:
        return Allow()
    return Defer(
        ready,
        "deferred_nach_cooling_period",
        f"{days}d cooling period since the last presentation has not elapsed",
    )


def gate_downtime(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    """Do not retry into a known outage.

    Retrying during a live issuer or PSP outage consumes one of a small number of
    capped attempts and returns the same decline. Parking the event until the
    window clears converts a wasted attempt into a likely success. The
    ``max_park_hours`` bound means a downtime feed that never reports resolution
    cannot strand an event forever.
    """
    downtime_cfg = ctx.policy.get("downtime") or {}
    if not downtime_cfg.get("enabled", True):
        return Allow()
    if channel is not Channel.GATEWAY or ctx.active_downtime_until is None:
        return Allow()
    max_park = timedelta(hours=int(downtime_cfg.get("max_park_hours", 12)))
    park_until = min(ctx.active_downtime_until, ctx.now + max_park)
    if park_until > ctx.now:
        return Defer(park_until, "deferred_downtime", "issuer/PSP downtime active")
    return Allow()


def gate_spend_caps(ctx: GateContext, action: ActionType, channel: Channel) -> Outcome:
    economics = ctx.economics
    costs = ctx.policy.get("channel_cost_paise") or {}
    cost = int(costs.get(channel.value, 0))
    if cost == 0:
        return Allow()
    daily_cap = int(economics.get("daily_spend_cap_paise", 0))
    if daily_cap and ctx.spend_today_paise + cost > daily_cap:
        return Block(
            "blocked_daily_spend_cap",
            f"{ctx.spend_today_paise}p + {cost}p exceeds daily cap {daily_cap}p",
        )
    event_cap = int(economics.get("per_event_spend_cap_paise", 0))
    if event_cap and ctx.spend_on_event_paise + cost > event_cap:
        return Block(
            "blocked_event_spend_cap",
            f"{ctx.spend_on_event_paise}p + {cost}p exceeds per-event cap {event_cap}p",
        )
    return Allow()


def message_window(ctx: GateContext, action: ActionType) -> tuple[str, str] | None:
    """The time window that applies to this action's message, if any.

    Returns ``None`` when the action's template is exempt (transactional traffic).
    """
    _, spec = template_for(ctx, action)
    if not spec:
        return None
    try:
        category = MsgCategory(spec.get("category", "transactional"))
    except ValueError:
        category = MsgCategory.PROMOTIONAL
    windows = ctx.compliance.get("quiet_hours") or {}
    if category.value not in windows:
        return ("10:00", "21:00")
    window = windows[category.value]
    if not window:
        return None
    return (window["allowed_start"], window["allowed_end"])


def enforce_send_window(
    ctx: GateContext, action: ActionType, channel: Channel, moment: datetime
) -> datetime:
    """Snap a *proposed* send time into the permitted window.

    This exists because of a real bug. The gates evaluate the moment the decision
    is made, but a scheduled action fires later — ``prenotify_then_debit`` sends its
    notice and schedules the debit 24 hours out. A quiet-hours deferral computed
    from "now" says nothing about whether now-plus-24-hours is inside the window, so
    64 service messages in one batch ended up scheduled for 01:00 IST while every
    gate reported compliant.

    So the final scheduled time is re-projected here, against the same window
    configuration the gate uses. Applied after the gate deferrals are combined,
    because a deferral can only move the time later and this can only move it later
    again.
    """
    if not _is_contact(channel):
        return moment

    window = message_window(ctx, action)
    if window and not within_window(moment, *window):
        moment = next_window_open(moment, *window)

    collections = ctx.compliance.get("collections_window") or {}
    applies = collections.get("applies_to_classes") or []
    if collections and ctx.diagnosis.failure_class.value in applies:
        start, end = collections["allowed_start"], collections["allowed_end"]
        if not within_window(moment, start, end):
            moment = next_window_open(moment, start, end)
        # Snapping into the collections window can push the time back out of the
        # message window, so re-apply once. Both windows are contiguous daily
        # ranges, so one extra pass reaches a fixed point.
        if window and not within_window(moment, *window):
            moment = next_window_open(moment, *window)
    return moment


GATES: list[Callable[[GateContext, ActionType, Channel], Outcome]] = [
    gate_kill_switch,
    gate_terminal,
    gate_unknown_needs_human,
    gate_amount_floor,
    gate_staleness,
    gate_do_not_contact,
    gate_consent,
    gate_fatigue,
    gate_attempt_caps,
    gate_prenotification,
    gate_nach_cooling_period,
    gate_afa_threshold,
    gate_registered_template,
    gate_promotional_consent,
    gate_contact_frequency,
    gate_quiet_hours,
    gate_collections_window,
    gate_downtime,
    gate_spend_caps,
]


@dataclass(frozen=True)
class GateResult:
    allowed: bool
    earliest: datetime
    blocks: list[Block] = field(default_factory=list)
    defers: list[Defer] = field(default_factory=list)

    @property
    def reason_code(self) -> str:
        if self.blocks:
            return self.blocks[0].reason_code
        if self.defers:
            return self.defers[0].reason_code
        return "allowed"

    @property
    def codes(self) -> list[str]:
        return [b.reason_code for b in self.blocks] + [d.reason_code for d in self.defers]


def evaluate(ctx: GateContext, action: ActionType, channel: Channel) -> GateResult:
    """Run every gate and combine.

    All gates run rather than short-circuiting on the first block, because the
    audit trail is more useful when it lists every reason an action was refused.
    A single blocking reason invites the reviewer to fix it and re-run into the
    next one.

    ``Defer`` outcomes accumulate to the *latest* deferral: satisfying the
    quiet-hours window at 09:00 is no good if the 24-hour contact cooldown does
    not expire until 14:00.
    """
    blocks: list[Block] = []
    defers: list[Defer] = []
    for gate in GATES:
        outcome = gate(ctx, action, channel)
        if isinstance(outcome, Block):
            blocks.append(outcome)
        elif isinstance(outcome, Defer):
            defers.append(outcome)
    earliest = max([d.until for d in defers], default=ctx.now)
    return GateResult(allowed=not blocks, earliest=earliest, blocks=blocks, defers=defers)
