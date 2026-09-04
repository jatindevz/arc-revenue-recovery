"""HTTP service: the live surface of ARC.

Three distinct trust zones, deliberately separated:

* **Unauthenticated:** ``/healthz`` and ``/readyz`` only. Liveness and readiness
  carry no business data, because a load balancer cannot present a credential.
* **Webhook-signed:** ``/webhooks/razorpay``. Authenticated by HMAC-SHA256 over
  the raw request body, verified before the payload is parsed. There is no
  "secret not configured" bypass; without a secret every request is rejected.
* **Bearer-authenticated:** everything under ``/admin`` and the operator console.
  This surface can trigger money movement and read customer-level records, so the
  process refuses to start without ``ARC_ADMIN_TOKEN``.

The webhook handler returns 200 for anything it has durably accepted, including
events it decided to take no action on, because a non-2xx makes Razorpay retry.
It returns 401 on a bad signature and 503 when the service is not ready — the two
cases where a retry is the correct client behaviour.
"""

from __future__ import annotations

import json
import logging
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse

from arc.config import Settings, load_settings
from arc.detect.webhook import WebhookAuthError, verify_bearer, verify_signature
from arc.diagnose.scorer import RecoverabilityScorer
from arc.diagnose.taxonomy import validate_taxonomy
from arc.measure.evaluate import Observation, evaluate
from arc.pipeline import Downtime, RunContext, build_run_context, process_webhook, run_batch
from arc.ratelimit import RateLimiter, from_config
from arc.store import Store, utcnow

logger = logging.getLogger("arc.api")

REPO_ROOT = Path(__file__).resolve().parents[2]
MODEL_PATH = REPO_ROOT / "models" / "recoverability.pkl"

STARTED_AT = utcnow()


# -- process-wide state -------------------------------------------------------
@dataclass
class ServiceState:
    """Shared mutable state for the running service.

    Guarded by one lock rather than made lock-free. The contended objects are the
    job registry and the counters; both are touched rarely enough that a mutex is
    the right trade against the debugging cost of a lock-free version.
    """

    settings: Settings
    store: Store
    scorer: RecoverabilityScorer
    limiter: RateLimiter = field(default_factory=lambda: from_config(None))
    lock: threading.RLock = field(default_factory=threading.RLock)
    jobs: dict[str, dict[str, Any]] = field(default_factory=dict)
    counters: dict[str, int] = field(default_factory=dict)
    kill_switch: bool = False
    customer_profiles: dict[str, dict[str, Any]] = field(default_factory=dict)
    downtimes: list[Downtime] = field(default_factory=list)
    seen_event_ids: OrderedDict[str, int] = field(default_factory=OrderedDict)

    def bump(self, name: str, by: int = 1) -> None:
        with self.lock:
            self.counters[name] = self.counters.get(name, 0) + by

    def note_delivery(self, razorpay_event_id: str | None) -> int:
        """Count deliveries per Razorpay event id and return the new count.

        A byte-identical replay is already harmless — the derived idempotency key
        and its unique index mean no second action can be written. What is missing
        without this is *visibility*: a replay and an ordinary at-least-once retry
        are both absorbed silently, so an operator cannot tell 200 legitimate
        retries from 200 attempts to replay one captured payload. Bounded to the
        most recent ids so a long-running process cannot grow this without limit.
        """
        if not razorpay_event_id:
            return 0
        with self.lock:
            count = self.seen_event_ids.get(razorpay_event_id, 0) + 1
            self.seen_event_ids[razorpay_event_id] = count
            self.seen_event_ids.move_to_end(razorpay_event_id)
            while len(self.seen_event_ids) > 10_000:
                self.seen_event_ids.popitem(last=False)
            return count


STATE: ServiceState | None = None


def state() -> ServiceState:
    if STATE is None:  # pragma: no cover - set during startup
        raise HTTPException(status_code=503, detail="service not initialised")
    return STATE


def _build_state() -> ServiceState:
    settings = load_settings()
    store = Store(settings.db_path)
    scorer = RecoverabilityScorer.load(MODEL_PATH)
    service_cfg = settings.policy.get("service") if isinstance(settings.policy, dict) else None
    return ServiceState(
        settings=settings,
        store=store,
        scorer=scorer,
        limiter=from_config(service_cfg if isinstance(service_cfg, dict) else None),
        kill_switch=settings.kill_switch,
    )


