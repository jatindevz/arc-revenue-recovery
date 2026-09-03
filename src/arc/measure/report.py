"""Reporting — console, JSON and standalone HTML.

Written so the honest numbers are the prominent ones. The gross recovery figure is
shown, but it is placed *beside* the control-arm baseline and below the incremental
figure, because gross recovery is the number that flatters and incremental is the
number that is true. Confidence intervals and the underpowered flags are printed
rather than tucked into a footnote.
"""

from __future__ import annotations

import html
import json
from datetime import datetime
from typing import Any

from arc.measure.evaluate import Evaluation


def rupees(paise: int) -> str:
    return f"₹{paise / 100:,.2f}"


def _row(label: str, value: str, width: int = 46) -> str:
    return f"  {label.ljust(width)} {value}"


def console_report(
    evaluation: Evaluation,
    *,
    run_id: str,
    gateway_mode: str,
    dry_run: bool,
    simulated: bool,
    scorer_metrics: dict[str, Any],
    llm_usage: dict[str, int],
    action_counts: dict[str, int],
    reason_counts: dict[str, int],
    breaker_tripped: bool,
    breaker_reason: str | None,
) -> str:
    lines: list[str] = []
    add = lines.append

    add("")
    add("=" * 78)
    add(f"  ARC RECOVERY RUN  {run_id}")
    add("=" * 78)
    add(_row("gateway", f"{gateway_mode}{'  (dry-run: no side effects)' if dry_run else ''}"))
    if simulated:
        add(_row("environment", "SIMULATED — outcomes drawn from a stated ground truth"))
    add("")

    add("-- BATCH ------------------------------------------------------------------")
    treatment, control = evaluation.treatment, evaluation.control
    add(_row("events evaluated", f"{treatment.n + control.n}"))
    add(_row("treatment / control", f"{treatment.n} / {control.n}"))
    add(_row("value exposed", rupees(treatment.exposed_paise + control.exposed_paise)))
    add(_row("actions executed", f"{evaluation.actions_taken}"))
    add("")

    add("-- RECOVERY (the honest version) ------------------------------------------")
    add(_row("control recovery rate (organic, no action)", f"{control.value_rate:.2%} by value"))
    add(_row("treatment recovery rate", f"{treatment.value_rate:.2%} by value"))
    add(_row("lift in value-recovery rate", f"{evaluation.lift_value_rate:+.2%}"))
    if evaluation.lift_ci:
        low, high = evaluation.lift_ci
        crosses = low <= 0.0 <= high
        add(_row("  bootstrap 95% CI (value-weighted)",
                 f"[{low:+.2%}, {high:+.2%}]{'  spans zero' if crosses else ''}"))
    else:
        add(_row("  bootstrap 95% CI (value-weighted)", "not computed (arm too small)"))
    add(_row("lift in count-recovery rate", f"{evaluation.lift_count_rate:+.2%}"))
    if evaluation.lift_count_ci:
        low, high = evaluation.lift_count_ci
        crosses = low <= 0.0 <= high
        add(_row("  bootstrap 95% CI (per payment)",
                 f"[{low:+.2%}, {high:+.2%}]{'  spans zero' if crosses else ''}"))
    if evaluation.p_value is not None:
        verdict = "distinguishable from zero" if evaluation.p_value < 0.05 else "NOT distinguishable from zero"
        add(_row("  two-proportion p-value (per payment)", f"{evaluation.p_value:.4f}  ({verdict})"))
    if evaluation.lift_ci and evaluation.lift_ci[0] <= 0.0:
        add("  note: the per-payment effect is the tight one. The value-weighted CI is")
        add("        wider because the amount distribution is heavy-tailed, so one large")
        add("        recovery moves the total. Read the rupee figure as a point estimate,")
        add("        not a bound.")
    add("")
    add(_row("gross recovered in treatment", rupees(evaluation.gross_recovered_paise)))
    add(_row("INCREMENTAL recovered (attributable)", rupees(evaluation.incremental_paise)))
    add(
        "  " + "note: the gap between gross and incremental is revenue that came back".ljust(46)
    )
    add("  " + "      on its own. Only the incremental figure is ARC's.".ljust(46))
    add("")

    add("-- COST ------------------------------------------------------------------")
    add(_row("intervention spend", rupees(evaluation.intervention_cost_paise)))
    add(_row("wasted spend (would have paid anyway)", rupees(evaluation.wasted_intervention_paise)))
    add(_row(f"net margin @ {evaluation.margin_rate:.0%} contribution", rupees(evaluation.net_margin_paise)))
    add(_row("return on spend", f"{evaluation.roi:.1f}x" if evaluation.roi is not None else "n/a"))
    add("")

    add("-- WHERE THE INTELLIGENCE CAME FROM --------------------------------------")
    total_diag = sum(evaluation.diagnosis_sources.values()) or 1
    for source, count in sorted(evaluation.diagnosis_sources.items(), key=lambda kv: -kv[1]):
        add(_row(f"diagnosis via {source}", f"{count} ({count / total_diag:.1%})"))
    total_uplift = sum(evaluation.uplift_sources.values()) or 1
    for source, count in sorted(evaluation.uplift_sources.items(), key=lambda kv: -kv[1]):
        add(_row(f"probability via {source}", f"{count} ({count / total_uplift:.1%})"))
    if scorer_metrics:
        add(
            _row(
                "scorer holdout metrics",
                f"AUC {scorer_metrics.get('auc')}  Brier {scorer_metrics.get('brier')}"
                f"  (n_test {scorer_metrics.get('n_test')}, {scorer_metrics.get('split')} split)",
            )
        )
    add(_row("llm calls / cache hits / errors",
             f"{llm_usage.get('calls', 0)} / {llm_usage.get('cache_hits', 0)} / {llm_usage.get('errors', 0)}"))
    add("")

    add("-- ACTIONS CHOSEN --------------------------------------------------------")
    for action, count in sorted(action_counts.items(), key=lambda kv: -kv[1]):
        add(_row(action, str(count)))
    add("")

    add("-- WHY ACTIONS WERE SUPPRESSED -------------------------------------------")
    suppressed = {k: v for k, v in reason_counts.items() if k != "ev_positive"}
    if suppressed:
        for reason, count in sorted(suppressed.items(), key=lambda kv: -kv[1]):
            add(_row(reason, str(count)))
    else:
        add(_row("(none)", ""))
    add("")

    add("-- PER-ROOT-CAUSE LIFT ---------------------------------------------------")
    add(f"  {'class'.ljust(26)} {'n':>5} {'treated':>8} {'control':>8} {'lift':>8}")
    for name, bucket in sorted(evaluation.by_class.items(), key=lambda kv: -kv[1]["n"]):
        flag = "  (underpowered)" if bucket["underpowered"] else ""
        add(
            f"  {name.ljust(26)} {bucket['n']:>5} {bucket['treated_rate']:>7.1%} "
            f"{bucket['control_rate']:>7.1%} {bucket['lift']:>+7.1%}{flag}"
        )
    add("")

    add("-- EXCEPTIONS (unresolved, needing a human) ------------------------------")
    if evaluation.exceptions:
        add(_row("count", f"{len(evaluation.exceptions)}"))
        add(_row("value at stake",
                 rupees(sum(e["amount_paise"] for e in evaluation.exceptions))))
        for item in evaluation.exceptions[:5]:
            add(f"    {item['event_id']}  {rupees(item['amount_paise']):>14}  {item['reason']}")
        if len(evaluation.exceptions) > 5:
            add(f"    ... {len(evaluation.exceptions) - 5} more (see reports/last_run.json)")
    else:
        add(_row("count", "0"))
    add("")

    if breaker_tripped:
        add("!! CIRCUIT BREAKER TRIPPED ----------------------------------------------")
        add(f"   {breaker_reason}")
        add("")

    add("=" * 78)
    return "\n".join(lines)


