"""Training for the recoverability scorer.

Isolated from serving so that sklearn is a training-time dependency only, and so
the runtime path cannot accidentally refit a model.

Two methodology choices a reviewer should push on, and the answers:

**Temporal split, not random.** Recovery behaviour drifts — issuer policies
change, festive-season liquidity differs, a merchant's customer mix shifts. A
random split lets the model see the future and inflates AUC. The split here is by
event time: the model trains on the older 70% and is scored on the newest 30%,
which is the only split that answers the question we actually care about, namely
whether it works on next week's failures.

**Calibration fitted on held-out data.** ``CalibratedClassifierCV`` with
cross-validated isotonic regression on the training slice. Calibrating on data the
base model already fit would report an optimistic Brier score.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, Sequence

from arc.diagnose.features import FEATURE_NAMES
from arc.diagnose.scorer import RecoverabilityScorer, TrainingMetrics

logger = logging.getLogger("arc.train")


@dataclass
class TrainingRow:
    """One historical (features, action, outcome) observation."""

    features: list[float]
    label: int
    occurred_at: str


def _calibration_table(y_true: Sequence[int], y_prob: Sequence[float], bins: int = 10) -> list[dict[str, float]]:
    """Reliability table: predicted vs observed frequency per probability decile.

    Printed in the evaluation because a single AUC number cannot show that a
    model is confidently wrong in the 0.7-0.9 band, which is precisely the band
    where ARC decides to spend money.
    """
    table: list[dict[str, float]] = []
    for i in range(bins):
        low, high = i / bins, (i + 1) / bins
        members = [
            (t, p) for t, p in zip(y_true, y_prob) if (p >= low and (p < high or (i == bins - 1 and p <= high)))
        ]
        if not members:
            continue
        mean_pred = sum(p for _, p in members) / len(members)
        observed = sum(t for t, _ in members) / len(members)
        table.append(
            {
                "bin_low": round(low, 2),
                "bin_high": round(high, 2),
                "n": len(members),
                "mean_predicted": round(mean_pred, 4),
                "observed_rate": round(observed, 4),
                "gap": round(observed - mean_pred, 4),
            }
        )
    return table


def train_scorer(rows: list[TrainingRow], *, test_fraction: float = 0.30) -> RecoverabilityScorer:
    """Fit and calibrate. Raises if the data cannot support an honest estimate."""
    from sklearn.calibration import CalibratedClassifierCV
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.metrics import brier_score_loss, log_loss, roc_auc_score

    if len(rows) < 100:
        raise ValueError(
            f"only {len(rows)} training rows; refusing to fit a model that would "
            "report meaningless metrics. Generate more history."
        )

    ordered = sorted(rows, key=lambda r: r.occurred_at)
    cut = int(len(ordered) * (1 - test_fraction))
    train, test = ordered[:cut], ordered[cut:]

    X_train = [r.features for r in train]
    y_train = [r.label for r in train]
    X_test = [r.features for r in test]
    y_test = [r.label for r in test]

    if len(set(y_train)) < 2 or len(set(y_test)) < 2:
        raise ValueError(
            "train or test split is single-class; AUC would be undefined. "
            "Check the generator's outcome distribution."
        )

    base = HistGradientBoostingClassifier(
        max_depth=4,
        max_iter=180,
        learning_rate=0.06,
        min_samples_leaf=25,
        l2_regularization=1.0,
        random_state=20260903,
    )
    # cv=3 isotonic: enough folds to calibrate without starving each fold at
    # this sample size.
    model = CalibratedClassifierCV(base, method="isotonic", cv=3)
    model.fit(X_train, y_train)

    probabilities = [float(p[1]) for p in model.predict_proba(X_test)]
    metrics = TrainingMetrics(
        n_train=len(train),
        n_test=len(test),
        auc=float(roc_auc_score(y_test, probabilities)),
        brier=float(brier_score_loss(y_test, probabilities)),
        log_loss=float(log_loss(y_test, probabilities, labels=[0, 1])),
        base_rate_train=sum(y_train) / len(y_train),
        base_rate_test=sum(y_test) / len(y_test),
        calibration_bins=_calibration_table(y_test, probabilities),
    )
    logger.info(
        "scorer trained: n=%d auc=%.3f brier=%.4f base_rate=%.3f",
        len(train), metrics.auc, metrics.brier, metrics.base_rate_test,
    )
    return RecoverabilityScorer(model, metrics.as_dict())