def _context(st: ServiceState, *, now: datetime | None = None) -> RunContext:
    """Fresh RunContext per request or job.

    Not cached: the context carries a circuit breaker and an LLM call budget, and
    both are per-batch concepts. Sharing one across a long-lived process would
    mean yesterday's failures could trip today's breaker.
    """
    ctx = build_run_context(st.settings, st.store, scorer=st.scorer, now=now)
    ctx.profiles = st.customer_profiles
    ctx.downtimes = list(st.downtimes)
    if st.kill_switch:
        ctx.settings = _with_kill_switch(st.settings)
    return ctx


def _with_kill_switch(settings: Settings) -> Settings:
    from dataclasses import replace as dc_replace

    return dc_replace(settings, kill_switch=True)


@asynccontextmanager
async def lifespan(_: FastAPI):
    """Build shared state once, and refuse to serve an unauthenticated admin API.

    ``cmd_serve`` checks the token before it ever reaches uvicorn; this covers
    someone running ``uvicorn arc.api:app`` directly, which is the path that
    actually happens in a container.
    """
    global STATE
    STATE = _build_state()
    if not STATE.settings.admin_token:
        raise RuntimeError(
            "ARC_ADMIN_TOKEN is not set. The admin surface can trigger money "
            "movement; refusing to serve it unauthenticated."
        )
    STATE.store.audit(
        "service_started",
        {
            "policy_version": STATE.settings.policy_version,
            "taxonomy_version": STATE.settings.taxonomy_version,
            "gateway_mode": STATE.settings.gateway_mode(),
            "dry_run": STATE.settings.dry_run,
        },
        actor="service",
    )
    logger.info("ARC service ready; gateway=%s", STATE.settings.gateway_mode())
    try:
        yield
    finally:
        if STATE is not None:
            STATE.store.audit("service_stopped", {}, actor="service")


app = FastAPI(
    title="ARC — Autonomous Recovery Controller",
    description="Failed-payment recovery with measured incremental lift.",
    version="1.0.0",
    docs_url="/admin/docs",
    redoc_url=None,
    openapi_url="/admin/openapi.json",
    lifespan=lifespan,
)


# -- throttling ---------------------------------------------------------------
def _zone_for(path: str) -> str | None:
    """Classify a path into a rate-limit zone, or None to exempt it.

    ``/healthz`` and ``/readyz`` are exempt on purpose: a load balancer polls them
    at a fixed rate and cannot present a credential, so throttling them would let
    a traffic spike mark the service unhealthy and pull it out of rotation. The
    console itself (``/``) is exempt for the same reason a static asset would be —
    it holds no data and one operator loading a page is not the abuse case.
    """
    if path in {"/healthz", "/readyz", "/", "/favicon.ico"}:
        return None
    if path.startswith("/webhooks/"):
        return "webhook"
    if path.startswith("/admin/") or path.startswith("/metrics"):
        return "admin"
    return None


def _client_key(request: Request) -> str:
    """Identify the caller for throttling.

    ``X-Forwarded-For`` is read but only its first hop, and only because ARC is
    expected to sit behind a reverse proxy in any real deployment — without it
    every request would appear to come from the proxy and share one bucket. This
    header is client-controlled and therefore spoofable; that is acceptable for
    throttling, where the worst case is an attacker giving themselves a fresh
    bucket, and unacceptable for anything authorising an action. Nothing in ARC
    authorises on it.
    """
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()[:64]
    client = request.client
    return client.host if client else "unknown"


@app.middleware("http")
async def throttle(request: Request, call_next):
    zone = _zone_for(request.url.path)
    if zone is None:
        return await call_next(request)

    st = STATE
    if st is None:  # pragma: no cover - only before lifespan completes
        return await call_next(request)

    verdict = st.limiter.check(zone, _client_key(request))
    if not verdict.allowed:
        st.bump(f"throttled_{zone}")
        return JSONResponse(
            {
                "detail": f"rate limit exceeded for the {zone} surface",
                "limit_per_minute": verdict.limit,
                "retry_after_seconds": verdict.retry_after_seconds,
            },
            status_code=429,
            headers={"Retry-After": str(verdict.retry_after_seconds)},
        )

    response = await call_next(request)
    if verdict.remaining >= 0:
        response.headers["X-RateLimit-Limit"] = str(verdict.limit)
        response.headers["X-RateLimit-Remaining"] = str(verdict.remaining)
    return response


