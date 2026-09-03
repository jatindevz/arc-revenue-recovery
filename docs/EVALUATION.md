# Evaluation

## The measurement problem

"We recovered ₹X" is not a claim you can check. Some of those payments would have
succeeded on the customer's own second attempt, and a recovery system that takes
credit for them looks effective while being worthless. Gross recovery is the number
that flatters; incremental recovery is the number that is true.

So ARC randomises. Every event is assigned to a **treatment** arm or a **holdout
control** arm before anything is scored, and the headline figure is the difference.

## Design

| | |
|---|---|
| unit of randomisation | the failure event |
| assignment | SHA-256 of `(event_id, salt)`, so a replay lands in the same arm |
| holdout share | 20%, configurable in `config/policy.yaml` |
| treatment | full pipeline — diagnose, score, gate, act |
| control | diagnosed and recorded, then `no_action` with reason `holdout_control` |
| primary outcome | recovered / not recovered within the batch horizon |
| primary metric | difference in recovery rate, reported both per-payment and value-weighted |
| interval | percentile bootstrap, 2,000 resamples, drawn **within** arm |
| test | two-proportion z-test via `math.erfc`, withheld below n=10 per arm |

Three properties are load-bearing and each has a test.

**Assignment happens before scoring.** A control-arm event returns from
`PolicyEngine.decide` before the scorer is touched. `test_policy.py` installs a
scorer that raises if consulted and asserts a control decision still completes. If
a control event could be influenced by a model output, even by being scored, the
holdout would stop estimating what would have happened without ARC.

**Assignment is deterministic.** Hash-based rather than `random()`, so the same
event lands in the same arm on every replay. A randomly-assigned arm would make the
measured lift unreplayable.

**Resampling is within arm.** Each bootstrap replicate draws
`len(treated)` from the treated arm and `len(control)` from the control arm,
preserving the original arm sizes. Pooling first would mix two populations and
understate the variance.

## Why two lift figures

They answer different questions and, at realistic batch sizes, they disagree.

- **Per-payment lift** asks "does intervening make a payment more likely to
  recover?" Its interval is tight.
- **Value-weighted lift** asks "how much money does that convert to?" Its interval
  is wide, because the amount distribution is heavy-tailed and one large recovery
  moves the total.

Reporting only the per-payment interval would overstate confidence in the rupee
figure. Reporting only the value interval would hide a real effect. Both are
printed with their intervals, and the console says in plain words that the rupee
number is a point estimate rather than a bound.

`test_measure.py::test_value_weighting_and_count_weighting_can_disagree` constructs
the case where one control-arm whale inverts the value-weighted verdict while the
per-payment verdict is unchanged, so the divergence is a tested property rather
than an observation.

## What the analysis is, precisely

**Intention-to-treat.** The denominator of the treatment arm is every event
assigned to it, including those the compliance gates then suppressed. That is the
conservative and correct framing: the question a merchant is asking is "what does
switching this system on get me?", and the answer has to include the events it
declined to act on.

A per-protocol figure — restricting to events actually acted on — would be higher
and would be the wrong number, because it selects on a post-assignment variable.
The `actions_taken` count is reported alongside so the difference is visible.

## The recoverability model

`HistGradientBoostingClassifier` (`max_depth=4`, `max_iter=180`,
`learning_rate=0.06`, `min_samples_leaf=25`, `l2_regularization=1.0`) wrapped in
`CalibratedClassifierCV(method="isotonic", cv=3)`. 49 features. Trained on a
**temporal** split, not a random one, so the test slice is strictly later than the
training slice and no future information leaks backwards.

```
n_train 4,200   n_test 1,800   split temporal
AUC       0.8107
Brier     0.1582
log loss  0.4798
base rate 0.2912 train / 0.3106 test
```

Calibration matters more than discrimination here, because expected value
multiplies the probability by rupees. A model that ranks correctly but is
systematically 20% high will spend 20% too much. So the reliability table is
reported, not just the AUC:

| predicted | n | mean predicted | observed | gap |
|---|---|---|---|---|
| 0.0–0.1 | 355 | 0.053 | 0.048 | −0.005 |
| 0.1–0.2 | 430 | 0.149 | 0.142 | −0.008 |
| 0.2–0.3 | 247 | 0.243 | 0.227 | −0.016 |
| 0.3–0.4 | 182 | 0.359 | 0.363 | +0.004 |
| 0.4–0.5 | 227 | 0.456 | 0.493 | +0.037 |
| 0.5–0.6 | 161 | 0.540 | 0.571 | +0.032 |
| **0.6–0.7** | **56** | **0.652** | **0.821** | **+0.169** |
| 0.7–0.8 | 65 | 0.757 | 0.692 | −0.065 |
| 0.8–0.9 | 52 | 0.860 | 0.808 | −0.052 |
| 0.9–1.0 | 25 | 0.941 | 0.880 | −0.061 |

**Read the bolded row as a real weakness, not a rounding artefact.** In the
0.6–0.7 bin the model predicts 0.65 and observes 0.82 — a 17-point gap. It is
under-confident where it should be most confident, on only 56 test events.

