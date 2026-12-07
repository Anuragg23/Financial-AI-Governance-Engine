// Aegis operator console.
// WebSocket drives the instant live feed; a 1s poll of /admin/state drives
// gauges, agent cards, the HOLD queue and control status (belt-and-braces).
//
// Two rules hold throughout this file:
//
// 1. NOTHING agent-supplied is ever written as markup. Every interpolated value
//    goes in through textContent. An agent_id of `<img src=x onerror=...>` was
//    previously stored verbatim and rendered into the operator console, which
//    handed a compromised agent the kill switch. Unknown agents are logged too,
//    so the payload needed no valid identity.
// 2. Every control is gated by the operator's role, and the server gates it
//    again. The UI hiding a button is a courtesy; the 403 is the control.

const $ = (id) => document.getElementById(id);
const money = (n) => "$" + Math.round(Number(n) || 0).toLocaleString();
const clock = (t) => new Date((Number(t) || 0) * 1000).toLocaleTimeString();

let spendChart, session = null, feedCache = new Map(), lastState = null;

// ------------------------------------------------------------------ DOM safety
function el(tag, cls, text) {
  const node = document.createElement(tag);
  if (cls) node.className = cls;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}
function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }
// Write a value and pulse it once if it actually changed. On a projector, the
// pulse is what turns "the number is different now" into a visible event.
function setVal(node, text) {
  text = String(text);
  if (node.textContent === text) return;
  node.textContent = text;
  node.classList.remove("tick");
  void node.offsetWidth;               // restart the animation
  node.classList.add("tick");
}
function badge(outcome) {
  return el("span", `px-1.5 py-0.5 rounded text-[11px] font-bold badge-${outcome}`, outcome);
}

// ------------------------------------------------------------------ transport
async function api(path, options = {}) {
  const opts = { headers: { "Content-Type": "application/json" }, ...options };
  if (session) opts.headers["Authorization"] = `Bearer ${session.token}`;
  const r = await fetch(path, opts);
  if (r.status === 401) { showLogin("Your session expired. Sign in again."); throw new Error("unauthorized"); }
  if (!r.ok) {
    let detail;
    try { detail = (await r.json()).detail; } catch { detail = r.statusText; }
    const err = new Error(typeof detail === "string" ? detail : JSON.stringify(detail));
    err.status = r.status;
    throw err;
  }
  return r.status === 204 ? null : r.json();
}
function setError(message) {
  $("errorStrip").classList.toggle("hidden", !message);
  if (message) $("errorStripText").textContent = message;
}
function can(permission) { return session && session.permissions.includes(permission); }

// ------------------------------------------------------------------ theme
const THEME_KEY = "aegis-theme";
function currentTheme() { return document.documentElement.getAttribute("data-theme") || "dark"; }
function setTheme(theme, persist) {
  document.documentElement.setAttribute("data-theme", theme);
  if (persist) { try { localStorage.setItem(THEME_KEY, theme); } catch { /* private mode */ } }
  $("themeIconMoon").classList.toggle("hidden", theme === "light");
  $("themeIconSun").classList.toggle("hidden", theme !== "light");
  // Chart.js colors are inline JS, not CSS, so they need an explicit refresh.
  if (lastState) renderChart(lastState.agents);
}
$("themeToggle").onclick = () => setTheme(currentTheme() === "light" ? "dark" : "light", true);
setTheme(currentTheme(), false);
try {
  // Follow the OS theme live, but only until the operator picks one explicitly.
  matchMedia("(prefers-color-scheme: light)").addEventListener("change", (e) => {
    if (!localStorage.getItem(THEME_KEY)) setTheme(e.matches ? "light" : "dark", false);
  });
} catch { /* older browsers: the toggle button still works */ }

// --------------------------------------------------------------------- nav
// The console outgrew one scroll. Each tab is a sibling panel in <main> and
// only the current one is in the DOM flow, so a hidden panel costs nothing and
// its JS-rendered contents stay live for the moment it is shown.
const VIEWS = {
  overview: "live traffic, counts, approvals, and what the database is writing",
  fleet:    "who is acting, under whose key, and whether they are worth running",
  audit:    "every event, hash-chained, filterable, exportable",
  reports:  "leading indicators computed from the chain at the moment you ask",
  settings: "caps, per-agent policy, console preferences, session authority",
};
const VIEW_KEY = "aegis-view";
const navTabs = () => document.querySelectorAll(".nav-tab");

function setView(name, persist) {
  if (!VIEWS[name]) name = "overview";
  for (const panel of document.querySelectorAll("[data-view]")) {
    panel.classList.toggle("hidden", panel.dataset.view !== name);
  }
  for (const tab of navTabs()) {
    if (tab.dataset.nav === name) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  if (location.hash.slice(1) !== name) history.replaceState(null, "", "#" + name);
  if (persist) { try { localStorage.setItem(VIEW_KEY, name); } catch { /* private mode */ } }
  // Chart.js measures its canvas when it draws, and a canvas inside a
  // display:none panel measures zero. It has to be told the moment it is
  // visible, or the fleet tab opens on a chart one pixel tall.
  if (name === "fleet" && spendChart) spendChart.resize();
  scrollTo(0, 0);
}
for (const tab of navTabs()) tab.onclick = () => setView(tab.dataset.nav, true);
addEventListener("hashchange", () => setView(location.hash.slice(1), false));

// ------------------------------------------------------------- preferences
// Browser-local and deliberately powerless: none of this reaches a decision,
// so none of it is written to the chain.
const POLL_KEY = "aegis-poll";
const LANDING_KEY = "aegis-remember-view";
let pollMs = 1000;
let pollTimer = null;

function startPolling() {
  if (pollTimer) clearInterval(pollTimer);
  pollTimer = pollMs ? setInterval(() => { if (session) refresh(); }, pollMs) : null;
}
function markThemeButtons() {
  let saved = null;
  try { saved = localStorage.getItem(THEME_KEY); } catch { /* private mode */ }
  for (const b of document.querySelectorAll(".themeSet")) {
    b.classList.toggle("pref-on", b.dataset.themeSet === (saved || "system"));
  }
}
function initPrefs() {
  for (const b of document.querySelectorAll(".themeSet")) {
    b.onclick = () => {
      const choice = b.dataset.themeSet;
      if (choice === "system") {
        try { localStorage.removeItem(THEME_KEY); } catch { /* private mode */ }
        setTheme(matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark", false);
      } else {
        setTheme(choice, true);
      }
      markThemeButtons();
    };
  }
  markThemeButtons();

  try {
    const saved = Number(localStorage.getItem(POLL_KEY));
    if (!Number.isNaN(saved) && localStorage.getItem(POLL_KEY) !== null) pollMs = saved;
  } catch { /* private mode */ }
  $("prefPoll").value = String(pollMs);
  $("prefPoll").onchange = () => {
    pollMs = Number($("prefPoll").value);
    try { localStorage.setItem(POLL_KEY, String(pollMs)); } catch { /* private mode */ }
    startPolling();
  };

  let remember = false;
  try { remember = localStorage.getItem(LANDING_KEY) === "1"; } catch { /* private mode */ }
  $("prefLanding").checked = remember;
  $("prefLanding").onchange = () => {
    try { localStorage.setItem(LANDING_KEY, $("prefLanding").checked ? "1" : "0"); }
    catch { /* private mode */ }
  };

  // Hash wins (a linked view is an explicit request), then the remembered one.
  let start = location.hash.slice(1);
  if (!VIEWS[start] && remember) {
    try { start = localStorage.getItem(VIEW_KEY) || "overview"; } catch { start = "overview"; }
  }
  setView(start, false);
}

// The authority this operator actually holds. Every control in the console is
// gated on it client-side for clarity and server-side for real.
function renderSessionCard() {
  if (!session) return;
  $("setName").textContent = session.display_name;
  $("setRole").textContent = session.role.replace(/_/g, " ");
  const host = $("setPerms");
  clear(host);
  for (const permission of session.permissions) {
    const chip = el("span", "mono text-[12px] px-2 py-1 rounded-md", permission);
    chip.style.background = "var(--card-2)";
    chip.style.color = "var(--ink-2)";
    host.appendChild(chip);
  }
}

// ------------------------------------------------------------------ sign in
async function initLogin() {
  const personas = await (await fetch("/auth/personas")).json();
  const users = [["ops", "Fleet Operator"], ["risk", "Risk and Controls Officer"],
                 ["approver", "Finance Approver"], ["owner", "Agent Owner"],
                 ["auditor", "Auditor"], ["admin", "Break-Glass Admin"]];
  const select = $("loginUser");
  clear(select);
  for (const [value, label] of users) {
    const option = el("option", null, label);
    option.value = value;
    select.appendChild(option);
  }
  select.value = "ops";
  void personas;
}
function showLogin(message) {
  session = null;
  $("loginOverlay").classList.remove("hidden");
  $("loginError").classList.toggle("hidden", !message);
  if (message) $("loginError").textContent = message;
}
$("loginForm").onsubmit = async (event) => {
  event.preventDefault();
  try {
    const r = await fetch("/auth/login", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("loginUser").value, password: $("loginPass").value }),
    });
    if (!r.ok) { showLogin("Wrong password for that operator."); return; }
    session = await r.json();
    $("loginOverlay").classList.add("hidden");
    $("loginPass").value = "";
    $("whoName").textContent = session.display_name;
    renderSessionCard();
    applyRoleGates();
    connectWS();
    // Every page load lands back on the login screen (the session is
    // in-memory only), so this is the reliable "the operator just refreshed"
    // hook: undo any tamper simulation still outstanding from before the
    // reload, so a stray F5 mid-demo cannot leave a corrupted-looking record
    // sitting in the Audit log with no context.
    api("/admin/audit/untamper", { method: "POST" }).catch(() => {});
    await refresh();
    await loadPolicyAgents();
  } catch {
    showLogin("Could not reach the gateway.");
  }
};
async function signOut() {
  try { await api("/auth/logout", { method: "POST" }); } catch { /* already gone */ }
  location.reload();
}
$("logoutBtn").onclick = signOut;
$("setSignOut").onclick = signOut;

// The default password for each demo persona, so the stage does not need notes.
const DEMO_PASSWORDS = { ops: "ops123", risk: "risk123", approver: "approve123",
                         owner: "owner123", auditor: "audit123", admin: "aegis123" };
$("loginUser").onchange = () => { $("loginPass").value = DEMO_PASSWORDS[$("loginUser").value] || ""; };

