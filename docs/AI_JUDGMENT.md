# AI judgment

The judging criteria state plainly that overusing AI where a simple rule would do
is a negative signal. This document is the full account of where a model is used,
where one is deliberately absent, and how the question was settled empirically
rather than by assertion.

The short version: a language model runs in **two** places, a calibrated
statistical model runs in **one**, and there are **four** obvious-looking places
where I decided against a model and can say why.

---

## Where a language model is load-bearing

### 1. Classifying an error signature the rulebook has never seen

`src/arc/diagnose/llm_fallback.py`

Deterministic layers resolve the large majority of a batch. What reaches the model
is text like this, from the mandate-return feed:

```
ARN 09 refer to remitter branch, funds position unclear at debit time
UMRN not present in destination CBS mandate master
RC U69 execution outside permitted debit window for this UMRN
ARN 23 destination account marked dormant per CBS flag
```

These do not come from Razorpay's payment error enum. They originate at the
sponsor bank and travel back through NPCI on the NACH / e-mandate / UPI AutoPay
return feed, so their codes sit outside the payments taxonomy by construction, and
the reason text is whatever the destination bank's core system wrote — free-form,
bank-specific, and not something you can pre-write a regex for without having seen
it first. Writing one pattern per sponsor-bank phrasing is a treadmill; a model
generalises.

**On a live 250-event batch against `claude-opus-5`:** 222 events resolved by
exact reason, 9 by tuple match, 13 accepted from the model, 4 refused for low
confidence, 2 abstentions. 15 model calls, 5 cache hits, 1 transport error that
degraded cleanly.

The model's freedom is deliberately tiny.

| constraint | why |
|---|---|
| output must be a member of the existing `FailureClass` enum | an invented label has no candidate actions and no gates written for it |
| `retryability` comes from a table in source control, never from the model | the model may say "this is an expired card"; it may not say "and therefore it is safe to auto-retry", because that conclusion decides whether money moves |
| below a 0.60 confidence floor the verdict is discarded | the failure mode of guessing is hammering a customer whose card was reported stolen |
| accepted confidence is capped at 0.85, below the deterministic layers | a model verdict must never outrank a matched rule |
| the prompt carries no PII | error metadata is sufficient to classify an error string; a phone number would be sent to a third party for no benefit |
| an accepted verdict is written to `taxonomy_proposals`, not to `taxonomy.yaml` | config that gates money movement changes by reviewed commit, not by model output |

That last row is the part I would defend hardest, because it inverts the usual
relationship. **The model's job is to make itself redundant.** Each classification
becomes a proposal a human can promote into a deterministic rule; once promoted,
layer 1 fires and the model is never consulted for that signature again. The LLM
is the mechanism by which the rulebook grows, not a permanent runtime dependency.

Here is what it actually produced, live:

| signature | proposed class | confidence | the model's stated reasoning |
|---|---|---|---|
| `nach_return_umrn_unregistered` | `mandate_invalid` | 0.93 | UMRN unregistered at destination bank mandate master; mandate itself invalid, not funds or config |
| `nach_return_arn_02` | `mandate_invalid` | 0.87 | payer withdrew mandate authorisation, so mandate no longer valid for recurring debit |
| `emandate_dest_bank_offline` | `issuer_or_psp_down` | 0.89 | destination bank CBS unresponsive before cut-off; no debit posted, mandate itself valid |
| `nach_return_arn_23` | `instrument_blocked` | 0.72 | account dormant, debits blocked; mandate valid, so instrument-level block, not mandate issue |
| `upi_autopay_rc_u69` | `mandate_invalid` | 0.60 | debit attempted outside UMRN's permitted window |
| `nach_return_arn_09` | `issuer_declined_soft` | 0.60 | refer-to-remitter is a retriable bank return; funds position unstated, so not definitively insufficient funds |

Two of those are worth reading closely.

The ARN 23 answer draws a distinction I did not prompt for: a dormant account is
an *instrument* problem while the mandate itself remains valid, which routes to
"get the customer to fix the account" rather than "the mandate is dead". That is
the correct operational call and it is not obvious.

The U69 answer is, I think, **wrong**. Debiting outside the permitted window is a
scheduling problem, not an invalid mandate — the right class is closer to "retry
inside the window". And the model's confidence was 0.60, exactly at the floor.
This is the case for the human-approval step existing: the system's response to a
weak answer is to file it for review, not to act on it. A reviewer would reject
that proposal and hand-write a rule.

### 2. Reading inbound customer replies

`src/arc/llm/reply_parser.py`

A customer who receives a recovery SMS replies like this:

```
bhai kal salary aayegi tab kar dunga
already paid kar diya hai check karo
mujhe ye nahi chahiye band karo
paise cut gaye but order nahi aaya
```

Four different required responses: schedule a retry for tomorrow; stop and
reconcile; opt out permanently; escalate to a human dispute queue. There is no
schema and no realistic regex set — the text is transliterated, code-mixed,
unpunctuated and endlessly varied. This is the shape of problem a language model
is genuinely good at.

Three constraints:

