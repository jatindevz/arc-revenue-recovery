# Compliance

Every gate, the rule it encodes, and — stated plainly — how well-sourced that rule
is. The last column is the part that matters: a compliance document that presents
folklore and statute in the same voice is worse than no document.

## Verification status, honestly

| status | meaning |
|---|---|
| **Statutory** | traced to a specific RBI circular or TRAI regulation, cited below with the notification number and date |
| **Industry practice** | how the rails actually behave — NPCI advisory or sponsor-bank convention rather than a rule with statutory force |
| **Conservative choice** | ARC applies a restriction that probably does not bind here, because the cost of being wrong is asymmetric |

Every constant below was checked against its primary source, and three of them
were wrong before I did. The corrections are called out where they occur rather
than quietly folded in, because which numbers moved is more informative than the
numbers themselves.

Nothing here is legal advice, including from me. Before this ran against real
money a compliance officer would need to re-verify against the current text, since
the e-mandate framework has been revised eight times since 2019 and a TCCCPR Third
Amendment is in draft consultation.

## Primary sources

Cite the current instrument, not the one that introduced the rule — the e-mandate
chain in particular has been repealed and replaced.

| instrument | reference | date | used for |
|---|---|---|---|
| RBI Digital Payments — E-mandate Framework, 2026 | RBI/DPSS/2026-27/396 · CO.DPSS.POLC.No.S56/02.14.003/2026-27 | 21 Apr 2026 | 24h pre-debit notification (para 6a); AFA ceilings (para 8a, 8b); FASTag/NCMC exemption (para 6d) |
| RBI — Processing of e-mandate on cards for recurring transactions | DPSS.CO.PD.No.447/02.14.003/2019-20 | 21 Aug 2019 | origin of the 24h rule (**repealed** by the 2026 framework) |
| RBI — AFA ceiling ₹5,000 → ₹15,000 | CO.DPSS.POLC.No.S-518/02.14.003/2022-23 | 16 Jun 2022 | history (**repealed**) |
| RBI — ₹1,00,000 for three categories | CO.DPSS.POLC.No.S-882/02.14.003/2023-24 | 12 Dec 2023 | history (**repealed**) |
| RBI — Authentication mechanisms for digital payment transactions Directions, 2025 | RBI/2025-26/79 | 25 Sep 2025 | lists recurring e-mandate transactions as an AFA-exempt use case, deferring thresholds to the e-mandate framework |
| NPCI — Penalty for high percentage of ACH debit returns, addendum | NPCI/NACH/OC No.010/2023-24 | 31 Oct 2023 | the 1+2 presentation restraint and the 3-day cooling period |
| TRAI TCCCPR 2018 | notification 6 of 2018 | 19 Jul 2018 | categories (2(au), 2(bh), 2(bt), 2(bw)); registered header and template (Reg. 3, 10, 32, Sch. I 6(1)(a)); time bands (Sch. II para 3, Notes 1 and 4) |
| TRAI TCCCPR Second Amendment, 2025 | 1 of 2025 | 12 Feb 2025 | government category; -P/-S/-T/-G header suffixes |
| RBI — Outsourcing of Financial Services / Recovery Agents | RBI/2022-23/108 · DOR.ORG.REC.65/21.04.158/2022-23 | 12 Aug 2022 | the 08:00–19:00 borrower-contact restriction |
| RBI — Responsible Business Conduct Directions, 2025 | RBI/DOR/2025-26/170 (banks) | 28 Nov 2025 | successor instrument folding in the recovery-agent conduct rules |

Two things I could not fully confirm and am not going to pretend otherwise. NACH
Procedural Guidelines V.6 and NACH Circular No. 225 could not be retrieved, so I
cannot rule out a codified re-presentation rule sitting in one of them — which
would upgrade that row from advisory to binding. And the exact restated wording of
the recovery-agent hours inside the 2025 Responsible Business Conduct Directions
was not readable, so the citation above is to the 2022 circular that the 2025
directions supersede.

---

## The gates

19 gates in `src/arc/decide/constraints.py`. All of them run — evaluation does not
short-circuit — and each returns `Allow`, `Block`, or `Defer` with a stable
machine-readable reason code. They execute **before** any expected-value
arithmetic and no score can outvote them.

### Regulatory

