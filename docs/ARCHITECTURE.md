# Architecture

Five stages, one direction. Each stage consumes the previous stage's record and
emits its own; nothing mutates an upstream record in place. That is what lets
`arc replay` reconstruct any past decision from stored records alone.

```
DETECT → DIAGNOSE → DECIDE → EXECUTE → MEASURE
```

The composition in `src/arc/pipeline.py` is linear and synchronous. At this volume
the bottleneck is the gateway, not CPU, so a concurrent version would trade real
debugging difficulty for throughput nobody needs. `process_webhook` handles one
event and `run_batch` calls it in a loop, which means a live webhook and a
replayed batch cannot diverge in what they decide — if they could, the measured
lift would not describe production.

---

## DETECT

**Input:** a Razorpay `payment.failed` webhook, or a mandate-return record from
the NACH / e-mandate / UPI AutoPay feed.

**`src/arc/detect/webhook.py`** — HMAC-SHA256 over the *raw request body*, keyed
by the webhook secret, compared with `hmac.compare_digest`.

Two details here are both security bugs if you get them wrong. The HMAC must
cover the exact bytes received: parsing the JSON and re-serialising changes
whitespace and key order, the digest stops matching for legitimate requests, and
the usual "fix" for that is to disable verification. So the API layer reads
`await request.body()` and hands those bytes straight to the verifier before
anything parses them. And the comparison must be constant-time, because `==` on a
hex digest leaks timing information.

An absent secret **raises** rather than skipping the check. "No secret
configured, so accept everything" turns a public endpoint into an
unauthenticated write path into a money pipeline, and it is exactly the kind of
default that survives to production unnoticed.

**`src/arc/detect/normalize.py`** — one canonical `FailureEvent`.

- Money is **integer paise**. A fractional amount raises rather than rounding;
  rounding would convert a loud failure into a quiet accounting discrepancy.
- Timestamps are stored in **UTC** and evaluated for compliance in
  **Asia/Kolkata**. Storing local time makes every window comparison a coin flip
  across a DST-free but offset timezone.
- Phone numbers are **SHA-256 digests**. A leaked database yields nothing
  contactable, and nothing identifying reaches an LLM prompt.
- Gateway nullish strings — `"NA"`, `"null"`, `"None"` — normalise to `None`.
  Storing them as values means every downstream comparison silently misses.
- `classify_loss_kind` separates one-off payment failures from mandate debit
  failures, because that distinction changes which regulations apply and it
  cannot be recovered later.

---

## DIAGNOSE

Five layers, highest precision first. **The layer that fired is recorded on every
diagnosis**, so the evaluation can report how much of the batch was resolved by
rules versus by a model — the honest measure of how much the AI is carrying.

| layer | mechanism | confidence |
|---|---|---|
| 1 | exact `error.reason` match | 0.95 |
| 2 | `(error.code, error.source, error.step)` tuple, wildcards allowed | 0.75 |
| 3 | case-insensitive regex over `error.description` | 0.55 |
| 4 | LLM, closed enum, confidence floor | capped at 0.85 |
| 5 | no match → `unknown`, `needs_human` | 0.0 |

Layer 1 exists because `error.reason` is already a machine-readable enum. Spending
a model call to re-derive what the gateway told us in a documented field would be
the textbook negative signal for AI judgment.

One entry is worth calling out: `payment_failed` maps to `unknown` deliberately.
It is Razorpay's uninformative catch-all and carries no root cause, so it must
fall through to the coarser layers. Mapping it to a class would be worse than not
matching it — it would look resolved and silently authorise the wrong action.

An accepted layer-4 verdict is capped **below** the deterministic layers' floor.
A model verdict must never outrank a matched rule when the engine weighs how much
to trust the diagnosis.

**Recoverability model** (`diagnose/train.py`, `diagnose/scorer.py`):
`HistGradientBoostingClassifier` wrapped in `CalibratedClassifierCV(method="isotonic")`,
49 features, trained on a **temporal** split. Calibration matters more than
discrimination here because expected value multiplies the probability by rupees —
a model that ranks correctly but is systematically 20% high will spend 20% too
much. Feature extraction is one shared module used by both training and serving,
which is how feature skew is prevented rather than hoped against.

The scorer refuses to load a model whose stored feature list differs from the
current one, and returns `None` rather than a guessed number when unavailable. The
policy engine then falls back to a documented per-class prior from
`config/policy.yaml` and records `uplift_source: prior` on the decision, so the
evaluation can report how many decisions rested on a model and how many on a
constant.

---

## DECIDE

### Randomisation comes first

Arm assignment is a SHA-256 hash of the event id and a salt, so it is
deterministic — a replay lands in the same arm. **A control-arm event returns
immediately, before anything is scored.** If a control event could be influenced
by a model output, even by being scored, the holdout would stop estimating what
would have happened without ARC. A test asserts this by installing a scorer that
raises if consulted.