# -- auth ---------------------------------------------------------------------
def require_admin(authorization: str | None = Header(default=None)) -> ServiceState:
    st = state()
    if not verify_bearer(authorization, st.settings.admin_token):
        st.bump("admin_auth_failures")
        raise HTTPException(status_code=401, detail="invalid or missing bearer token")
    return st


# -- health -------------------------------------------------------------------
@app.get("/healthz")
def healthz() -> dict[str, Any]:
    """Liveness. Deliberately does not touch the database.

    A health check that queries the DB reports unhealthy during a transient lock
    and gets the container killed mid-batch, which turns a hiccup into an outage.
    """
    return {"status": "ok", "uptime_seconds": int((utcnow() - STARTED_AT).total_seconds())}


@app.get("/readyz")
def readyz() -> JSONResponse:
    """Readiness: can this instance actually process an event right now?

    Reports each dependency separately. The scorer and the LLM are listed but do
    not gate readiness, because ARC is designed to run without either — it falls
    back to configured priors and to the deterministic taxonomy. Only the database
    and a valid taxonomy are hard requirements.
    """
    st = state()
    checks: dict[str, Any] = {}
    ready = True

    try:
        st.store.one("SELECT 1")
        checks["database"] = "ok"
    except Exception as exc:
        checks["database"] = f"failed: {exc}"
        ready = False

    problems = validate_taxonomy(st.settings.taxonomy)
    checks["taxonomy"] = "ok" if not problems else f"{len(problems)} problems"
    if problems:
        ready = False

    checks["scorer"] = "loaded" if st.scorer.available else "absent — priors will be used"
    checks["llm"] = "configured" if st.settings.llm.configured else "absent — rules only"
    checks["gateway"] = st.settings.gateway_mode()
    checks["webhook_secret"] = "set" if st.settings.webhook_secret else "MISSING"
    checks["kill_switch"] = st.kill_switch

    return JSONResponse(
        {"ready": ready, "checks": checks}, status_code=200 if ready else 503
    )


@app.get("/metrics")
def metrics(st: ServiceState = Depends(require_admin)) -> PlainTextResponse:
    """Prometheus text exposition.

    Behind the admin token rather than open. These series include recovered rupees
    and per-arm counts; that is business-sensitive, and an open metrics endpoint is
    a common way it leaks.
    """
    rows = st.store.one(
        "SELECT (SELECT COUNT(*) FROM events) AS events,"
        " (SELECT COUNT(*) FROM decisions) AS decisions,"
        " (SELECT COUNT(*) FROM actions) AS actions,"
        " (SELECT COUNT(*) FROM outbox) AS messages,"
        " (SELECT COUNT(*) FROM audit_log) AS audit_rows,"
        " (SELECT COALESCE(SUM(recovered_paise),0) FROM outcomes) AS recovered_paise,"
        " (SELECT COALESCE(SUM(cost_paise),0) FROM actions) AS spend_paise,"
        " (SELECT COUNT(*) FROM taxonomy_proposals WHERE status='pending') AS pending_proposals,"
        " (SELECT COUNT(*) FROM diagnoses WHERE needs_human=1) AS needs_human"
    )
    lines = [
        "# HELP arc_events_total Failure events ingested.",
        "# TYPE arc_events_total counter",
        f"arc_events_total {rows['events']}",
        "# HELP arc_decisions_total Decisions recorded.",
        "# TYPE arc_decisions_total counter",
        f"arc_decisions_total {rows['decisions']}",
        "# HELP arc_actions_total Actions executed.",
        "# TYPE arc_actions_total counter",
        f"arc_actions_total {rows['actions']}",
        "# HELP arc_messages_total Messages rendered into the outbox.",
        "# TYPE arc_messages_total counter",
        f"arc_messages_total {rows['messages']}",
        "# HELP arc_audit_rows_total Rows in the hash-chained audit log.",
        "# TYPE arc_audit_rows_total counter",
        f"arc_audit_rows_total {rows['audit_rows']}",
        "# HELP arc_recovered_paise Total recovered, in paise.",
        "# TYPE arc_recovered_paise gauge",
        f"arc_recovered_paise {rows['recovered_paise']}",
        "# HELP arc_spend_paise Total intervention spend, in paise.",
        "# TYPE arc_spend_paise gauge",
        f"arc_spend_paise {rows['spend_paise']}",
        "# HELP arc_pending_taxonomy_proposals LLM proposals awaiting human review.",
        "# TYPE arc_pending_taxonomy_proposals gauge",
        f"arc_pending_taxonomy_proposals {rows['pending_proposals']}",
        "# HELP arc_needs_human Diagnoses escalated to a human.",
        "# TYPE arc_needs_human gauge",
        f"arc_needs_human {rows['needs_human']}",
        "# HELP arc_kill_switch_enabled 1 when all outbound action is halted.",
        "# TYPE arc_kill_switch_enabled gauge",
        f"arc_kill_switch_enabled {int(st.kill_switch)}",
    ]
    with st.lock:
        for name, value in sorted(st.counters.items()):
            lines += [f"# TYPE arc_{name} counter", f"arc_{name} {value}"]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain; version=0.0.4")