function applyRoleGates() {
  const gates = [
    ["estopBtn", "control.stop"], ["resumeBtn", "control.stop"],
    ["cfgSave", "config.write"], ["polSave", "policy.write"],
    ["polRollback", "policy.write"], ["polPropose", "policy.propose"],
    ["polSimulate", "policy.simulate"], ["tamperBtn", "demo.run"],
    ["resetBtn", "demo.run"], ["rogueBtn", "control.revoke"],
    ["checkpointBtn", "audit.verify"],
    ["verifyBtn", "audit.verify"], ["exportJsonBtn", "audit.export"],
    ["exportCsvBtn", "audit.export"],
  ];
  for (const [id, permission] of gates) {
    const node = $(id);
    if (!node) continue;
    node.disabled = !can(permission);
    node.title = node.disabled ? `Your role (${session.role}) cannot do this` : "";
  }
  document.querySelectorAll(".scenarioBtn").forEach((b) => { b.disabled = !can("demo.run"); });
}

// ------------------------------------------------------------------ live feed
function feedRow(d) {
  const row = el("div", `feed-row o-${d.outcome} pl-3 py-1.5 flex items-center gap-2.5`);
  row.tabIndex = 0;
  row.appendChild(badge(d.outcome));
  row.appendChild(el("span", "text-slate-300 w-40 truncate", d.agent_id));
  row.appendChild(el("span", "text-slate-400 w-32 truncate mono text-[13px]", d.action));
  row.appendChild(el("span", "text-slate-300 w-24 text-right mono text-[13px]",
                     d.amount ? money(d.amount_usd || d.amount) : "-"));
  row.appendChild(el("span", "text-slate-500 flex-1 truncate", d.reason));
  row.appendChild(el("span", "text-slate-600 mono text-xs",
                     `r${d.risk_score} · ${Number(d.latency_ms).toFixed(2)}ms`));
  if (d.seq) feedCache.set(d.seq, d);
  const open = () => openDrawer(d);
  row.onclick = open;
  row.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); open(); } };
  return row;
}
function pushFeed(d) {
  const feed = $("feed");
  feed.prepend(feedRow(d));
  while (feed.childElementCount > 200) feed.removeChild(feed.lastChild);
}

// ------------------------------------------------------------------ drawer
async function openDrawer(decision) {
  const drawer = $("drawer");
  $("drawerTitle").textContent = `${decision.outcome} · ${decision.action}`;
  $("drawerSub").textContent =
    `${decision.agent_id} · ${decision.amount ? money(decision.amount_usd || decision.amount) : "no value"}`
    + (decision.counterparty ? ` to ${decision.counterparty}` : "");

  const list = $("drawerChecks");
  clear(list);
  let checks = decision.checks;
  if (!checks && decision.seq) {
    try { checks = (await api(`/v1/decision/${decision.seq}`)).checks; } catch { checks = null; }
  }
  if (!checks || !checks.length) {
    list.appendChild(el("div", "text-sm", "No control trace stored for this record."));
  } else {
    checks.forEach((check, index) => {
      const wrap = el("div", "flex items-start gap-3 py-2 border-b", null);
      wrap.style.borderColor = "var(--line)";
      wrap.appendChild(el("span", "mono text-xs w-5 pt-0.5", String(index + 1)));
      const label = el("div", "flex-1");
      label.appendChild(el("div", "text-sm font-semibold", check.name));
      label.appendChild(el("div", "text-xs mt-0.5", check.detail));
      label.lastChild.style.color = "var(--ink-2)";
      wrap.appendChild(label);
      wrap.appendChild(el("span",
        `mono text-xs font-bold ${check.passed ? "text-emerald-400" : "text-red-400"}`,
        check.passed ? "PASS" : "FAIL"));
      list.appendChild(wrap);
    });
    const ran = checks.length;
    list.appendChild(el("div", "text-xs pt-3",
      `${ran} control${ran === 1 ? "" : "s"} ran, in order, before this decision. `
      + "Anything after the first failure never ran."));
    list.lastChild.style.color = "var(--ink-3)";
  }
  const meta = $("drawerMeta");
  clear(meta);
  const rows = [
    ["seq", decision.seq ?? "not recorded"],
    ["time", clock(decision.timestamp)],
    ["risk score", decision.risk_score],
    ["decision cost", `${Number(decision.latency_ms || 0).toFixed(3)} ms`],
    ["currency", `${decision.currency} (${money(decision.amount_usd || decision.amount)} normalized)`],
    ["reason", decision.reason],
  ];
  for (const [k, v] of rows) {
    const line = el("div", "flex gap-3");
    line.appendChild(el("span", "w-28", k));
    line.appendChild(el("span", "flex-1", String(v)));
    meta.appendChild(line);
  }
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");
}
$("drawerClose").onclick = () => {
  $("drawer").classList.remove("open");
  $("drawer").setAttribute("aria-hidden", "true");
};

// ------------------------------------------------------------ agent dossier
// Every other panel on this console is a view onto decisions and answers "was
// this action allowed, and why". This is the only view onto an actor, and it
// answers the question a bank has to settle separately: should this agent hold
// this authority, at this cost, given what stalls without it.
function adSection(title) {
  const wrap = el("div");
  wrap.appendChild(el("h3", "card-title", title));
  return wrap;
}
function adRow(label, value, mono = true) {
  const line = el("div", "flex gap-3 text-sm py-1");
  const k = el("span", "w-40 shrink-0", label);
  k.style.color = "var(--ink-3)";
  line.appendChild(k);
  line.appendChild(el("span", `flex-1 ${mono ? "mono" : ""}`, value));
  return line;
}

async function openAgentDrawer(agentId) {
  const drawer = $("agentDrawer");
  const body = $("adBody");
  $("adTitle").textContent = agentId;
  $("adSub").textContent = "loading";
  clear(body);
  drawer.classList.add("open");
  drawer.setAttribute("aria-hidden", "false");

  let d;
  try {
    d = await api(`/admin/agent/${encodeURIComponent(agentId)}/dossier`);
  } catch (err) {
    body.appendChild(el("div", "text-sm", `Could not load the dossier: ${err.message}`));
    return;
  }

  $("adTitle").textContent = d.name || d.agent_id;
  $("adSub").textContent =
    `${d.agent_id} · policy v${d.policy_version} by ${d.policy_updated_by}`
    + (d.revoked ? " · REVOKED" : "");
  clear(body);
  if (d.description) {
    const desc = el("p", "text-sm leading-relaxed", d.description);
    desc.style.color = "var(--ink-2)";
    body.appendChild(desc);
  }

  // ---- 1. Separation of duties: the grant diffed against every attempt
  // observed, plus the one action this agent is explicitly barred from.
  // Terse by design: the table already carries the finding (never used /
  // always blocked / in use), so it needs no paragraph restating it.
  const auth = adSection("Separation of Duties");
  const table = el("div", "mt-3");
  for (const row of d.authority.granted) {
    const line = el("div", "flex items-baseline gap-3 text-sm py-1.5 border-b");
    line.style.borderColor = "var(--line)";
    line.appendChild(el("span", "mono flex-1", row.action));
    const counts = el("span", "mono text-xs w-32 text-right",
                      `${row.allowed} of ${row.attempted}`);
    counts.style.color = "var(--ink-3)";
    line.appendChild(counts);
    const verdict = row.unused ? "never used"
                  : row.always_blocked ? "always blocked" : "in use";
    const tag = el("span", "text-xs w-28 text-right font-semibold", verdict);
    // Deliberately colorless. DESIGN.md reserves semantic color for decision
    // outcomes, and a governance finding is not a decision.
    tag.style.color = row.unused || row.always_blocked ? "var(--ink)" : "var(--ink-3)";
    line.appendChild(tag);
    table.appendChild(line);
  }
  auth.appendChild(table);
  if (d.sod_conflicts.length) {
    auth.appendChild(adRow("Blocked by SoD", d.sod_conflicts.join(", ")));
  }
  body.appendChild(auth);

  // ---- 2. Behaviour: which control is actually binding.
  const e = d.economics;
  const behaviour = adSection("Behaviour");
  const counts = el("div", "flex gap-6 mt-3");
  for (const [label, n] of [["ALLOW", e.allow], ["DENY", e.deny], ["HOLD", e.hold]]) {
    const cell = el("div");
    cell.appendChild(el("div", "mono text-2xl font-semibold", n));
    const cap = el("div", "text-xs mt-0.5", label);
    cap.style.color = "var(--ink-3)";
    cell.appendChild(cap);
    counts.appendChild(cell);
  }
  behaviour.appendChild(counts);
  behaviour.appendChild(adRow("Enforcement p50 / p95",
    `${e.latency_ms.p50} ms / ${e.latency_ms.p95} ms`));
  if (e.binding_controls.length) {
    behaviour.appendChild(adRow("Binding controls",
      e.binding_controls.map((c) => `${c.control} x${c.count}`).join(" · ")));
  }
  behaviour.appendChild(adRow("Daily spend",
    `${money(d.daily_spent)} of ${d.caps.daily ? money(d.caps.daily) : "no cap"}`));
  body.appendChild(behaviour);

  // ---- 3. Economics: modeled unit values, measured counts.
  const econ = adSection("Economics");
  const grid = el("div", "grid grid-cols-3 gap-4 mt-3");
  const stat = (label, value) => {
    const cell = el("div");
    cell.appendChild(el("div", "mono text-xl font-semibold", value));
    const cap = el("div", "text-xs mt-0.5", label);
    cap.style.color = "var(--ink-3)";
    cell.appendChild(cap);
    return cell;
  };
  grid.appendChild(stat("Value delivered", money(e.value_usd)));
  grid.appendChild(stat("Cost incurred", "$" + e.cost_usd.toFixed(2)));
  grid.appendChild(stat("Value blocked", money(e.blocked_usd)));
  econ.appendChild(grid);
  econ.appendChild(adRow("Cost per success",
    e.cost_per_success_usd === null
      ? "no successful action yet"
      : "$" + e.cost_per_success_usd.toFixed(2)));
  econ.appendChild(adRow("Share of fleet",
    `${(e.cost_share * 100).toFixed(1)}% of cost, ${(e.value_share * 100).toFixed(1)}% of value`));
  body.appendChild(econ);

  // ---- 4. Fleet orchestration: what revoking this agent strands, from the
  // journey's own enforced prerequisite edges. Rows only, no narration.
  const br = d.blast_radius;
  const blast = adSection("Fleet Orchestration");
  if (br.owns.length) {
    blast.appendChild(adRow("Owns", br.owns.map((s) => s.label).join(", "), false));
  }
  if (br.stalls.length) {
    blast.appendChild(adRow("Stalls downstream",
      br.stalls.map((s) => `${s.label} (${s.agent})`).join(", "), false));
  } else {
    blast.appendChild(adRow("Stalls downstream", "nothing", false));
  }
  for (const a of br.applicants) {
    blast.appendChild(adRow(a.applicant, `stops at ${a.blocked_on[0]}`, false));
  }
  body.appendChild(blast);

  // ---- Recent decisions, as a way back into the trace drawer.
  if (d.recent_decisions.length) {
    const recent = adSection("Recent Decisions");
    const list = el("div", "mt-3");
    for (const r of d.recent_decisions) {
      const row = el("button",
        "w-full flex items-center gap-3 text-left text-sm py-1.5 border-b hover:opacity-70");
      row.style.borderColor = "var(--line)";
      row.appendChild(badge(r.outcome));
      row.appendChild(el("span", "mono flex-1 truncate", r.action));
      const t = el("span", "mono text-xs", clock(r.timestamp));
      t.style.color = "var(--ink-3)";
      row.appendChild(t);
      row.onclick = () => openDrawer(r);
      list.appendChild(row);
    }
    recent.appendChild(list);
    body.appendChild(recent);
  }
}
$("adClose").onclick = () => {
  $("agentDrawer").classList.remove("open");
  $("agentDrawer").setAttribute("aria-hidden", "true");
};
document.addEventListener("keydown", (e) => {
  if (e.key !== "Escape") return;
  $("drawerClose").onclick();
  $("adClose").onclick();
});