### Gates before arithmetic

19 gates in `decide/constraints.py`, each returning `Allow`, `Block`, or `Defer`.
They run **before** any expected-value calculation and cannot be outvoted by a
score. That ordering is the whole point: if a high predicted uplift could
override a quiet-hours rule or an attempt cap, the model would be setting
regulatory policy.

`Defer` matters more than it looks. A time-restricted message at 03:00 IST is
*early*, not forbidden. Blocking it would discard recoverable revenue while
looking identical in the metrics to a working policy, so the gate reschedules to
the window opening.

Evaluation does not short-circuit. Every gate runs, and deferrals accumulate to
the **latest** one — satisfying a 09:00 window is no good if a 24-hour contact
cooldown does not expire until 14:00. Short-circuiting would also report
whichever gate happens to be first in the list, inviting a reviewer to fix one
reason and re-run into the next.

Every outcome carries a stable machine-readable `reason_code`, so a batch that
took very few actions is still a fully explained batch.

### Expected value

```
EV(action) = uplift × amount_paise × margin_rate
             − channel_cost(action)
             − annoyance_cost(action)
```

`uplift` is `P(recover | action) − P(recover | no action)`, not raw probability.
Absolute probability would send a nudge to every customer who was going to pay
anyway; only the increment is worth spending on.

`margin_rate` is 0.35. Recovering ₹1,000 of revenue is worth the contribution
margin on it, not ₹1,000. An engine optimising gross revenue will happily spend
₹40 chasing a ₹50 sale, which is how recovery programmes end up unprofitable.

`annoyance_cost` is the false-positive cost expressed **in money** — ₹3 for an
SMS against a ₹0.25 wire cost. Without it the optimiser sends a message whenever
uplift is fractionally above zero, because messaging is nearly free. Pricing
irritation is what makes the optimiser respect it.

The engine takes the argmax over permitted candidates and records **every**
candidate with its uplift, provenance, EV, cost, permission, and the gates that
fired. That is what makes the choice auditable rather than merely asserted: a
reviewer can see what the alternative was worth and which rule stopped it.

### Timing

Three regimes, because "wait a bit and retry" is wrong for two of them.

- **Liquidity failures** are timed to salary credit, not to a backoff curve.
  Indian retail balances spike on and just after payday; re-presenting an
  insufficient-funds decline 60 minutes later mostly buys a second decline.
- **Recurring debits** must clear the pre-debit notice window first.
- **Everything else** uses exponential backoff with jitter. Fixed retry times
  cluster load onto the issuer at the same instant as every other merchant's
  cron.

---

## EXECUTE

Order of operations in `execute/executor.py`:

1. **Never act twice.** The idempotency key is derived from
   `(event_id, action, attempt_no)` — not a UUID, which would make every retry
   look new — and it is the **primary key** of the `actions` table. The database
   is the guarantee; the in-process check is only an optimisation, because a
   second worker has its own memory. At-least-once webhook delivery plus a
   retrying worker makes duplicates ordinary traffic, and a duplicate here debits
   a customer twice.
2. **Audit everything, including refusals.** A log containing only successes
   cannot answer "why did nothing happen to this customer".
3. **Distinguish transport failure from payment decline.** A 503 from the gateway
   is not "the customer did not pay". Conflating them corrupts the outcome data
   the scorer trains on, and only the former counts toward the circuit breaker.

**Gateway** (`execute/gateway.py`) — three implementations behind one protocol.
`MockGateway` is a deterministic simulator seeded per idempotency key, so outcomes
do not depend on batch ordering. `RazorpayTestGateway` makes real HTTP against
test mode and refuses to construct with a live key; its recovery path creates a
**payment link** rather than re-debiting a stored token. There is deliberately no
live implementation.

**Outbox** (`execute/outbox.py`) — the DLT constraint drove the design. Under
India's DLT regime a commercial SMS body must match a template already registered
against a registered sender header. So a model cannot rewrite copy: rendering is
deterministic substitution into a pre-registered template, and the renderer
refuses undeclared variables, unfilled placeholders, and length overflow rather
than downgrading to a warning. The category is pinned by the template, not chosen
at send time — otherwise quiet-hours rules would be gameable by labelling a
promotion "transactional".

`SimulatedOutbox` is the terminal sink. Nothing in this repo is wired to a
transport, and a test greps the module to keep it that way.

**Circuit breaker** — halts a batch whose own executions are mostly failing, after
a minimum sample so three unlucky failures at the start do not stop a run. It
guards against a broken adapter burning the entire contact budget one event at a
time.

---

## MEASURE

`measure/evaluate.py`. Treatment versus a randomised holdout control arm.

- **`incremental = (treatment_value_rate − control_value_rate) × treatment_exposed`.**
  Deliberately allowed to go negative. If the treated arm underperforms, that is
  the finding, and clamping at zero would be the dishonest choice.
