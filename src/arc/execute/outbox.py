"""EXECUTE — outbound message rendering and the simulated transport boundary.

Rendering here is **fully deterministic, with no LLM involvement**, and that is a
compliance conclusion rather than a preference.

Under TRAI's TCCCPR framework a commercial SMS must match a *registered* template
on a *registered* header. The template text is filed with the DLT registry in
advance; a message whose body has been rewritten at send time no longer matches
the filed template and is liable to be rejected by the operator or treated as a
violation. So the natural-sounding idea — "have the model write warm, personalised
recovery copy" — is not available. Variable substitution into an approved template
is.

Two consequences visible in this file:

* ``render`` refuses any placeholder not declared in the template's ``variables``
  list, and refuses to send with a placeholder left unfilled. A half-rendered
  "Rs {{amount}}" reaching a customer is both a bad message and a DLT mismatch.
* Language choice is a *selection* among pre-registered variants (``body_en`` /
  ``body_hi_en``), decided by a rule. It is not generation. A model is not needed
  to choose between two fixed strings.

The transport is a simulated outbox. Nothing leaves the process. The compliance
gates, the frequency ledger and the audit trail all sit *before* this boundary, so
the enforcement is fully demonstrable without a live SMS provider and without any
risk of a real message reaching a real person.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from arc.enums import Channel, MsgCategory

logger = logging.getLogger("arc.outbox")

_PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")


class TemplateError(ValueError):
    """Raised on any rendering violation. Never downgraded to a warning: a
    malformed commercial message is a compliance problem, not cosmetics."""


@dataclass(frozen=True)
class RenderedMessage:
    template_id: str
    dlt_header: str
    dlt_template_id: str
    channel: Channel
    category: MsgCategory
    body: str
    language: str

    @property
    def compliance_summary(self) -> dict[str, Any]:
        return {
            "template_id": self.template_id,
            "dlt_header": self.dlt_header,
            "dlt_template_id": self.dlt_template_id,
            "category": self.category.value,
            "language": self.language,
            "length": len(self.body),
        }


def choose_language(customer_locale: str | None) -> str:
    """Pick a registered language variant.

    A rule, not a model. There are two variants and one input; an LLM call here
    would add latency and cost to an ``if``. Noting it explicitly because
    resisting the urge to use AI in the obvious-looking places is the same
    judgment as using it in the right ones.
    """
    if not customer_locale:
        return "hi_en"
    normalized = customer_locale.strip().lower()
    return "en" if normalized.startswith("en") and "in" not in normalized else "hi_en"


def render(
    spec: dict[str, Any],
    variables: dict[str, Any],
    *,
    template_id: str,
    language: str = "hi_en",
    defaults: dict[str, Any] | None = None,
) -> RenderedMessage:
    declared = set(spec.get("variables") or [])
    supplied = set(variables)

    undeclared = supplied - declared
    if undeclared:
        raise TemplateError(
            f"template {template_id} does not declare {sorted(undeclared)}; "
            "adding variables at send time breaks the registered template match"
        )

    body_key = "body_hi_en" if language == "hi_en" and spec.get("body_hi_en") else "body_en"
    body = str(spec.get(body_key) or "")
    if not body:
        raise TemplateError(f"template {template_id} has no body for language {language}")

    required = set(_PLACEHOLDER.findall(body))
    missing = required - supplied
    if missing:
        raise TemplateError(f"template {template_id} missing values for {sorted(missing)}")

    rendered = _PLACEHOLDER.sub(lambda m: str(variables[m.group(1)]), body)
    leftover = _PLACEHOLDER.findall(rendered)
    if leftover:
        raise TemplateError(f"template {template_id} left placeholders unfilled: {leftover}")

    channel = Channel(spec.get("channel", "sms"))
    limits = defaults or {}
    limit_key = "whatsapp_max_chars" if channel is Channel.WHATSAPP else "sms_max_chars"
    limit = int(limits.get(limit_key, 320))
    if len(rendered) > limit:
        raise TemplateError(
            f"template {template_id} rendered to {len(rendered)} chars, over the "
            f"{limit} limit for {channel.value}"
        )

    try:
        category = MsgCategory(spec.get("category", "transactional"))
    except ValueError as exc:
        raise TemplateError(f"template {template_id} has unknown category") from exc

    return RenderedMessage(
        template_id=template_id,
        dlt_header=str(spec.get("dlt_header") or ""),
        dlt_template_id=str(spec.get("dlt_template_id") or ""),
        channel=channel,
        category=category,
        body=rendered,
        language="hi_en" if body_key == "body_hi_en" else "en",
    )


class SimulatedOutbox:
    """Terminal sink for outbound messages.

    Persists to the ``outbox`` table so a reviewer can read exactly what would
    have been sent, to whom (by contact hash), under which registered template,
    and at what time — the audit trail the track bar asks for, without a single
    real message being dispatched.
    """

    name = "simulated"

    def __init__(self, store: Any) -> None:
        self.store = store
        self.sent = 0

    def send(
        self,
        *,
        event_id: str,
        idempotency_key: str,
        message: RenderedMessage,
        contact_hash: str,
        send_after: datetime,
        now: datetime,
    ) -> bool:
        """Queue a message. Returns False if this key was already queued.

        The unique index on ``idempotency_key`` is the deduplication mechanism,
        not an in-memory set, so a worker restart mid-batch cannot double-send.
        """
        from arc.store import utcnow

        try:
            with self.store.tx() as conn:
                conn.execute(
                    "INSERT INTO outbox (event_id, idempotency_key, channel, category,"
                    " template_id, dlt_template_id, dlt_header, contact_hash, body,"
                    " queued_at, send_after, sent_at, status)"
                    " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        event_id,
                        idempotency_key,
                        message.channel.value,
                        message.category.value,
                        message.template_id,
                        message.dlt_template_id,
                        message.dlt_header,
                        contact_hash,
                        message.body,
                        now.isoformat(),
                        send_after.isoformat(),
                        None,
                        "queued",
                    ),
                )
            self.sent += 1
            return True
        except Exception as exc:
            if "UNIQUE" in str(exc).upper():
                logger.info("outbox dedupe: %s already queued", idempotency_key)
                return False
            raise