# -- webhook ------------------------------------------------------------------
@app.post("/webhooks/razorpay")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: str | None = Header(default=None),
    x_razorpay_event_id: str | None = Header(default=None),
) -> JSONResponse:
    """Ingest one Razorpay webhook and process it through the full pipeline.

    Order of operations matters. The raw bytes are read and the HMAC verified
    before anything is parsed, so a forged payload never reaches the normalizer.
    """
    st = state()
    raw = await request.body()

    try:
        verify_signature(raw, x_razorpay_signature, st.settings.webhook_secret)
    except WebhookAuthError as exc:
        st.bump("webhook_rejected")
        st.store.audit(
            "webhook_rejected",
            {"reason": str(exc), "razorpay_event_id": x_razorpay_event_id, "bytes": len(raw)},
            actor="webhook",
        )
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        st.bump("webhook_malformed")
        # A signed but unparseable body is our problem, not a delivery problem.
        # 200 stops Razorpay retrying a payload that will never parse.
        st.store.audit("webhook_malformed", {"error": str(exc)}, actor="webhook")
        return JSONResponse({"accepted": False, "reason": "malformed json"}, status_code=200)

    st.bump("webhook_accepted")
    deliveries = st.note_delivery(x_razorpay_event_id)
    if deliveries > 1:
        # Not an error and not blocked: at-least-once delivery makes repeats
        # ordinary. Recorded separately so an operator can distinguish Razorpay
        # retrying from someone replaying one captured payload at volume.
        st.bump("webhook_repeat_delivery")
        st.store.audit(
            "webhook_repeat_delivery",
            {"razorpay_event_id": x_razorpay_event_id, "delivery_count": deliveries},
            actor="webhook",
        )
    event_name = payload.get("event", "")
    if event_name not in {"payment.failed", "subscription.charged.failed", "order.paid"}:
        st.store.audit("webhook_ignored", {"event": event_name}, actor="webhook")
        return JSONResponse({"accepted": True, "processed": False, "reason": f"event {event_name} not handled"})

    ctx = _context(st)
    result = process_webhook(ctx, payload, simulate=st.settings.gateway_mode() == "mock")

    if result.duplicate:
        st.bump("webhook_duplicate")
        return JSONResponse({"accepted": True, "processed": False, "reason": "duplicate event"})
    if result.error:
        st.bump("webhook_event_error")
        return JSONResponse({"accepted": True, "processed": False, "error": result.error}, status_code=200)

    decision = result.decision
    assert decision is not None and result.diagnosis is not None
    return JSONResponse(
        {
            "accepted": True,
            "processed": True,
            "event_id": result.event.event_id if result.event else None,
            "failure_class": result.diagnosis.failure_class.value,
            "diagnosis_source": result.diagnosis.source,
            "arm": decision.arm.value,
            "action": decision.action.value,
            "reason_code": decision.reason_code,
            "expected_value_paise": decision.expected_value_paise,
            "scheduled_for": decision.scheduled_for.isoformat(),
        }
    )


