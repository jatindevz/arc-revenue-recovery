"""ARC command line.

    arc train              build a randomised-exploration history and fit the scorer
    arc run                run a recovery batch and write the reports
    arc compare            run the full pipeline against a rules-only baseline
    arc replay <event_id>  reconstruct one decision from the audit log
    arc verify-audit       recompute the audit hash chain
    arc reply "<text>"     test inbound Hinglish reply understanding
    arc doctor             report what is configured and what will be used
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
MODEL_PATH = REPO_ROOT / "models" / "recoverability.pkl"
REPORT_DIR = REPO_ROOT / "reports"


def _setup_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)-22s %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _load_settings():
    from arc.config import ConfigError, LiveKeyRefused, load_settings

    try:
        return load_settings()
    except LiveKeyRefused as exc:
        print(f"\n  REFUSED\n\n  {exc}\n", file=sys.stderr)
        raise SystemExit(2) from exc
    except ConfigError as exc:
        print(f"\n  CONFIG ERROR\n\n  {exc}\n", file=sys.stderr)
        raise SystemExit(2) from exc


# -- commands ----------------------------------------------------------------
def cmd_train(args: argparse.Namespace) -> int:
    from arc.diagnose.train import train_scorer
    from arc.simulate.history import build_training_rows

    settings = _load_settings()
    print(f"generating {args.events} historical events with randomised action assignment...")
    rows = build_training_rows(settings.taxonomy, n_events=args.events, seed=settings.seed)
    positive = sum(r.label for r in rows) / len(rows)
    print(f"  {len(rows)} usable rows, {positive:.1%} recovered")

    print("fitting calibrated model on a temporal split...")
    scorer = train_scorer(rows)
    scorer.save(MODEL_PATH)

    metrics = scorer.metrics
    print(f"\n  AUC        {metrics['auc']}   (holdout, temporal split)")
    print(f"  Brier      {metrics['brier']}")
    print(f"  log loss   {metrics['log_loss']}")
    print(f"  base rate  {metrics['base_rate_test']}  (test slice)")
    print("\n  calibration — predicted vs observed:")
    for b in metrics["calibration_bins"]:
        bar = "#" * max(1, int(b["n"] / 12))
        print(
            f"    [{b['bin_low']:.1f},{b['bin_high']:.1f})  n={b['n']:>4}  "
            f"pred={b['mean_predicted']:.3f}  obs={b['observed_rate']:.3f}  "
            f"gap={b['gap']:+.3f}  {bar}"
        )
    print(f"\n  saved {MODEL_PATH.relative_to(REPO_ROOT)}")
    return 0


def _run_pipeline(settings, *, n_events: int, rules_only: bool, seed_offset: int = 0):
    """Shared batch runner used by both ``run`` and ``compare``."""
    from arc.diagnose.scorer import RecoverabilityScorer
    from arc.llm.client import StubLLMClient
    from arc.measure.evaluate import evaluate
    from arc.pipeline import Downtime, build_run_context, run_batch
    from arc.simulate.generator import GeneratorConfig, generate_batch
    from arc.store import Store

    store = Store(settings.db_path)
    scorer = RecoverabilityScorer(None, {}) if rules_only else RecoverabilityScorer.load(MODEL_PATH)
    llm = StubLLMClient() if rules_only else None

    now = datetime.now(timezone.utc)
    config = GeneratorConfig(seed=settings.seed + seed_offset)
    webhooks, customers = generate_batch(config, n_events=n_events, now=now)

    ctx = build_run_context(settings, store, llm=llm, scorer=scorer, now=now)
    ctx.profiles = {c["customer_id"]: c for c in customers}
    ctx.downtimes = [
        Downtime(instrument=config.downtime_bank, until=now + timedelta(hours=config.downtime_hours))
    ]

    run_id = f"run_{uuid.uuid4().hex[:10]}"
    result = run_batch(ctx, webhooks, run_id=run_id, simulate=True)
    evaluation = evaluate(
        result.observations,
        margin_rate=float(settings.policy.get("economics", {}).get("margin_rate", 1.0)),
        bootstrap_iterations=int(settings.policy.get("experiment", {}).get("bootstrap_iterations", 2000)),
        confidence=float(settings.policy.get("experiment", {}).get("confidence_level", 0.95)),
        seed=settings.seed,
    )
    return store, ctx, result, evaluation, scorer


def cmd_run(args: argparse.Namespace) -> int:
    from arc.measure.report import console_report, html_report, json_report

    settings = _load_settings()
    if args.plan_only:
        # Plan-but-do-not-execute. Every decision is still made, scored and
        # audited; no adapter is called and no execution record is written.
        os.environ["ARC_DRY_RUN"] = "true"
        settings = _load_settings()

    store, ctx, result, evaluation, scorer = _run_pipeline(
        settings, n_events=args.events, rules_only=args.rules_only
    )

    meta = dict(
        run_id=result.run_id,
        gateway_mode=result.gateway_mode,
        dry_run=result.dry_run,
        simulated=result.simulated,
        policy_version=settings.policy_version,
        taxonomy_version=settings.taxonomy_version,
        reason_counts=result.reason_counts,
        action_counts=result.action_counts,
        llm_usage=result.llm_usage,
        scorer_metrics=scorer.metrics,
        n_duplicate=result.n_duplicate,
    )
    print(
        console_report(
            evaluation,
            run_id=result.run_id,
            gateway_mode=result.gateway_mode,
            dry_run=result.dry_run,
            simulated=result.simulated,
            scorer_metrics=scorer.metrics,
            llm_usage=result.llm_usage,
            action_counts=result.action_counts,
            reason_counts=result.reason_counts,
            breaker_tripped=result.breaker_tripped,
            breaker_reason=result.breaker_reason,
        )
    )

    REPORT_DIR.mkdir(parents=True, exist_ok=True)
    (REPORT_DIR / "last_run.json").write_text(json_report(evaluation, **meta), encoding="utf-8")
    (REPORT_DIR / "last_run.html").write_text(html_report(evaluation, **meta), encoding="utf-8")

    ok, problem = store.verify_audit_chain()
    print(f"  audit chain: {'VERIFIED' if ok else 'BROKEN — ' + str(problem)}")
    print(f"  reports:     reports/last_run.html  reports/last_run.json")
    store.close()
    return 0 if ok else 1


def cmd_compare(args: argparse.Namespace) -> int:
    """Quantify what the AI components actually contribute.

    Runs the same generated batch twice on an identical seed: once with the
    calibrated scorer and the LLM fallback available, once with both removed so the
    policy falls back to configured priors and unmatched errors go straight to the
    exception queue. The difference is the AI's measured contribution.

    This exists because "we used AI" is not evidence. If the deterministic baseline
    performed as well, the correct engineering answer would be to ship the baseline,
    and this command is how that question gets settled rather than argued.
    """
    from arc.measure.report import rupees

    settings = _load_settings()
    db_path = settings.db_path

    variants: dict[str, dict] = {}
    for label, rules_only in (("rules-only baseline", True), ("ARC (model + LLM)", False)):
        # Separate database per variant so neither variant's attempt caps, contact
        # ledger or idempotency records leak into the other's run.
        os.environ["ARC_DB_PATH"] = str(db_path.parent / f"compare_{'baseline' if rules_only else 'arc'}.db")
        for stale in (Path(os.environ["ARC_DB_PATH"]), Path(os.environ["ARC_DB_PATH"] + "-wal"),
                      Path(os.environ["ARC_DB_PATH"] + "-shm")):
            stale.unlink(missing_ok=True)
        variant_settings = _load_settings()
        store, ctx, result, evaluation, scorer = _run_pipeline(
            variant_settings, n_events=args.events, rules_only=rules_only
        )
        variants[label] = {
            "evaluation": evaluation,
            "result": result,
            "unresolved": sum(
                1 for o in result.observations if o.needs_human
            ),
        }
        store.close()
    os.environ["ARC_DB_PATH"] = str(db_path)

    print("\n" + "=" * 78)
    print("  DOES THE AI EARN ITS KEEP?  identical batch, identical seed")
    print("=" * 78)
    header = f"  {'metric'.ljust(34)}" + "".join(label.rjust(21) for label in variants)
    print(header)
    print("  " + "-" * 76)

    def line(name: str, fn) -> None:
        print(f"  {name.ljust(34)}" + "".join(fn(v).rjust(21) for v in variants.values()))

    line("incremental recovered", lambda v: rupees(v["evaluation"].incremental_paise))
    line("lift in value-recovery rate", lambda v: f"{v['evaluation'].lift_value_rate:+.2%}")
    line("intervention spend", lambda v: rupees(v["evaluation"].intervention_cost_paise))
    line("net margin", lambda v: rupees(v["evaluation"].net_margin_paise))
    line("actions executed", lambda v: str(v["evaluation"].actions_taken))
    line("wasted spend", lambda v: rupees(v["evaluation"].wasted_intervention_paise))
    baseline = variants["rules-only baseline"]["evaluation"]
    full = variants["ARC (model + LLM)"]["evaluation"]

    # Charge the AI for itself. Comparing a free intelligence against a paid one
    # would be the flattering version of this question, not the useful one.
    cost_cfg = settings.policy.get("llm_cost") or {}
    usage = variants["ARC (model + LLM)"]["result"].llm_usage
    llm_cost = int(round(
        usage.get("prompt_tokens", 0) / 1000 * float(cost_cfg.get("input_paise_per_1k_tokens", 0))
        + usage.get("completion_tokens", 0) / 1000
        * float(cost_cfg.get("output_paise_per_1k_tokens", 0))
    ))
    line("llm calls", lambda v: str(v["result"].llm_usage.get("calls", 0)))
    print(f"  {'llm inference cost'.ljust(34)}{'—'.rjust(21)}{rupees(llm_cost).rjust(21)}")

    delta = full.net_margin_paise - baseline.net_margin_paise
    net_of_llm = delta - llm_cost
    print("  " + "-" * 76)
    print(f"  net margin attributable to the AI components: {rupees(delta)}")
    print(f"  less model inference cost:                    {rupees(llm_cost)}")
    print(f"  net of inference:                             {rupees(net_of_llm)}")
    print(f"  human-review queue: {variants['rules-only baseline']['unresolved']} "
          f"-> {variants['ARC (model + LLM)']['unresolved']} events")
    if net_of_llm <= 0:
        print("  -> On this batch the AI did NOT pay for itself. Ship the baseline.")
    else:
        print("  Note: the deterministic core does most of the work. The AI is a margin")
        print("  improvement plus a reduction in events a human has to look at, which is")
        print("  the honest claim; it is not the thing recovering the money.")
    print("=" * 78 + "\n")
    return 0


def cmd_replay(args: argparse.Namespace) -> int:
    """Reconstruct one decision from stored records.

    The point of an audit trail is that a specific past decision can be explained
    on demand — months later, to someone who was not there. This prints the
    diagnosis, every candidate action with its expected value, the gates that
    fired, and what was executed.
    """
    from arc.store import Store

    settings = _load_settings()
    store = Store(settings.db_path)

    event_row = store.one("SELECT payload FROM events WHERE event_id = ?", (args.event_id,))
    if not event_row:
        print(f"no such event: {args.event_id}", file=sys.stderr)
        return 1
    event = json.loads(event_row["payload"])

    print(f"\nEVENT {args.event_id}")
    print(f"  {event['loss_kind']}  {event['method']}  ₹{event['amount_paise'] / 100:,.2f}")
    print(f"  error: {event.get('error_code')} / {event.get('error_reason')}")
    print(f"  description: {event.get('error_description')}")

    diagnosis = store.one("SELECT * FROM diagnoses WHERE event_id = ?", (args.event_id,))
    if diagnosis:
        print(f"\nDIAGNOSIS")
        print(f"  class        {diagnosis['failure_class']}  ({diagnosis['retryability']})")
        print(f"  via          {diagnosis['source']}  confidence {diagnosis['confidence']:.2f}")
        print(f"  taxonomy     {diagnosis['taxonomy_version']}")
        if diagnosis["recoverability_p"] is not None:
            print(f"  baseline P   {diagnosis['recoverability_p']:.3f}  ({diagnosis['scorer_version']})")
        print(f"  rationale    {diagnosis['rationale']}")

    for row in store.query(
        "SELECT * FROM decisions WHERE event_id = ? ORDER BY seq", (args.event_id,)
    ):
        payload = json.loads(row["payload"])
        print(f"\nDECISION #{row['seq']}  arm={row['arm']}  policy={row['policy_version']}")
        print(f"  chose        {row['action']} on {row['channel']}")
        print(f"  reason       {row['reason_code']}")
        print(f"  EV           ₹{row['expected_value_paise'] / 100:,.2f}  "
              f"(uplift {row['p_success']:.3f}, cost ₹{row['expected_cost_paise'] / 100:.2f})")
        print(f"  scheduled    {row['scheduled_for']}")
        print(f"  explanation  {payload.get('explanation')}")
        if payload.get("considered"):
            print("  candidates considered:")
            for c in payload["considered"]:
                mark = "->" if c["action"] == row["action"] else "  "
                gates = ",".join(c["gate_codes"]) or "-"
                print(f"    {mark} {c['action']:<26} EV ₹{c['ev_paise'] / 100:>9,.2f}  "
                      f"uplift {c['uplift']:.3f} ({c['uplift_source']})  "
                      f"allowed={c['allowed']}  gates={gates}")

    for row in store.query("SELECT * FROM actions WHERE event_id = ?", (args.event_id,)):
        print(f"\nEXECUTED  {row['action']} on {row['channel']}")
        print(f"  ok={bool(row['ok'])} dry_run={bool(row['dry_run'])} "
              f"cost=₹{row['cost_paise'] / 100:.2f}")
        print(f"  key={row['idempotency_key']}")
        if row["provider_ref"]:
            print(f"  provider_ref={row['provider_ref']}")
        if row["error"]:
            print(f"  error={row['error']}")

    for row in store.query("SELECT * FROM outbox WHERE event_id = ?", (args.event_id,)):
        print(f"\nMESSAGE QUEUED  template={row['template_id']} header={row['dlt_header']} "
              f"category={row['category']}")
        print(f"  send_after={row['send_after']}")
        print(f"  body: {row['body']}")

    print(f"\nAUDIT TRAIL")
    for row in store.query(
        "SELECT seq, ts, kind, row_hash FROM audit_log WHERE event_id = ? ORDER BY seq",
        (args.event_id,),
    ):
        print(f"  #{row['seq']:>5}  {row['ts']}  {row['kind']:<22} {row['row_hash'][:16]}...")
    store.close()
    print()
    return 0


def cmd_verify_audit(args: argparse.Namespace) -> int:
    from arc.store import Store

    settings = _load_settings()
    store = Store(settings.db_path)
    total = store.one("SELECT COUNT(*) AS n FROM audit_log")
    ok, problem = store.verify_audit_chain()
    store.close()
    print(f"audit rows: {total['n'] if total else 0}")
    if ok:
        print("chain VERIFIED — every row commits to its predecessor's hash")
        return 0
    print(f"chain BROKEN — {problem}")
    return 1


def cmd_reply(args: argparse.Namespace) -> int:
    from arc.llm.client import LLMClient
    from arc.llm.reply_parser import analyze_reply

    settings = _load_settings()
    client = LLMClient(
        api_key=settings.llm.api_key,
        base_url=settings.llm.base_url,
        model=settings.llm.model,
        timeout=settings.llm.timeout_seconds,
    )
    analysis = analyze_reply(client, args.text, now=datetime.now(timezone.utc))
    print(f"\n  reply     {args.text!r}")
    print(f"  intent    {analysis.intent.value}")
    print(f"  source    {analysis.source}")
    print(f"  confidence{analysis.confidence:>6.2f}")
    print(f"  effect    {analysis.effect}")
    if analysis.promised_at:
        print(f"  promised  {analysis.promised_at.isoformat()}")
    print(f"  human     {analysis.needs_human}")
    print(f"  rationale {analysis.rationale}\n")
    return 0


def cmd_ingest(args: argparse.Namespace) -> int:
    """Run the pipeline over a real export instead of generated events.

    This command deliberately does **not** print a lift figure, and that absence is
    the point. With generated data the environment resolves each attempt, so a
    recovery rate exists the moment the batch ends. With real data nobody knows yet
    whether the money came back — the outcome arrives days later as its own
    webhook. Printing a lift here would mean inventing outcomes, which is the exact
    dishonesty the holdout arm exists to prevent.

    What it does print is everything that *is* known at decision time: how each
    failure was diagnosed and by which layer, what was chosen, what was suppressed
    and by which rule, the arm split, and the committed spend.
    """
    from arc.detect.ingest import IngestError, read
    from arc.diagnose.scorer import RecoverabilityScorer
    from arc.pipeline import build_run_context, run_batch
    from arc.store import Store

    settings = _load_settings()
    path = Path(args.path)
    try:
        payloads, report = read(path)
    except IngestError as exc:
        print(f"\n  cannot ingest {path}: {exc}\n")
        return 2

    print(f"\n  read {report.rows_read} rows from {path.name} -> {report.events} failure events")
    if report.skipped_non_failures:
        print(f"  skipped {report.skipped_non_failures} rows that were not failures")
    if report.missing_error_reason:
        print(
            f"  {report.missing_error_reason} rows carry no error reason; these will "
            "resolve to human review rather than a guessed diagnosis"
        )

    store = Store(settings.db_path)
    scorer = RecoverabilityScorer.load(MODEL_PATH) if MODEL_PATH.exists() else RecoverabilityScorer(None, {})
    now = datetime.now(timezone.utc)
    ctx = build_run_context(settings, store, scorer=scorer, now=now)

    run_id = f"ingest_{uuid.uuid4().hex[:10]}"
    result = run_batch(ctx, payloads, run_id=run_id, simulate=False)

    print(f"\n  run {run_id}   policy {settings.policy_version}   gateway {settings.gateway_mode()}")
    print(f"\n  -- DIAGNOSED BY --------------------------------------------------")
    # Read back from the store rather than from observations: an observation only
    # exists once an outcome is known, and on real data no outcome exists yet.
    event_ids = [d.event_id for d in result.decisions]
    sources: dict[str, int] = {}
    if event_ids:
        placeholders = ",".join("?" for _ in event_ids)
        rows = store.query(
            f"SELECT source, COUNT(*) AS n FROM diagnoses WHERE event_id IN ({placeholders})"
            " GROUP BY source ORDER BY n DESC",
            tuple(event_ids),
        )
        sources = {str(r["source"]): int(r["n"]) for r in rows}
    for name, count in sources.items():
        print(f"    {name:<34} {count:>5}")

    print(f"\n  -- ACTIONS CHOSEN ------------------------------------------------")
    for name, count in sorted(result.action_counts.items(), key=lambda kv: -kv[1]):
        print(f"    {name:<34} {count:>5}")

    print(f"\n  -- SUPPRESSED, AND BY WHICH RULE ---------------------------------")
    for name, count in sorted(result.reason_counts.items(), key=lambda kv: -kv[1]):
        if name == "ev_positive":
            continue
        print(f"    {name:<34} {count:>5}")

    committed = sum(d.expected_cost_paise for d in result.decisions)
    treatment = sum(1 for d in result.decisions if d.arm.value == "treatment")
    control = len(result.decisions) - treatment
    print(f"\n  -- COMMITTED -----------------------------------------------------")
    print(f"    treatment / holdout control        {treatment} / {control}")
    print(f"    spend committed                    Rs {committed / 100:,.2f}")

    print(
        "\n  No lift figure is printed. Outcomes are not known at decision time on\n"
        "  real data; they arrive later as their own webhooks. Point Razorpay's\n"
        "  webhook at /webhooks/razorpay to close the loop, then the same holdout\n"
        "  arithmetic in `arc run` produces a measured incremental number."
    )

    ok, problem = store.verify_audit_chain()
    print(f"\n  audit chain: {'VERIFIED' if ok else 'BROKEN — ' + str(problem)}\n")
    store.close()
    return 0 if ok else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    """Report what is configured, without printing any secret."""
    settings = _load_settings()
    print("\n  ARC configuration")
    print(f"    policy version      {settings.policy_version}")
    print(f"    taxonomy version    {settings.taxonomy_version}")
    print(f"    database            {settings.db_path}")
    print(f"    dry run             {settings.dry_run}")
    print(f"    kill switch         {settings.kill_switch}")
    print(f"    gateway             {settings.gateway_mode()}", end="")
    if settings.razorpay.configured:
        print(f"  (key {settings.razorpay.key_id[:12]}...)")
    else:
        print("  (no Razorpay credentials; deterministic simulator)")
    print(f"    llm                 {'configured: ' + settings.llm.model if settings.llm.configured else 'not configured — rules-only fallback'}")
    print(f"    scorer              {'trained: ' + str(MODEL_PATH.relative_to(REPO_ROOT)) if MODEL_PATH.exists() else 'not trained — run `arc train`'}")
    print(f"    webhook secret      {'set' if settings.webhook_secret else 'NOT SET — /webhooks/razorpay will reject every request'}")
    print(f"    admin token         {'set' if settings.admin_token else 'NOT SET — admin API will refuse to start'}")

    from arc.diagnose.taxonomy import validate_taxonomy

    problems = validate_taxonomy(settings.taxonomy)
    print(f"    taxonomy validation {'OK' if not problems else str(len(problems)) + ' PROBLEMS'}")
    for problem in problems:
        print(f"      - {problem}")
    print()
    return 0 if not problems else 1


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    settings = _load_settings()
    if not settings.admin_token:
        print(
            "\n  REFUSED: ARC_ADMIN_TOKEN is not set.\n\n"
            "  The admin API can trigger recovery batches and read customer-level\n"
            "  records. Binding it without authentication would expose an\n"
            "  unauthenticated write path into the money pipeline. Set\n"
            "  ARC_ADMIN_TOKEN to a strong random value and retry.\n",
            file=sys.stderr,
        )
        return 2
    uvicorn.run("arc.api:app", host=args.host, port=args.port, log_level="info")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="arc", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("train", help="fit the recoverability scorer")
    p.add_argument("--events", type=int, default=6000)
    p.set_defaults(func=cmd_train)

    p = sub.add_parser("run", help="run a recovery batch")
    p.add_argument("--events", type=int, default=600)
    p.add_argument("--rules-only", action="store_true", help="disable scorer and LLM")
    p.add_argument("--plan-only", action="store_true",
                   help="decide and audit everything, call no adapter")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("compare", help="AI-assisted vs rules-only on the same batch")
    p.add_argument("--events", type=int, default=600)
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("replay", help="reconstruct one decision from the audit log")
    p.add_argument("event_id")
    p.set_defaults(func=cmd_replay)

    p = sub.add_parser("verify-audit", help="recompute the audit hash chain")
    p.set_defaults(func=cmd_verify_audit)

    p = sub.add_parser("reply", help="test inbound Hinglish reply understanding")
    p.add_argument("text")
    p.set_defaults(func=cmd_reply)

    p = sub.add_parser("doctor", help="show configuration and validate it")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("ingest", help="run the pipeline over a real payments export")
    p.add_argument("path", help="path to a .csv dashboard export or .jsonl of webhook bodies")
    p.set_defaults(func=cmd_ingest)

    p = sub.add_parser("serve", help="run the HTTP service")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    p.set_defaults(func=cmd_serve)

    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
