"""ARC — Autonomous Recovery Controller.

Detects revenue at risk from failed payments and failed recurring debits,
diagnoses root cause, chooses a bounded intervention by expected value, executes
it idempotently, and measures incremental recovery against a randomised holdout.
"""

__version__ = "1.0.0"