// ------------------------------------------------------------------ websocket
function connectWS() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}/ws?token=${encodeURIComponent(session.token)}`);
  ws.onopen = () => setLive(true);
  ws.onclose = () => { setLive(false); if (session) setTimeout(connectWS, 1200); };
  ws.onmessage = (e) => {
    const msg = JSON.parse(e.data);
    if (msg.type === "decision") pushFeed(msg.data);
    if (msg.type === "demo") $("demoNote").textContent = msg.data.note;
    if (msg.type === "demo_complete") {
      $("demoNote").textContent = msg.data.note || `${msg.data.scenario} complete`;
      refresh();
    }
    if (["control", "policy_updated", "config_updated", "incidents", "intervention", "reset"].includes(msg.type)) refresh();
  };
}
let wsLive = false, restStale = false;
function paintLiveDot() {
  const cls = restStale ? "bg-amber-400" : wsLive ? "bg-emerald-400" : "bg-slate-500";
  $("liveDot").firstElementChild.className = `w-2 h-2 rounded-full ${cls}`;
  $("liveTxt").textContent = wsLive ? "live" : "reconnecting";
}
function setLive(on) { wsLive = on; paintLiveDot(); }
function setStale(on) { restStale = on; paintLiveDot(); }

// ------------------------------------------------------------------ state
async function refresh() {
  if (!session) return;
  let s;
  try {
    s = await api("/admin/state");
    setError("");
    setStale(false);
  } catch {
    setStale(true);
    return;
  }
  lastState = s;

  // The scripted-rehearsal bar exists only when the server runs in demo mode.
  $("demoBar").classList.toggle("hidden", !(s.config && s.config.demo_mode));

  setVal($("kAllow"), s.counts.ALLOW ?? 0);
  setVal($("kDeny"), s.counts.DENY ?? 0);
  setVal($("kHold"), s.counts.HOLD ?? 0);

  const fleet = s.spend.fleet_daily, cap = s.spend.fleet_cap;
  setVal($("kFleet"), money(fleet));
  $("fleetBar").style.width = Math.min(100, (fleet / cap) * 100) + "%";
  $("fleetCapTxt").textContent = `of ${money(cap)} fleet cap (${((fleet / cap) * 100).toFixed(1)}%)`;

  const halted = s.control.halted;
  $("haltBanner").classList.toggle("hidden", !halted);
  $("resumeBtn").classList.toggle("hidden", !halted || !can("control.stop"));
  document.querySelector("header").classList.toggle("glow-red", halted);
  if (halted) {
    $("haltBannerText").textContent =
      `FLEET EMERGENCY-STOPPED by ${s.control.halted_by || "operator"}: ${s.control.halt_reason || "no reason given"}`;
  }

  renderAgents(s.agents);
  renderRogueControl(s.control);
  renderDependencyGraph(s);
  renderEconomics(s.economics, s.economic_flags);
  renderPending(s.pending, s.server_time);
  renderNotifBell(s.pending);
  renderIncidents(s.incidents);
  renderAccounts(s.accounts);
  renderChart(s.agents);
  loadRegistry();

  if (document.activeElement.id !== "cfgFleet") $("cfgFleet").value = s.config.fleet_daily_cap;
  if (document.activeElement.id !== "cfgRisk") $("cfgRisk").value = s.config.risk_threshold;
  if (document.activeElement.id !== "cfgTtl") $("cfgTtl").value = s.config.hold_ttl_seconds;
  if (document.activeElement.id !== "cfgBurst") $("cfgBurst").value = s.config.deny_burst_threshold;
  if (document.activeElement.id !== "cfgHitl") $("cfgHitl").checked = s.config.hitl_enabled;

  refreshAuditIfIdle();
}

// The audit table holds up to 500 rows and is rebuilt from scratch, so
// reloading it on every poll tick throws away whatever the operator was
// doing with it: a scroll into history snaps back to the top once a second,
// and a selected hash never survives long enough to be read aloud. Reload it
// only when it is the visible view and the reader is sitting at the top,
// where a rebuild is invisible. Verify, tamper and the filter still call
// loadAudit directly, so an explicit action is never deferred.
function refreshAuditIfIdle() {
  const panel = document.querySelector('[data-view="audit"]');
  if (!panel || panel.classList.contains("hidden")) return;
  const scroller = $("auditScroll");
  if (scroller && scroller.scrollTop > 0) return;
  loadAudit();
}

// ------------------------------------------------------- rogue agent (demo)
// Mirrors journey.py's CARD_JOURNEY_AGENTS / AGENT_LABELS: only the six
// agents that own a stage of the card journey can meaningfully go rogue, so
// those are the only ones offered here.
const JOURNEY_AGENT_LABELS = {
  "application-agent": "Application", "decisioning-agent": "Decisioning",
  "fulfillment-agent": "Fulfillment", "servicing-agent": "Servicing",
  "billpay-agent": "Bill Pay", "dispute-agent": "Dispute",
};
let rogueSelectBuilt = false;
function renderRogueControl(control) {
  const select = $("rogueAgentSelect");
  const btn = $("rogueBtn");
  if (!select || !btn || !control) return;
  if (!rogueSelectBuilt) {
    clear(select);
    for (const [id, label] of Object.entries(JOURNEY_AGENT_LABELS)) {
      const option = el("option", null, label);
      option.value = id;
      select.appendChild(option);
    }
    rogueSelectBuilt = true;
  }
  const active = (control.rogue || []).find((id) => JOURNEY_AGENT_LABELS[id]);
  select.classList.toggle("hidden", !!active);
  btn.disabled = !can("control.revoke");
  if (active) {
    btn.textContent = `Clear rogue: ${JOURNEY_AGENT_LABELS[active]}`;
    btn.style.background = "var(--card-2)";
    btn.style.color = "var(--ink)";
    btn.onclick = () => act(`/admin/agent/${encodeURIComponent(active)}/clear-rogue`, { reason: "" });
  } else {
    btn.textContent = "Make agent rogue";
    btn.style.background = "var(--deny)";
    btn.style.color = "#fff";
    btn.onclick = () => act(`/admin/agent/${encodeURIComponent(select.value)}/make-rogue`,
      { reason: "Triggered from the console for a demo" });
  }
}

function renderAgents(agents) {
  const host = $("agents");
  clear(host);
  for (const a of agents) {
    const cap = a.caps.daily || 0;
    const pct = cap ? Math.min(100, (a.daily_spent / cap) * 100) : 0;
    const barColor = pct > 90 ? "bg-red-500" : pct > 70 ? "bg-amber-500" : "bg-[#7d8ba3]";
    const card = el("div", "agent-card border border-[var(--line)] bg-[var(--card-2)] rounded-xl p-4 "
                    + (a.revoked ? "opacity-60" : ""));
    // The card is the way into the dossier. It is a button in every respect
    // except the tag, so it gets the role and the keyboard handling too.
    card.tabIndex = 0;
    card.setAttribute("role", "button");
    card.setAttribute("aria-label", `Open the dossier for ${a.name}`);
    card.onclick = (e) => {
      // The revoke control lives inside the card and is not a way in.
      if (e.target.closest("button")) return;
      openAgentDrawer(a.agent_id);
    };
    card.onkeydown = (e) => {
      if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openAgentDrawer(a.agent_id); }
    };

    const head = el("div", "flex items-center justify-between mb-2.5");
    const title = el("div", "font-semibold text-[15px]", a.name);
    if (a.revoked) {
      const tag = el("span", "text-[11px] px-1.5 py-0.5 rounded bg-red-900 text-red-300 ml-1.5", "REVOKED");
      title.appendChild(tag);
    }
    if (a.rogue) {
      const tag = el("span", "text-[11px] px-1.5 py-0.5 rounded bg-red-900 text-red-300 ml-1.5", "ROGUE");
      title.appendChild(tag);
    }
    head.appendChild(title);
    const button = el("button",
      `btn text-xs font-semibold px-2.5 py-1 rounded-md text-white ${a.revoked ? "bg-emerald-700 hover:bg-emerald-600" : "bg-red-800 hover:bg-red-700"}`,
      a.revoked ? "Restore" : "Revoke");
    button.disabled = !can("control.revoke");
    button.onclick = async () => {
      if (a.revoked) return act(`/admin/agent/${encodeURIComponent(a.agent_id)}/restore`, { reason: "" });
      // Name the consequence before the operator commits to it. Revocation is
      // the second most destructive control in the product and used to be a red
      // button with no statement of what it strands.
      let radius = "";
      try {
        const d = await api(`/admin/agent/${encodeURIComponent(a.agent_id)}/dossier`);
        radius = " " + d.blast_radius.summary;
      } catch { /* the confirmation still stands without it */ }
      confirmThen({
        title: `Revoke ${a.name}?`,
        body: "Every action by this agent is denied on the next request, including any payment already held for approval."
              + radius,
        onConfirm: (reason) => act(`/admin/agent/${encodeURIComponent(a.agent_id)}/revoke`, { reason }),
      });
    };
    head.appendChild(button);
    card.appendChild(head);

    if (a.revoked && a.revoke_reason) {
      card.appendChild(el("div", "text-xs text-red-400 mb-2", a.revoke_reason));
    }
    if (a.rogue) {
      card.appendChild(el("div", "text-xs text-red-400 mb-2",
        "Will attempt an off-policy action on its next journey stage (demo trigger)"));
    }

    if (cap) {
      const track = el("div", "w-full h-1.5 bg-[var(--line)] rounded");
      const fill = el("div", `h-1.5 ${barColor} rounded`);
      fill.style.width = pct + "%";
      track.appendChild(fill);
      card.appendChild(track);
      card.appendChild(el("div", "text-xs text-slate-500 mt-1.5 mono",
                          `${money(a.daily_spent)} / ${money(cap)} daily`));
    } else {
      card.appendChild(el("div", "text-xs text-slate-600 mt-1.5", "no spend cap (utility agent)"));
    }

    host.appendChild(card);
  }

  // Break-glass only: registering an agent mints a live credential, so the
  // button is gated by role, not just the shared agent.register permission
  // that agent owners also hold for proposing policy.
  const isAdmin = session && session.role === "admin";
  const addCard = el("button",
    "agent-card border border-[var(--line)] bg-[var(--card)] hover:bg-[var(--card-2)] "
    + "rounded-xl p-4 flex flex-col items-center justify-center gap-1.5 min-h-[128px]");
  addCard.type = "button";
  addCard.disabled = !isAdmin;
  if (!isAdmin) addCard.title = "Only the break-glass admin can register an agent";
  const plus = el("div", "text-2xl font-bold text-emerald-600", "+");
  const label = el("div", "text-sm font-semibold text-emerald-600", "Add agent");
  addCard.appendChild(plus);
  addCard.appendChild(label);
  addCard.onclick = openAddAgentModal;
  host.appendChild(addCard);
}

// ------------------------------------------------------- dependency graph
// The same prerequisite edges journey.blast_radius already walks for the
// dossier, drawn once as a DAG instead of only narrated (backend:
// journey.dependency_graph / journey.graph_state, served on /admin/state as
// `graph`). Hovering an agent is a colorless "what if" preview — weight
// only, never color, the same rule the governance-alert panels already
// follow because nothing has actually happened yet. An agent that is really
// revoked or auto-quarantined gets the one red the console already uses for
// the REVOKED tag and the Revoke button, computed live from real journeys.
const GRAPH_LAYOUT = {
  "application-agent": [100, 70], "decisioning-agent": [290, 70],
  "fulfillment-agent": [480, 70], "servicing-agent": [670, 70],
  "billpay-agent": [860, 70], "dispute-agent": [670, 230],
  "ds:card_production": [60, 340], "ds:network_provisioning": [200, 340],
  "ds:credit_line_loaded": [340, 340], "ds:wallet_token": [480, 340],
  "ds:rewards_enrollment": [620, 340], "ds:statement_cycle": [760, 340],
  "ds:fraud_profile": [900, 340],
};
const SVG_NS = "http://www.w3.org/2000/svg";
let graphHoverId = null;
// Rebuilding the SVG while the pointer is inside it removes the very node the
// pointer is on, which makes the browser fire mouseleave, then mouseenter on
// whatever replaced it. Doing that from both the hover handler and the
// once-a-second poll made the preview flicker and could chase its own tail.
// So hovering never rebuilds anything (applyGraphHover only moves classes),
// and a poll that lands mid-hover parks its state here for the moment the
// pointer leaves.
let graphPending = null;
let graphLast = null;
let graphSig = null;

function svgEl(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) node.setAttribute(k, v);
  return node;
}

// Forward reachability from one node, following the same edges the operator
// is about to break. A delegated key only dies when its delegator is
// revoked directly, not when the delegator is merely stalled two hops
// upstream, so a delegation edge only counts when this node is its source.
function graphReachableFrom(originId, edges) {
  const adj = {};
  for (const e of edges) {
    if (e.kind === "delegation" && e.from !== originId) continue;
    (adj[e.from] ||= []).push(e.to);
  }
  const seen = new Set([originId]);
  const queue = [originId];
  while (queue.length) {
    const cur = queue.shift();
    for (const next of (adj[cur] || [])) {
      if (!seen.has(next)) { seen.add(next); queue.push(next); }
    }
  }
  return seen;
}

function renderDependencyGraph(s) {
  const svg = $("depGraph");
  const graph = s.graph;
  if (!svg || !graph) return;
  // Mid-hover: hold the picture still and take this state on the way out, so
  // a revoke landing under the pointer is at most a one-second wait for the
  // drawing. The stall panel underneath is not what the pointer is on, so it
  // keeps updating live.
  if (graphHoverId) {
    graphPending = s;
    renderGraphStall(Object.values(graph.highlights || {}), graph);
    return;
  }
  graphLast = s;

  // The drawing only changes when a revocation does, but the poll calls this
  // once a second. Rebuilding regardless restarted the at-risk pulse on every
  // tick, so a quarantined agent stuttered instead of pulsing for the rest of
  // a run. Redraw on a real change; otherwise leave the SVG alone and just
  // refresh the text underneath, which does move every tick.
  const sig = JSON.stringify([
    s.agents.filter((a) => a.revoked).map((a) => a.agent_id).sort(),
    Object.values(graph.highlights || {}).map((h) => [h.agent_id, h.at_risk_agents,
                                                      h.downstream_at_risk, h.mandate_broken]),
  ]);
  if (sig === graphSig && svg.childElementCount) {
    renderGraphStall(Object.values(graph.highlights || {}), graph);
    return;
  }
  graphSig = sig;
  clear(svg);

  const isDS = (id) => id.startsWith("ds:");
  const halfW = (id) => (isDS(id) ? 64 : 75);
  const halfH = (id) => (isDS(id) ? 20 : 27);
  const posOf = (id) => GRAPH_LAYOUT[id] || [480, 200];
  const edgeKey = (from, to) => `${from}>${to}`;

  const revokedIds = new Set(s.agents.filter((a) => a.revoked).map((a) => a.agent_id));
  const highlights = Object.values(graph.highlights || {});
  // Union of every live blast radius on screen right now, in case more than
  // one agent is down at once (an operator's click plus an unrelated
  // incident's auto-quarantine, for instance).
  const atRiskNodes = new Set();
  const atRiskEdges = new Set();
  for (const h of highlights) {
    const reach = new Set([h.agent_id, ...h.at_risk_agents,
                           ...h.downstream_at_risk.map((k) => "ds:" + k)]);
    for (const id of reach) atRiskNodes.add(id);
    for (const e of graph.edges) {
      if (reach.has(e.from) && reach.has(e.to)) atRiskEdges.add(edgeKey(e.from, e.to));
    }
  }

  const previewNodes = graphHoverId ? graphReachableFrom(graphHoverId, graph.edges) : null;
  const previewEdges = new Set();
  if (previewNodes) {
    for (const e of graph.edges) {
      if (previewNodes.has(e.from) && previewNodes.has(e.to)) previewEdges.add(edgeKey(e.from, e.to));
    }
  }

  const defs = svgEl("defs", {});
  const marker = (id, cls) => {
    const m = svgEl("marker", { id, viewBox: "0 0 10 10", refX: "9", refY: "5",
                                markerWidth: "7", markerHeight: "7", orient: "auto-start-reverse" });
    m.appendChild(svgEl("path", { d: "M0,0L10,5L0,10z", class: cls }));
    defs.appendChild(m);
  };
  marker("gArrowN", "graph-arrow-neutral");
  marker("gArrowP", "graph-arrow-preview");
  marker("gArrowR", "graph-arrow-risk");
  svg.appendChild(defs);

  // ---- edges first, so node rectangles paint over their endpoints ----
  for (const e of graph.edges) {
    const [x1, y1] = posOf(e.from), [x2, y2] = posOf(e.to);
    const key = edgeKey(e.from, e.to);
    const risk = atRiskEdges.has(key);
    const preview = !risk && previewEdges.has(key);
    let cls = "graph-edge " + e.kind;
    if (risk) cls += " at-risk"; else if (preview) cls += " preview";
    const markerId = risk ? "gArrowR" : preview ? "gArrowP" : "gArrowN";
    let d;
    if (y1 === y2 && !isDS(e.from) && !isDS(e.to)) {
      d = `M${x1 + halfW(e.from) + 4},${y1} L${x2 - halfW(e.to) - 4},${y2}`;
    } else {
      const startY = y1 + halfH(e.from), endY = y2 - halfH(e.to);
      const midY = (startY + endY) / 2;
      d = `M${x1},${startY} C${x1},${midY} ${x2},${midY} ${x2},${endY}`;
    }
    svg.appendChild(svgEl("path", { d, class: cls, "marker-end": `url(#${markerId})`,
                                    "data-edge": key }));
  }

  // ---- nodes ----
  for (const n of [...graph.agents, ...graph.downstream]) {
    const [cx, cy] = posOf(n.id);
    const isDown = n.kind === "downstream";
    const w = isDown ? 128 : 150, h = isDown ? 40 : 54;
    const revoked = revokedIds.has(n.id);
    const atRisk = atRiskNodes.has(n.id);
    const previewed = !revoked && !atRisk && previewNodes && previewNodes.has(n.id);
    let cls = "graph-node" + (isDown ? " downstream" : " clickable");
    if (revoked) cls += " revoked"; else if (atRisk) cls += " at-risk"; else if (previewed) cls += " preview";
    const g = svgEl("g", { class: cls, "data-node": n.id,
                           transform: `translate(${cx - w / 2},${cy - h / 2})` });
    g.appendChild(svgEl("rect", { width: w, height: h, rx: isDown ? 8 : 10 }));
    const text = svgEl("text", { x: w / 2, y: isDown ? h / 2 + 4 : h / 2 - 2,
                                 "text-anchor": "middle",
                                 "font-size": isDown ? 11 : 13,
                                 "font-weight": isDown ? 500 : 600 });
    text.textContent = n.label;
    g.appendChild(text);
    if (!isDown) {
      const sub = svgEl("text", { x: w / 2, y: h / 2 + 16, "text-anchor": "middle",
                                  "font-size": 10, class: "graph-node-sub" });
      sub.textContent = revoked ? "revoked" : atRisk ? "stalled" : n.id.replace("-agent", "");
      g.appendChild(sub);
    }
    const title = svgEl("title", {});
    title.textContent = isDown ? n.description : `${n.label} · click for the dossier`;
    g.appendChild(title);
    if (!isDown) {
      g.tabIndex = 0;
      g.setAttribute("role", "button");
      g.setAttribute("aria-label", `Open the dossier for ${n.label}`);
      g.onclick = () => openAgentDrawer(n.id);
      g.onkeydown = (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); openAgentDrawer(n.id); } };
      g.onmouseenter = () => applyGraphHover(n.id);
      g.onmouseleave = () => applyGraphHover(null);
      // Keyboard reaches the same preview: tabbing the graph should tell the
      // same story as the mouse, not just open dossiers.
      g.onfocus = () => applyGraphHover(n.id);
      g.onblur = () => applyGraphHover(null);
    }
    svg.appendChild(g);
  }

  renderGraphLegend();
  renderGraphStall(highlights, graph);
}