Two things follow. First, 78% of the test mass sits in the four bins below 0.5,
where gaps are under two points; the model is well calibrated where most of the
decisions are made. Second, the sparse high-probability bins are where an
uncalibrated model would cause the most damage, because those are the events worth
the most spend, and I would not ship this to production without either more
exploration data in that region or a conservative shrinkage toward the base rate
above 0.6.

Two guards limit the blast radius in the meantime. `predict_uplift` clamps uplift
at zero, so a miscalibration cannot produce a negative expected value that reads
as positive. And `RecoverabilityScorer.load` refuses a model whose stored feature
list differs from the current `FEATURE_NAMES`, so a feature change cannot silently
score against a stale model.

## Uplift, and why the training data is randomised

The policy consumes `P(recover | action) − P(recover | no action)`, not raw
probability. Absolute probability would send a nudge to every customer who was
going to pay anyway; only the increment is worth spending on.

Estimating it as an **S-learner** — action as a feature, score twice, subtract —
rather than a T-learner or a causal forest. One model to calibrate and monitor, and
the interaction the policy needs is exactly what a boosted tree captures.

This carries an identifiability requirement that is easy to miss. Uplift is only
recoverable if action assignment was **randomised** in the training history.
Train on a logged policy's data and the estimate is confounded with whatever that
policy was targeting: if the old system only nudged high-value customers, the model
learns "nudges work on high-value customers" when the truth may be "high-value
customers pay anyway".

`simulate/history.py` therefore assigns actions **uniformly at random** across the
training history, and the docstring states why. Against real production data the
honest first step is an exploration period — randomised or epsilon-greedy action
assignment for long enough to identify uplift — not a model trained on whatever the
previous dunning cron happened to do.

## The environment, stated plainly

With no Razorpay credentials the gateway is `MockGateway` and outcomes are drawn
from `SIM_RECOVERY` in `src/arc/execute/gateway.py`. Those probabilities are
**the environment**, not a model output; the scorer never sees them and has to
learn them from observed outcomes, which is what makes the holdout comparison
checkable against a known answer.

What is real in a simulated run: the LLM calls, all 18 compliance gates, the
idempotency guarantees, the audit chain, the message rendering, the cost
arithmetic, the statistics. What is not real: whether the money came back.

**A recovery figure from a demo run is a measurement of the policy against a
stated environment, not a claim about a real merchant portfolio.** The console and
the HTML report both carry that banner. Point ARC at real traffic and the same
arithmetic produces a real number, because the control arm supplies the
counterfactual either way.

## A representative run

400 events, live LLM, deterministic simulator, 20% holdout:

```
treatment / control                    322 / 78
control recovery (organic, by value)   11.54%
treatment recovery (by value)          36.37%

lift per payment                       +23.51%   95% CI [+14.31%, +32.10%]   p = 0.0001
lift in value-recovery                 +24.82%   95% CI [+10.73%, +37.26%]

gross recovered                        ₹342,727.04
INCREMENTAL recovered                  ₹233,934.07
intervention spend                     ₹85.30
wasted spend                           ₹10.94
net margin @ 35%                        ₹81,791.62
return on spend                        958.9x     (read the note below)
actions executed                       267
escalated to a human                   22

diagnosis via reason_exact             352  (88.0%)
diagnosis via llm (accepted)            26  ( 6.5%)
diagnosis via tuple_match               14  ( 3.5%)
diagnosis via llm (refused / abstained)  8  ( 2.0%)
llm calls / cache hits / errors        24 / 10 / 0
```

An earlier run of the same batch recorded one LLM transport failure, which degraded
cleanly: the event went to the human queue and the batch completed. That is designed
behaviour rather than a lucky outcome, and it is why the error counter is in the
report at all.

Note the gap between gross and incremental: roughly ₹109,000 of the gross figure
came back on its own. Only the incremental number is ARC's, and it is the one the
console shows in the highlighted card.

Both intervals exclude zero on this batch, which is the case where the two
weightings agree. They do not always — see below.

The suppression breakdown for the same run, which is the other half of the story:

```
holdout_control                        78    (by design)
blocked_dnc                            11
blocked_prenotification_required       10    (recurring debit; notify first)
deferred_quiet_hours                    4    (rescheduled, not dropped)
ev_below_floor                          2
blocked_no_sms_consent                  2
deferred_contact_cap_24h                2
blocked_no_whatsapp_consent             1
blocked_contact_cap_7d                  1
```

200 messages were rendered into the outbox, and **zero** non-transactional messages
are scheduled outside 10:00–21:00 IST. That invariant is asserted directly against
the outbox table by a test, not only against the function meant to enforce it —
because the first version of this system queued 64 service messages for 01:00 IST
while every gate reported compliant. See `docs/POSTMORTEM.md` §5.

Every template also resolves to exactly the action it is registered for on this run:
`prenotify_then_debit` produced 81 decisions and 81 mandate-notice messages, with no
substitutions. That correspondence is the check that caught a compliant decision
being queued with a payment-link body instead of a pre-debit notice
(`docs/POSTMORTEM.md` §6).

