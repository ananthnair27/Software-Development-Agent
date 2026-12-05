// Local web UI for the ASDLC orchestrator. Plain JS, no build step.
// Everything from the server (model output included) is rendered with textContent, never as HTML.
"use strict";

const $ = (id) => document.getElementById(id);
const ICONS = { succeeded: "✓", failed: "✗", blocked: "!", awaiting_approval: "?", running: "●",
                pending: "·", skipped: "–", rolled_back: "↺" };
const STATUS_TEXT = { running: "working", starting: "starting", completed: "completed", failed: "failed",
                      safe_stopped: "stopped", interrupted: "interrupted" };
let cfg = null;
let current = null;          // selected run id
let selectedArtifact = null;
let timer = null;
let runsCache = [];

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  const res = await fetch(path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text !== undefined) e.textContent = text;
  return e;
}

function mode() { return document.querySelector("input[name=mode]:checked").value; }
function llm() { return document.querySelector("input[name=llm]:checked").value; }

// ------------------------------------------------------------------ form
function refreshForm() {
  const typed = mode() === "requirement";
  $("requirement-block").hidden = !typed;
  $("scenario-block").hidden = typed;
  const offline = document.querySelector("input[name=llm][value=offline]");
  offline.disabled = typed;
  for (const p of cfg.providers) document.querySelector(`input[name=llm][value=${p.id}]`).disabled = !p.configured;
  const ready = cfg.providers.filter((p) => p.configured);
  const checked = document.querySelector("input[name=llm]:checked");
  if (!checked || checked.disabled) {
    if (typed && ready.length) document.querySelector(`input[name=llm][value=${ready[0].id}]`).checked = true;
    else offline.checked = true;
  }
  const hint = $("llm-hint");
  hint.className = "hint";
  const missing = cfg.providers.filter((p) => !p.configured)
    .map((p) => `${p.label} is not configured (set ${p.env.join(", ")} in the shell, then restart python -m asdlc ui).`);
  if (typed && !ready.length) {
    hint.textContent = "Typed requirements need a real model, so only the built-in scenarios can run now. " +
      missing.join(" ");
    hint.className = "hint warn";
  } else if (typed) {
    hint.textContent = ["Typed requirements always use a real model.", ...missing].join(" ");
  } else {
    hint.textContent = ["Offline replays reviewed answers. A real model is asked first, with the playbook as fallback.",
                        ...missing].join(" ");
  }
  const sc = cfg.scenarios.find((s) => s.id === $("scenario").value);
  $("scenario-text").textContent = sc ? `“${sc.requirement}”` : "";
  refreshWorkspaceHint();
  $("start").disabled = typed && !ready.length;
}

function refreshWorkspaceHint() {
  const v = $("workspace").value;
  const sc = mode() === "scenario" ? $("scenario").value : null;
  let text = "";
  if (v === "shortener") text = "A fresh copy of the repository's workspace/ (the URL shortener). The original is not touched.";
  else if (v === "empty") text = "A new empty folder: the agents build from scratch (greenfield).";
  else if (v.startsWith("run:")) text = "Changes the same folder that run used, so scenarios can build on each other.";
  if (sc === "greenfield" && v !== "empty") text += " Greenfield expects an empty folder.";
  if (sc === "brownfield") text += " Brownfield expects the output of a greenfield run.";
  if (sc === "ambiguous") text += " Ambiguous expects the output of a brownfield run.";
  $("workspace-hint").textContent = text.trim();
}

function fillWorkspaces() {
  const sel = $("workspace");
  const keep = sel.value;
  sel.replaceChildren();
  if (cfg.shortener_available) sel.append(new Option("Copy of the URL shortener (workspace/)", "shortener"));
  sel.append(new Option("New empty folder", "empty"));
  const seen = new Set();
  for (const r of runsCache) {
    if (!r.workspace || seen.has(r.workspace) || !r.status || r.status === "running") continue;
    seen.add(r.workspace);
    sel.append(new Option(`Workspace of run ${r.run_id} (${STATUS_TEXT[r.status] || r.status})`, `run:${r.run_id}`));
  }
  if ([...sel.options].some((o) => o.value === keep)) sel.value = keep;
}