// The "what if I revoked this" preview, applied by moving classes on the
// nodes and edges already on screen. Nothing is created or destroyed, so the
// pointer never loses the element it is on and the preview cannot flicker.
// A node that is really revoked or really stalled keeps that state: a live
// consequence outranks a hypothetical one, which is also why preview is
// weight-only and red is reserved for what actually happened.
function applyGraphHover(id) {
  const svg = $("depGraph");
  if (!svg || !graphLast || !graphLast.graph) return;
  graphHoverId = id;
  const edges = graphLast.graph.edges;
  const nodes = id ? graphReachableFrom(id, edges) : new Set();
  const keys = new Set();
  if (id) {
    for (const e of edges) {
      if (nodes.has(e.from) && nodes.has(e.to)) keys.add(`${e.from}>${e.to}`);
    }
  }
  for (const g of svg.querySelectorAll("[data-node]")) {
    const live = g.classList.contains("revoked") || g.classList.contains("at-risk");
    g.classList.toggle("preview", !live && nodes.has(g.getAttribute("data-node")));
  }
  for (const p of svg.querySelectorAll("[data-edge]")) {
    const live = p.classList.contains("at-risk");
    const on = !live && keys.has(p.getAttribute("data-edge"));
    p.classList.toggle("preview", on);
    if (!live) p.setAttribute("marker-end", on ? "url(#gArrowP)" : "url(#gArrowN)");
  }
  // A poll that arrived while the pointer was inside now gets its turn.
  if (!id && graphPending) {
    const pending = graphPending;
    graphPending = null;
    renderDependencyGraph(pending);
  }
}