def json_report(evaluation: Evaluation, **meta: Any) -> str:
    payload = {
        "generated_at": datetime.now().astimezone().isoformat(),
        "meta": meta,
        "evaluation": evaluation.as_dict(),
        "exceptions": evaluation.exceptions,
    }
    return json.dumps(payload, indent=2, default=str)


def html_report(evaluation: Evaluation, **meta: Any) -> str:
    """Single self-contained HTML file. No CDN, no build step.

    A reviewer opens it with a double-click. Anything requiring `npm install`
    first is a report that will not get read.
    """
    e = html.escape

    def metric(label: str, value: str, note: str = "") -> str:
        note_html = f'<div class="note">{e(note)}</div>' if note else ""
        return (
            f'<div class="card"><div class="label">{e(label)}</div>'
            f'<div class="value">{e(value)}</div>{note_html}</div>'
        )

    ci = (
        f"[{evaluation.lift_ci[0]:+.2%}, {evaluation.lift_ci[1]:+.2%}]"
        if evaluation.lift_ci
        else "not computed"
    )
    count_ci = (
        f"[{evaluation.lift_count_ci[0]:+.2%}, {evaluation.lift_count_ci[1]:+.2%}]"
        if evaluation.lift_count_ci
        else "not computed"
    )
    p_text = f"{evaluation.p_value:.4f}" if evaluation.p_value is not None else "n/a"

    class_rows = "".join(
        f"<tr><td>{e(name)}</td><td>{b['n']}</td><td>{b['treated_rate']:.1%}</td>"
        f"<td>{b['control_rate']:.1%}</td><td class='{'pos' if b['lift'] > 0 else 'neg'}'>"
        f"{b['lift']:+.1%}</td><td>{'underpowered' if b['underpowered'] else ''}</td></tr>"
        for name, b in sorted(evaluation.by_class.items(), key=lambda kv: -kv[1]["n"])
    )
    exception_rows = "".join(
        f"<tr><td><code>{e(item['event_id'])}</code></td><td>{e(item['failure_class'])}</td>"
        f"<td>{rupees(item['amount_paise'])}</td><td>{e(item['reason'])}</td></tr>"
        for item in evaluation.exceptions[:40]
    ) or "<tr><td colspan='4'>None — every event was diagnosed.</td></tr>"

    suppressed = {k: v for k, v in (meta.get("reason_counts") or {}).items() if k != "ev_positive"}
    suppressed_rows = "".join(
        f"<tr><td><code>{e(k)}</code></td><td>{v}</td></tr>"
        for k, v in sorted(suppressed.items(), key=lambda kv: -kv[1])
    ) or "<tr><td colspan='2'>None</td></tr>"

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<title>ARC recovery run {e(str(meta.get('run_id', '')))}</title>
<style>
 :root {{ --ink:#12161c; --dim:#5c6773; --line:#e3e7ec; --pos:#0a7d52; --neg:#b3261e; --bg:#f7f8fa; }}
 * {{ box-sizing:border-box; }}
 body {{ font:15px/1.55 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
        margin:0; padding:40px 32px 64px; color:var(--ink); background:var(--bg); }}
 .wrap {{ max-width:1080px; margin:0 auto; }}
 h1 {{ font-size:22px; margin:0 0 4px; }}
 h2 {{ font-size:15px; text-transform:uppercase; letter-spacing:.06em; color:var(--dim);
       margin:36px 0 12px; border-bottom:1px solid var(--line); padding-bottom:6px; }}
 .sub {{ color:var(--dim); font-size:13px; margin-bottom:8px; }}
 .banner {{ background:#fff8e1; border:1px solid #f0d68a; border-radius:8px;
            padding:10px 14px; font-size:13px; margin:16px 0; }}
 .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(210px,1fr)); gap:12px; }}
 .card {{ background:#fff; border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
 .label {{ font-size:11px; text-transform:uppercase; letter-spacing:.07em; color:var(--dim); }}
 .value {{ font-size:22px; font-weight:600; margin-top:4px; font-variant-numeric:tabular-nums; }}
 .note {{ font-size:12px; color:var(--dim); margin-top:5px; }}
 table {{ width:100%; border-collapse:collapse; background:#fff;
          border:1px solid var(--line); border-radius:10px; overflow:hidden; font-size:14px; }}
 th,td {{ text-align:left; padding:9px 12px; border-bottom:1px solid var(--line); }}
 th {{ font-size:11px; text-transform:uppercase; letter-spacing:.06em; color:var(--dim);
       background:#fafbfc; }}
 tr:last-child td {{ border-bottom:none; }}
 td {{ font-variant-numeric:tabular-nums; }}
 .pos {{ color:var(--pos); font-weight:600; }} .neg {{ color:var(--neg); font-weight:600; }}
 code {{ font-size:12.5px; background:#f0f2f5; padding:1px 5px; border-radius:4px; }}
</style></head><body><div class="wrap">
<h1>ARC — recovery run <code>{e(str(meta.get('run_id', '')))}</code></h1>
<div class="sub">gateway: {e(str(meta.get('gateway_mode', '')))}
 &middot; dry-run: {e(str(meta.get('dry_run', '')))}
 &middot; policy {e(str(meta.get('policy_version', '')))}
 &middot; taxonomy {e(str(meta.get('taxonomy_version', '')))}</div>

{'<div class="banner"><strong>Simulated environment.</strong> Outcomes are drawn from '
 'the ground-truth probabilities documented in <code>execute/gateway.py</code>. These '
 'figures measure the policy against a stated environment; they are not a claim about '
 'a real merchant portfolio.</div>' if meta.get('simulated') else ''}

<h2>Recovery, measured against a randomised holdout</h2>
<div class="grid">
{metric("Control recovery (organic)", f"{evaluation.control.value_rate:.2%}", f"{evaluation.control.n} events, no intervention")}
{metric("Treatment recovery", f"{evaluation.treatment.value_rate:.2%}", f"{evaluation.treatment.n} events")}
{metric("Lift in value-recovery", f"{evaluation.lift_value_rate:+.2%}", f"95% CI {ci} — heavy-tailed, wide")}
{metric("Lift per payment", f"{evaluation.lift_count_rate:+.2%}", f"95% CI {count_ci} · p={p_text}")}
{metric("Gross recovered", rupees(evaluation.gross_recovered_paise), "includes revenue that returned on its own")}
{metric("Incremental recovered", rupees(evaluation.incremental_paise), "the only figure attributable to ARC")}
{metric("Intervention spend", rupees(evaluation.intervention_cost_paise), f"{evaluation.actions_taken} actions executed")}
{metric("Wasted spend", rupees(evaluation.wasted_intervention_paise), "spent on customers who would have paid anyway")}
{metric("Net margin", rupees(evaluation.net_margin_paise), f"at {evaluation.margin_rate:.0%} contribution margin")}
</div>

<h2>Lift by root cause</h2>
<table><thead><tr><th>root cause</th><th>n</th><th>treated</th><th>control</th><th>lift</th><th></th></tr></thead>
<tbody>{class_rows}</tbody></table>

<h2>Why actions were suppressed</h2>
<div class="sub">Every suppression carries a reason code. A batch that took few actions is
still fully explainable.</div>
<table><thead><tr><th>reason code</th><th>count</th></tr></thead><tbody>{suppressed_rows}</tbody></table>

<h2>Exceptions requiring a human</h2>
<table><thead><tr><th>event</th><th>class</th><th>amount</th><th>reason</th></tr></thead>
<tbody>{exception_rows}</tbody></table>

</div></body></html>"""
