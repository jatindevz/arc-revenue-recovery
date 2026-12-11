# ARC Project Guide

This is a code-first guide to understanding ARC (Autonomous Recovery
Controller) end to end. Read it alongside the source. The central question is:

> Given one failed payment, how does ARC decide whether to do nothing, retry,
> contact the customer, or send the case to a human, and how does it prove that
> the choice was safe and valuable?

## 1. Mental Model

ARC is a bounded recovery pipeline, not an autonomous agent that can invent
actions:

```text
input webhook or export
        |
        v
DETECT -> DIAGNOSE -> DECIDE -> EXECUTE -> MEASURE
        |         |         |         |          |
     event    cause    action +   side       outcome +
                         reason   effect      experiment
```

Each stage receives a record and returns a new record. Upstream records are not
mutated. This gives the system three useful properties:

- each stage can be tested independently;
- every decision can be reconstructed from stored records;
- live webhooks and batch replay use the same `process_webhook()` path.

The main orchestrator is [pipeline.py](../src/arc/pipeline.py). Its important
functions are:

| Function | Responsibility |
| --- | --- |
| `build_run_context` | Wires settings, store, matcher, scorer, LLM, policy engine, gateway, outbox, and circuit breaker. |
| `process_webhook` | Runs one input through normalization, diagnosis, decision, execution, and optional outcome simulation. |
| `run_batch` | Creates a run record, processes inputs one by one, counts results, and closes the run. |

The system is intentionally linear and synchronous. At this scale the external
gateway is slower than the CPU work, and a simple path makes replay and auditing
easier.

## 2. Start Here

Run the safe local demo first:

```bash
make demo
```

This creates the virtual environment, trains a scorer on simulated history,
runs a simulated batch, prints the evaluation, and writes:

- `reports/last_run.json`: machine-readable evaluation and run metadata;
- `reports/last_run.html`: readable report;
- `data/runs/arc.db`: SQLite state and audit log;
- `models/recoverability.pkl`: trained recoverability model.

Useful commands:

```bash
make test                         # run the test suite
make doctor                       # validate configuration and show active modes
make train TRAIN_EVENTS=6000      # fit the recoverability scorer
make run EVENTS=600              # run a simulated batch
make compare                     # compare ARC with a rules-only baseline
make ingest FILE=path/to/file    # process a CSV or JSONL export
make serve                       # start the API and operator console
make verify                      # verify the audit hash chain
make replay ID=pay_or_event_id   # inspect one stored decision
```

The default path needs no credentials and makes no outbound calls. It uses a
mock gateway and simulated outbox. Test-mode Razorpay and an LLM are optional.
Live Razorpay keys are rejected in `config.py` and again by the gateway.

## 3. Follow One Event

### Step 1: DETECT

The HTTP entry point is `POST /webhooks/razorpay` in
[api.py](../src/arc/api.py). It performs these operations in this order:

1. Read the raw request bytes.
2. Verify the Razorpay HMAC signature over those exact bytes.
3. Parse JSON only after authentication succeeds.
4. Ignore unsupported event types.
5. Pass the payload to `process_webhook()`.

This order matters. Re-serializing JSON before HMAC verification can change
whitespace or key order. Accepting a webhook when the secret is missing would
create an unauthenticated write path into the money pipeline.

`make ingest` reaches the same pipeline from a CSV or JSONL input. Adapter
differences stop at the boundary; downstream code consumes one canonical
`FailureEvent`.

Normalization lives in [normalize.py](../src/arc/detect/normalize.py):

- amounts become integer paise, never floating-point rupees;
- timestamps become timezone-aware UTC datetimes;
- `NA`, `null`, `None`, and empty strings become `None`;
- payment, subscription, invoice, card, and acquirer fields are flattened;
- one-off failures and recurring mandate failures are separated;
- phone and email values become stable hashes;
- the raw payload is retained for audit and replay.

The output is the immutable `FailureEvent` in
[domain.py](../src/arc/domain.py). The event is stored in `events` before later
stages run. If it already exists, the database primary key makes the input a
duplicate and the pipeline stops before taking another action.

### Step 2: DIAGNOSE

`pipeline.diagnose()` uses a deliberate fallback chain:

1. exact `error.reason` match from `config/taxonomy.yaml`;
2. `(error_code, error_source, error_step)` match, including wildcards;
3. regular expression against the free-text description;
4. LLM classification only when there is an error signal and the rules missed;
5. unresolved event sent to human review.