| gate | reason code | rule | status |
|---|---|---|---|
| `gate_prenotification` | `blocked_prenotification_required` | A recurring e-mandate debit must be preceded by notice to the customer at least 24 hours in advance. So `auto_retry` on a recurring event is not a legal move; `prenotify_then_debit` is. | **Statutory.** RBI Digital Payments — E-mandate Framework, 2026 (RBI/DPSS/2026-27/396, 21 April 2026), para 6(a): *"An issuer shall send a pre-transaction notification to the customer, at least 24 hours prior to the actual charge / debit."* Originates in DPSS.CO.PD.No.447/02.14.003/2019-20 (21 Aug 2019). Para 6(d) exempts FASTag and NCMC auto-replenishment; ARC has no such path, and the exemption is recorded in config as a stated scope decision. |
| `gate_afa_threshold` | `blocked_afa_threshold` | Above the AFA-free ceiling a recurring debit requires the customer to authenticate. A silent re-debit is unavailable, so the candidate set routes to an authenticated payment link. ₹15,000. | **Statutory.** E-mandate Framework 2026 para 8(a): recurring transactions may be authorised without AFA up to ₹15,000 per transaction. Registration, the first transaction and any modification always require AFA regardless. |
| `gate_afa_threshold` (by category) | as above | ₹1,00,000 for insurance premiums, mutual fund subscriptions, and credit card bill payments. | **Statutory.** E-mandate Framework 2026 para 8(b). Introduced by CO.DPSS.POLC.No.S-882/02.14.003/2023-24 (12 Dec 2023). Note the scope is mutual fund **subscriptions** generally, not SIPs specifically — an earlier version of this config said SIP. Applying the ₹15,000 default to a ₹50,000 subscription would block a debit that is permitted, so getting this wrong costs real recovery. |
| `gate_attempt_caps` | `blocked_nach_representation_cap` | At most 3 presentations of a returned mandate debit — one presentation plus two re-presentations. | **Industry practice, not a cap.** This is the row I got wrong first. NPCI/NACH/OC No.010/2023-24 (31 Oct 2023, addendum to NPCI/2023-24/NACH/007) asks participants to *"exercise utmost restraint (1 presentation + 2 representations)"*. It is an advisory. The **enforceable** NPCI lever is percentage-based — a bar on registering new mandates once a corporate's return rate is too high — not count-based. ARC treats the advisory as binding because staying inside it is how you stay under the thing that actually bites. |
| `gate_nach_cooling_period` | `deferred_nach_cooling_period` | 3-day cooling period before re-presenting a returned debit. | **Industry practice.** Same NPCI circular: *"a 3-day cooling period may be given … before representing a returned transaction."* This gate was **added after verification** — the original implementation had the count and not the interval, which would have let ARC burn all three permitted presentations inside an afternoon. |
| `gate_quiet_hours` | `deferred_quiet_hours` | Promotional, service and government traffic restricted to 10:00–21:00 IST. Transactional traffic exempt. | **Statutory, and corrected twice.** TCCCPR 2018 (notification 6 of 2018, 19 July 2018) Schedule II para 3 defines nine selectable time bands, not one window. Note-1 makes 00:00–06:00, 06:00–08:00, 08:00–10:00 and 21:00–24:00 default-OFF for every customer regardless of registration, leaving a default-permitted window of **10:00–21:00**. Note-4 exempts transactional traffic from time-band blocking. See the two corrections below. |
| `gate_registered_template` | `blocked_no_registered_template`, `blocked_unregistered_header` | A commercial SMS must use a registered sender header and a pre-registered content template. No template, no send. | **Statutory.** TCCCPR Regulations 3 and 10 require commercial communication *"only … using registered header(s) assigned to the sender(s)"*; Schedule I clause 6(1)(a) requires *"only using registered content template(s)"*; Regulation 32 bars unregistered senders. This is the constraint that makes model-generated copy unusable. |
| `gate_promotional_consent` | `blocked_no_promo_consent` | Promotional traffic requires promotional consent specifically. Accepting service messages is not accepting marketing. | **Statutory** in substance. TCCCPR 2(au) defines a promotional message as one *"for which the sender has not taken any explicit consent"*, and 2(bw) excludes transactional and service messages from UCC. |
| `gate_collections_window` | `deferred_collections_window` | Dunning-flavoured contact restricted to 08:00–19:00 IST. | **Conservative choice.** RBI/2022-23/108 (12 Aug 2022), *Outsourcing of Financial Services — Responsibilities of regulated entities employing Recovery Agents*, prohibits *"calling the borrower before 8:00 a.m. and after 7:00 p.m. for recovery of overdue loans."* Now folded into the Responsible Business Conduct Directions, 2025 (28 Nov 2025). Scope is RBI-regulated **lenders** recovering loan dues — a merchant collecting a failed e-commerce payment is not covered, and there is no equivalent RBI hour restriction that binds one. ARC applies the tighter window anyway to `insufficient_funds` and `limit_exceeded`, because the cost of being wrong is a regulatory finding rather than a missed rupee. |
| `gate_do_not_contact` | `blocked_dnc` | A do-not-contact flag blocks messaging. | **Statutory** under the TCCCPR preference regime. Note the scope: it blocks *contact*, not payment attempts. Conflating the two either leaks messages to opted-out customers or discards revenue recoverable with no contact at all. |
| `gate_consent` | `blocked_no_sms_consent`, `blocked_no_whatsapp_consent` | Channel consent, checked per channel. | **Statutory** for WhatsApp under Meta's business-messaging opt-in rules; **conservative choice** for SMS beyond what the DLT preference regime requires. |

