# ARC — Autonomous Recovery Controller

For a code-first walkthrough of the complete event path, data model, commands,
configuration, and recommended reading order, see
[docs/PROJECT_GUIDE.md](docs/PROJECT_GUIDE.md).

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

```bash
git clone https://github.com/jatindevz/arc-revenue-recovery.git
cd arc-revenue-recovery
make demo
```

No credentials. `make setup` needs the network to install six pinned
dependencies; after that nothing in the default path makes an outbound call.
Python 3.11 or newer.

`make demo` creates a virtualenv, fits the recoverability model on a temporal
split of 6,000 simulated events, runs a 600-event recovery batch, and prints the
evaluation. Roughly two minutes, most of it pip. Then:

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

The admin surface refuses to start without that token, because it can trigger a
batch. There is no default value and no way to disable the check. If you also set
`ARC_ADMIN_TOKEN` in `.env`, note that an exported shell variable wins — `.env`
only fills in keys the environment has not already set — so pick one place and
stay there, or the console will reject a token that looks right.

Or with Docker:

```bash
ARC_ADMIN_TOKEN=$(openssl rand -hex 16) docker compose up --build
```

To raise fidelity, copy `.env.example` to `.env` and add an LLM key
(`gemini` and `groq` have free tiers) and/or a Razorpay **test-mode** key. With
neither, the LLM layer falls back to a deterministic stub and the gateway to a
simulator, and every command above still works. A live `rzp_live_` key is
rejected at startup.

With a `rzp_test_` key configured the gateway chip in the console turns green and
reads `razorpay_test`: payment links are created by real HTTP against Razorpay's
API, with adaptive pacing because Razorpay throttles and publishes no rate-limit
headers. No money can move — live keys are refused, and the recovery path creates
a payment link rather than re-debiting a stored token.

Other entry points: `make test` (231 tests), `make compare` (does the AI earn its
keep?), `make ingest FILE=…` (run it over a real payments export),
`make replay ID=pay_...` (reconstruct one past decision),
`make verify` (recompute the audit chain), `make doctor` (what is configured).

### Or run it on real data

```bash
make ingest FILE=data/samples/razorpay_payments_export.csv
```

Point it at a Razorpay dashboard export (`.csv`) or captured webhook bodies
(`.jsonl`) and the same pipeline runs over real failures. Email addresses and
notes are dropped at the boundary; phone numbers are stored only as a SHA-256
digest. Rows with no error detail resolve to `no_error_signal` and go to a human
rather than being handed to a model to guess at.

That command deliberately prints **no lift figure**. On real data the outcome is
not known at decision time — it arrives days later as its own webhook — so a lift
number there would mean inventing outcomes. It reports what is known: the
diagnosis breakdown by layer, what was chosen, what was suppressed and by which
rule, the arm split, and committed spend. `docs/DATASET.md` explains why the
default environment is synthetic and what would have to be true to replace it.

---

## Verify it yourself

Every claim on this page is checkable from a clean clone. These are the checks,
in the order worth running them.

**1. The test suite.** 231 tests, no network, no credentials.

```bash
make test
```

The interesting ones are adversarial rather than confirmatory:
`tests/test_policy.py` injects a scorer that raises on call to prove the control
arm is never scored, and a scorer that returns 0.99 uplift to prove a high score
still cannot unlock a debit that the pre-notification rule forbids.
`tests/test_gates.py` asserts one specific reason code per gate, plus two
structural tests that fail if a gate is ever added without a reason code or if
evaluation starts short-circuiting.

An autouse fixture patches `httpx` to raise, so the suite physically cannot reach
a payment API. That guard exists because it was once needed: fixtures cleared
credentials with `monkeypatch.delenv`, but `load_dotenv` fills a key only when it
is *absent* from the environment — so deleting the variable invited `.env` to
supply a real one, and the tests quietly started calling Razorpay. See
`docs/POSTMORTEM.md` §12.

**2. The audit chain is not decorative.**

```bash
make verify
```

Recomputes every hash from the genesis entry. Then break it deliberately and
watch it fail:

```bash
sqlite3 data/runs/arc.db "UPDATE audit_log SET payload='{\"tampered\":true}' WHERE seq=5;"
make verify                 # -> chain BROKEN — seq=5 row_hash mismatch (content altered)
make clean && make run      # restore a good chain
```

