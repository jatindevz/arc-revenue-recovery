# The pitch

Five minutes. The structure below is what I would actually say, with the reasoning
behind each choice, followed by the questions I expect and the answers I would give.

---

## The script

### 0:00 — The problem, stated as money

> Every merchant on Razorpay loses revenue to failed payments they never chase, and
> to recurring mandate debits that bounce and quietly kill a subscription. The
> reason isn't that nobody knows recovery works. It's that nobody can answer four
> questions at once: which failures are worth chasing, with what, when, and within
> which rules. Get any one wrong and you're either leaving money on the table or
> spamming customers into unsubscribing.
>
> And there's a fifth question that makes the other four hard to take seriously:
> how would you know it worked? Because a lot of what a recovery system "recovers"
> would have come back on its own.

**Why open here.** Problem taste is a judged axis, and the sharpest version of
this problem is not "payments fail" — everyone knows that. It is that recovery is
*unfalsifiable* by default, so the industry runs on gross-recovery numbers that
are structurally inflated.

### 0:45 — What ARC is

> ARC is an autonomous recovery controller. A failed payment comes in. It diagnoses
> the root cause, decides what to do by expected-value arithmetic, executes it once
> under hard compliance gates, and measures what it actually recovered against a
> randomised holdout control group.
>
> That last part is the one I'd start with, because it constrains everything else.

**Why.** Leading with the measurement discipline rather than the AI signals what
kind of engineer built this.

### 1:00 — The holdout, on screen

Show the console. Point at two numbers side by side.

> Twenty percent of every batch is randomly held out and gets nothing. That arm
> recovered 9.8% by value on its own. The treated arm recovered 31.5%. The
> difference is mine — about ₹1.4 lakh on this batch, against a gross figure of
> ₹2.07 lakh. So roughly ₹65,000 of what a normal dashboard would call "recovered"
> came back without me, and I'm not counting it.
>
> The arm assignment is a hash of the event id, so it's reproducible — you can
> replay this batch and get the same split. And a control event returns from the
> decision engine *before* the model is ever consulted, because if a control event
> could be influenced by a model output the holdout would stop measuring anything.

**Why this order.** The gross-versus-incremental gap is the single most persuasive
thing in the build, and it is persuasive because it is *self-deprecating*: I am
showing a number I chose not to claim.

### 1:45 — Where AI is, and where it deliberely is not

> The criteria say overusing AI is a negative signal, so let me be precise.
>
> A language model runs in two places. One: classifying error signatures my rulebook
> has never seen. On this batch the deterministic layers resolved 92% of events —
> exact error reason, then a code-source-step tuple, then a description regex. What
> reached the model was text like *"ARN 09 refer to remitter branch, funds position
> unclear at debit time."* That's sponsor-bank return text off the NACH feed. It
> isn't in Razorpay's error enum, it's whatever twelve different banks' core systems
> decided to write, and you cannot pre-write a regex for it.
>
> Two: reading customer replies. *"bhai kal salary aayegi tab kar dunga"* versus
> *"paise cut gaye but order nahi aaya"* need completely different responses.
> Code-mixed unpunctuated Hinglish is what a language model is actually for.
>
> Now the places I *didn't* put one.

Show the decision trace on one event.

> The decision itself is arithmetic. Uplift times amount times margin, minus channel
> cost, minus a price on annoying the customer. Every candidate is scored and
> recorded, including the ones a gate blocked. An LLM asked "should I retry this?"
> would be less accurate, slower, and unauditable.
>
> Message copy is the interesting one, because it looks like the perfect LLM use
> case and it's actually illegal. Under India's DLT rules a commercial SMS has to
> match a template already registered against a registered header. A model
> rewriting copy produces a message that fails template matching and gets your
> sender header suspended. So rendering is deterministic substitution, and the only
> choice is which registered variant to use.
>
> And language selection is an `if`. Two variants, one input. I'm mentioning it
> because not using AI in the obvious place is the same judgment as using it in the
> right one.

**Why include the negative list.** The AI-judgment axis is easier to score from
absences than presences, and most submissions will only show presences.

### 3:00 — Compliance as gates, not as prose

Show the suppression reason codes.

> Nineteen gates, and they run *before* the expected-value arithmetic. That ordering
> is the whole point — if a high predicted uplift could override a quiet-hours rule
> or an attempt cap, the model would be setting regulatory policy.
>
> RBI e-mandate pre-debit notification means the answer to a failed mandate debit is
> never an immediate silent re-debit. The AFA ceiling means above ₹15,000 a
> recurring debit needs the customer to re-authenticate, so a silent retry isn't
> available and the system routes to an authenticated link instead. TRAI's
> quiet-hour rules apply to promotional traffic but not to transactional, and the
> category is pinned by the template rather than chosen by the code — otherwise
> you could label a promotion "transactional" and send it at 3am.
>
> And gates can *defer*, not just block. A time-restricted message at 3am is early,
> not forbidden. Blocking it would throw away recoverable revenue and look
> identical in the metrics to a policy that's working.

