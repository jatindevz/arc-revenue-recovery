"""Operator console — a single self-contained HTML document.

No build step, no CDN, no framework. Two reasons that is the right call here
rather than laziness: a reviewer cloning this repo on a train must get a working
console with no network, and a CDN script tag on a page that holds an admin
bearer token is a supply-chain hole for no benefit.

The document ships with no data in it. It prompts for the admin token, keeps it
in ``sessionStorage``, and calls the same authenticated JSON API any other client
would use — so what a reviewer sees in the console is exactly what the API
returns, not a separately-rendered story.
"""

CONSOLE_HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>ARC — Autonomous Recovery Controller</title>
<style>
:root{
  --bg:#0d1117; --panel:#161b22; --panel2:#1c2230; --line:#2a3038; --ink:#e6edf3;
  --dim:#8b949e; --acc:#3b82f6; --pos:#3fb950; --neg:#f85149; --warn:#d29922;
  --mono:ui-monospace,SFMono-Regular,"SF Mono",Menlo,Consolas,monospace;
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:14px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
a{color:var(--acc)}
header{position:sticky;top:0;z-index:20;background:rgba(13,17,23,.92);
  backdrop-filter:blur(8px);border-bottom:1px solid var(--line);padding:12px 20px;
  display:flex;flex-wrap:wrap;gap:14px;align-items:center}
.brand{font-weight:700;font-size:15px;letter-spacing:-.01em}
.brand span{color:var(--dim);font-weight:400}
.chips{display:flex;flex-wrap:wrap;gap:6px;margin-left:auto}
.chip{font:11px/1 var(--mono);padding:5px 8px;border:1px solid var(--line);
  border-radius:5px;color:var(--dim);background:var(--panel)}
.chip b{color:var(--ink);font-weight:600}
.chip.ok{border-color:#1f6f3f;color:#7ee2a8}
.chip.bad{border-color:#6e2724;color:#ff9d97}
.chip.warn{border-color:#6d5013;color:#e8c25a}
main{max-width:1500px;margin:0 auto;padding:20px}
h2{font-size:12px;text-transform:uppercase;letter-spacing:.09em;color:var(--dim);
  margin:26px 0 10px;font-weight:600}
h2:first-child{margin-top:0}
.panel{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:16px}
.grid{display:grid;gap:12px;grid-template-columns:repeat(auto-fit,minmax(190px,1fr))}
.kpi{background:var(--panel);border:1px solid var(--line);border-radius:10px;padding:13px 15px}
.kpi .k{font-size:10.5px;text-transform:uppercase;letter-spacing:.07em;color:var(--dim)}
.kpi .v{font:600 21px/1.25 var(--mono);margin-top:5px;font-variant-numeric:tabular-nums}
.kpi .n{font-size:11.5px;color:var(--dim);margin-top:5px}
.kpi.hero{border-color:#2d5a8a;background:linear-gradient(160deg,#16243a,#161b22)}
.pos{color:var(--pos)} .neg{color:var(--neg)} .warn{color:var(--warn)} .dim{color:var(--dim)}
button{font:600 13px/1 inherit;padding:9px 15px;border-radius:7px;border:1px solid var(--line);
  background:var(--panel2);color:var(--ink);cursor:pointer}
button:hover:not(:disabled){border-color:#3d4653}
button:disabled{opacity:.45;cursor:not-allowed}
button.primary{background:var(--acc);border-color:var(--acc);color:#fff}
button.danger{background:#3b1d1d;border-color:#6e2724;color:#ff9d97}
button.tiny{font-size:11px;padding:5px 9px}
input,select{font:13px/1 inherit;padding:8px 10px;border-radius:7px;border:1px solid var(--line);
  background:#0d1117;color:var(--ink)}
input[type=number]{width:96px}
.row{display:flex;flex-wrap:wrap;gap:10px;align-items:center}
label.inline{display:flex;gap:6px;align-items:center;color:var(--dim);font-size:12.5px}
table{width:100%;border-collapse:collapse;font-size:13px}
th{text-align:left;font-size:10.5px;text-transform:uppercase;letter-spacing:.06em;
  color:var(--dim);padding:8px 10px;border-bottom:1px solid var(--line);
  position:sticky;top:0;background:var(--panel)}
td{padding:8px 10px;border-bottom:1px solid #21262d;vertical-align:top}
tbody tr:last-child td{border-bottom:none}
tbody tr.clickable{cursor:pointer}
tbody tr.clickable:hover{background:var(--panel2)}
td.num,th.num{text-align:right;font-family:var(--mono);font-variant-numeric:tabular-nums}
code,.mono{font-family:var(--mono);font-size:12px}
.tag{display:inline-block;font:11px/1 var(--mono);padding:3px 6px;border-radius:4px;
  background:var(--panel2);border:1px solid var(--line);color:var(--dim)}
.tag.t{border-color:#2d5a8a;color:#79b8ff}
.tag.c{border-color:#6d5013;color:#e8c25a}
.tag.llm{border-color:#5a3d8a;color:#c9a8ff}
.tag.rule{border-color:#1f6f3f;color:#7ee2a8}
.scroll{max-height:420px;overflow:auto;border:1px solid var(--line);border-radius:10px;
  background:var(--panel);scrollbar-gutter:stable}
/* Minimal scrollbars. The platform default is a wide light-grey bar that reads as
   a rendering bug on a dark panel, and on a page this dense there are up to six of
   them visible at once. Firefox gets the standard two-property form; Chromium and
   Safari need the vendor pseudo-elements, which are additive rather than a
   fallback — both blocks are required for full coverage. `scrollbar-gutter:stable`
   above reserves the track so a table does not shift sideways when rows arrive and
   the bar appears. */
*{scrollbar-width:thin;scrollbar-color:#333b47 transparent}
::-webkit-scrollbar{width:9px;height:9px}
::-webkit-scrollbar-track{background:transparent}
::-webkit-scrollbar-thumb{background:#333b47;border-radius:5px;
  border:2px solid transparent;background-clip:content-box}
::-webkit-scrollbar-thumb:hover{background:#48525f;background-clip:content-box}
::-webkit-scrollbar-corner{background:transparent}
.bar{height:7px;border-radius:4px;background:#21262d;overflow:hidden}
.bar i{display:block;height:100%;background:var(--acc);transition:width .25s}
.note{font-size:12px;color:var(--dim);line-height:1.55}
.banner{border:1px solid #6d5013;background:#1e1803;border-radius:8px;padding:11px 14px;
  font-size:12.5px;color:#e8c25a;margin-bottom:16px}
.split{display:grid;gap:14px;grid-template-columns:1fr 1fr}
@media(max-width:1000px){.split{grid-template-columns:1fr}}
dialog{border:1px solid var(--line);border-radius:12px;background:var(--panel);color:var(--ink);
  padding:0;max-width:960px;width:94vw;max-height:88vh}
dialog::backdrop{background:rgba(0,0,0,.72)}
/* Flex only while open, because `dialog` relies on display:none when closed.
   The body was previously sized with calc(88vh - 60px), which assumed a
   single-line header — on a narrow window the title wraps, the head grows past
   60px, and the last rows of a decision trace fall outside the dialog with no
   way to reach them. Letting flex distribute the height removes the assumption. */
dialog[open]{display:flex;flex-direction:column}
.dlg-head{display:flex;gap:12px;align-items:center;padding:14px 18px;
  border-bottom:1px solid var(--line);background:var(--panel);flex:0 0 auto}
.dlg-body{padding:18px;overflow:auto;flex:1 1 auto;min-height:0}
.trace{font-family:var(--mono);font-size:12px;white-space:pre-wrap;color:var(--dim)}
.gate{color:var(--neg)}
#gate{max-width:520px;margin:60px auto}
.hidden{display:none!important}
.spin{display:inline-block;width:12px;height:12px;border:2px solid var(--line);
  border-top-color:var(--acc);border-radius:50%;animation:s .7s linear infinite}
@keyframes s{to{transform:rotate(360deg)}}
</style></head><body>
<header>
  <div class="brand">ARC <span>— Autonomous Recovery Controller</span></div>
  <div class="chips" id="chips"></div>
</header>

<main>
<section id="gate" class="panel">
  <h2 style="margin-top:0">Admin token required</h2>
  <p class="note">This console holds no data of its own. It calls the same
  bearer-authenticated JSON API any other client would use, so it cannot show you
  anything the API would not. The token is kept in <code>sessionStorage</code> and
  never written to disk.</p>
  <div class="row" style="margin-top:14px">
    <input id="token" type="password" placeholder="ARC_ADMIN_TOKEN" style="flex:1;min-width:240px">
    <button class="primary" onclick="signIn()">Connect</button>
  </div>
  <p class="note" id="gateErr" style="color:var(--neg);margin-top:10px"></p>
</section>

<div id="app" class="hidden">
  <div class="banner" id="envBanner"></div>

  <h2>Run a recovery batch</h2>
  <div class="panel">
    <div class="row">
      <label class="inline">events <input id="nEvents" type="number" value="400" min="1" max="5000"></label>
      <label class="inline"><input id="rulesOnly" type="checkbox"> rules-only (no model, no LLM)</label>
      <button class="primary" id="runBtn" onclick="runBatch()">Run batch</button>
      <button onclick="loadAll()">Refresh</button>
      <span id="runState" class="note"></span>
    </div>
    <div class="bar" style="margin-top:12px"><i id="prog" style="width:0"></i></div>
    <p class="note" style="margin:10px 0 0">Each event is randomised into a treatment or a
    holdout control arm before anything is scored. The control arm is what makes the
    recovered-rupees figure falsifiable rather than asserted — without it you can only
    report gross recovery, which includes every payment that would have retried on its own.</p>
  </div>

  <h2>Recovery, measured against a randomised holdout</h2>
  <div class="grid" id="kpis"></div>
  <p class="note" id="ciNote" style="margin-top:10px"></p>

  <div class="split" style="margin-top:14px">
    <div>
      <h2>Where each diagnosis came from</h2>
      <div class="panel" id="sources"></div>
    </div>
    <div>
      <h2>Actions chosen, and what was suppressed</h2>
      <div class="panel" id="actions"></div>
    </div>
  </div>

  <h2>Lift by root cause</h2>
  <div class="scroll"><table id="byClass"><thead><tr>
    <th>root cause</th><th class="num">n</th><th class="num">treated</th>
    <th class="num">control</th><th class="num">lift</th><th>power</th>
  </tr></thead><tbody></tbody></table></div>

  <h2>Events — click any row for the full decision trace</h2>
  <div class="row" style="margin-bottom:10px">
    <label class="inline"><input id="onlyHuman" type="checkbox" onchange="loadEvents()">
      only events escalated to a human</label>
  </div>
  <div class="scroll"><table id="events"><thead><tr>
    <th>event</th><th class="num">amount</th><th>root cause</th><th>via</th>
    <th>arm</th><th>action</th><th>reason code</th><th>outcome</th>
  </tr></thead><tbody></tbody></table></div>

  <h2>LLM proposals awaiting human promotion into the rulebook</h2>
  <div class="panel" style="margin-bottom:10px"><p class="note" style="margin:0">
    When the deterministic taxonomy has never seen an error signature, the model
    classifies it into the existing closed enum and files the result here. Approving a
    proposal records the human verdict — it does not edit
    <code>config/taxonomy.yaml</code>. Config that decides whether money moves changes
    through a reviewed commit, not an HTTP call. The model's job is to make itself
    redundant one rule at a time.</p></div>
  <div class="scroll"><table id="proposals"><thead><tr>
    <th>error signature</th><th>proposed class</th><th>retryability</th>
    <th class="num">conf</th><th class="num">seen</th><th>rationale</th><th></th>
  </tr></thead><tbody></tbody></table></div>

  <h2>Outbox — rendered messages and the compliance metadata that authorised them</h2>
  <div class="panel" style="margin-bottom:10px"><p class="note" style="margin:0">
    Under India's DLT regime the message body must match a template already registered
    against a registered sender header. That is why no model writes copy here: rendering
    is deterministic substitution into a pre-registered template, and the only choice is
    which registered variant to use. Nothing in this repo is wired to a transport — this
    table is the terminal sink.</p></div>
  <div class="scroll"><table id="outbox"><thead><tr>
    <th>template</th><th>header</th><th>category</th><th>channel</th>
    <th>send after</th><th>body</th>
  </tr></thead><tbody></tbody></table></div>

  <h2>Audit chain</h2>
  <div class="panel">
    <div class="row">
      <button onclick="verifyAudit()">Recompute the whole chain</button>
      <span id="auditState" class="note"></span>
    </div>
    <p class="note" style="margin:10px 0 0">Every row commits to its predecessor's hash,
    so altering any historical record invalidates everything after it. Verification is
    exposed here and asserted in the test suite, because an audit log nobody checks is
    decoration.</p>
    <div class="scroll" style="margin-top:12px;max-height:280px"><table id="audit"><thead><tr>
      <th class="num">seq</th><th>time</th><th>actor</th><th>kind</th><th>hash</th>
    </tr></thead><tbody></tbody></table></div>
  </div>

  <h2>Inbound reply understanding</h2>
  <div class="panel">
    <div class="row">
      <input id="replyText" placeholder="salary aayegi 5 tarikh ko, tab pay kar dunga"
        style="flex:1;min-width:260px">
      <button onclick="testReply()">Interpret</button>
    </div>
    <div id="replyOut" class="note" style="margin-top:12px"></div>
    <p class="note" style="margin:10px 0 0">Opt-out detection runs deterministically
    <em>before</em> the model is consulted: honouring a withdrawal of consent is a legal
    obligation and cannot be contingent on a provider being reachable. The model only
    supplies intent and a relative day count; the actual date is re-derived locally and
    bounded.</p>
  </div>

  <h2 style="margin-top:30px">Stop everything</h2>
  <div class="panel">
    <div class="row">
      <button class="danger" onclick="toggleKill(true)">Engage kill switch</button>
      <button onclick="toggleKill(false)">Release</button>
      <span id="killState" class="note"></span>
    </div>
    <p class="note" style="margin:10px 0 0">Takes effect on the next decision. It stops new
    spend; it does not recall a message already handed to the outbox. Stating that limit is
    more useful than implying a reach the switch does not have.</p>
  </div>
</div>
</main>

<dialog id="trace"><div class="dlg-head">
  <strong id="traceTitle">Decision trace</strong>
  <button class="tiny" style="margin-left:auto" onclick="document.getElementById('trace').close()">Close</button>
</div><div class="dlg-body" id="traceBody"></div></dialog>
<script>
let TOKEN = sessionStorage.getItem('arc_token') || '';
let LAST = null;

const $ = id => document.getElementById(id);
const esc = s => String(s == null ? '' : s).replace(/[&<>"']/g,
  c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const rup = p => '\u20b9' + (Number(p||0)/100).toLocaleString('en-IN',
  {minimumFractionDigits:2, maximumFractionDigits:2});
const pct = x => (x==null ? '\u2014' : (x>=0?'+':'') + (x*100).toFixed(2) + '%');
const rate = x => (x==null ? '\u2014' : (x*100).toFixed(1) + '%');

async function api(path, opts) {
  const o = opts || {};
  o.headers = Object.assign({'Authorization': 'Bearer ' + TOKEN}, o.headers || {});
  if (o.body) o.headers['Content-Type'] = 'application/json';
  const r = await fetch(path, o);
  if (r.status === 401) { signOut('Token rejected by the server.'); throw new Error('unauthorized'); }
  if (!r.ok) {
    let detail = r.statusText;
    try { detail = (await r.json()).detail || detail; } catch (e) {}
    throw new Error(detail);
  }
  return r.json();
}

function signOut(msg) {
  TOKEN = ''; sessionStorage.removeItem('arc_token');
  $('app').classList.add('hidden'); $('gate').classList.remove('hidden');
  $('gateErr').textContent = msg || '';
}

async function signIn() {
  TOKEN = $('token').value.trim();
  if (!TOKEN) { $('gateErr').textContent = 'Enter the token.'; return; }
  try {
    await api('/admin/summary');
    sessionStorage.setItem('arc_token', TOKEN);
    $('gate').classList.add('hidden'); $('app').classList.remove('hidden');
    loadAll();
  } catch (e) { $('gateErr').textContent = e.message; }
}

async function loadAll() {
  await Promise.all([loadSummary(), loadEvents(), loadProposals(), loadOutbox(),
                     loadAudit(), loadLastBatch()]);
}

async function loadSummary() {
  const s = await api('/admin/summary');
  const c = s.config, t = s.totals;
  const m = c.scorer_metrics || {};
  const chips = [
    ['policy', c.policy_version, ''],
    ['taxonomy', c.taxonomy_version, ''],
    ['gateway', c.gateway_mode, c.gateway_mode === 'mock' ? 'warn' : 'ok'],
    ['mode', c.dry_run ? 'plan-only' : 'executing', ''],
    ['llm', c.llm_model || 'absent', c.llm_model ? 'ok' : 'warn'],
    ['scorer', m.auc ? ('AUC ' + m.auc) : 'untrained', m.auc ? 'ok' : 'warn'],
    ['events', t.events, ''],
    ['audit rows', t.audit_rows, ''],
    ['kill switch', c.kill_switch ? 'ENGAGED' : 'off', c.kill_switch ? 'bad' : 'ok'],
  ];
  $('chips').innerHTML = chips.map(x =>
    '<span class="chip ' + x[2] + '">' + esc(x[0]) + ' <b>' + esc(x[1]) + '</b></span>').join('');
  $('killState').textContent = c.kill_switch
    ? 'Engaged. Every candidate action is now blocked at the first gate.' : 'Not engaged.';
  $('envBanner').innerHTML = c.gateway_mode === 'mock'
    ? '<b>Simulated gateway.</b> No Razorpay credentials are configured, so payment '
      + 'outcomes are drawn from the ground-truth probabilities stated in '
      + '<code>src/arc/execute/gateway.py</code> — which the scorer never sees. The LLM '
      + 'calls and every compliance gate are real; only the money is not. '
      + 'This repo contains no live-mode gateway adapter, and an <code>rzp_live_</code> '
      + 'key aborts startup.'
    : '<b>Razorpay test mode.</b> Gateway calls are real HTTP against test-mode APIs. '
      + 'No real money can move: live keys are refused at startup.';
}
async function runBatch() {
  const btn = $('runBtn');
  btn.disabled = true;
  $('runState').innerHTML = '<span class="spin"></span> starting';
  try {
    const job = await api('/admin/batch', {method:'POST', body: JSON.stringify({
      events: Number($('nEvents').value) || 400,
      rules_only: $('rulesOnly').checked,
    })});
    await pollJob(job.job_id);
  } catch (e) {
    $('runState').innerHTML = '<span class="neg">' + esc(e.message) + '</span>';
  } finally { btn.disabled = false; }
}

async function pollJob(jobId) {
  for (;;) {
    const j = await api('/admin/batch/' + jobId);
    const frac = j.total ? j.processed / j.total : 0;
    $('prog').style.width = (frac * 100).toFixed(1) + '%';
    if (j.status === 'running') {
      $('runState').innerHTML = '<span class="spin"></span> ' + j.processed + ' / '
        + j.total + ' events';
      await new Promise(r => setTimeout(r, 500));
      continue;
    }
    if (j.status === 'failed') {
      $('runState').innerHTML = '<span class="neg">failed: ' + esc(j.error) + '</span>';
      return;
    }
    $('runState').innerHTML = '<span class="pos">done</span> \u00b7 ' + esc(j.job_id);
    render(j);
    await Promise.all([loadSummary(), loadEvents(), loadProposals(), loadOutbox(), loadAudit()]);
    return;
  }
}

async function loadLastBatch() {
  const r = await api('/admin/batches');
  const done = (r.jobs || []).find(j => j.status === 'completed');
  if (done) { render(done); $('prog').style.width = '100%'; }
}

function kpi(k, v, n, cls, hero) {
  return '<div class="kpi' + (hero ? ' hero' : '') + '"><div class="k">' + esc(k) + '</div>'
    + '<div class="v ' + (cls||'') + '">' + esc(v) + '</div>'
    + '<div class="n">' + n + '</div></div>';
}
function render(job) {
  LAST = job;
  const ev = job.evaluation;
  if (!ev) return;
  const t = ev.treatment, c = ev.control;
  const ci = ev.lift_ci_95, cci = ev.lift_count_ci_95;
  const roi = ev.roi == null ? '\u2014' : ev.roi.toFixed(1) + 'x';

  $('kpis').innerHTML = [
    kpi('Control recovery (organic)', rate(c.value_rate), c.n + ' events, no action taken'),
    kpi('Treatment recovery', rate(t.value_rate), t.n + ' events'),
    kpi('Lift per payment', pct(ev.lift_count_rate),
        (cci ? '95% CI [' + pct(cci[0]) + ', ' + pct(cci[1]) + ']' : 'CI not computed')
        + (ev.p_value != null ? ' \u00b7 p=' + ev.p_value.toFixed(4) : ''),
        ev.lift_count_rate > 0 ? 'pos' : 'neg'),
    kpi('Gross recovered', rup(ev.gross_recovered_paise),
        'includes revenue that would have returned anyway'),
    kpi('Incremental recovered', rup(ev.incremental_recovered_paise),
        'the only figure attributable to ARC', 'pos', true),
    kpi('Intervention spend', rup(ev.intervention_cost_paise),
        ev.actions_taken + ' actions executed'),
    kpi('Wasted spend', rup(ev.wasted_intervention_paise),
        'spent on customers the control arm says would have paid anyway',
        ev.wasted_intervention_paise > 0 ? 'warn' : ''),
    kpi('Net margin', rup(ev.net_margin_paise),
        'at ' + (ev.margin_rate * 100).toFixed(0) + '% contribution \u00b7 ROI ' + roi,
        ev.net_margin_paise > 0 ? 'pos' : 'neg'),
    kpi('Escalated to a human', String(ev.exception_count),
        'no silent guess was recorded for these'),
  ].join('');

  $('ciNote').innerHTML = ci
    ? 'Value-weighted lift is ' + pct(ev.lift_value_rate) + ' with a 95% CI of ['
      + pct(ci[0]) + ', ' + pct(ci[1]) + ']'
      + (ci[0] <= 0 ? ' \u2014 which spans zero. ' : '. ')
      + 'The per-payment effect above is the tight one; the rupee interval is wider because '
      + 'the amount distribution is heavy-tailed, so a single large recovery moves the total. '
      + 'Read the incremental figure as a point estimate, not a bound.'
    : '';

  renderSources(ev, job);
  renderActions(job);

  const rows = Object.entries(ev.by_class || {}).sort((a,b)=>b[1].n - a[1].n);
  $('byClass').querySelector('tbody').innerHTML = rows.map(([name,b]) =>
    '<tr><td><code>' + esc(name) + '</code></td><td class="num">' + b.n + '</td>'
    + '<td class="num">' + rate(b.treated_rate) + '</td>'
    + '<td class="num">' + rate(b.control_rate) + '</td>'
    + '<td class="num ' + (b.lift > 0 ? 'pos' : b.lift < 0 ? 'neg' : 'dim') + '">'
    + pct(b.lift) + '</td>'
    + '<td>' + (b.underpowered ? '<span class="tag c">underpowered</span>' : '') + '</td></tr>'
  ).join('');

  if (job.audit_chain_ok === false) {
    $('auditState').innerHTML = '<span class="neg">chain BROKEN: '
      + esc(job.audit_chain_problem) + '</span>';
  }
  if (job.breaker_tripped) {
    $('runState').innerHTML += ' <span class="neg">circuit breaker tripped: '
      + esc(job.breaker_reason) + '</span>';
  }
}

const SRC_LABEL = {
  reason_exact: ['rule \u2014 exact error reason', 'rule'],
  tuple_match: ['rule \u2014 (code, source, step) tuple', 'rule'],
  description_regex: ['rule \u2014 description regex', 'rule'],
  llm: ['LLM \u2014 accepted', 'llm'],
  llm_rejected: ['LLM \u2014 refused, below confidence floor', 'c'],
  llm_abstained: ['LLM \u2014 abstained, sent to a human', 'c'],
  llm_unavailable: ['LLM \u2014 unreachable, degraded to a human', 'c'],
  default: ['no match \u2014 human review', 'c'],
};

function renderSources(ev, job) {
  const src = ev.diagnosis_sources || {};
  const total = Object.values(src).reduce((a,b)=>a+b, 0) || 1;
  const u = job.llm_usage || {};
  $('sources').innerHTML = Object.entries(src).sort((a,b)=>b[1]-a[1]).map(([k,v]) => {
    const l = SRC_LABEL[k] || [k, ''];
    return '<div style="margin-bottom:9px"><div class="row" style="gap:8px">'
      + '<span class="tag ' + l[1] + '">' + esc(l[0]) + '</span>'
      + '<span class="mono dim" style="margin-left:auto">' + v + ' \u00b7 '
      + (100*v/total).toFixed(1) + '%</span></div>'
      + '<div class="bar" style="margin-top:5px"><i style="width:'
      + (100*v/total) + '%"></i></div></div>';
  }).join('')
    + '<p class="note" style="margin:12px 0 0">Deterministic rules run first and resolve most '
    + 'of the batch. The model is consulted only on a total miss, and only to answer one '
    + 'narrow question. Spending a model call to re-derive what the gateway already told us '
    + 'in a documented enum would be the textbook waste.</p>'
    + '<p class="note" style="margin:8px 0 0">This run: ' + (u.calls||0) + ' model calls, '
    + (u.cache_hits||0) + ' cache hits, ' + (u.errors||0) + ' errors.</p>';
}

function renderActions(job) {
  const acts = job.action_counts || {}, reasons = job.reason_counts || {};
  const supp = Object.entries(reasons).filter(([k]) => k !== 'ev_positive');
  $('actions').innerHTML =
    '<table><tbody>' + Object.entries(acts).sort((a,b)=>b[1]-a[1]).map(([k,v]) =>
      '<tr><td><code>' + esc(k) + '</code></td><td class="num">' + v + '</td></tr>').join('')
    + '</tbody></table>'
    + '<h2 style="margin:18px 0 8px">Suppression reasons</h2>'
    + '<table><tbody>' + (supp.length ? supp.sort((a,b)=>b[1]-a[1]).map(([k,v]) =>
      '<tr><td><code>' + esc(k) + '</code></td><td class="num">' + v + '</td></tr>').join('')
      : '<tr><td class="dim">none</td></tr>') + '</tbody></table>'
    + '<p class="note" style="margin:12px 0 0">Every suppression carries a machine-readable '
    + 'reason code. A quiet batch is still a fully explained batch.</p>';
}
async function loadEvents() {
  const only = $('onlyHuman').checked;
  const r = await api('/admin/events?limit=120' + (only ? '&needs_human=true' : ''));
  $('events').querySelector('tbody').innerHTML = (r.events || []).map(e =>
    '<tr class="clickable" onclick="showTrace(' + JSON.stringify(e.event_id) + ')">'
    + '<td><code>' + esc(e.event_id) + '</code></td>'
    + '<td class="num">' + rup(e.amount_paise) + '</td>'
    + '<td>' + esc(e.failure_class || '\u2014') + '</td>'
    + '<td><span class="tag ' + (String(e.source||'').startsWith('llm') ? 'llm' : 'rule')
      + '">' + esc(e.source || '\u2014') + '</span></td>'
    + '<td><span class="tag ' + (e.arm === 'control' ? 'c' : 't') + '">'
      + esc(e.arm || '\u2014') + '</span></td>'
    + '<td><code>' + esc(e.action || '\u2014') + '</code></td>'
    + '<td class="dim mono">' + esc(e.reason_code || '\u2014') + '</td>'
    + '<td class="' + (e.outcome === 'recovered' ? 'pos' : 'dim') + '">'
      + esc(e.outcome || '\u2014')
      + (e.recovered_paise ? ' ' + rup(e.recovered_paise) : '') + '</td></tr>'
  ).join('') || '<tr><td colspan="8" class="dim">No events yet. Run a batch.</td></tr>';
}

async function showTrace(eventId) {
  const d = await api('/admin/events/' + encodeURIComponent(eventId));
  const ev = d.event, dg = d.diagnosis;
  $('traceTitle').textContent = 'Decision trace \u2014 ' + eventId;

  let h = '<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(150px,1fr))">'
    + kpi('amount', rup(ev.amount_paise), esc(ev.method) + ' \u00b7 ' + esc(ev.loss_kind))
    + kpi('error', esc(ev.error_reason || '\u2014'), esc(ev.error_code || ''))
    + kpi('root cause', esc(dg ? dg.failure_class : '\u2014'),
          dg ? esc(dg.retryability) : '')
    + kpi('diagnosed via', esc(dg ? dg.source : '\u2014'),
          dg ? 'confidence ' + Number(dg.confidence).toFixed(2) : '')
    + '</div>';

  h += '<p class="note" style="margin:14px 0 4px"><b>Gateway description:</b> '
    + esc(ev.error_description || '\u2014') + '</p>';
  if (dg) h += '<p class="note" style="margin:4px 0 0"><b>Rationale:</b> '
    + esc(dg.rationale || '\u2014')
    + (dg.recoverability_p != null
       ? ' \u00b7 <b>model baseline P(recover | no action):</b> '
         + Number(dg.recoverability_p).toFixed(3) : '') + '</p>';

  for (const dec of (d.decisions || [])) {
    const p = dec.payload || {};
    h += '<h2 style="margin:22px 0 8px">Decision \u00b7 arm ' + esc(dec.arm)
      + ' \u00b7 policy ' + esc(dec.policy_version) + '</h2>';
    h += '<p class="note" style="margin:0 0 10px">Chose <code>' + esc(dec.action)
      + '</code> on <code>' + esc(dec.channel) + '</code>, reason <code>'
      + esc(dec.reason_code) + '</code>, scheduled ' + esc(dec.scheduled_for) + '.<br>'
      + esc(p.explanation || '') + '</p>';
    const cand = p.considered || [];
    if (cand.length) {
      h += '<table><thead><tr><th>candidate</th><th class="num">uplift</th>'
        + '<th>uplift from</th><th class="num">EV</th><th class="num">cost</th>'
        + '<th>allowed</th><th>gates that fired</th></tr></thead><tbody>'
        + cand.map(c =>
          '<tr' + (c.action === dec.action ? ' style="background:#16243a"' : '') + '>'
          + '<td><code>' + esc(c.action) + '</code>'
          + (c.action === dec.action ? ' <span class="tag t">chosen</span>' : '') + '</td>'
          + '<td class="num">' + Number(c.uplift).toFixed(3) + '</td>'
          + '<td><span class="tag ' + (c.uplift_source === 'model' ? 'llm' : '') + '">'
            + esc(c.uplift_source) + '</span></td>'
          + '<td class="num ' + (c.ev_paise > 0 ? 'pos' : 'neg') + '">'
            + rup(c.ev_paise) + '</td>'
          + '<td class="num dim">' + rup(c.cost_paise || 0) + '</td>'
          + '<td>' + (c.allowed ? '<span class="pos">yes</span>'
                                : '<span class="neg">no</span>') + '</td>'
          + '<td class="mono gate">' + esc((c.gate_codes || []).join(', ') || '\u2014')
          + '</td></tr>').join('')
        + '</tbody></table>'
        + '<p class="note" style="margin:8px 0 0">Every candidate is scored and recorded, not '
        + 'just the winner. That is what makes the choice auditable rather than merely '
        + 'asserted \u2014 you can see what the alternative was worth and which gate stopped it.</p>';
    }
  }

  if ((d.actions || []).length) {
    h += '<h2 style="margin:22px 0 8px">Execution</h2><table><thead><tr><th>action</th>'
      + '<th>channel</th><th>ok</th><th class="num">cost</th><th>idempotency key</th>'
      + '<th>provider ref / error</th></tr></thead><tbody>'
      + d.actions.map(a => '<tr><td><code>' + esc(a.action) + '</code></td>'
        + '<td>' + esc(a.channel) + '</td>'
        + '<td class="' + (a.ok ? 'pos' : 'neg') + '">' + (a.ok ? 'yes' : 'no') + '</td>'
        + '<td class="num">' + rup(a.cost_paise) + '</td>'
        + '<td class="mono dim">' + esc(a.idempotency_key) + '</td>'
        + '<td class="mono dim">' + esc(a.provider_ref || a.error || '\u2014')
        + '</td></tr>').join('')
      + '</tbody></table>'
      + '<p class="note" style="margin:8px 0 0">The idempotency key is derived from '
      + '(event, action, attempt) rather than generated, and it is the primary key of the '
      + 'actions table. A duplicate webhook delivery therefore cannot debit twice \u2014 the '
      + 'database refuses the second write.</p>';
  }

  for (const m of (d.messages || [])) {
    h += '<h2 style="margin:22px 0 8px">Message rendered</h2>'
      + '<div class="panel" style="background:var(--panel2)">'
      + '<div class="row" style="gap:8px;margin-bottom:10px">'
      + '<span class="tag">template ' + esc(m.template_id) + '</span>'
      + '<span class="tag">header ' + esc(m.dlt_header) + '</span>'
      + '<span class="tag">DLT id ' + esc(m.dlt_template_id) + '</span>'
      + '<span class="tag">' + esc(m.category) + '</span>'
      + '<span class="tag">' + esc(m.channel) + '</span></div>'
      + '<div class="mono" style="white-space:pre-wrap">' + esc(m.body) + '</div></div>';
  }

  if ((d.audit || []).length) {
    h += '<h2 style="margin:22px 0 8px">Audit rows for this event</h2><div class="trace">'
      + d.audit.map(a => '#' + a.seq + '  ' + a.ts + '  ' + a.kind + '  '
        + String(a.row_hash).slice(0,16) + '...').join('\n') + '</div>';
  }

  $('traceBody').innerHTML = h;
  $('trace').showModal();
}
async function loadProposals() {
  const r = await api('/admin/proposals');
  $('proposals').querySelector('tbody').innerHTML = (r.proposals || []).map(p =>
    '<tr><td class="mono">' + esc(p.error_signature) + '</td>'
    + '<td><code>' + esc(p.proposed_class) + '</code></td>'
    + '<td class="dim">' + esc(p.proposed_retryability) + '</td>'
    + '<td class="num ' + (p.confidence < 0.7 ? 'warn' : '') + '">'
      + Number(p.confidence).toFixed(2) + '</td>'
    + '<td class="num">' + p.occurrences + '</td>'
    + '<td class="note">' + esc(p.rationale) + '</td>'
    + '<td>' + (p.status === 'pending'
      ? '<div class="row" style="gap:6px"><button class="tiny" onclick="review('
        + p.id + ',&quot;approve&quot;)">Approve</button>'
        + '<button class="tiny" onclick="review(' + p.id + ',&quot;reject&quot;)">Reject</button></div>'
      : '<span class="tag ' + (p.status === 'approved' ? 'rule' : 'c') + '">'
        + esc(p.status) + '</span>') + '</td></tr>'
  ).join('') || '<tr><td colspan="7" class="dim">None. Every error signature in the batch '
    + 'matched a deterministic rule.</td></tr>';
}

async function review(id, verdict) {
  await api('/admin/proposals/' + id + '/' + verdict, {method:'POST'});
  await Promise.all([loadProposals(), loadAudit()]);
}

async function loadOutbox() {
  const r = await api('/admin/outbox?limit=60');
  $('outbox').querySelector('tbody').innerHTML = (r.messages || []).map(m =>
    '<tr><td class="mono">' + esc(m.template_id) + '</td>'
    + '<td class="mono">' + esc(m.dlt_header) + '</td>'
    + '<td><span class="tag">' + esc(m.category) + '</span></td>'
    + '<td>' + esc(m.channel) + '</td>'
    + '<td class="mono dim">' + esc(m.send_after) + '</td>'
    + '<td class="note" style="min-width:340px">' + esc(m.body) + '</td></tr>'
  ).join('') || '<tr><td colspan="6" class="dim">Nothing rendered yet.</td></tr>';
}

async function loadAudit() {
  const r = await api('/admin/audit?limit=60');
  $('audit').querySelector('tbody').innerHTML = (r.rows || []).map(a =>
    '<tr><td class="num">' + a.seq + '</td>'
    + '<td class="mono dim">' + esc(a.ts) + '</td>'
    + '<td>' + esc(a.actor) + '</td>'
    + '<td><code>' + esc(a.kind) + '</code></td>'
    + '<td class="mono dim">' + esc(String(a.row_hash).slice(0,20)) + '\u2026</td></tr>'
  ).join('') || '<tr><td colspan="5" class="dim">Empty.</td></tr>';
}

async function verifyAudit() {
  $('auditState').innerHTML = '<span class="spin"></span> recomputing';
  const r = await api('/admin/audit/verify');
  $('auditState').innerHTML = r.verified
    ? '<span class="pos">VERIFIED</span> \u00b7 ' + r.rows
      + ' rows recomputed from the genesis hash'
    : '<span class="neg">BROKEN</span> \u00b7 ' + esc(r.problem);
}

async function testReply() {
  const text = $('replyText').value.trim();
  if (!text) return;
  $('replyOut').innerHTML = '<span class="spin"></span> interpreting';
  try {
    const r = await api('/admin/reply', {method:'POST', body: JSON.stringify({text})});
    $('replyOut').innerHTML =
      '<div class="row" style="gap:8px;margin-bottom:8px">'
      + '<span class="tag t">intent ' + esc(r.intent) + '</span>'
      + '<span class="tag ' + (r.source === 'rule' ? 'rule' : 'llm') + '">via '
        + esc(r.source) + '</span>'
      + '<span class="tag">confidence ' + Number(r.confidence).toFixed(2) + '</span>'
      + (r.promised_at ? '<span class="tag">promised ' + esc(r.promised_at) + '</span>' : '')
      + (r.needs_human ? '<span class="tag c">needs a human</span>' : '')
      + '</div><div><b>Effect:</b> <code>' + esc(r.effect) + '</code></div>'
      + '<div style="margin-top:4px"><b>Rationale:</b> ' + esc(r.rationale) + '</div>';
  } catch (e) { $('replyOut').innerHTML = '<span class="neg">' + esc(e.message) + '</span>'; }
}

async function toggleKill(enabled) {
  await api('/admin/killswitch', {method:'POST', body: JSON.stringify({enabled})});
  await loadSummary();
}

$('token').addEventListener('keydown', e => { if (e.key === 'Enter') signIn(); });
$('replyText').addEventListener('keydown', e => { if (e.key === 'Enter') testReply(); });
if (TOKEN) { $('token').value = TOKEN; signIn(); }
</script>
</body></html>
"""