The deterministic matcher is in
[taxonomy.py](../src/arc/diagnose/taxonomy.py). Every result becomes a
`Diagnosis` containing the failure class, retryability, confidence, source, and
taxonomy version. The source lets evaluation show how much of the batch was
handled by rules versus the LLM.

The LLM is not allowed to create a new class or directly choose an action. Its
reply is parsed into the closed enums in [enums.py](../src/arc/enums.py), its
confidence is bounded, and rejected or ambiguous replies become human review.
Repeated unknown signatures are cached and can create a pending taxonomy
proposal, but a model never edits the taxonomy automatically.

The recoverability model is a separate concern. `train.py` creates historical
training rows, `features.py` defines the shared feature order, and
[scorer.py](../src/arc/diagnose/scorer.py) loads a calibrated model. For each
candidate action it estimates:

```text
uplift = P(recover | action) - P(recover | no action)
```

If the model is missing, corrupt, or has a feature-schema mismatch, the policy
uses documented per-class priors from `policy.yaml`. It does not invent a
probability.

### Step 3: DECIDE

`process_webhook()` asks `build_gate_context()` to read current counters from
SQLite: previous gateway attempts, contact attempts, customer contact history,
spend, cooldown timestamps, and active downtime. A restart must not reset safety
limits.

The policy engine is in [policy.py](../src/arc/decide/policy.py). It does four
things.

#### 3.1 Assign the experiment arm

The event id is SHA-256 hashed with a configured salt. A stable fraction becomes
the control arm. Control returns `NO_ACTION` before model scoring. This is what
makes control represent the no-intervention counterfactual.

#### 3.2 Choose coherent candidates

`CANDIDATES` maps a root cause to actions that make domain sense. For example,
an expired instrument can receive an update-instrument nudge, but it is never a
candidate for blindly retrying the expired card.

#### 3.3 Run hard gates

The gates in [constraints.py](../src/arc/decide/constraints.py) run before an
action can win. They cover the kill switch, terminal causes, human-review
requirements, consent, do-not-contact, fatigue, amount and age limits, attempt
caps, customer frequency, registered templates, quiet hours, mandate notice,
downtime, and spend limits.

Each gate returns `Allow`, `Block`, or `Defer`. A defer keeps the action legal
but moves it to the earliest permitted time. All gates are evaluated so the
decision records the complete explanation rather than whichever gate happened
to run first.

#### 3.4 Compare expected value

For each permitted candidate:

```text
EV = uplift * amount_paise * margin_rate
     - channel_cost
     - annoyance_cost
```

The winner must clear `min_ev_paise`. The resulting `Decision` records the
winner, schedule, expected value, cost, reason code, policy version, idempotency
key, and every candidate considered. A suppressed action still has a reason
such as `blocked_dnc`, `blocked_attempt_cap`, or `ev_below_floor`.

### Step 4: EXECUTE

The executor is in [executor.py](../src/arc/execute/executor.py). Its order is
important:

1. `NO_ACTION` and `HUMAN_REVIEW` are audited as suppressed.
2. A tripped batch circuit breaker refuses further execution.
3. The idempotency key is checked.
4. The selected gateway or contact adapter runs.
5. The action is recorded with the database unique key.
6. The execution is written to the audit log.

The idempotency key is derived from `(event_id, action, attempt_no)`. The
database uniqueness constraint, not an in-process set, is the protection against
duplicate debits after retries or worker restarts.

Gateway actions are implemented behind the `PaymentGateway` protocol in
[gateway.py](../src/arc/execute/gateway.py):

- `MockGateway` is deterministic per idempotency key and supplies the demo's
  ground-truth recovery environment;
- `RazorpayTestGateway` makes test-mode HTTP requests and creates payment links;
- there is intentionally no live gateway implementation.

Contact actions go through [outbox.py](../src/arc/execute/outbox.py). The
message is selected from a registered template, rendered with declared
variables, checked for length and DLT metadata, and stored in `outbox`. The
transport is simulated, so the repository never sends a real SMS or WhatsApp
message.

Transport failure and payment decline are different. A gateway 503 is an
execution error and can trip the circuit breaker; it is not evidence that the
customer failed to pay.

### Step 5: MEASURE

In a simulated batch, `simulate_outcome()` uses the mock environment to produce
a `RecoveryOutcome`. In a real integration, the outcome would arrive later from
payment success or reconciliation data. The observation stores the arm, amount,
recovery, cost, diagnosis source, uplift source, and human-review status.

[evaluate.py](../src/arc/measure/evaluate.py) compares treatment with control:

```text
value_rate = recovered_paise / exposed_paise
incremental_value_rate = treatment_value_rate - control_value_rate
incremental_money = incremental_value_rate * treatment_exposed_paise
```

