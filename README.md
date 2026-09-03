# ARC — Autonomous Recovery Controller

**Razorpay AI Buildathon · Track 03, AI Revenue Recovery**

Failed payments and failed recurring debits are recoverable revenue that mostly
goes uncollected because nobody can say which failures are worth chasing, with
what, when, and within which rules. ARC ingests failed payments, diagnoses the
root cause, chooses an intervention by expected-value arithmetic, executes it
once under hard compliance gates, and measures **incremental** money recovered
against a randomised holdout control group.

The track bar is *"don't just identify the problem — show measured money
recovered across a batch, with compliant escalation, stopping rules, and an audit
trail."* Those four clauses map onto four things in this repo, and each is
checkable:

| The bar says | Where it is | How you check it |
|---|---|---|
| measured money recovered | `src/arc/measure/evaluate.py` | 20% of every batch is a randomised holdout; the headline figure is treatment minus control, with a bootstrap CI |
| compliant escalation | `src/arc/decide/constraints.py` | 19 gates run before any expected-value arithmetic and cannot be outvoted by a score |
| stopping rules | `config/policy.yaml` | attempt caps, spend caps, contact-frequency caps, staleness abandonment, a circuit breaker, a kill switch |
| audit trail | `src/arc/store/schema.py` | hash-chained log; `make verify` recomputes it from the genesis hash |

---

## Run it

No credentials needed. No network needed.

```bash
make demo
```

That creates a virtualenv, fits the recoverability model on a temporal split,
runs a 600-event recovery batch, and prints the evaluation. Then:

```bash
export ARC_ADMIN_TOKEN=$(openssl rand -hex 16)
make serve
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080), paste the token, and click
**Run batch**. The console shows the incremental-recovery figures, every action
chosen and every action suppressed with its reason code, the rendered messages
with the DLT metadata that authorised them, the LLM proposals waiting for a human
to promote them into the rulebook, and a per-event decision trace listing every
candidate action with its expected value and the gates that fired.

Or with Docker:

```bash
ARC_ADMIN_TOKEN=$(openssl rand -hex 16) docker compose up --build
```

Other entry points: `make test` (168 tests), `make compare` (does the AI earn its
keep?), `make replay ID=pay_...` (reconstruct one past decision),
`make verify` (recompute the audit chain), `make doctor` (what is configured).

---

## What it does, in the order it does it

```
                    payment.failed webhook                mandate-return feed
                    (HMAC over raw body)                  (NACH / e-mandate / UPI AutoPay)
                              │                                     │
                              └──────────────┬──────────────────────┘
                                             ▼
  DETECT     normalize to one event shape · integer paise · hash the phone number
                                             ▼
  DIAGNOSE   layer 1  exact error.reason            ─┐
             layer 2  (code, source, step) tuple     │ deterministic
             layer 3  description regex             ─┘
             layer 4  LLM, closed enum, confidence floor, retryability from a code table
             layer 5  no match → human review. Never a silent guess.
                                             ▼
             calibrated model → P(recover | action) − P(recover | no action)
                                             ▼
  DECIDE     randomise into treatment / holdout ── control? stop here, record why
             18 compliance and stopping gates ── Allow · Block · Defer
             EV = uplift × amount × margin − channel cost − annoyance cost
             argmax over permitted candidates, all candidates recorded
                                             ▼
  EXECUTE    derived idempotency key, unique in the database
             gateway retry (simulator or Razorpay test mode)
             or a message rendered from a pre-registered DLT template
                                             ▼
  MEASURE    treatment vs control · value-weighted and per-payment lift
             incremental rupees · wasted spend · net margin at contribution
```

Every stage writes to a hash-chained audit log, including every refusal.

---

## Where AI is load-bearing, and where it deliberately is not

The judging criteria say overusing AI where a simple rule would do is a negative
signal. That constraint shaped the architecture, so here is the full account.

**A model is used in exactly three places.**

1. **Classifying an error signature the rulebook has never seen.**
   Deterministic layers resolve the large majority of a batch. What reaches the
   model is text like *"ARN 09 refer to remitter branch, funds position unclear at
   debit time"* — sponsor-bank return text from the NACH feed, which is
   free-form, bank-specific, and not something you can pre-write a regex for
   without having seen it first. The model picks one label from the existing
   closed enum. It cannot invent a label, it cannot set retryability, and below a
   confidence floor its answer is discarded and the event goes to a human.

2. **Reading inbound customer replies.** *"bhai kal salary aayegi tab kar dunga"*
   needs a different response from *"paise cut gaye but order nahi aaya"*.
   Transliterated, code-mixed, unpunctuated Hinglish is the shape of problem a
   language model is genuinely good at. Opt-out detection still runs by rule
   first and wins outright, because honouring a withdrawal of consent cannot
   depend on a provider being reachable.

3. **Estimating recovery probability** — a gradient-boosted model with isotonic
   calibration, which is machine learning rather than a language model, and is
   the right tool because the question is numeric and the answer must be
   calibrated: expected value multiplies a probability by rupees.

**A model is deliberately absent from four places it would be easy to put one.**

- *The decision.* Action choice is arithmetic over a probability and a cost. An
  LLM asked "should I retry this?" would be less accurate, unauditable, and
  slower than a comparison.
- *Message copy.* Under India's DLT regime the body of a commercial SMS must
  match a template already registered against a registered sender header. A
  model rewriting copy would produce an unsendable message. Rendering is
  deterministic substitution; the only choice is which registered variant to use.
- *Language selection.* Two variants, one input. A model call here would add
  latency and cost to an `if`.
- *Retryability.* The model may say "this is an expired card". It may not say
  "and therefore it is safe to auto-retry", because that conclusion decides
  whether money moves. It comes from a table in source control with tests.

`make compare` runs the same batch twice on the same seed, once with the model
and the LLM available and once with both removed, and prints the difference in
net margin. If the AI does not pay for itself, that command says so.

---

## What a run actually reports

400 events, live LLM, deterministic simulator, 20% randomised holdout:

```
treatment / control                    322 / 78
control recovery (organic, by value)   11.54%      <- what happens with no ARC
treatment recovery (by value)          36.37%