# -- admin: batches -----------------------------------------------------------
def _run_job(st: ServiceState, job_id: str, n_events: int, rules_only: bool) -> None:
    from arc.llm.client import StubLLMClient
    from arc.simulate.generator import GeneratorConfig, generate_batch

    def progress(done: int, total: int) -> None:
        with st.lock:
            st.jobs[job_id].update(processed=done, total=total)

    try:
        now = datetime.now(timezone.utc)
        config = GeneratorConfig(seed=st.settings.seed + int(time.time()) % 1000)
        webhooks, customers = generate_batch(config, n_events=n_events, now=now)
        st.customer_profiles = {c["customer_id"]: c for c in customers}
        st.downtimes = [
            Downtime(
                instrument=config.downtime_bank,
                until=now + timedelta(hours=config.downtime_hours),
            )
        ]

        scorer = RecoverabilityScorer(None, {}) if rules_only else st.scorer
        ctx = build_run_context(
            st.settings,
            st.store,
            llm=StubLLMClient() if rules_only else None,
            scorer=scorer,
            now=now,
        )
        ctx.profiles = st.customer_profiles
        ctx.downtimes = list(st.downtimes)
        if st.kill_switch:
            ctx.settings = _with_kill_switch(st.settings)

        result = run_batch(ctx, webhooks, run_id=job_id, simulate=True, on_progress=progress)
        evaluation = evaluate(
            result.observations,
            margin_rate=float(st.settings.policy.get("economics", {}).get("margin_rate", 1.0)),
            bootstrap_iterations=int(
                st.settings.policy.get("experiment", {}).get("bootstrap_iterations", 2000)
            ),
            confidence=float(
                st.settings.policy.get("experiment", {}).get("confidence_level", 0.95)
            ),
            seed=st.settings.seed,
        )
        chain_ok, chain_problem = st.store.verify_audit_chain()
        with st.lock:
            st.jobs[job_id].update(
                status="completed",
                finished_at=utcnow().isoformat(),
                evaluation=evaluation.as_dict(),
                action_counts=result.action_counts,
                reason_counts=result.reason_counts,
                llm_usage=result.llm_usage,
                scorer_metrics=scorer.metrics,
                gateway_mode=result.gateway_mode,
                dry_run=result.dry_run,
                breaker_tripped=result.breaker_tripped,
                breaker_reason=result.breaker_reason,
                n_duplicate=result.n_duplicate,
                audit_chain_ok=chain_ok,
                audit_chain_problem=chain_problem,
            )
    except Exception as exc:  # pragma: no cover - defensive
        logger.exception("batch job failed")
        with st.lock:
            st.jobs[job_id].update(
                status="failed", error=f"{type(exc).__name__}: {exc}"[:500],
                finished_at=utcnow().isoformat(),
            )


@app.post("/admin/batch")
def start_batch(
    body: dict[str, Any] | None = None, st: ServiceState = Depends(require_admin)
) -> dict[str, Any]:
    """Start a recovery batch in the background and return a job handle.

    Asynchronous because a batch takes long enough that a synchronous request
    would hit proxy timeouts, and because the operator console polls progress.
    """
    body = body or {}
    n_events = max(1, min(int(body.get("events", 300)), 5000))
    rules_only = bool(body.get("rules_only", False))
    job_id = f"run_{uuid.uuid4().hex[:10]}"
    with st.lock:
        running = [j for j in st.jobs.values() if j["status"] == "running"]
        if running:
            raise HTTPException(
                status_code=409,
                detail=f"batch {running[0]['job_id']} is still running; "
                "concurrent batches would double-count the shared attempt caps",
            )
        st.jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "started_at": utcnow().isoformat(),
            "requested_events": n_events,
            "rules_only": rules_only,
            "processed": 0,
            "total": n_events,
        }
    st.store.audit(
        "batch_started",
        {"job_id": job_id, "events": n_events, "rules_only": rules_only},
        actor="admin",
    )
    threading.Thread(
        target=_run_job, args=(st, job_id, n_events, rules_only), daemon=True
    ).start()
    return {"job_id": job_id, "status": "running", "poll": f"/admin/batch/{job_id}"}


@app.get("/admin/batch/{job_id}")
def batch_status(job_id: str, st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    with st.lock:
        job = st.jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="no such job")
    return job