function renderGraphLegend() {
  const host = $("graphLegend");
  if (host.childElementCount) return;          // static shape, build once
  const row = (mark, label) => {
    const span = el("span", "inline-flex items-center gap-1.5");
    span.appendChild(el("span", "mono", mark));
    span.appendChild(el("span", "", label));
    host.appendChild(span);
  };
  row("—", "sequence: one agent's work gates the next");
  row("- -", "delegated key: dispute acts under servicing's mandate");
  row("···", "provisioning fan-out to the seven downstream systems");
  const risk = el("span", "inline-flex items-center gap-1.5");
  const dot = el("span", "inline-block w-2 h-2 rounded-full");
  dot.style.background = "var(--deny)";
  risk.appendChild(dot);
  risk.appendChild(el("span", "", "revoked or stalled by it, live"));
  host.appendChild(risk);
}

function renderGraphStall(highlights, graph) {
  const host = $("graphStall");
  clear(host);
  if (!highlights.length) { host.classList.add("hidden"); return; }
  host.classList.remove("hidden");
  const labelOf = Object.fromEntries(graph.agents.map((a) => [a.id, a.label]));
  for (const h of highlights) {
    const box = el("div", "border-l-2 pl-3 py-2 mb-2");
    box.style.borderColor = "var(--deny)";
    box.appendChild(el("div", "text-sm font-semibold", labelOf[h.agent_id] || h.agent_id));
    box.appendChild(el("div", "text-sm mt-0.5", h.summary));
    if (h.mandate_broken) {
      box.appendChild(el("div", "text-xs mt-1",
        "Dispute's delegated key for account.update dies with it too — the dashed edge."));
    }
    if (h.applicants.length) {
      const shown = h.applicants.slice(0, 6)
        .map((a) => `${a.applicant} stalled at ${a.blocked_on[0]}`).join(" · ");
      const more = h.applicants.length > 6 ? ` · +${h.applicants.length - 6} more` : "";
      const list = el("div", "text-xs mt-1.5 mono", shown + more);
      list.style.color = "var(--ink-2)";
      box.appendChild(list);
    }
    host.appendChild(box);
  }
}

function openAddAgentModal() {
  const modal = $("addAgentModal");
  $("addAgentId").value = "";
  $("addAgentName").value = "";
  $("addAgentOwner").value = "";
  $("addAgentError").classList.add("hidden");
  $("addAgentForm").classList.remove("hidden");
  $("addAgentResult").classList.add("hidden");
  modal.classList.remove("hidden");
  $("addAgentId").focus();
}
$("addAgentCancel").onclick = () => $("addAgentModal").classList.add("hidden");
$("addAgentDone").onclick = () => { $("addAgentModal").classList.add("hidden"); refresh(); };
$("addAgentSubmit").onclick = async () => {
  const agent_id = $("addAgentId").value.trim();
  const name = $("addAgentName").value.trim();
  const owner = $("addAgentOwner").value.trim();
  const errEl = $("addAgentError");
  if (!agent_id) {
    errEl.textContent = "Agent ID is required.";
    errEl.classList.remove("hidden");
    $("addAgentId").focus();
    return;
  }
  try {
    const r = await api("/admin/agents/register", {
      method: "POST", body: JSON.stringify({ agent_id, name, owner }),
    });
    $("addAgentToken").value = r.token;
    $("addAgentPrivateKey").value = r.signing_key.private_key;
    $("addAgentForm").classList.add("hidden");
    $("addAgentResult").classList.remove("hidden");
  } catch (err) {
    errEl.textContent = err.message;
    errEl.classList.remove("hidden");
  }
};

function renderEconomics(totals, flags) {
  const host = $("econTotals");
  clear(host);
  if (!totals) return;
  const cells = [
    ["value delivered", money(totals.value_usd)],
    ["cost incurred", "$" + Number(totals.cost_usd || 0).toFixed(2)],
    // The only number in the product that argues against tightening a control.
    // Governance that can only tighten is a tax nobody can measure.
    ["value blocked", money(totals.blocked_usd)],
    ["net", money(totals.net_usd)],
  ];
  for (const [label, value] of cells) {
    const cell = el("div");
    cell.appendChild(el("div", "mono text-2xl font-semibold", value));
    const cap = el("div", "text-xs mt-0.5", label);
    cap.style.color = "var(--ink-3)";
    cell.appendChild(cap);
    host.appendChild(cell);
  }

  const flagHost = $("econFlags");
  clear(flagHost);
  if (!flags || !flags.length) {
    const quiet = el("div", "text-sm",
      "No agent is over-blocked or under-earning right now. Modeled unit values "
      + "against real decision counts; open an agent for the assumption behind its number.");
    quiet.style.color = "var(--ink-3)";
    flagHost.appendChild(quiet);
    return;
  }
  for (const f of flags) {
    // A governance alert is not a security incident and must not borrow the
    // incident palette. It gets a rule and weight, not color.
    const row = el("button", "w-full text-left pl-4 py-2 border-l-2 hover:opacity-80");
    row.style.borderColor = "var(--ink-2)";
    const head = el("div", "flex items-baseline gap-2");
    head.appendChild(el("span", "text-sm font-semibold", f.headline));
    const who = el("span", "text-xs mono", f.agent_name);
    who.style.color = "var(--ink-3)";
    head.appendChild(who);
    row.appendChild(head);
    const detail = el("div", "text-xs mt-1 leading-relaxed", f.detail + " " + f.remedy);
    detail.style.color = "var(--ink-2)";
    row.appendChild(detail);
    row.onclick = () => openAgentDrawer(f.agent_id);
    flagHost.appendChild(row);
  }
}