lift per payment                       +23.51%   95% CI [+14.31%, +32.10%]   p = 0.0001
lift in value-recovery                 +24.82%   95% CI [+10.73%, +37.26%]

gross recovered                        ₹342,727.04  <- the flattering number
INCREMENTAL recovered                  ₹233,934.07  <- the true one
wasted spend                           ₹10.94       <- spent on people who'd have paid
net margin @ 35% contribution           ₹81,791.62
escalated to a human                   22           <- no silent guesses

diagnosis via deterministic rules      366  (91.5%)
diagnosis via the LLM, accepted         26  ( 6.5%)
diagnosis via the LLM, refused           8  ( 2.0%)
llm calls / cache hits / errors        24 / 10 / 0
```

Roughly ₹109,000 of that gross figure came back on its own. ARC does not claim it.

And `make compare`, which runs the same batch with and without the AI:

```
                            rules-only baseline    ARC (model + LLM)
net margin                           ₹80,095.48           ₹82,690.15
human-review queue                           34                   18
llm inference cost                            —              ₹249.87

net margin attributable to the AI, net of inference:  ₹2,344.80
```

**The deterministic core does most of the work.** The AI adds a few percent of
margin and roughly halves the events a human has to triage. That is a smaller
claim than "AI recovered the money" and it is the one the numbers support.

---

## Honest framing of the numbers

The default environment is a **simulator**. With no Razorpay credentials the
gateway is deterministic and payment outcomes are drawn from ground-truth
probabilities stated in `src/arc/execute/gateway.py` — which the scorer never
sees and has to learn from observed outcomes. The LLM calls are real, every
compliance gate is real, the audit chain is real. Only the money is not.

So a recovery figure from a demo run is **a measurement of the policy against a
stated environment, not a claim about a real merchant portfolio.** The reason the
holdout arm exists is that it makes the claim falsifiable in either setting: run
this against real traffic and the same arithmetic yields a real number, because
the control arm supplies the counterfactual.

Two lift figures are reported, not one. The per-payment lift has a tight
confidence interval. The value-weighted lift has a wider one, because the amount
distribution is heavy-tailed and a single large recovery moves the total. Both
are printed with their intervals. `docs/EVALUATION.md` sets out the design, the
model's calibration table including the bin where it is visibly miscalibrated, and
what would falsify the result.

---

## Safety posture

This is a public repository that a reviewer will clone and run, which sets the
security bar.

- **A live Razorpay key aborts startup.** Not a warning — `LiveKeyRefused`, at
  load time and again in the gateway constructor. There is no live gateway
  adapter anywhere in this repo, and a test asserts that none has been added. The
  strongest form of "it cannot move real money" is the absence of the code that
  would.
- **The gateway's recovery path creates a payment link rather than re-debiting a
  stored token,** even in test mode. Silently re-charging a saved instrument is a
  capability that should not exist in a public demo.
- **The admin API refuses to bind without `ARC_ADMIN_TOKEN`,** and the webhook
  endpoint rejects every request when no secret is configured rather than
  accepting everything. `/metrics` is behind the token too, because it carries
  revenue figures.
- **No message reaches a transport.** There is no SMS, WhatsApp or voice provider
  in the dependency list. Compliance is enforced *before* the boundary, and the
  outbox is a terminal sink you can read.
- **No real customer data.** Fixtures are synthetic. Phone numbers are stored as
  SHA-256 digests, so a leaked database yields nothing contactable, and nothing
  identifying goes into an LLM prompt.

---

## Documentation

| | |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | stage-by-stage walkthrough, data model, the decisions and their alternatives |
| [docs/AI_JUDGMENT.md](docs/AI_JUDGMENT.md) | every place a model is and is not used, with the reasoning |
| [docs/COMPLIANCE.md](docs/COMPLIANCE.md) | each gate, the rule it encodes, and how well-sourced that rule is |
| [docs/EVALUATION.md](docs/EVALUATION.md) | experiment design, model calibration, what would falsify the result |
| [docs/POSTMORTEM.md](docs/POSTMORTEM.md) | what broke while building this, including the bug that failed all 600 events |
| [docs/PITCH.md](docs/PITCH.md) | the five-minute script and the panel questions expected |

---

## Layout

```
config/         policy.yaml · taxonomy.yaml · templates.yaml — every contestable number
src/arc/
  detect/       webhook HMAC, normalisation
  diagnose/     taxonomy layers, LLM fallback, features, scorer, training
  decide/       compliance gates, expected-value policy engine, time windows
  execute/      gateway port, outbox, idempotent executor, circuit breaker
  measure/      holdout evaluation, bootstrap CI, reporting
  llm/          transport with budget + cache, reply parser
  simulate/     event generator, randomised-exploration history
  store/        schema, migrations, hash-chained audit log
  api.py        HTTP service        console.py  operator console      cli.py  commands
tests/          168 tests
```