def _evaluation_from_store(st: ServiceState) -> dict[str, Any] | None:
    """Rebuild the evaluation from persisted rows.

    The in-memory job registry is lost on restart, so a reviewer who runs
    ``make demo`` and then ``make serve`` would otherwise open the console to empty
    cards despite a completed batch sitting in the database. The evaluation is a
    pure function of stored observations, so it can simply be recomputed.
    """
    from arc.enums import Arm

    rows = st.store.query(
        "SELECT o.event_id, o.arm, o.outcome, o.recovered_paise, o.intervention_cost_paise,"
        " e.amount_paise, d.failure_class, d.source, d.needs_human, dc.action"
        " FROM outcomes o"
        " JOIN events e ON e.event_id = o.event_id"
        " LEFT JOIN diagnoses d ON d.event_id = o.event_id"
        " LEFT JOIN decisions dc ON dc.event_id = o.event_id"
    )
    if not rows:
        return None

    observations = [
        Observation(
            event_id=r["event_id"],
            arm=Arm(r["arm"]),
            amount_paise=int(r["amount_paise"]),
            recovered=r["outcome"] == "recovered",
            recovered_paise=int(r["recovered_paise"] or 0),
            intervention_cost_paise=int(r["intervention_cost_paise"] or 0),
            acted=r["action"] not in {None, "no_action", "human_review"},
            failure_class=r["failure_class"] or "unknown",
            diagnosis_source=r["source"] or "default",
            uplift_source="model" if st.scorer.available else "prior",
            needs_human=bool(r["needs_human"]) or r["action"] == "human_review",
        )
        for r in rows
    ]
    evaluation = evaluate(
        observations,
        margin_rate=float(st.settings.policy.get("economics", {}).get("margin_rate", 1.0)),
        bootstrap_iterations=int(
            st.settings.policy.get("experiment", {}).get("bootstrap_iterations", 2000)
        ),
        confidence=float(
            st.settings.policy.get("experiment", {}).get("confidence_level", 0.95)
        ),
        seed=st.settings.seed,
    )
    actions = {
        r["action"]: r["n"]
        for r in st.store.query("SELECT action, COUNT(*) AS n FROM decisions GROUP BY action")
    }
    reasons = {
        r["reason_code"]: r["n"]
        for r in st.store.query(
            "SELECT reason_code, COUNT(*) AS n FROM decisions GROUP BY reason_code"
        )
    }
    chain_ok, chain_problem = st.store.verify_audit_chain()
    run = st.store.one(
        "SELECT run_id FROM runs WHERE finished_at IS NOT NULL ORDER BY started_at DESC LIMIT 1"
    )
    return {
        "job_id": run["run_id"] if run else "reconstructed",
        "status": "completed",
        "started_at": "",
        "source": "reconstructed from the database",
        "processed": len(observations),
        "total": len(observations),
        "evaluation": evaluation.as_dict(),
        "action_counts": actions,
        "reason_counts": reasons,
        # Per-batch LLM usage is not persisted; the run-level source breakdown in
        # the evaluation is the durable record of what the model contributed.
        "llm_usage": {"calls": 0, "cache_hits": 0, "errors": 0},
        "scorer_metrics": st.scorer.metrics,
        "gateway_mode": st.settings.gateway_mode(),
        "dry_run": st.settings.dry_run,
        "breaker_tripped": False,
        "breaker_reason": None,
        "audit_chain_ok": chain_ok,
        "audit_chain_problem": chain_problem,
    }