// Plain-English labels so an operator reads a request, not a code path. Keys
// are the action strings agents actually submit through the gateway.
const ACTION_NOUNS = {
  "credit.goodwill": "goodwill credit", "credit.provisional": "provisional credit",
  "credit.decision": "credit decision", "payment.send": "payment",
  "card.issue": "card issuance", "card.activate": "card activation",
  "autopay.enroll": "autopay enrollment", "dispute.file": "dispute filing",
  "downstream.provision": "provisioning step", "identity.verify": "identity verification",
  "fraud.screen": "fraud screen", "bureau.pull": "credit bureau pull",
  "account.update": "account update",
};
const FACTOR_PHRASES = {
  amount_ratio: "near the agent's per-transaction limit",
  large_transfer: "an unusually large transfer",
  novel_counterparty: "a first-time payee",
  velocity_pressure: "elevated activity from this agent right now",
  high_risk_mcc: "a high-risk category",
  off_hours: "outside normal business hours",
};
function actionNoun(action) { return ACTION_NOUNS[action] || action.replace(/[._]/g, " "); }
function agentLabel(agentId) {
  return agentId.split("-").map((w) => w[0].toUpperCase() + w.slice(1)).join(" ");
}
function countdown(seconds) {
  const m = Math.floor(seconds / 60), s = seconds % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function renderPending(pending, serverTime) {
  const host = $("pending");
  clear(host);
  if (!pending.length) {
    const empty = el("div", "text-sm", "No approvals pending.");
    empty.style.color = "var(--ink-3)";
    host.appendChild(empty);
    return;
  }
  for (const p of pending) {
    const r = p.req;
    const escalated = p.status === "escalated";
    const card = el("div",
      `border rounded-lg p-3 flex items-center justify-between gap-3 ${escalated ? "border-red-800/60 bg-red-950/20" : "border-amber-800/50 bg-amber-950/20"}`);

    const left = el("div", "text-sm flex-1 min-w-0");

    const badges = el("div", "flex items-center gap-2 mb-1.5");
    badges.appendChild(el("span", "badge-HOLD px-1.5 py-0.5 rounded text-xs font-bold", `Risk Score - ${p.risk}`));
    if (escalated) badges.appendChild(el("span", "text-xs font-bold text-red-400", "Escalated"));
    left.appendChild(badges);

    const headlineText = r.counterparty
      ? `${agentLabel(r.agent_id)} wants to send ${money(r.amount)} (${actionNoun(r.action)}) to ${r.counterparty}`
      : `${agentLabel(r.agent_id)} wants to run a ${actionNoun(r.action)} for ${money(r.amount)}`;
    left.appendChild(el("div", "font-semibold", headlineText));

    const phrases = (p.factors || []).map((f) => FACTOR_PHRASES[f.name] || f.name.replace(/_/g, " "));
    const reasonHead = el("div", "text-xs mt-1", phrases.length ? "Flagged because:" : "Flagged for review.");
    reasonHead.style.color = "var(--ink-2)";
    left.appendChild(reasonHead);
    if (phrases.length) {
      const list = el("ul", "text-xs mt-0.5 ml-4");
      list.style.color = "var(--ink-2)";
      list.style.listStyleType = "disc";
      for (const phrase of phrases) list.appendChild(el("li", "", phrase));
      left.appendChild(list);
    }

    const remaining = Math.max(0, Math.round(p.expires_at - (serverTime || Date.now() / 1000)));
    const footer = el("div", "text-xs mt-1", `Auto-denies in ${countdown(remaining)} unless reviewed`);
    footer.style.color = "var(--ink-3)";
    left.appendChild(footer);

    card.appendChild(left);

    const buttons = el("div", "flex flex-col gap-2 shrink-0");
    const approve = el("button", "btn text-xs font-semibold px-2.5 py-1.5 rounded-md text-white bg-emerald-700 hover:bg-emerald-600", "Approve");
    const reject = el("button", "btn text-xs font-semibold px-2.5 py-1.5 rounded-md text-white bg-red-800 hover:bg-red-700", "Reject");
    approve.disabled = reject.disabled = !can("approval.decide");
    if (approve.disabled) approve.title = reject.title = `Your role (${session.role}) cannot release payments`;
    approve.onclick = () => act(`/admin/pending/${p.seq}/approve`);
    reject.onclick = () => act(`/admin/pending/${p.seq}/reject`);
    buttons.appendChild(approve);
    buttons.appendChild(reject);
    card.appendChild(buttons);
    host.appendChild(card);
  }
}

// The bell is the only signal an operator standing on Fleet/Audit/Reports/
// Settings gets that something is waiting on Overview — everything else about
// a hold (risk, reason, countdown) is already owned by the pending card itself.
function renderNotifBell(pending) {
  $("notifDot").classList.toggle("hidden", !pending.length);
  const list = $("notifList");
  clear(list);
  if (!pending.length) {
    const empty = el("div", "text-xs", "Nothing waiting on you.");
    empty.style.color = "var(--ink-3)";
    list.appendChild(empty);
    return;
  }
  for (const p of pending) {
    const r = p.req;
    const row = el("button", "w-full text-left text-xs px-2 py-1.5 rounded hover:opacity-80 flex items-center justify-between gap-2");
    row.style.color = "var(--ink)";
    const label = el("span", "truncate", `${agentLabel(r.agent_id)} — ${money(r.amount)} to ${r.counterparty || "-"}`);
    const risk = el("span", "badge-HOLD px-1.5 py-0.5 rounded text-[10px] font-bold shrink-0", `${p.risk}`);
    row.appendChild(label);
    row.appendChild(risk);
    row.onclick = () => { $("notifPanel").classList.add("hidden"); setView("overview", true); $("pending").scrollIntoView({ behavior: "smooth", block: "center" }); };
    list.appendChild(row);
  }
}

$("notifBell").onclick = (e) => {
  e.stopPropagation();
  $("notifPanel").classList.toggle("hidden");
};
$("notifPanel").onclick = (e) => e.stopPropagation();
document.addEventListener("click", () => $("notifPanel").classList.add("hidden"));

function renderIncidents(incidents) {
  const section = $("incidentSection");
  section.classList.toggle("hidden", !incidents.length);
  // Incidents live on Overview, so the tab has to carry the count for an
  // operator who is standing on another one. Colorless: it is a fact, not an
  // outcome, and the incident panel itself owns the decision palette.
  const navBadge = $("navIncidents");
  navBadge.textContent = String(incidents.length);
  navBadge.classList.toggle("hidden", !incidents.length);
  const host = $("incidents");
  clear(host);
  for (const inc of incidents) {
    const card = el("div", "border border-red-900/60 rounded-lg p-3 flex items-center justify-between gap-3");
    const left = el("div");
    left.appendChild(el("div", "font-semibold text-sm",
                        `#${inc.id} ${inc.kind.replace(/_/g, " ")} · ${inc.agent_id}`));
    left.appendChild(el("div", "text-xs text-slate-400 mt-0.5",
                        inc.detail + (inc.auto_quarantined ? " · agent auto-quarantined" : "")));
    left.appendChild(el("div", "text-xs mono text-slate-600 mt-0.5", clock(inc.opened_at)));
    card.appendChild(left);
    const buttons = el("div", "flex gap-2");
    for (const [label, path] of [["Acknowledge", "acknowledge"], ["Close", "close"]]) {
      const b = el("button", "btn btn-ghost text-xs px-2.5 py-1.5", label);
      b.disabled = !can("incident.manage");
      b.onclick = () => act(`/admin/incidents/${inc.id}/${path}`);
      buttons.appendChild(b);
    }
    card.appendChild(buttons);
    host.appendChild(card);
  }
}

const prevBalances = new Map();  // account id -> last rendered balance
function renderAccounts(accounts) {
  const host = $("accounts");
  clear(host);
  const internal = accounts.filter((a) => a.kind === "internal");
  const external = accounts.filter((a) => a.kind !== "internal").slice(0, 6);
  for (const a of internal.concat(external)) {
    const row = el("div", "flex items-center justify-between");
    const name = el("span", a.kind === "internal" ? "text-slate-300" : "text-slate-500", a.name);
    row.appendChild(name);
    const amount = el("span", "mono text-[13px] px-1", money(a.balance));
    // The rows are rebuilt every poll, so "changed" is tracked across renders.
    const before = prevBalances.get(a.id);
    if (before !== undefined && before !== a.balance) amount.classList.add("tick");
    prevBalances.set(a.id, a.balance);
    row.appendChild(amount);
    host.appendChild(row);
  }
  if (!accounts.length) {
    const empty = el("div", "text-sm", "No accounts yet.");
    empty.style.color = "var(--ink-3)";
    host.appendChild(empty);
  }
}

// ------------------------------------------------------------------ report
// The fleet report answers "what is about to happen": near-misses, decayed
// grants, drift, never-bound controls, HITL health, concentration. Generated
// on demand (the demo beat is watching it compute from whatever just ran),
// never on the poll. Findings are colorless per DESIGN.md: a leading
// indicator is not a decision outcome, so it gets weight, not color. The
// outcome badges inside near-miss rows are decision outcomes and keep theirs.
let lastReport = null;

function repSection(title, note) {
  const wrap = el("div");
  wrap.appendChild(el("h3", "card-title", title));
  if (note) {
    const sub = el("div", "text-xs mt-1 leading-relaxed", note);
    sub.style.color = "var(--ink-3)";
    wrap.appendChild(sub);
  }
  return wrap;
}
function seqLink(seq) {
  const b = el("button", "mono text-xs underline decoration-dotted hover:opacity-70",
               `seq ${seq}`);
  b.style.color = "var(--ink-2)";
  b.onclick = async () => {
    try { openDrawer(await api(`/v1/decision/${seq}`)); } catch { /* pruned */ }
  };
  return b;
}
function repRow() {
  const line = el("div", "flex flex-wrap items-baseline gap-3 text-sm py-1.5 border-b");
  line.style.borderColor = "var(--line)";
  return line;
}

function renderReport(r) {
  lastReport = r;
  $("reportDownloadBtn").disabled = false;
  const host = $("reportBody");
  clear(host);
  $("reportEmpty").classList.add("hidden");

  const head = el("div", "text-xs mono", `generated ${clock(r.generated_at)} · `
    + `${r.chain.decisions} decisions · seq ${r.chain.first_seq ?? "-"} to `
    + `${r.chain.last_seq ?? "-"} · chain head ${String(r.chain.head).slice(0, 12)}...`);
  head.style.color = "var(--ink-3)";
  host.appendChild(head);

  // ---- 1. Near-misses
  const nm = r.near_misses;
  const nmSec = repSection("Near-misses", nm.note);
  for (const i of nm.items) {
    const row = repRow();
    row.appendChild(badge(i.outcome));
    row.appendChild(el("span", "w-36 truncate", i.agent_id));
    row.appendChild(el("span", "mono text-[13px] w-32 truncate", i.action));
    row.appendChild(el("span", "mono text-[13px] w-20 text-right", money(i.amount_usd)));
    const pct = el("span", "mono text-[13px] font-bold w-24 text-right",
                   `${(i.utilization * 100).toFixed(1)}%`);
    row.appendChild(pct);
    row.appendChild(el("span", "mono text-xs flex-1 truncate",
                       `of ${i.control} (${i.detail})`));
    row.lastChild.style.color = "var(--ink-3)";
    row.appendChild(seqLink(i.seq));
    nmSec.appendChild(row);
  }
  host.appendChild(nmSec);

  // ---- 2. Permission decay
  const pd = r.permission_decay;
  const pdSec = repSection("Permission decay", pd.note);
  for (const i of pd.items) {
    const row = repRow();
    row.appendChild(el("span", "mono text-[13px] w-64 truncate", i.grant_id));
    row.appendChild(el("span", "text-xs flex-1",
      `zero attempts · unused for ${Math.max(1, Math.round(i.unused_for_seconds / 3600))}h of observed history`));
    row.lastChild.style.color = "var(--ink-2)";
    const tag = el("span", "text-xs font-semibold", "never used");
    tag.style.color = "var(--ink)";
    row.appendChild(tag);
    pdSec.appendChild(row);
  }
  host.appendChild(pdSec);

  // ---- 3. Behavioural drift
  const bd = r.behavioural_drift;
  const bdSec = repSection("Behavioural drift", bd.note);
  for (const i of bd.items.filter((x) => x.flagged)) {
    const row = repRow();
    row.appendChild(el("span", "w-36 truncate font-semibold", i.agent_id));
    row.appendChild(el("span", "mono text-xs flex-1",
      `action mix shift ${(i.action_mix_shift * 100).toFixed(0)}% · mean amount `
      + `${money(i.mean_amount_baseline_usd)} to ${money(i.mean_amount_recent_usd)}`
      + (i.novel_counterparties.length
         ? ` · new counterparties: ${i.novel_counterparties.join(", ")}` : "")));
    row.lastChild.style.color = "var(--ink-2)";
    row.appendChild(seqLink(i.recent_seqs[0]));
    bdSec.appendChild(row);
  }
  const steady = bd.items.filter((x) => !x.flagged).length;
  if (steady || bd.insufficient_history.length) {
    const foot = el("div", "text-xs mt-2",
      `${steady} agent${steady === 1 ? "" : "s"} within thresholds`
      + (bd.insufficient_history.length
         ? ` · ${bd.insufficient_history.length} with too little history to compare`
         : ""));
    foot.style.color = "var(--ink-3)";
    bdSec.appendChild(foot);
  }
  host.appendChild(bdSec);

  // ---- 4. Control saturation
  const cs = r.control_saturation;
  const csSec = repSection("Control saturation", cs.note);
  for (const i of cs.items) {
    const row = repRow();
    row.appendChild(el("span", "mono text-[13px] w-52 truncate", i.control));
    row.appendChild(el("span", "mono text-[13px] w-28 text-right",
                       `${i.binding_denials} denial${i.binding_denials === 1 ? "" : "s"}`));
    const reading = el("span", "text-xs flex-1 truncate", i.reading);
    reading.style.color = "var(--ink-3)";
    reading.title = `defined by: ${i.defined_by.join(", ")}`;
    row.appendChild(reading);
    if (i.seqs.length) row.appendChild(seqLink(i.seqs[i.seqs.length - 1]));
    csSec.appendChild(row);
  }
  host.appendChild(csSec);

  // ---- 5. HITL health
  const hh = r.hitl_health;
  const hhSec = repSection("HITL health", hh.note);
  const grid = el("div", "grid grid-cols-2 sm:grid-cols-5 gap-4 mt-3");
  const stat = (label, value) => {
    const cell = el("div");
    cell.appendChild(el("div", "mono text-xl font-semibold", value));
    const cap = el("div", "text-xs mt-0.5", label);
    cap.style.color = "var(--ink-3)";
    cell.appendChild(cap);
    return cell;
  };
  grid.appendChild(stat("holds", hh.hold_volume));
  grid.appendChild(stat("open now", hh.open));
  grid.appendChild(stat("median decision",
    hh.median_time_to_decision_s === null ? "-" : `${hh.median_time_to_decision_s}s`));
  grid.appendChild(stat("expired as deny",
    hh.expiry_as_deny_rate === null ? "-" : `${(hh.expiry_as_deny_rate * 100).toFixed(0)}%`));
  grid.appendChild(stat("operator override",
    hh.operator_override_rate === null ? "-" : `${(hh.operator_override_rate * 100).toFixed(0)}%`));
  hhSec.appendChild(grid);
  host.appendChild(hhSec);

  // ---- 6. Concentration
  const cc = r.concentration;
  const ccSec = repSection("Concentration", cc.note);
  for (const i of cc.items.slice(0, 5)) {
    const row = repRow();
    row.appendChild(el("span", "w-36 truncate font-semibold", i.agent_id));
    row.appendChild(el("span", "mono text-[13px] w-40 text-right",
                       `${i.in_flight_stalled} in flight stalled`));
    row.appendChild(el("span", "mono text-xs w-44 text-right",
                       `${i.stages_owned} owned · ${i.stages_stalled_downstream} downstream`));
    const who = el("span", "text-xs flex-1 truncate",
      i.journeys.map((j) => j.applicant).join(", ") || "-");
    who.style.color = "var(--ink-3)";
    row.appendChild(who);
    ccSec.appendChild(row);
  }
  host.appendChild(ccSec);

  // ---- 7. The evidence map: a jurisdiction selector over the same run.
  // Wording rule, hard: statuses say Evidenced / Partially evidenced /
  // Not covered, never anything stronger. Statuses are not decision
  // outcomes, so they get weight, not color; NOT COVERED is the row that
  // makes the map credible and renders the heaviest.
  if (r.evidence_map) host.appendChild(buildEvidencePanel(r.evidence_map));

  const caveats = el("div", "text-xs leading-relaxed",
    (r.caveats || []).join(" "));
  caveats.style.color = "var(--ink-3)";
  host.appendChild(caveats);
}

function buildEvidencePanel(em) {
  const wrap = el("div");
  const head = el("div", "flex flex-wrap items-baseline justify-between gap-3");
  head.appendChild(el("h3", "card-title", "Evidence map"));
  const select = el("select", "field px-3 py-2 text-sm");
  for (const j of em.jurisdictions) {
    const option = el("option", null, j.name);
    option.value = j.code;
    select.appendChild(option);
  }
  select.value = "IN";
  head.appendChild(select);
  wrap.appendChild(head);
  const posture = el("p", "text-xs mt-1 leading-relaxed", em.posture);
  posture.style.color = "var(--ink-3)";
  wrap.appendChild(posture);
  const body = el("div", "mt-3");
  wrap.appendChild(body);

  const render = (code) => {
    clear(body);
    const j = em.jurisdictions.find((x) => x.code === code);
    if (!j) return;
    const inst = el("div", "text-sm");
    inst.appendChild(el("span", "font-semibold", j.instrument));
    const status = el("span", "text-xs ml-2", j.status_line);
    status.style.color = "var(--ink-2)";
    inst.appendChild(status);
    body.appendChild(inst);
    for (const o of j.obligations) {
      const row = el("div", "py-2.5 border-b");
      row.style.borderColor = "var(--line)";
      const top = el("div", "flex items-baseline gap-3");
      top.appendChild(el("span", "mono text-xs w-10 shrink-0", o.id));
      top.appendChild(el("span", "text-sm flex-1 leading-snug", o.description));
      const tag = el("span",
        "text-xs w-40 text-right shrink-0 "
        + (o.status === "Not covered" ? "font-bold" :
           o.status === "Partially evidenced" ? "font-semibold" : ""),
        o.status.toUpperCase());
      tag.style.color = o.status === "Evidenced" ? "var(--ink-2)" : "var(--ink)";
      top.appendChild(tag);
      row.appendChild(top);
      if (o.controls.length) {
        const ctl = el("div", "text-xs mono mt-1 pl-13", o.controls
          .map((c) => c.label + (c.live ? ` (${c.live})` : "")).join(" · "));
        ctl.style.color = "var(--ink-3)";
        ctl.style.paddingLeft = "3.25rem";
        ctl.title = o.controls.map((c) => `${c.label}: ${c.surface}`).join("\n");
        row.appendChild(ctl);
      }
      if (o.gap) {
        const gap = el("div", "text-xs mt-1 leading-relaxed", o.gap);
        gap.style.color = "var(--ink-2)";
        gap.style.paddingLeft = "3.25rem";
        row.appendChild(gap);
      }
      body.appendChild(row);
    }
    const counts = el("div", "text-xs mt-2 mono",
      em.statuses.map((s) => `${s}: ${j.counts[s]}`).join(" · "));
    counts.style.color = "var(--ink-3)";
    body.appendChild(counts);
  };
  select.onchange = () => render(select.value);
  render(select.value);
  return wrap;
}

$("reportBtn").onclick = async () => {
  $("reportBtn").disabled = true;
  try {
    renderReport(await api("/admin/reports/fleet"));
    setError("");
  } catch (err) { setError(`Could not generate the report: ${err.message}`); }
  $("reportBtn").disabled = false;
};
$("reportDownloadBtn").onclick = () => download("/admin/reports/fleet?format=download");

// ------------------------------------------------------------------ registry
// Every agent credential is a registered Ed25519 key; revocation is
// cryptographic and the row shows it. Status is the only thing here that may
// take semantic color: active stays neutral, revoked reuses the deny
// treatment the fleet cards already use. Fingerprints truncate like every
// other hash on this console, full value on hover.
const dateShort = (t) => new Date((Number(t) || 0) * 1000).toLocaleDateString();
async function loadRegistry() {
  let reg;
  try { reg = await api("/admin/registry"); } catch { return; }
  const body = $("registryBody");
  clear(body);
  $("registryEmpty").classList.toggle("hidden", reg.keys.length > 0);
  for (const k of reg.keys) {
    const revoked = k.status === "revoked" || k.agent_revoked;
    const tr = el("tr", "border-t border-[var(--line)]" + (revoked ? " opacity-60" : ""));
    tr.appendChild(el("td", "py-1.5 pr-3 text-slate-300", k.agent_id));
    tr.appendChild(el("td", "pr-3 text-slate-400", k.key_id));
    const fp = el("td", "pr-3 text-slate-600", `${String(k.fingerprint).slice(0, 12)}...`);
    fp.title = k.fingerprint;
    tr.appendChild(fp);
    tr.appendChild(el("td", "pr-3 text-slate-500", dateShort(k.issued_at)));
    const status = el("td", "pr-3");
    if (revoked) {
      status.appendChild(el("span",
        "text-[11px] px-1.5 py-0.5 rounded bg-red-900 text-red-300 font-bold", "REVOKED"));
    } else {
      status.appendChild(el("span", "text-slate-400", "active"));
    }
    tr.appendChild(status);
    tr.appendChild(el("td", "pr-3 text-slate-400", k.delegated_by || "-"));
    const scope = el("td", "pr-3 text-slate-500",
      k.scope.policy_version === null ? "no policy"
        : `${k.scope.policy_id} v${k.scope.policy_version} · ${k.scope.actions.length} action${k.scope.actions.length === 1 ? "" : "s"}`);
    scope.title = k.scope.actions.join(", ");
    tr.appendChild(scope);
    body.appendChild(tr);
  }
}

function chartTheme() {
  // Chart.js colors are plain JS strings, not CSS, so the current theme's
  // custom properties are read fresh on every render rather than baked in once.
  const css = getComputedStyle(document.documentElement);
  const v = (name) => css.getPropertyValue(name).trim();
  return { accent: v("--accent"), track: v("--track"), grid: v("--chart-grid"),
           tick: v("--chart-tick"), tickX: v("--chart-tick-x"), legend: v("--chart-legend") };
}
function renderChart(agents) {
  const spend = agents.filter((a) => a.caps.daily);
  const labels = spend.map((a) => a.agent_id.replace("-agent", ""));
  const used = spend.map((a) => a.daily_spent);
  const caps = spend.map((a) => a.caps.daily);
  const t = chartTheme();
  if (!spendChart) {
    spendChart = new Chart($("spendChart"), {
      type: "bar",
      data: { labels, datasets: [
        { label: "spent", data: used, backgroundColor: t.accent },
        { label: "daily cap", data: caps, backgroundColor: t.track }] },
      options: { responsive: true, animation: false,
        scales: { y: { ticks: { color: t.tick, font: { family: "IBM Plex Mono" } }, grid: { color: t.grid } },
                  x: { ticks: { color: t.tickX, font: { family: "IBM Plex Mono" } }, grid: { display: false } } },
        plugins: { legend: { labels: { color: t.legend, font: { family: "Instrument Sans" } } } } },
    });
  } else {
    spendChart.data.labels = labels;
    spendChart.data.datasets[0].data = used;
    spendChart.data.datasets[0].backgroundColor = t.accent;
    spendChart.data.datasets[1].data = caps;
    spendChart.data.datasets[1].backgroundColor = t.track;
    spendChart.options.scales.y.ticks.color = t.tick;
    spendChart.options.scales.y.grid.color = t.grid;
    spendChart.options.scales.x.ticks.color = t.tickX;
    spendChart.options.plugins.legend.labels.color = t.legend;
    spendChart.update("none");
  }
}

// ------------------------------------------------------------------ audit
let tamperedSeq = null;
// "Simulate tamper" arms picking mode instead of tampering a record outright:
// the operator names the target by clicking its row, which is the more
// convincing demo (an attacker altered *this* payment) and means a click on
// the table means one of two different things depending on whether picking
// is armed, so every row's onclick has to check it.
let tamperPicking = false;
function setTamperPicking(on) {
  tamperPicking = on;
  const btn = $("tamperBtn");
  btn.classList.toggle("btn-accent", on);
  btn.classList.toggle("btn-ghost", !on);
  btn.textContent = on ? "Cancel: click a record to tamper" : "Simulate tamper";
}
async function loadAudit() {
  let records;
  const filter = $("auditFilter").value;
  try {
    records = await api(`/audit?limit=500${filter ? `&event_type=${encodeURIComponent(filter)}` : ""}`);
  } catch { return; }
  const body = $("auditBody");
  clear(body);
  $("auditEmpty").classList.toggle("hidden", records.length > 0);
  for (const r of records) {
    const tr = el("tr", "border-t border-[var(--line)]" + (r.seq === tamperedSeq ? " row-tamper" : ""));
    tr.style.cursor = "pointer";
    const cells = [
      ["py-1.5 pr-3 text-slate-500", r.seq],
      ["pr-3 text-slate-300", `${r.actor_type}:${r.actor_id}`],
      ["pr-3 text-slate-500", r.event_type],
      ["pr-3 text-slate-400", r.agent_id || "-"],
      ["pr-3 text-slate-400", r.action],
      ["pr-3 text-slate-300", r.amount ? money(r.amount_usd || r.amount) : "-"],
    ];
    for (const [cls, value] of cells) tr.appendChild(el("td", cls, value));
    const outcomeCell = el("td", "pr-3");
    outcomeCell.appendChild(badge(r.outcome));
    tr.appendChild(outcomeCell);
    tr.appendChild(el("td", "pr-3 text-slate-600", `${String(r.hash).slice(0, 12)}...`));
    tr.onclick = () => (tamperPicking ? tamperRecord(r.seq) : openDrawer(feedCache.get(r.seq) || r));
    body.appendChild(tr);
  }
}
$("auditFilter").onchange = loadAudit;

$("verifyBtn").onclick = async () => {
  const r = await api("/audit/verify");
  const node = $("verifyResult");
  clear(node);
  const span = el("span", r.ok ? "text-emerald-400" : "text-red-400",
    r.ok ? `Integrity verified. ${r.detail}` : `TAMPER DETECTED. ${r.detail}`);
  node.appendChild(span);
};
$("checkpointBtn").onclick = async () => {
  const cp = await api("/audit/checkpoint", { method: "POST" });
  const node = $("verifyResult");
  clear(node);
  node.appendChild(el("span", "text-slate-300",
    `Chain checkpointed at seq ${cp.seq}, root ${String(cp.root_hash).slice(0, 16)}...`));
};
async function tamperRecord(seq) {
  setTamperPicking(false);
  const node = $("verifyResult");
  clear(node);
  try {
    const r = await api("/admin/audit/tamper", { method: "POST", body: JSON.stringify({ seq }) });
    tamperedSeq = r.tampered_seq;
    node.appendChild(el("span", "text-slate-400",
      `A stored record was altered by a simulated attacker (seq ${r.tampered_seq}, highlighted below). Click Verify integrity.`));
  } catch (err) {
    node.appendChild(el("span", "text-red-400", `Could not tamper that record: ${err.message}`));
  }
  loadAudit();
}
$("tamperBtn").onclick = () => {
  if (tamperPicking) { setTamperPicking(false); return; }
  setTamperPicking(true);
  const node = $("verifyResult");
  clear(node);
  node.appendChild(el("span", "text-slate-400",
    "Click any record below to simulate an attacker altering it."));
};
$("untamperBtn").onclick = async () => {
  setTamperPicking(false);
  const node = $("verifyResult");
  clear(node);
  try {
    const r = await api("/admin/audit/untamper", { method: "POST" });
    if (r.reverted_seq === tamperedSeq) tamperedSeq = null;
    node.appendChild(el("span", "text-slate-400", r.reverted_seq
      ? `Reverted the simulated tamper on seq ${r.reverted_seq}.`
      : "Nothing to revert."));
  } catch (err) {
    node.appendChild(el("span", "text-red-400", `Could not clear the tamper: ${err.message}`));
  }
  loadAudit();
};
function download(path) {
  const a = document.createElement("a");
  a.href = path;
  a.download = "";
  document.body.appendChild(a);
  a.click();
  a.remove();
}
$("exportJsonBtn").onclick = () => download("/audit/export?format=json");
$("exportCsvBtn").onclick = () => download("/audit/export?format=csv");

// ------------------------------------------------------------------ controls
async function act(path, body) {
  try {
    await api(path, { method: "POST", body: JSON.stringify(body || {}) });
    setError("");
  } catch (err) {
    setError(err.message);
  }
  refresh();
}

function confirmThen({ title, body, onConfirm, needsReason = true }) {
  const modal = $("confirmModal");
  $("confirmTitle").textContent = title;
  $("confirmBody").textContent = body;
  $("confirmReason").value = "";
  $("confirmReason").parentElement.classList.toggle("hidden", !needsReason);
  modal.classList.remove("hidden");
  $("confirmReason").focus();
  const close = () => { modal.classList.add("hidden"); $("confirmOk").onclick = null; };
  $("confirmCancel").onclick = close;
  $("confirmOk").onclick = () => {
    const reason = $("confirmReason").value.trim();
    if (needsReason && !reason) { $("confirmReason").focus(); return; }
    close();
    onConfirm(reason);
  };
}

$("estopBtn").onclick = () => confirmThen({
  title: "Emergency stop the entire fleet?",
  body: "Every agent action is denied on the next request, including any payment already held for approval. The reason is written to the audit chain.",
  onConfirm: async (reason) => {
    const t0 = performance.now();
    try {
      const r = await api("/admin/emergency-stop", { method: "POST", body: JSON.stringify({ reason }) });
      const roundTrip = (performance.now() - t0).toFixed(1);
      $("haltLatency").textContent = `halted · server flip ${r.flip_latency_ms}ms · round trip ${roundTrip}ms`;
    } catch (err) { setError(err.message); }
    refresh();
  },
});
$("resumeBtn").onclick = () => confirmThen({
  title: "Resume the fleet?",
  body: "Agents can act again from the next request onward.",
  onConfirm: async (reason) => {
    $("haltLatency").textContent = "";
    await act("/admin/resume", { reason });
  },
});
$("cfgSave").onclick = async () => {
  const config = { ...(lastState ? lastState.config : {}) };
  config.fleet_daily_cap = Number($("cfgFleet").value);
  config.risk_threshold = Number($("cfgRisk").value);
  config.hold_ttl_seconds = Number($("cfgTtl").value);
  config.deny_burst_threshold = Number($("cfgBurst").value);
  config.hitl_enabled = $("cfgHitl").checked;
  try {
    await api("/admin/config", { method: "PUT", body: JSON.stringify(config) });
    setError("");
  } catch (err) { setError(err.message); }
  refresh();
};

// ------------------------------------------------------------ live traffic
// Start a real application from the console, so an operator can drive genuine
// fleet traffic without a second device. This is the same unauthenticated
// customer endpoint the /journey screen uses: no scripted scenario.
const APPLICANTS = ["Maya Chandra", "Devin Alvarez", "Priya Kapoor",
                    "Sam Whitfield", "Noor Haddad", "Leo Fontaine"];
$("startAppBtn").onclick = async () => {
  const applicant = APPLICANTS[Math.floor(Math.random() * APPLICANTS.length)];
  $("demoNote").textContent = `Live application for ${applicant}`;
  try {
    const r = await fetch("/v1/journey/start", {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ applicant, product: "Platinum Card", requested_line: 18000 }),
    });
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    setError("");
  } catch (err) { setError(`Could not start an application: ${err.message}`); }
};