## On that ROI figure

Return on spend comes out around 880×, and it should be read as a statement about
the *cost structure* rather than a boast. An SMS costs about ₹0.25 and a gateway
retry costs about ₹0.50, while the amounts being recovered are ₹300 to ₹25,000. Of
course the ratio is enormous.

Which is exactly why cost is the wrong constraint to optimise against, and why the
expected-value function prices **annoyance** at ₹3 per SMS — twelve times the wire
cost. The binding constraints on a recovery programme are customer patience and
regulatory contact limits, not the messaging bill. A system that treated cost as
the constraint would send an SMS to every customer with a fractionally positive
uplift, and it would be right on the arithmetic and wrong on the outcome. `wasted
spend` exists to keep that visible: it is spend the control arm says bought
nothing.

## Does the AI earn its keep?

`arc compare` runs the same generated batch twice on an identical seed, in separate
databases so neither variant's attempt caps or contact ledger leak into the other's
run: once with the calibrated scorer and the LLM available, once with both removed.
400 events:

```
metric                              rules-only baseline    ARC (model + LLM)
incremental recovered                       ₹229,091.22          ₹236,504.85
lift in value-recovery rate                     +24.31%              +25.09%
intervention spend                               ₹86.45               ₹86.55
net margin                                   ₹80,095.48           ₹82,690.15
actions executed                                    271                  272
wasted spend                                     ₹11.08               ₹11.10
llm calls                                             0                   24
llm inference cost                                    —              ₹249.87

net margin attributable to the AI components: ₹2,594.67
less model inference cost:                    ₹249.87
net of inference:                             ₹2,344.80
human-review queue: 34 -> 18 events
```

**Read this as the deterministic core doing most of the work.** The rules-only
baseline already achieves +24.31% value lift, because the gates, the candidate map
and the configured priors carry it. The AI adds about 2.9% to net margin after
paying for its own inference, and cuts the events a human has to look at by 47%.

That is a much smaller claim than "AI recovered the money", and it is the true one.
The AI's contribution is a margin improvement plus a reduction in human toil, and
the human-queue number is arguably the more valuable of the two — 16 fewer events
someone has to triage per 400.

Inference cost is charged explicitly, using rates in `config/policy.yaml`, because
comparing a free intelligence against a paid one would be the flattering version of
this question rather than the useful one. At frontier-model rates the LLM costs
₹250 per 400 events; a smaller model would move that by an order of magnitude and
the task — picking one label from a closed enum — is not one that obviously needs a
frontier model.

### The AI delta is itself noisy

Worth stating because it undercuts a number I would otherwise be quoting as
precise. Two consecutive `compare` runs on the same seed gave AI deltas of
**₹4,536.95** and **₹2,594.67**.

The baseline was byte-identical across both runs (₹80,095.48), because it is fully
deterministic. The variance is entirely in the AI arm: the language model is not
reproducible even at temperature 0, so a classification can differ between runs,
which changes a failure class, which changes the candidate set, which changes the
action, which changes the simulated outcome.

Two consequences. The honest form of the claim is "a few percent of net margin",
not a point estimate — a single `compare` run over-states its own precision, and
properly bounding the AI delta needs the comparison repeated across seeds. And the
persistent LLM cache is doing more than saving money: it makes a *replayed* batch
reproducible, since a cached signature returns the same classification. A cold-cache
run and a warm-cache run are not the same experiment.


Stated deliberately, because a result with no failure condition is not a result.

1. **A control-arm recovery rate at or above the treatment arm.** The reported
   incremental figure is allowed to go negative and the code does not clamp it.
2. **A per-payment confidence interval spanning zero.** At 250 events it does not;
   at 60 it would, and the interval is printed either way.
3. **`arc compare` showing the rules-only baseline matching the full system.** That
   command exists to make the AI's contribution refutable, and it prints an explicit
   "ship the baseline" verdict when the delta is non-positive.
4. **Calibration drift in the bins that carry spend.** If the sub-0.5 bins started
   showing the kind of gap the 0.6–0.7 bin has, the EV arithmetic would be
   systematically wrong and the reported margin would be fiction.

## Known limits

- **The simulator's ground truth is my model of reality, not reality.** It encodes
  defensible structure — a transient gateway error usually clears, an expired card
  never does, liquidity declines depend on payday — but it is stipulated. The
  measurement machinery is what transfers to production; the numbers are not.
- **Per-class lift is mostly underpowered** at a few hundred events, and every such
  bucket is flagged `underpowered` in the output rather than quietly reported.
- **Outcomes resolve within the batch horizon.** A real deployment needs a longer
  attribution window and a rule for late organic recoveries, which would move some
  treatment-arm "successes" into the organic bucket and reduce the measured lift.
- **One merchant, one policy version.** No cross-merchant heterogeneity, no policy
  A/B beyond the on/off holdout.
- **No sequential-testing correction.** Repeatedly checking a running experiment
  inflates false positives; a production deployment needs alpha spending or a
  fixed horizon declared in advance.