async function startRun(ev) {
  ev.preventDefault();
  $("form-error").textContent = "";
  const body = { llm: llm(), workspace: $("workspace").value };
  if (mode() === "requirement") {
    body.requirement = $("requirement").value.trim();
    if (!body.requirement) { $("form-error").textContent = "Type a requirement first."; return; }
  } else {
    body.scenario = $("scenario").value;
  }
  $("start").disabled = true;
  try {
    const { run_id } = await api("/api/runs", body);
    await loadRuns();
    select(run_id);
  } catch (e) {
    $("form-error").textContent = e.message;
  } finally {
    refreshForm();
  }
}

// ------------------------------------------------------------------ runs list
async function loadRuns() {
  const { runs } = await api("/api/runs");
  runsCache = runs;
  const ul = $("runs");
  ul.replaceChildren();
  for (const r of runs.slice(0, 30)) {
    const li = el("li", r.run_id === current ? "sel" : "");
    const head = el("div");
    head.append(el("span", "id", r.run_id), document.createTextNode("  "),
                el("span", `pill ${r.status}`, STATUS_TEXT[r.status] || r.status));
    li.append(head, el("div", "req", r.requirement || r.scenario));
    li.addEventListener("click", () => select(r.run_id));
    ul.append(li);
  }
  if (!runs.length) ul.append(el("li", "muted", "No runs yet."));
  fillWorkspaces();
  refreshWorkspaceHint();
}

function select(runId) {
  current = runId;
  selectedArtifact = null;
  $("artifact-view").hidden = true;
  history.replaceState(null, "", `#run=${encodeURIComponent(runId)}`);
  for (const li of $("runs").children) li.classList.toggle("sel", li.querySelector(".id")?.textContent === runId);
  poll();
}

// ------------------------------------------------------------------ run detail
async function poll() {
  clearTimeout(timer);
  if (!current) return;
  let d;
  try {
    d = await api(`/api/runs/${encodeURIComponent(current)}`);
  } catch (e) {
    $("empty-run").hidden = false;
    $("empty-run").textContent = e.message;
    $("run").hidden = true;
    return;
  }
  render(d);
  if (d.working || d.status === "starting") timer = setTimeout(poll, 1500);
  else { loadRuns(); timer = setTimeout(poll, 8000); }
}

function render(d) {
  $("empty-run").hidden = true;
  $("run").hidden = false;
  $("run-title").textContent = d.run_id;
  const st = $("run-status");
  st.className = `pill ${d.status}`;
  st.textContent = STATUS_TEXT[d.status] || d.status;
  const provider = cfg.providers.find((p) => p.id === d.llm);
  const llmName = provider ? provider.label : d.llm ? "offline playbook" : "";
  $("run-meta").textContent = [d.scenario === "custom" ? "typed requirement" : d.scenario, llmName,
                               d.workspace && `workspace ${d.workspace}`].filter(Boolean).join(" · ");
  $("run-requirement").textContent = d.requirement || "";
  $("run-requirement").hidden = !d.requirement;

  const trace = $("run-trace");
  trace.replaceChildren();
  if (d.trace_urls.length) {
    trace.append("Langfuse: ");
    d.trace_urls.forEach((u, i) => {
      const a = el("a", "", d.trace_urls.length > 1 ? `trace ${i + 1}` : "open trace");
      a.href = u; a.target = "_blank"; a.rel = "noopener noreferrer";
      if (i) trace.append(" · ");
      trace.append(a);
    });
  } else if (cfg.langfuse_enabled) {
    trace.textContent = "Langfuse: the trace link appears once the run has started.";
  }
  $("run-reason").textContent = !d.working && d.stop_reason ? `Stopped: ${d.stop_reason}` : "";

  $("stop").hidden = !d.working;
  $("resume").hidden = d.working || d.pending.length > 0 || !["failed", "safe_stopped", "interrupted"].includes(d.status);

  renderApprovals(d);
  const ol = $("stages");
  ol.replaceChildren();
  for (const s of d.stages) {
    const li = el("li", `st-${s.status}`);
    const body = el("div");
    body.append(el("span", "name", s.name), document.createTextNode(`  ${s.status.replace("_", " ")}`));
    if (s.attempts > 1) body.append(document.createTextNode(` · ${s.attempts} attempts`));
    if (s.error && ["failed", "blocked", "rolled_back"].includes(s.status)) body.append(el("span", "err", s.error));
    li.append(el("span", "icon", ICONS[s.status] || "·"), body);
    ol.append(li);
  }

  const arts = $("artifacts");
  arts.replaceChildren();
  for (const name of d.artifacts) {
    const b = el("button", name === selectedArtifact ? "sel" : "", name);
    b.type = "button";
    b.addEventListener("click", () => showArtifact(name));
    arts.append(b);
  }
  if (!d.artifacts.length) arts.append(el("span", "muted", "None yet."));
  if (selectedArtifact && d.working) showArtifact(selectedArtifact, true);

  const log = $("log");
  const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
  log.textContent = d.log;
  if (atBottom) log.scrollTop = log.scrollHeight;
}