// ------------------------------------------------------------------ demo
document.querySelectorAll(".scenarioBtn").forEach((button) => {
  button.onclick = async () => {
    $("demoNote").textContent = "starting";
    await act("/admin/demo/run", { scenario: button.dataset.scenario });
  };
});
$("resetBtn").onclick = () => confirmThen({
  title: "Reset the demo state?",
  body: "Decisions, spend, holds, incidents, balances and the audit chain are cleared. Agents, tokens and policies are kept.",
  needsReason: false,
  onConfirm: async () => {
    feedCache.clear();
    tamperedSeq = null;
    setTamperPicking(false);
    clear($("feed"));
    clear($("verifyResult"));
    $("demoNote").textContent = "";
    await act("/admin/demo/reset");
  },
});

// ------------------------------------------------------------------ policy editor
async function loadPolicyAgents() {
  if (!lastState) return;
  const select = $("polAgent");
  const previous = select.value;
  clear(select);
  for (const a of lastState.agents) {
    const option = el("option", null, a.agent_id);
    option.value = a.agent_id;
    select.appendChild(option);
  }
  select.value = previous || lastState.agents[0]?.agent_id || "";
  await loadPolicy();
}
async function loadPolicy() {
  const agent = $("polAgent").value;
  if (!agent) return;
  try {
    const policy = await api(`/admin/policy/${encodeURIComponent(agent)}`);
    $("polBody").value = JSON.stringify(policy, null, 2);
    const versions = await api(`/admin/policy/${encodeURIComponent(agent)}/versions`);
    const select = $("polVersion");
    clear(select);
    for (const v of versions.versions) {
      const option = el("option", null,
        `v${v.version} by ${v.created_by}${v.version === versions.active_version ? " (active)" : ""}`);
      option.value = v.version;
      select.appendChild(option);
    }
    select.value = versions.active_version;
  } catch (err) { setError(err.message); }
}
$("polAgent").onchange = loadPolicy;