**Why "defer" gets its own sentence.** It is the detail that shows the compliance
layer was designed by someone thinking about revenue, not just about not getting
fined.

### 4:00 — What broke

> Two things worth telling you.
>
> First: I was given a live Razorpay key and refused to wire it in. This is a public
> repo — the first reviewer to run `make demo` would have moved real money out of a
> real account. So a live key aborts startup, there's no live gateway adapter
> anywhere in the repo, and there's a test that fails if someone adds one. A flag
> can be flipped; missing code can't be.
>
> Second, and this is the one I'd actually want to talk about. My first full batch
> failed on all 600 events — I'd used `**obj.__dict__` on frozen slotted
> dataclasses, which don't have a `__dict__`. The per-event error isolation caught
> all 600 exceptions, logged them, and printed a clean report where every number was
> zero, with a verified audit chain underneath it.
>
> The resilience worked perfectly. And it made total failure look like a quiet day.
> That's a worse failure mode than crashing, because a crash gets noticed. So the
> error count is now surfaced, `/metrics` exposes it for alerting, and the fix I'd
> still add is a sanity floor that fails the run non-zero when the ingest ratio
> collapses. Per-event isolation without run-level alerting is a silent-failure
> machine.

**Why lead the failure section with the refusal.** It reframes a "no" as
engineering judgment, and it is the strongest available evidence for the
bounded-money-actions clause of the track bar.

### 4:40 — Close on the honest claim

> One thing I want to be straight about. I have a command that runs the same batch
> twice, with and without the AI, in separate databases so the caps don't leak. The
> deterministic core gets most of the way there on its own. The AI adds a few
> percent of net margin and cuts the human-review queue by about a third.
>
> That's a smaller claim than "AI recovered the money," and it's the true one. The
> deterministic core is the product. The model is how the rulebook grows — every
> classification it makes becomes a proposal a human can promote into a rule, and
> once promoted the model is never asked about that signature again. Its job is to
> make itself redundant.
>
> Clone it, `make demo`, no credentials needed. 168 tests. Everything I've claimed
> is a command you can run.

---

## Shot list

| time | on screen |
|---|---|
| 0:00 | title card: the four track-bar clauses, each with its file path |
| 0:45 | the five-stage diagram from `docs/ARCHITECTURE.md` |
| 1:00 | console: control vs treatment, then the gross/incremental cards |
| 1:30 | the CI note under the KPIs — say out loud that the rupee interval is wide |
| 1:45 | the diagnosis-source bars: rules vs LLM, with the percentages |
| 2:15 | the taxonomy-proposals table with the model's own reasoning text |
| 2:40 | one event's decision trace: candidates, EVs, gate codes |
| 3:00 | the suppression reason-code table |
| 3:20 | the outbox: rendered Hinglish message with its DLT header |
| 4:00 | terminal: `arc doctor`, then the `LiveKeyRefused` message |
| 4:15 | the all-zeros report screenshot next to `audit chain: VERIFIED` |
| 4:40 | `arc compare` output |
| 4:55 | `make demo` and the repo URL |

**Recording notes.** Pre-run the batch so the LLM cache is warm and the console
loads instantly. Use `--events 400`; big enough for tight intervals, fast enough to
re-record. Keep the terminal at a readable font size — the `LiveKeyRefused` message
is long and it needs to be legible, because it is the shot that does the most work.

---

## Panel defence

### "Your numbers come from a simulator. Why should I believe any of this?"

You shouldn't believe the numbers, and I don't ask you to — the console and the
report both carry a banner saying the outcomes are drawn from ground truth stated
in `execute/gateway.py`. What transfers to production isn't the numbers, it's the
measurement machinery: the holdout arm, the incremental arithmetic, the confidence
intervals, the wasted-spend calculation. Point this at real traffic and the same
code produces a real number, because the control arm supplies the counterfactual
either way. What I'd defend is that the alternative — a mock that always returns
success — would have let me report anything.

Worth adding: the simulator's ground truth is deliberately hidden from the scorer,
which has to learn it from observed outcomes. That's what makes the whole thing a
test rather than a tautology.

### "How do you know your uplift model isn't just fitting your simulator?"

I don't, and that's the honest answer for the numbers. But the *method* has a
property worth checking: uplift is only identifiable if action assignment was
randomised in the training history. `simulate/history.py` assigns actions uniformly
at random for exactly that reason. Train on a logged policy's data and you learn
the old policy's targeting — if it only nudged high-value customers you learn
"nudges work on high-value customers" when the truth may be "high-value customers
pay anyway". So against real data my first step isn't a model, it's an exploration
period.

### "The 0.6–0.7 calibration bin is off by 17 points. Isn't your EV arithmetic garbage?"

