"""Recoverability scorer — the ML component, and the one place a model output is
allowed to influence how much money ARC spends.

**Why a model rather than a rule.** A rule can say "expired cards need a customer
nudge". It cannot say "this particular expired card, on a 14-month-tenure customer
with two prior recoveries, at ₹2,400, has a 31% chance of paying after one SMS and
a 12% chance of paying anyway". That is a probability over a population, estimated
from outcomes, and it is exactly what the expected-value comparison needs. This is
the honest answer to "where does ML earn its keep here" — not classification,
which the taxonomy already does deterministically, but calibrated probability.

**Uplift, not response.** The model is trained on both arms with the action as a
feature (an S-learner). What the policy engine consumes is
``p(recover | action) - p(recover | no_action)``, the *incremental* probability.
Scoring on raw response probability is the classic revenue-recovery error: it
spends the budget on customers who were going to pay regardless, then reports
their payments as recovered revenue.

**Calibration is mandatory, not decoration.** EV arithmetic multiplies the
probability by rupees, so a model that ranks well but is systematically
overconfident produces systematically wrong spending. Isotonic calibration is
fitted on a held-out slice and the Brier score is reported.

**Absent model, conservative prior.** If no model file exists, ``predict_uplift``
returns ``None`` and the policy engine falls back to the documented per-class
priors in ``config/policy.yaml``. It does not invent a number.
"""

from __future__ import annotations

import json
import logging
import pickle
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from arc.diagnose.features import FEATURE_NAMES, extract_features
from arc.domain import Diagnosis, FailureEvent
from arc.enums import ActionType

logger = logging.getLogger("arc.scorer")

MODEL_VERSION = "recoverability-v1"


@dataclass
class TrainingMetrics:
    """Reported verbatim in the evaluation. No cherry-picking."""

    n_train: int
    n_test: int
    auc: float
    brier: float
    log_loss: float
    base_rate_train: float
    base_rate_test: float
    calibration_bins: list[dict[str, float]] = field(default_factory=list)
    feature_count: int = len(FEATURE_NAMES)
    split: str = "temporal"

    def as_dict(self) -> dict[str, Any]:
        return {
            "model_version": MODEL_VERSION,
            "n_train": self.n_train,
            "n_test": self.n_test,
            "auc": round(self.auc, 4),
            "brier": round(self.brier, 4),
            "log_loss": round(self.log_loss, 4),
            "base_rate_train": round(self.base_rate_train, 4),
            "base_rate_test": round(self.base_rate_test, 4),
            "feature_count": self.feature_count,
            "split": self.split,
            "calibration_bins": self.calibration_bins,
        }


class RecoverabilityScorer:
    def __init__(self, model: Any | None = None, metrics: dict[str, Any] | None = None) -> None:
        self.model = model
        self.metrics = metrics or {}

    @property
    def available(self) -> bool:
        return self.model is not None

    @property
    def version(self) -> str | None:
        return MODEL_VERSION if self.available else None

    def predict_proba(
        self, event: FailureEvent, diagnosis: Diagnosis, action: ActionType
    ) -> float | None:
        if not self.available:
            return None
        features = [extract_features(event, diagnosis, action)]
        try:
            return float(self.model.predict_proba(features)[0][1])
        except Exception as exc:
            # A scoring failure must not abort the batch; the caller degrades to
            # the configured prior for this failure class.
            logger.warning("scorer failed for %s: %s", event.event_id, exc)
            return None

    def predict_uplift(
        self, event: FailureEvent, diagnosis: Diagnosis, action: ActionType
    ) -> tuple[float, float, float] | None:
        """Return ``(uplift, p_action, p_baseline)`` or ``None``.

        Uplift is clamped at zero. A negative estimate means the model believes
        the intervention makes payment *less* likely; that is almost always noise
        at this sample size, and acting on it by "un-nudging" is not a thing you
        can do. Clamping keeps it out of the EV comparison instead.
        """
        p_action = self.predict_proba(event, diagnosis, action)
        p_base = self.predict_proba(event, diagnosis, ActionType.NO_ACTION)
        if p_action is None or p_base is None:
            return None
        return max(0.0, p_action - p_base), p_action, p_base

    # -- persistence ---------------------------------------------------------
    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("wb") as fh:
            pickle.dump({"model": self.model, "metrics": self.metrics, "features": FEATURE_NAMES}, fh)
        path.with_suffix(".metrics.json").write_text(
            json.dumps(self.metrics, indent=2), encoding="utf-8"
        )

    @classmethod
    def load(cls, path: Path) -> "RecoverabilityScorer":
        if not path.exists():
            logger.info("no scorer at %s; policy will use configured priors", path)
            return cls(None, {})
        try:
            with path.open("rb") as fh:
                blob = pickle.load(fh)
        except Exception as exc:
            logger.warning("could not load scorer at %s: %s", path, exc)
            return cls(None, {})
        # Feature-order drift between a pickled model and current code would
        # silently score the wrong columns. Refuse rather than mis-score.
        if blob.get("features") != FEATURE_NAMES:
            logger.error(
                "scorer feature schema mismatch (model has %d, code has %d); refusing to load",
                len(blob.get("features") or []),
                len(FEATURE_NAMES),
            )
            return cls(None, {})
        return cls(blob.get("model"), blob.get("metrics") or {})