- **`wasted = acted_spend × control_count_rate`** — the false-positive cost the
  track bar asks for. Control-arm evidence says a fraction of treated customers
  would have paid anyway; money spent contacting them bought nothing.
- **Two lift figures with two bootstrap intervals**, resampled *within* arm so
  each replicate preserves the original arm sizes. Pooling first would mix two
  populations and understate the variance. Per-payment lift is tight;
  value-weighted lift is wide, because the amount distribution is heavy-tailed.
- **Confidence intervals and p-values are withheld below a minimum sample** rather
  than printed. A CI computed from twelve events is not evidence, and printing one
  implies it is.
- **Per-class buckets carry an `underpowered` flag.** A per-class lift from a
  handful of control events is flagged rather than omitted, so the reader can see
  why to discount it.

---

## Data model

Twelve tables in `store/schema.py`, migrated forward-only.

| table | purpose |
|---|---|
| `events` | normalised failures, raw payload retained for replay against a newer taxonomy |
| `diagnoses` | class, retryability, source layer, confidence, model baseline |
| `decisions` | chosen action, arm, reason code, EV, and every candidate considered |
| `actions` | executions, keyed by idempotency key — the deduplication guarantee |
| `outcomes` | recovered or not, per arm, with attributed cost |
| `audit_log` | hash-chained; every row commits to its predecessor |
| `outbox` | rendered messages with DLT metadata; terminal |
| `contact_ledger` | customer-level contact history for frequency caps |
| `llm_cache` | persisted across runs, so a second demo costs nothing |
| `taxonomy_proposals` | LLM classifications awaiting human promotion |
| `downtimes` | known issuer/PSP outage windows |
| `runs` | batch metadata with the policy and taxonomy version in force |

SQLite is a deliberate choice. A reviewer clones the repo and runs one command;
requiring a Postgres cluster first is friction that costs more than it buys at
this scale. Concurrency needs are one writer plus readers, which WAL handles. The
DDL is plain enough to port if throughput ever demands it.

**The audit chain.** Each row's hash covers the previous row's hash plus its own
canonical payload, so editing or deleting a historical record invalidates
everything after it. The tip read and the insert share a transaction, so two
concurrent writers cannot fork the chain. Verification is exposed on the CLI, on
the admin API, and in the console, because an audit log nobody verifies is
decoration.

---

## The HTTP surface

Three trust zones in `src/arc/api.py`.

- **Unauthenticated:** `/healthz`, `/readyz` only. A load balancer cannot present
  a credential, so these carry no business data. `/healthz` deliberately does not
  touch the database — a health check that queries the DB reports unhealthy during
  a transient lock and gets the container killed mid-batch.
- **Webhook-signed:** `/webhooks/razorpay`. Returns 200 for anything durably
  accepted, including events it decided not to act on, because a non-2xx makes
  Razorpay retry. 401 on a bad signature; 200 with `accepted: false` on a signed
  but unparseable body, since that will never parse and retrying it forever helps
  nobody.
- **Bearer-authenticated:** everything under `/admin`, and `/metrics`. Metrics is
  behind the token because those series include recovered rupees, and an open
  metrics endpoint is a common way business figures leak.

`/readyz` reports each dependency separately, and the scorer and LLM are listed
but do **not** gate readiness — ARC is designed to run without either. Only the
database and a valid taxonomy are hard requirements.

The operator console is served unauthenticated because it contains no data: it is
a static shell that asks for the token and then calls the same JSON API any other
client would use. No framework, no CDN — a reviewer on a train gets a working
console, and a CDN script tag on a page holding an admin bearer token is a
supply-chain hole for no benefit.

---

## Decisions and their alternatives

**Uplift modelling as an S-learner** (action as a feature, score twice, subtract)
rather than a T-learner or a causal forest. One model to calibrate and monitor,
and the interaction the policy needs is exactly what a boosted tree captures. The
identifiability requirement is real, though: uplift is only recoverable if action
assignment was randomised in the training history, otherwise the estimate is
confounded with whatever the prior policy was targeting. `simulate/history.py`
assigns actions **uniformly at random** for that reason, and the docstring says so.
Against real production data the honest first step is an exploration period, not a
model trained on a logged policy.

**One shared feature module** rather than separate training and serving paths.
Feature skew is the most common silent failure in deployed models and the least
visible in a demo.

**Config over code for every contestable number.** `policy.yaml` carries the
margin rate, the caps, the priors, the annoyance costs, the compliance constants.
A reviewer who disagrees with 0.35 can change one line rather than reading the
policy engine.

**A `Defer` outcome as a first-class gate result** rather than block-or-allow.
Without it, half the compliance rules would silently destroy recoverable revenue.

**Hash-chained audit rather than an append-only file.** For a system that moves
money, "we have logs" is weaker than "we can prove the logs were not edited".

**No live gateway adapter.** A flag can be flipped; missing code cannot. A test
asserts none has been added.