It also reports count lift, value lift, intervention cost, wasted spend, margin,
ROI, per-class breakdowns, confidence intervals, and a p-value when the sample
is large enough. Gross recovered money alone cannot distinguish ARC's effect
from organic recovery.

## 4. Persistence and Auditability

SQLite is initialized and migrated in [schema.py](../src/arc/store/schema.py).
The core tables are:

| Table | Meaning |
| --- | --- |
| `events` | normalized failures and raw payloads |
| `diagnoses` | root cause, confidence, source, and scorer baseline |
| `decisions` | chosen action, candidates, EV, gates, and policy version |
| `actions` | actual execution attempts keyed by idempotency key |
| `outcomes` | recovered/not recovered result and attributed cost |
| `outbox` | rendered messages at the simulated transport boundary |
| `contact_ledger` | customer-level contact history |
| `llm_cache` | reusable model classifications |
| `taxonomy_proposals` | unknown signatures awaiting human approval |
| `downtimes` | issuer or PSP outage windows |
| `runs` | batch metadata and completion status |
| `audit_log` | tamper-evident event history |

The audit log is hash-chained. Each row hashes the previous row hash plus a
canonical representation of its own payload. `make verify` recomputes the chain
from the genesis hash. Editing or deleting an old row invalidates the chain from
that point onward.

## 5. Configuration Map

Configuration is loaded by [config.py](../src/arc/config.py):

| File | Controls |
| --- | --- |
| `config/policy.yaml` | economics, gates, retry timing, compliance, experiment, priors, safety |
| `config/taxonomy.yaml` | deterministic diagnosis rules and taxonomy version |
| `config/templates.yaml` | fixed message bodies, variables, channels, categories, DLT identifiers |
| environment | credentials, database path, dry-run flag, kill switch, seed, API token |

Important safety defaults are dry-run execution, mock gateway without test
credentials, a required admin token for the service, webhook authentication,
bounded LLM calls, batch limits, and live-key rejection.

`Settings.gateway_mode()` returns `mock` without Razorpay test credentials and
`razorpay_test` when both test credentials are present. The absence of a model
or LLM is supported by design: rules and priors remain usable.

## 6. CLI and API Surfaces

The CLI in [cli.py](../src/arc/cli.py) is the best learning surface because it
shows how a reviewer runs training, simulation, comparison, replay, and audit
verification.

The FastAPI service in [api.py](../src/arc/api.py) adds:

- `/healthz`: liveness, without touching the database;
- `/readyz`: database, taxonomy, credential, scorer, LLM, and gateway status;
- `/webhooks/razorpay`: authenticated event ingestion;
- `/admin/*`: token-protected console and operational actions;
- `/metrics`: token-protected Prometheus-style counters.

The service creates shared state once, but creates a fresh `RunContext` per
batch. Circuit breakers and LLM budgets are batch-scoped, not accidentally
shared across the lifetime of the process.

## 7. Recommended Reading Order

Read in this order and run a test after each conceptual jump:

1. `README.md` for the product claim and demo commands.
2. `domain.py` and `enums.py` for records and the closed vocabulary.
3. `pipeline.py` for the complete control flow.
4. `normalize.py` and `webhook.py` for input and security boundaries.
5. `taxonomy.py`, `llm_fallback.py`, `features.py`, and `scorer.py` for diagnosis and ML.
6. `constraints.py`, `policy.py`, and `windows.py` for safety and decision arithmetic.
7. `executor.py`, `gateway.py`, and `outbox.py` for side effects.
8. `schema.py` and `store/repo.py` for persistence and replay.
9. `evaluate.py` and `report.py` for causal measurement.
10. `api.py` and `cli.py` for production-shaped entry points.

The tests follow the same boundaries. Start with
`tests/test_ingest.py`, `tests/test_diagnose.py`, `tests/test_policy.py`,
`tests/test_gates.py`, `tests/test_gateway.py`, `tests/test_messaging.py`,
`tests/test_measure.py`, and `tests/test_integrity.py`.

## 8. Questions to Ask While Reading

For every new behavior, ask:

- What is the input record and what record does it produce?
- Is the behavior deterministic and replayable?
- Is it a hard safety rule, a model estimate, or a business heuristic?
- What happens when its dependency is missing or fails?
- What is stored so an operator can explain the result later?
- Which test proves the dangerous alternative is impossible?

Those questions reveal the main design boundary in ARC: models may estimate
recoverability and classify unresolved text, but deterministic code owns money,
compliance, side effects, and measurement.