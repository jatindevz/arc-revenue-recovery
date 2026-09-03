"""DIAGNOSE, layer 1-3: deterministic root-cause classification.

Layered matcher over ``config/taxonomy.yaml``, highest precision first. The
layer that fired is recorded on the ``Diagnosis`` so the evaluation can state
plainly what fraction of a batch the rules handled alone — which is the honest
way to report how much the LLM is actually contributing.

Ordering rationale: an exact ``error.reason`` match is the gateway telling us the
cause in its own documented vocabulary and is trusted at 0.95. The
(code, source, step) tuple is coarser but still structured, at 0.75. A regex over
free-text issuer description is a guess, at 0.55 — high enough to act on for
retryable classes, low enough that the policy engine discounts it. A total miss
becomes ``unknown`` and is escalated, never quietly defaulted to "retry".
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from arc.domain import Diagnosis, FailureEvent
from arc.enums import FailureClass, Retryability

CONF_REASON_EXACT = 0.95
CONF_TUPLE = 0.75
CONF_DESCRIPTION = 0.55
CONF_MISS = 0.0


@dataclass(frozen=True)
class Match:
    failure_class: FailureClass
    retryability: Retryability
    confidence: float
    layer: str
    detail: str = ""


def _coerce(class_name: str, retry_name: str) -> tuple[FailureClass, Retryability]:
    """Map YAML strings onto the enums.

    A typo in the config becomes ``unknown`` rather than an exception. A crash
    here would take down ingestion for every event, not just the mistyped one;
    ``unknown`` routes that single event to human review instead. The startup
    validator in ``validate_taxonomy`` is what surfaces the typo loudly.
    """
    try:
        failure_class = FailureClass(class_name)
    except ValueError:
        failure_class = FailureClass.UNKNOWN
    try:
        retryability = Retryability(retry_name)
    except ValueError:
        retryability = Retryability.UNKNOWN
    return failure_class, retryability


def validate_taxonomy(taxonomy: dict[str, Any]) -> list[str]:
    """Return a list of problems. Called at startup and asserted in tests, so a
    bad config fails fast rather than silently degrading every diagnosis."""
    problems: list[str] = []
    valid_classes = {c.value for c in FailureClass}
    valid_retry = {r.value for r in Retryability}

    for reason, spec in (taxonomy.get("reason_exact") or {}).items():
        if spec.get("class") not in valid_classes:
            problems.append(f"reason_exact[{reason}]: unknown class {spec.get('class')!r}")
        if spec.get("retryability") not in valid_retry:
            problems.append(f"reason_exact[{reason}]: unknown retryability {spec.get('retryability')!r}")

    for key, spec in (taxonomy.get("tuple_match") or {}).items():
        if len(key.split("|")) != 3:
            problems.append(f"tuple_match[{key}]: expected 'code|source|step'")
        if spec.get("class") not in valid_classes:
            problems.append(f"tuple_match[{key}]: unknown class {spec.get('class')!r}")

    for i, spec in enumerate(taxonomy.get("description_regex") or []):
        try:
            re.compile(spec.get("pattern", ""))
        except re.error as exc:
            problems.append(f"description_regex[{i}]: bad pattern: {exc}")
        if spec.get("class") not in valid_classes:
            problems.append(f"description_regex[{i}]: unknown class {spec.get('class')!r}")
    return problems


@lru_cache(maxsize=64)
def _compiled(pattern: str) -> re.Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


def error_signature(event: FailureEvent) -> str:
    """Stable key for an unrecognised error shape.

    Used to cache LLM verdicts and to deduplicate the human review queue: a
    thousand identical unknown errors are one gap in the taxonomy, not a thousand
    review items.
    """
    return "|".join(
        [
            (event.error_code or "-"),
            (event.error_source or "-"),
            (event.error_step or "-"),
            (event.error_reason or "-"),
        ]
    ).lower()


class TaxonomyMatcher:
    def __init__(self, taxonomy: dict[str, Any]) -> None:
        self.taxonomy = taxonomy
        self.version = str(taxonomy.get("version", "unknown"))
        self._reasons: dict[str, dict[str, Any]] = taxonomy.get("reason_exact") or {}
        self._tuples: dict[str, dict[str, Any]] = taxonomy.get("tuple_match") or {}
        self._regexes: list[dict[str, Any]] = taxonomy.get("description_regex") or []

    def match(self, event: FailureEvent) -> Match:
        for layer in (self._match_reason, self._match_tuple, self._match_description):
            found = layer(event)
            if found is not None:
                return found
        return Match(FailureClass.UNKNOWN, Retryability.UNKNOWN, CONF_MISS, "miss")

    # -- layer 1 -------------------------------------------------------------
    def _match_reason(self, event: FailureEvent) -> Match | None:
        reason = (event.error_reason or "").strip().lower()
        if not reason:
            return None
        spec = self._reasons.get(reason)
        if not spec:
            return None
        failure_class, retryability = _coerce(spec.get("class", ""), spec.get("retryability", ""))
        # `payment_failed` is Razorpay's catch-all and is mapped to unknown in
        # config. Treating it as a layer-1 hit would stop the cascade on a
        # non-answer, so it explicitly falls through to the coarser layers.
        if failure_class is FailureClass.UNKNOWN:
            return None
        confidence = CONF_REASON_EXACT if spec.get("verified", False) else CONF_REASON_EXACT - 0.10
        return Match(failure_class, retryability, confidence, "reason_exact", reason)

    # -- layer 2 -------------------------------------------------------------
    def _match_tuple(self, event: FailureEvent) -> Match | None:
        code = (event.error_code or "-").strip()
        source = (event.error_source or "-").strip().lower()
        step = (event.error_step or "-").strip().lower()
        # Most specific first: exact, then wildcard step, then wildcard source.
        for candidate in (
            f"{code}|{source}|{step}",
            f"{code}|{source}|*",
            f"{code}|*|{step}",
            f"{code}|*|*",
        ):
            spec = self._tuples.get(candidate)
            if spec:
                failure_class, retryability = _coerce(
                    spec.get("class", ""), spec.get("retryability", "")
                )
                if failure_class is FailureClass.UNKNOWN:
                    continue
                return Match(failure_class, retryability, CONF_TUPLE, "tuple_match", candidate)
        return None

    # -- layer 3 -------------------------------------------------------------
    def _match_description(self, event: FailureEvent) -> Match | None:
        text = event.error_description or ""
        if not text:
            return None
        for spec in self._regexes:
            pattern = spec.get("pattern")
            if pattern and _compiled(pattern).search(text):
                failure_class, retryability = _coerce(
                    spec.get("class", ""), spec.get("retryability", "")
                )
                if failure_class is FailureClass.UNKNOWN:
                    continue
                return Match(
                    failure_class, retryability, CONF_DESCRIPTION, "description_regex", pattern
                )
        return None


def diagnose_deterministic(matcher: TaxonomyMatcher, event: FailureEvent) -> Diagnosis:
    found = matcher.match(event)
    return Diagnosis(
        event_id=event.event_id,
        failure_class=found.failure_class,
        retryability=found.retryability,
        confidence=found.confidence,
        source=found.layer,
        taxonomy_version=matcher.version,
        rationale=f"matched by {found.layer}: {found.detail}" if found.detail else "no rule matched",
        needs_human=found.layer == "miss",
    )