**3. The compliance claim, checked against the artifact rather than the code.**
Non-transactional messages must fall inside 10:00–21:00 IST. The outbox stores
UTC, so the window is 04:30–15:30 UTC:

```bash
sqlite3 data/runs/arc.db \
  "SELECT count(*) FROM outbox
    WHERE category != 'transactional'
      AND (time(send_after) < '04:30:00' OR time(send_after) >= '15:30:00');"
```

Expected: `0`. This check is here because it once returned 64 — see
`docs/POSTMORTEM.md` §5. The gates were evaluated at decision time and the send
was scheduled for later, so every gate reported compliant while the message was
queued for 01:00 IST. Reading the code would not have caught it.

**4. It cannot move real money.** The guard is the absence of the capability, not
a flag:

```bash
grep -rn "rzp_live" src/                     # 4 hits, all of them the refusal path
git grep -riE "twilio|gupshup|msg91" -- src/ # nothing: no transport exists
make doctor                                  # what is actually wired
```

The four `rzp_live` hits are the prefix check, the gateway constructor's second
refusal, and two strings explaining them. `tests/test_credentials.py` fails if
anyone adds a live gateway adapter, and `tests/test_messaging.py` fails if a
provider name ever appears in the send path.

**5. One decision, end to end.** Pick any event id from the console or the
report and reconstruct it:

```bash
make replay ID=pay_...
```

Prints the diagnosis and which of the five layers produced it, every candidate
action with its expected value, which gates fired on each, why the winner won,
and the exact message body with the DLT template and header that authorised it.

**6. The AI's own cost/benefit.**

```bash
make compare
```

Same batch, same seed, run twice: once with the model and LLM, once with both
removed. Prints the margin difference with inference cost charged against it.
Run it twice — the baseline is byte-identical and the AI delta moves by a few
hundred rupees, which is itself the finding: the LLM is not reproducible at
temperature 0, so the honest claim is "a few percent", not a point estimate.

**7. The HTTP surface, without the console.**

```bash
export ARC_ADMIN_TOKEN=$(openssl rand -hex 16)
make serve &

curl -s localhost:8080/healthz                                   # no auth, no DB
curl -s -o /dev/null -w '%{http_code}\n' localhost:8080/admin/summary   # 401
curl -s -H "Authorization: Bearer $ARC_ADMIN_TOKEN" localhost:8080/admin/summary
curl -s -X POST -H "Authorization: Bearer $ARC_ADMIN_TOKEN" \
     -H 'content-type: application/json' -d '{"events":200}' \
     localhost:8080/admin/batch
```

An unsigned or wrongly-signed webhook is rejected before the body is parsed:

```bash
curl -s -o /dev/null -w '%{http_code}\n' -X POST localhost:8080/webhooks/razorpay \
     -H 'X-Razorpay-Signature: forged' -d '{"event":"payment.failed"}'   # 401
```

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
             19 compliance and stopping gates ── Allow · Block · Defer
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

**Your numbers will differ, and here is why.** `make demo` runs 600 events with
no LLM key, which is the configuration a reviewer gets by default. On a clean
clone that produces `+19.6%` lift per payment and `+12.25%` in value-recovery
rather than the figures above — lower, because with no LLM configured the
sponsor-bank return codes that the deterministic layers cannot parse are
diagnosed as `llm_unavailable` and routed to a human instead of being acted on.
54 of 600 events took that path. That gap is the LLM layer's contribution, and it
is visible in the run output as `diagnosis via llm_unavailable`. Add a free
Gemini or Groq key to `.env` and it closes.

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
  identifying goes into an LLM prompt. When you ingest a real export, email
  addresses and free-text notes are dropped at the boundary rather than stored and
  forgotten about.
- **Both authenticated surfaces are throttled.** A signed webhook replayed at line
  rate cannot cause a second action — the derived idempotency key and its unique
  index prevent that — but it can cause unbounded *work*, because every delivery is
  parsed, diagnosed, scored and written to the audit chain before the duplicate is
  recognised. And a single static admin token, which is what this ships with, needs
  something between a leak and someone enumerating every customer record at line
  rate. Liveness probes are exempt in code, so the limiter cannot cause the outage
  it exists to prevent.

---

## Documentation

| | |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | stage-by-stage walkthrough, data model, the decisions and their alternatives |
| [docs/DATASET.md](docs/DATASET.md) | what the data is, every ground-truth constant and whether it is sourced or assumed, and how to run it on real data |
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
tests/          231 tests
```