### The two TRAI corrections, stated plainly

Both were wrong in the first version of this build and both were material.

**The window is 10:00–21:00, not 09:00–21:00.** 09:00 is legacy TCCCPR-2010-era
phrasing that vendor DLT documentation still repeats. Under Schedule II Note-1 the
08:00–10:00 band is default-OFF, so a "compliant" 09:00 send would have been in a
blocked band.

**"service_implicit" and "service_explicit" are not TCCCPR categories.** They are
access-provider DLT-portal terminology. The regulation's categories are
promotional, service, transactional, and — since the Second Amendment (1 of 2025,
12 February 2025) — government, carried as the header suffixes -P / -S / -T / -G.

The second correction changed behaviour, not just vocabulary. The DLT vocabulary
implies service-implicit traffic is unrestricted, and the earlier config exempted
it. Under the regulation, service traffic is carved out of the promotional
*preference* block — a different mechanism — but is **not** exempt from the time
bands. Only transactional traffic is. So the earlier version would have sent
mandate-failure notices at 03:00 and believed it was compliant.

Every service template is now time-restricted, the quiet-hours gate **fails closed**
on any category with no window configured, and there is a test asserting that every
non-transactional category carries a window opening no earlier than 10:00.


### Stopping rules

The "bounded" half of the track bar. These are business choices, not law, and
`config/policy.yaml` is where you argue with them.

| gate | reason code | bound |
|---|---|---|
| `gate_attempt_caps` | `blocked_gateway_retry_cap` | 3 gateway retries per event |
| `gate_attempt_caps` | `blocked_nudge_cap` | 2 nudges per event |
| `gate_attempt_caps` | `blocked_total_action_cap` | 4 total actions per event |
| `gate_contact_frequency` | `blocked_contact_frequency_24h`, `_7d`, `deferred_contact_cooldown` | 1 contact per customer per 24h, 3 per 7 days, 24h cooldown after a nudge |
| `gate_fatigue` | `blocked_fatigue` | stop after 3 consecutive ignored contacts |
| `gate_staleness` | `blocked_stale` | abandon after 168 hours |
| `gate_amount_floor` | `blocked_below_amount_floor` | ₹20 minimum |
| `gate_spend_caps` | `blocked_daily_spend_cap`, `blocked_event_spend_cap` | ₹5,000/day, ₹15/event |
| `gate_terminal` | `blocked_terminal_cause` | no spend on an unrecoverable cause |
| `gate_unknown_needs_human` | `blocked_needs_human` | no action on an undiagnosed failure |
| `gate_kill_switch` | `blocked_kill_switch` | operator halt |

Two of these are worth a note.

**`gate_contact_frequency` is customer-scoped, not event-scoped.** A customer with
six failing subscriptions would otherwise receive six individually-compliant
messages in an hour. Event-scoped caps would call that compliant. It is not.