@app.get("/admin/batches")
def batch_list(st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    with st.lock:
        jobs = sorted(st.jobs.values(), key=lambda j: j["started_at"], reverse=True)
    if not any(j["status"] == "completed" for j in jobs):
        reconstructed = _evaluation_from_store(st)
        if reconstructed:
            jobs = jobs + [reconstructed]
    return {"jobs": jobs[:25]}


# -- admin: read models -------------------------------------------------------
@app.get("/admin/summary")
def summary(st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    """Everything the console header needs, in one query round trip."""
    totals = st.store.one(
        "SELECT (SELECT COUNT(*) FROM events) AS events,"
        " (SELECT COUNT(*) FROM decisions) AS decisions,"
        " (SELECT COUNT(*) FROM actions) AS actions,"
        " (SELECT COUNT(*) FROM outbox) AS messages,"
        " (SELECT COUNT(*) FROM audit_log) AS audit_rows,"
        " (SELECT COUNT(*) FROM taxonomy_proposals WHERE status='pending') AS pending_proposals,"
        " (SELECT COUNT(*) FROM diagnoses WHERE needs_human=1) AS needs_human,"
        " (SELECT COALESCE(SUM(amount_paise),0) FROM events) AS exposed_paise,"
        " (SELECT COALESCE(SUM(recovered_paise),0) FROM outcomes) AS recovered_paise,"
        " (SELECT COALESCE(SUM(cost_paise),0) FROM actions) AS spend_paise"
    )
    arms = {
        row["arm"]: {"n": row["n"], "recovered": row["recovered"], "recovered_paise": row["paise"]}
        for row in st.store.query(
            "SELECT arm, COUNT(*) AS n,"
            " SUM(CASE WHEN outcome='recovered' THEN 1 ELSE 0 END) AS recovered,"
            " COALESCE(SUM(recovered_paise),0) AS paise FROM outcomes GROUP BY arm"
        )
    }
    sources = {
        row["source"]: row["n"]
        for row in st.store.query("SELECT source, COUNT(*) AS n FROM diagnoses GROUP BY source")
    }
    return {
        "totals": dict(totals) if totals else {},
        "arms": arms,
        "diagnosis_sources": sources,
        "config": {
            "policy_version": st.settings.policy_version,
            "taxonomy_version": st.settings.taxonomy_version,
            "gateway_mode": st.settings.gateway_mode(),
            "dry_run": st.settings.dry_run,
            "kill_switch": st.kill_switch,
            "llm_model": st.settings.llm.model if st.settings.llm.configured else None,
            "scorer": st.scorer.version if st.scorer.available else None,
            "scorer_metrics": st.scorer.metrics,
        },
    }


@app.get("/admin/events")
def event_list(
    limit: int = 50,
    needs_human: bool = False,
    st: ServiceState = Depends(require_admin),
) -> dict[str, Any]:
    limit = max(1, min(limit, 500))
    where = "WHERE d.needs_human = 1" if needs_human else ""
    rows = st.store.query(
        "SELECT e.event_id, e.amount_paise, e.method, e.loss_kind, e.error_reason,"
        " d.failure_class, d.source, d.confidence, d.needs_human,"
        " dc.action, dc.arm, dc.reason_code, dc.expected_value_paise,"
        " o.outcome, o.recovered_paise"
        " FROM events e"
        " LEFT JOIN diagnoses d ON d.event_id = e.event_id"
        " LEFT JOIN decisions dc ON dc.event_id = e.event_id"
        " LEFT JOIN outcomes o ON o.event_id = e.event_id"
        f" {where} ORDER BY e.amount_paise DESC LIMIT ?",
        (limit,),
    )
    return {"events": [dict(r) for r in rows]}


@app.get("/admin/events/{event_id}")
def event_detail(event_id: str, st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    """The full decision trace for one event — the audit answer to "why this?"."""
    event_row = st.store.one("SELECT payload FROM events WHERE event_id = ?", (event_id,))
    if not event_row:
        raise HTTPException(status_code=404, detail="no such event")

    diagnosis = st.store.one("SELECT * FROM diagnoses WHERE event_id = ?", (event_id,))
    decisions = []
    for row in st.store.query(
        "SELECT * FROM decisions WHERE event_id = ? ORDER BY seq", (event_id,)
    ):
        record = dict(row)
        record["payload"] = json.loads(row["payload"])
        decisions.append(record)
    return {
        "event": json.loads(event_row["payload"]),
        "diagnosis": dict(diagnosis) if diagnosis else None,
        "decisions": decisions,
        "actions": [
            dict(r) for r in st.store.query("SELECT * FROM actions WHERE event_id = ?", (event_id,))
        ],
        "messages": [
            dict(r) for r in st.store.query("SELECT * FROM outbox WHERE event_id = ?", (event_id,))
        ],
        "outcome": (
            dict(o)
            if (o := st.store.one("SELECT * FROM outcomes WHERE event_id = ?", (event_id,)))
            else None
        ),
        "audit": [
            dict(r)
            for r in st.store.query(
                "SELECT seq, ts, kind, payload, row_hash FROM audit_log"
                " WHERE event_id = ? ORDER BY seq",
                (event_id,),
            )
        ],
    }


@app.get("/admin/outbox")
def outbox_list(limit: int = 50, st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    """Rendered messages with the compliance metadata that authorised each one."""
    rows = st.store.query(
        "SELECT * FROM outbox ORDER BY id DESC LIMIT ?", (max(1, min(limit, 500)),)
    )
    return {"messages": [dict(r) for r in rows]}


@app.get("/admin/proposals")
def proposal_list(st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    """LLM classifications awaiting human promotion into the deterministic rules."""
    rows = st.store.query(
        "SELECT * FROM taxonomy_proposals ORDER BY occurrences DESC, confidence DESC"
    )
    return {"proposals": [dict(r) for r in rows]}


@app.post("/admin/proposals/{proposal_id}/{verdict}")
def proposal_review(
    proposal_id: int, verdict: str, st: ServiceState = Depends(require_admin)
) -> dict[str, Any]:
    """Record a human verdict on an LLM proposal.

    Approval marks the signature as ready to be written into ``taxonomy.yaml``; it
    does not edit the file. Config that gates money movement changes through a
    reviewed commit, not through an HTTP call.
    """
    if verdict not in {"approve", "reject"}:
        raise HTTPException(status_code=400, detail="verdict must be approve or reject")
    row = st.store.one("SELECT * FROM taxonomy_proposals WHERE id = ?", (proposal_id,))
    if not row:
        raise HTTPException(status_code=404, detail="no such proposal")
    status = "approved" if verdict == "approve" else "rejected"
    st.store.execute(
        "UPDATE taxonomy_proposals SET status = ? WHERE id = ?", (status, proposal_id)
    )
    st.store.audit(
        "taxonomy_proposal_reviewed",
        {
            "proposal_id": proposal_id,
            "signature": row["error_signature"],
            "proposed_class": row["proposed_class"],
            "verdict": status,
            "note": "approval records intent; taxonomy.yaml still changes by commit",
        },
        actor="human",
    )
    return {"proposal_id": proposal_id, "status": status}


@app.get("/admin/audit")
def audit_tail(limit: int = 100, st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    rows = st.store.query(
        "SELECT seq, ts, actor, event_id, kind, payload, prev_hash, row_hash"
        " FROM audit_log ORDER BY seq DESC LIMIT ?",
        (max(1, min(limit, 1000)),),
    )
    return {"rows": [dict(r) for r in rows]}


@app.get("/admin/audit/verify")
def audit_verify(st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    total = st.store.one("SELECT COUNT(*) AS n FROM audit_log")
    ok, problem = st.store.verify_audit_chain()
    return {"rows": total["n"] if total else 0, "verified": ok, "problem": problem}


@app.post("/admin/reply")
def parse_reply(
    body: dict[str, Any], st: ServiceState = Depends(require_admin)
) -> dict[str, Any]:
    """Interpret one inbound customer reply.

    Opt-out detection runs deterministically before the model is consulted, so
    honouring a withdrawal of consent never depends on a provider being up.
    """
    text = str(body.get("text", "")).strip()
    if not text:
        raise HTTPException(status_code=400, detail="text is required")

    from arc.llm.client import LLMClient, SqliteCache
    from arc.llm.reply_parser import analyze_reply

    client = LLMClient(
        api_key=st.settings.llm.api_key,
        base_url=st.settings.llm.base_url,
        model=st.settings.llm.model,
        timeout=st.settings.llm.timeout_seconds,
        cache=SqliteCache(st.store),
    )
    analysis = analyze_reply(client, text, now=utcnow())
    st.store.audit(
        "reply_analyzed",
        {"intent": analysis.intent.value, "source": analysis.source,
         "confidence": analysis.confidence, "needs_human": analysis.needs_human},
        actor="admin",
    )
    return {
        "intent": analysis.intent.value,
        "source": analysis.source,
        "confidence": analysis.confidence,
        "effect": analysis.effect,
        "promised_at": analysis.promised_at.isoformat() if analysis.promised_at else None,
        "needs_human": analysis.needs_human,
        "rationale": analysis.rationale,
    }


@app.post("/admin/killswitch")
def killswitch(
    body: dict[str, Any], st: ServiceState = Depends(require_admin)
) -> dict[str, Any]:
    """Halt or resume all outbound action.

    Takes effect on the next decision rather than cancelling work already
    executed, and that limit is stated rather than papered over: the switch stops
    new spend, it does not recall a message already handed to the outbox.
    """
    enabled = bool(body.get("enabled"))
    with st.lock:
        st.kill_switch = enabled
    st.store.audit("kill_switch_toggled", {"enabled": enabled}, actor="admin")
    return {"kill_switch": enabled}


@app.get("/admin/config")
def config_view(st: ServiceState = Depends(require_admin)) -> dict[str, Any]:
    """The contestable numbers, served so a reviewer can read the policy live.

    No secrets: credentials are reported as configured/absent only.
    """
    return {
        "policy": st.settings.policy,
        "templates": st.settings.templates,
        "taxonomy_version": st.settings.taxonomy_version,
        "credentials": {
            "razorpay": "configured (test mode)" if st.settings.razorpay.configured else "absent",
            "llm": "configured" if st.settings.llm.configured else "absent",
            "webhook_secret": "set" if st.settings.webhook_secret else "absent",
            "admin_token": "set",
        },
    }


# -- console ------------------------------------------------------------------
@app.get("/", response_class=HTMLResponse)
def console() -> HTMLResponse:
    """Operator console.

    Served unauthenticated because it contains no data — it is a static shell that
    asks for the admin token and then calls the same authenticated JSON API any
    other client would use. Nothing sensitive ships in this document.
    """
    from arc.console import CONSOLE_HTML

    return HTMLResponse(CONSOLE_HTML)


@app.get("/favicon.ico")
def favicon() -> Response:
    return Response(status_code=204)