**Opt-out is decided by rule and the rule wins outright.** `detect_optout` runs
first over an English / Hinglish / Devanagari pattern list. If it fires, the model
is not consulted at all. Honouring a withdrawal of consent is a regulatory
obligation, so it cannot be contingent on a provider being reachable, in budget,
or correct.

That pattern list is deliberately **over**-inclusive, which is the opposite of how
the error taxonomy is tuned, because the errors are not symmetric: stopping
contact with someone who did not quite ask costs one recovery, while missing a
genuine opt-out is a regulatory breach and a complaint. When in doubt, stop.
(Writing the tests for this found a real gap — "mujhe message nahi chahiye"
matched nothing. Fixed, and the asymmetry is now stated in the source.)

**Dates are re-derived locally.** The model returns a relative offset in days;
ARC computes the date, bounded at 30 days. Asking a model for an absolute date
invites a wrong year, and a promise date schedules a real debit. A promise with no
usable offset is downgraded to human review rather than silently defaulted to
"tomorrow".

**Low confidence routes to a human, not to a default.** "Unclear" is a valid and
common answer. The failure mode of guessing is debiting someone who was disputing
a charge.

### 3. Estimating recovery probability

`src/arc/diagnose/train.py` — this is machine learning rather than a language
model, and it is the right tool because the question is numeric and the answer
must be **calibrated**. Expected value multiplies a probability by rupees, so a
model that ranks correctly but is systematically 20% high spends 20% too much.
That is why the estimator is wrapped in isotonic calibration and reported with a
Brier score and a reliability table, not just an AUC.

---

## Where a model is deliberately absent

### The decision itself

The choice of action is arithmetic:

```
EV = uplift × amount × margin − channel_cost − annoyance_cost
argmax over candidates that passed every gate
```

An LLM asked "should I retry this payment?" would be less accurate than the
comparison, unauditable, non-deterministic, slower, and impossible to unit test.
Worse, it would put a model inside the money path — the exact thing the compliance
gates exist to prevent. Every input to that arithmetic is a number I can print,
and the console prints all of them.

### Message copy

This is the most interesting one, because it looks like the perfect LLM use case
and it is actually **illegal**.

Under India's DLT regime a commercial SMS must match a template already registered
against a registered sender header. A model that rewrote copy per customer would
produce a message that fails template matching and gets the sender header
suspended. So personalisation happens by variable substitution into a
pre-registered template, and the only genuine choice is *which registered variant
to use*.

That constraint is the reason the outbox is fully deterministic, and the renderer
refuses undeclared variables, unfilled placeholders and length overflow rather
than downgrading to a warning. It is also the clearest illustration of the general
point: the compliance environment, not the model's capability, decides where a
model is allowed to run.

### Language selection

Two registered variants, one input. An LLM call here would add latency and cost to
an `if`. I am noting it explicitly because resisting the urge to use AI in the
obvious-looking place is the same judgment as using it in the right one.

### Retryability

Covered above, but it bears repeating as its own decision. `CLASS_TO_RETRYABILITY`
is a dictionary in source control with a test asserting every class is mapped.
Whether a failure class is safe to auto-retry is a policy question owned by
engineering. Letting a model answer it would mean a prompt change could authorise
new categories of debit.

---

## Settling it empirically

"We used AI" is not evidence. `arc compare` runs the same generated batch twice on
an identical seed — once with the calibrated scorer and the LLM available, once
with both removed so the policy falls back to configured priors and unmatched
errors go straight to the exception queue — and prints the difference in net
margin, in separate databases so neither variant's attempt caps or contact ledger
leak into the other's run.

If the deterministic baseline performed as well, the correct engineering answer
would be to ship the baseline, and this is the command that settles it rather than
arguing about it. It prints `-> On this batch the AI did NOT pay for itself. Ship
the baseline.` when that is the finding.

---

## Cost discipline

The LLM is behind a transport (`llm/client.py`) with:

- a **hard per-batch call budget**, enforced in-process, because one malformed
  fixture file otherwise becomes an unbounded bill;
- a **persistent SQLite cache** keyed on prompt content, so the same unrecognised
  error string across hundreds of events costs one call and a reviewer's second
  `make demo` costs nothing. This matters more than usual with the configured
  endpoint, which prepends a large fixed system prefix — roughly 7,000 tokens per
  call regardless of how short the actual question is;
- **`None` on every failure**, never an exception. A provider outage must not stop
  a recovery run. A batch that would have recovered money should not be lost to a
  503 from a model API.

`StubLLMClient` returns `None` from every call and is used across the test suite,
which means the suite proves the pipeline is correct with the model absent — the
state it will be in during any provider incident.

---

## Summary

| place | mechanism | why |
|---|---|---|
| unmapped error signature | LLM, closed enum, floor, human approval | unbounded natural-language tail |
| inbound reply intent | LLM, rule-first opt-out, local date derivation | code-mixed free text |
| recovery probability | calibrated gradient boosting | numeric, must be calibrated |
| action choice | arithmetic | auditable, testable, deterministic |
| message copy | pre-registered templates | DLT makes rewriting unlawful |
| language choice | rule | two variants, one input |
| retryability | code table | decides whether money moves |
| does the AI earn its keep | `arc compare` | measured, not asserted |