**`gate_fatigue` is both a courtesy and an economic rule.** Past a few unanswered
attempts, continuing is harassment rather than recovery — and it is also negative
expected value, because the annoyance cost keeps accruing while the response
probability has gone to roughly zero.

---

## Design decisions this forced

### Defer, not just block

A time-restricted message at 03:00 IST is *early*, not forbidden. A gate layer that
could only block or allow would silently destroy recoverable revenue and look
identical in the metrics to a policy that was working. So `Defer` carries the
earliest lawful time, deferrals accumulate to the **latest** one, and the decision
records the scheduled time.

Satisfying a 09:00 window is no good if a 24-hour contact cooldown does not expire
until 14:00. That is why they accumulate rather than taking the first.

### Gates before arithmetic, always

If a high predicted uplift could override a quiet-hours rule or an attempt cap,
the model would be setting regulatory policy. Money-movement limits belong in
deterministic code with unit tests, not in a probability. `test_policy.py` installs
a scorer that returns 0.99 uplift on everything and asserts it still cannot unlock
a debit the AFA rules forbid.

### The DLT regime removes a whole category of AI use

Because the message body must match a pre-registered template, a model cannot
rewrite copy — the message would fail template matching and the sender header
would be at risk. Personalisation is variable substitution; the only real choice is
which registered variant to use. The renderer therefore refuses undeclared
variables, unfilled placeholders and length overflow rather than downgrading to a
warning.

And the category is pinned by the template, not chosen at send time. If the code
could pick the category, the time bands would be gameable: label a promotion
"transactional" and send it at 3am.

### A template is registered for a purpose, not just for a topic

Each template declares `applies_to_actions` as well as `applies_to_classes`, and
both must match. This is not decoration. A pre-debit notification and a
payment-link nudge are different messages with different regulatory jobs, and
resolving on failure class alone let a compliant `prenotify_then_debit` decision
borrow the copy of a payment-link nudge — a message reading "complete your payment
here" where the regulation requires "we will debit Rs X on date Y". Both conditions
are now required, and a test asserts every candidate action in the policy has a
template registered for it. `docs/POSTMORTEM.md` §6 has the detail.

### The gates judge the decision moment; the send happens later

`enforce_send_window` re-projects the final scheduled time into the permitted
window after all deferrals are combined. Without it, a deferral computed at decision
time said nothing about whether decision-time-plus-24-hours was inside the window,
and 64 service messages in one batch were queued for 01:00 IST with every gate
reporting compliant. The invariant is now asserted against the outbox table itself,
not only against the function meant to enforce it. `docs/POSTMORTEM.md` §5.

### Category assignment, and why a failure notice is transactional

A payment-failure notification is transactional: the customer initiated the payment
and is entitled to know it failed. A win-back discount is promotional. Treating the
first as promotional would delay recovery for no regulatory reason; treating the
second as transactional would be the abuse the regime exists to prevent.
`config/templates.yaml` pins one category per template, so this cannot be decided
by the code path.

### Timezone handling

Timestamps are stored in UTC and evaluated for compliance in Asia/Kolkata. Every
window in this document is an IST window. Storing local time makes every comparison
depend on the writer's environment.

### Data protection

Not a gate, but the same category of concern.

- Phone numbers are stored as SHA-256 digests. A leaked database yields nothing
  contactable.
- Nothing identifying goes into an LLM prompt — error metadata only, and a test
  asserts the contact hash, email hash, customer id and amount are absent from the
  prompt.
- No message reaches a transport. There is no SMS, WhatsApp or voice provider in
  the dependency list, and a test greps the outbox module to keep it that way.
- All fixtures are synthetic.

---

## What this does not cover

- **PA/PG licensing.** ARC is merchant-side tooling and does not handle or hold
  funds. A production deployment inside a payment aggregator has obligations this
  document does not touch.
- **DPDP Act obligations** — consent records, purpose limitation, retention limits,
  data-principal rights. ARC stores hashes and synthetic data, so the question is
  deferred rather than answered.
- **Cross-border.** International cards are flagged on the event but no
  jurisdiction-specific handling exists.
- **Per-merchant policy variation.** One policy file, one merchant. Real deployments
  need per-merchant overrides with their own approval trail.
- **Consent provenance.** ARC reads consent flags; it does not record where they
  came from or when. A real system needs an auditable consent history, not a boolean.