In that bin, yes, and I put the reliability table in the docs rather than just the
AUC so you'd find it. Two mitigations. 78% of the test mass sits below 0.5 where
gaps are under two points, so the model is calibrated where most decisions happen.
And the sparse high-probability bins are exactly where miscalibration costs most,
because those events attract the most spend — so I would not ship this without
either more exploration data up there or a conservative shrinkage toward the base
rate above 0.6. Uplift is also clamped at zero so miscalibration can't flip an EV's
sign.

### "Why not just retry everything three times? It's nearly free."

Because that's the policy that gets a sender header suspended and a merchant's
decline ratio flagged. Three specific reasons. Blind retries into a live issuer
outage burn capped attempts and reproduce the same decline, which is why there's a
downtime park. On recurring debits, RBI pre-debit notification means a silent
re-debit isn't lawful, so "retry" isn't a legal move. And NACH caps
re-presentations independently of whatever budget I set.

But the deeper answer is that cost is the wrong constraint. An SMS is ₹0.25 and the
recoveries are ₹300 to ₹25,000, which is why ROI comes out near 880× — that ratio
is a statement about the cost structure, not about how good the policy is. The
binding constraints are customer patience and regulatory contact limits, which is
why the EV function prices annoyance at ₹3 per SMS, twelve times the wire cost.
Optimise on money alone and you spam.

### "Your LLM is only doing 8% of the diagnoses. Why is it there at all?"

That's the right question and I have the number that answers it: `arc compare` runs
the same batch with and without it, and the LLM plus scorer add a few percent of
net margin and cut the human-review queue by about a third — 34 events down to 22.
So it's a real but modest contribution, and I'd rather tell you that than imply the
model is recovering the money.

The structural argument matters more than the percentage. The 8% is where the
rulebook has *no* answer, so without the model those events go to a human queue.
And each classification becomes a proposal that a human can promote into a
deterministic rule, after which the model is never consulted for that signature
again. The right long-run picture is that the model's share trends toward zero as
the rulebook absorbs the tail — which is a strange thing to want from a component
you're being judged on, and is exactly why I want it.

### "Show me where a model could move money if it were wrong."

It can't, and that's arranged in three layers. Retryability comes from a table in
source control, not the model — the model may say "expired card", it may not say
"and therefore safe to auto-retry". The 19 gates run before the arithmetic and
return `Block`, so no score can outvote them. And below a 0.60 confidence floor the
verdict is discarded entirely and the event goes to a human.

Live example: the model classified a UPI AutoPay U69 return as `mandate_invalid` at
exactly 0.60 confidence. I think it's wrong — that's a scheduling problem, not a
dead mandate. It's sitting in the proposals queue, unactioned, and I've left it
there rather than quietly correcting it, because it's the best evidence I have that
the approval step isn't ceremonial.

### "What happens when your LLM provider goes down mid-batch?"

The batch completes. Every LLM method returns `None` on failure rather than
raising, unresolved events go to the human queue, and the recovery run keeps going
— a batch that would have recovered money shouldn't be lost to a 503 from a model
API. `StubLLMClient` returns `None` from everything and is used across the test
suite, so the suite proves the pipeline is correct with the model absent, which is
its state during any provider incident. One transport error actually occurred on
the 250-event run and degraded cleanly.

### "Same webhook delivered twice. Walk me through it."

The idempotency key is derived from `(event_id, action, attempt_no)`, not
generated, and it's the primary key of the `actions` table. So the second write
fails on the constraint, `record_action` returns `False`, and the executor reports
it as deduplicated. The in-process check before it is only an optimisation — a
second worker has its own memory, so the database has to be the guarantee. There's
a test that inserts the same action twice and asserts the spend total counts it
once.

### "Your audit log is a SQLite table. I could just edit it."

You could edit a row, and then verification fails. Each row's hash covers its
predecessor's hash plus its own canonical payload, so altering any historical
record invalidates every hash after it. `make verify` recomputes the whole chain
from the genesis hash, and there's a test that tampers with a payload and asserts
the chain reports the specific sequence number. What this gives you is
tamper-*evidence*, not tamper-proofing — for the real thing you'd anchor the tip
hash somewhere you don't control. The distinction is worth being precise about.

### "This is a demo. What's missing before production?"

Six things, and I'd rather list them than be asked. A longer attribution window
with a rule for late organic recoveries, which would reduce my measured lift. A
real downtime feed instead of an injected window. Sequential-testing correction,
because repeatedly checking a running experiment inflates false positives. Postgres
if the write volume outgrows one SQLite writer. The exploration period I mentioned,
before trusting an uplift model on real data. And the two things I haven't verified
at all: the Docker image has never been built because Docker isn't installed where
I built this, and the Razorpay test-mode HTTP adapter has never run against
Razorpay, because I had no test credentials. Both are in the postmortem.