function renderApprovals(d) {
  const box = $("approvals");
  const open = new Set(d.pending.map((p) => p.checkpoint));
  for (const card of [...box.children]) if (!open.has(card.dataset.cp)) card.remove();
  for (const p of d.pending) {
    if (box.querySelector(`[data-cp="${CSS.escape(p.checkpoint)}"]`)) continue;   // keep what the user typed
    const card = $("approval-tpl").content.firstElementChild.cloneNode(true);
    card.dataset.cp = p.checkpoint;
    card.querySelector(".cp").textContent = p.checkpoint;
    card.querySelector(".summary").textContent = p.summary;
    card.querySelector(".by").value = localStorage.getItem("asdlc-approver") || "";
    const decide = async (decision) => {
      const by = card.querySelector(".by").value.trim();
      const err = card.querySelector(".error");
      if (!by) { err.textContent = "Enter your name: the audit log records who decided."; return; }
      localStorage.setItem("asdlc-approver", by);
      card.querySelectorAll("button").forEach((b) => { b.disabled = true; });
      try {
        await api(`/api/runs/${encodeURIComponent(d.run_id)}/decision`,
                  { checkpoint: p.checkpoint, decision, by, note: card.querySelector(".note").value });
        card.remove();
        poll();
      } catch (e) {
        err.textContent = e.message;
        card.querySelectorAll("button").forEach((b) => { b.disabled = false; });
      }
    };
    card.querySelector(".approve").addEventListener("click", () => decide("approve"));
    card.querySelector(".deny").addEventListener("click", () => decide("deny"));
    box.append(card);
  }
}

async function showArtifact(name, quiet) {
  selectedArtifact = name;
  for (const b of $("artifacts").children) b.classList.toggle("sel", b.textContent === name);
  try {
    const a = await api(`/api/runs/${encodeURIComponent(current)}/artifacts/${encodeURIComponent(name)}`);
    $("artifact-view").textContent = a.content;
    $("artifact-view").hidden = false;
  } catch (e) {
    if (!quiet) { $("artifact-view").textContent = e.message; $("artifact-view").hidden = false; }
  }
}

async function control(action) {
  try { await api(`/api/runs/${encodeURIComponent(current)}/${action}`, {}); }
  catch (e) { $("run-reason").textContent = e.message; }
  poll();
}

// ------------------------------------------------------------------ boot
async function boot() {
  cfg = await api("/api/config");
  for (const p of cfg.providers) {
    const badge = el("span", p.configured ? "badge on" : "badge", `${p.label}: ${p.configured ? "configured" : "not configured"}`);
    $("badges").insertBefore(badge, $("badge-langfuse"));
    const label = el("label");
    const radio = el("input");
    radio.type = "radio"; radio.name = "llm"; radio.value = p.id;
    label.append(radio, document.createTextNode(` ${p.label}`));
    $("llm-options").append(label);
  }
  const lf = $("badge-langfuse");
  lf.textContent = `Langfuse: ${cfg.langfuse_enabled ? "on" : "off"}`;
  lf.title = cfg.langfuse;
  lf.classList.toggle("on", cfg.langfuse_enabled);
  $("requirement").maxLength = cfg.max_requirement_chars;
  for (const s of cfg.scenarios) $("scenario").append(new Option(s.id, s.id));
  if (!cfg.providers.some((p) => p.configured)) document.querySelector("input[name=mode][value=scenario]").checked = true;
  document.querySelectorAll("input[name=mode], input[name=llm]").forEach((i) => i.addEventListener("change", refreshForm));
  $("scenario").addEventListener("change", refreshForm);
  $("workspace").addEventListener("change", refreshWorkspaceHint);
  $("run-form").addEventListener("submit", startRun);
  $("stop").addEventListener("click", () => control("stop"));
  $("resume").addEventListener("click", () => control("resume"));
  await loadRuns();
  refreshForm();
  const m = location.hash.match(/run=([^&]+)/);
  if (m) select(decodeURIComponent(m[1]));
  else if (cfg.active_run) select(cfg.active_run);
}

boot().catch((e) => { $("form-error").textContent = `Could not reach the server: ${e.message}`; });