function policyFromEditor() {
  try { return JSON.parse($("polBody").value); }
  catch { showPolicyResult("That is not valid JSON.", true); return null; }
}
function showPolicyResult(text, isError) {
  const node = $("polResult");
  clear(node);
  node.appendChild(el("div", isError ? "text-red-400" : "text-slate-300", text));
}
$("polSave").onclick = async () => {
  const policy = policyFromEditor();
  if (!policy) return;
  try {
    const r = await api(`/admin/policy/${encodeURIComponent($("polAgent").value)}`,
                        { method: "PUT", body: JSON.stringify(policy) });
    showPolicyResult(`Activated as v${r.policy.version}. The change is in the audit chain.`, false);
    loadPolicy();
    refresh();
  } catch (err) { showPolicyResult(`Rejected: ${err.message}`, true); }
};
$("polPropose").onclick = async () => {
  const policy = policyFromEditor();
  if (!policy) return;
  try {
    const r = await api(`/admin/policy/${encodeURIComponent($("polAgent").value)}/propose`,
                        { method: "POST", body: JSON.stringify(policy) });
    showPolicyResult(`Proposed as v${r.proposed_version}. ${r.note}`, false);
    loadPolicy();
  } catch (err) { showPolicyResult(`Rejected: ${err.message}`, true); }
};
$("polRollback").onclick = async () => {
  const version = $("polVersion").value;
  try {
    await api(`/admin/policy/${encodeURIComponent($("polAgent").value)}/rollback/${version}`,
              { method: "POST" });
    showPolicyResult(`Rolled back to v${version}.`, false);
    loadPolicy();
    refresh();
  } catch (err) { showPolicyResult(`Rejected: ${err.message}`, true); }
};
$("polSimulate").onclick = async () => {
  const policy = policyFromEditor();
  if (!policy) return;
  showPolicyResult("Replaying recorded traffic against this candidate...", false);
  try {
    const sim = await api(`/admin/policy/${encodeURIComponent($("polAgent").value)}/simulate`,
                          { method: "POST", body: JSON.stringify(policy) });
    const node = $("polResult");
    clear(node);
    node.appendChild(el("div", "font-semibold", sim.summary));
    const counts = el("div", "text-xs mono mt-2");
    counts.style.color = "var(--ink-2)";
    counts.textContent = Object.entries(sim.transitions)
      .map(([k, v]) => `${k.replace("->", " becomes ")}: ${v}`).join(" · ") || "no recorded traffic in the window";
    node.appendChild(counts);
    for (const ex of sim.examples.slice(0, 5)) {
      const line = el("div", "text-xs mono mt-1");
      line.style.color = "var(--ink-3)";
      line.textContent = `seq ${ex.seq} · ${money(ex.amount_usd)} to ${ex.counterparty || "-"} · would ${ex.would_be}: ${ex.reason}`;
      node.appendChild(line);
    }
    for (const caveat of sim.caveats) {
      const line = el("div", "text-xs mt-2");
      line.style.color = "var(--ink-3)";
      line.textContent = caveat;
      node.appendChild(line);
    }
  } catch (err) { showPolicyResult(`Simulation failed: ${err.message}`, true); }
};

// ------------------------------------------------------------------ boot
initLogin();
initPrefs();
showLogin("");
$("loginPass").value = DEMO_PASSWORDS.ops;
startPolling();
