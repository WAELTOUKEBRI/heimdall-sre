"use strict";
// Heimdall console. It reads Heimdall's read-only API and renders it, nothing more.
//
// Alert text, log lines and the model's words can carry anything, including text written
// to fool a model or a browser. Every value goes into the page through createTextNode or
// setAttribute, never parsed as markup, and links are kept only when they are http(s).

const POLL_MS = 5000;
const STATUS_EVERY = 6; // polls: the model and Gitea checks every 30 s
const BENCHMARK_EVERY = 12; // polls: the Chaos Lab results every minute

const state = {
  about: null,
  incidents: null,
  llm: null,
  remediation: null,
  benchmark: null,
  details: {},
  errors: {},
  updatedAt: null,
  filter: "all",
};
let tick = 0;
let timer = null;
let lastSignature = "";
let lastRoute = "";
let lastSide = "";

// ---------- DOM ----------

const SVG_NS = "http://www.w3.org/2000/svg";

function setAttrs(el, attrs) {
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.setAttribute("class", [].concat(value).filter(Boolean).join(" "));
    else if (key.startsWith("on") && typeof value === "function") el.addEventListener(key.slice(2), value);
    else el.setAttribute(key, value === true ? "" : String(value));
  }
}

function append(el, children) {
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
}

function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  setAttrs(el, attrs);
  append(el, children);
  return el;
}

function s(tag, attrs, ...children) {
  const el = document.createElementNS(SVG_NS, tag);
  setAttrs(el, attrs);
  append(el, children);
  return el;
}

function safeUrl(url) {
  return typeof url === "string" && /^https?:\/\//i.test(url) ? url : null;
}

function extLink(url, text, cls) {
  const href = safeUrl(url);
  if (!href) return h("span", { class: cls }, text);
  return h("a", { href, class: cls, target: "_blank", rel: "noopener noreferrer" }, text);
}

// ---------- formatting ----------

function when(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "–" : d;
}

function clock(iso) {
  const d = when(iso);
  return d === "–" ? d : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function dateTime(iso) {
  const d = when(iso);
  if (d === "–") return d;
  return `${d.toLocaleDateString([], { day: "2-digit", month: "short" })} ${d.toLocaleTimeString([], {
    hour: "2-digit",
    minute: "2-digit",
  })}`;
}

function ago(iso) {
  const d = when(iso);
  if (d === "–") return d;
  return duration((Date.now() - d.getTime()) / 1000) + " ago";
}

function duration(seconds) {
  if (seconds === null || seconds === undefined || Number.isNaN(seconds)) return "–";
  const sec = Math.max(0, Math.round(seconds));
  if (sec < 60) return `${sec} s`;
  const min = Math.floor(sec / 60);
  if (min < 60) return sec % 60 && min < 10 ? `${min} min ${sec % 60} s` : `${min} min`;
  const hours = Math.floor(min / 60);
  if (hours < 48) return min % 60 ? `${hours} h ${min % 60} min` : `${hours} h`;
  return `${Math.floor(hours / 24)} days`;
}

function pct(value) {
  return value === null || value === undefined ? "–" : `${Math.round(value * 100)} %`;
}

function median(values) {
  const known = values.filter((v) => typeof v === "number").sort((a, b) => a - b);
  if (!known.length) return null;
  const mid = Math.floor(known.length / 2);
  return known.length % 2 ? known[mid] : (known[mid - 1] + known[mid]) / 2;
}

function arrow(change) {
  return change ? change.replace(" -> ", " → ") : "";
}

const REMEDIATION = {
  proposed: ["Awaiting merge", "warn"],
  declined: ["Declined", "plain"],
  merged: ["Merged, applying", "info"],
  applied: ["Live, watching", "info"],
  verified: ["Verified", "ok"],
  not_fixed: ["Not fixed", "bad"],
  rollout_failed: ["Rollout failed", "bad"],
  revert_proposed: ["Revert proposed", "warn"],
  reverted: ["Reverted", "plain"],
};

const MERGED = new Set(["merged", "applied", "verified", "not_fixed", "rollout_failed", "revert_proposed", "reverted"]);

const DIAGNOSIS = {
  pending: ["Collecting evidence", "plain"],
  running: ["Diagnosing", "info"],
  skipped: ["No diagnosis", "plain"],
  failed: ["Diagnosis failed", "bad"],
};

function incidentBadge(i) {
  if (i.remediation_status) {
    const [text, tone] = REMEDIATION[i.remediation_status] || [i.remediation_status, "plain"];
    return h("span", { class: ["badge", tone] }, text);
  }
  if (i.status === "resolved") return h("span", { class: "badge plain" }, "Resolved");
  if (i.diagnosis_status !== "complete") {
    const [text, tone] = DIAGNOSIS[i.diagnosis_status] || [i.diagnosis_status, "plain"];
    return h("span", { class: ["badge", tone] }, text);
  }
  return h("span", { class: "badge warn" }, "Open, no change proposed");
}

function severityBadge(severity) {
  const tone = { critical: "bad", warning: "warn", info: "info" }[severity] || "plain";
  return h("span", { class: ["badge", tone] }, (severity || "none").toUpperCase());
}

function sourceBadge(source) {
  if (!source) return null;
  return h("span", { class: ["badge", source === "llm" ? "accent" : "info"] }, source === "llm" ? "model" : "rules");
}

// ---------- data ----------

async function getJSON(path) {
  const response = await fetch(path, { headers: { Accept: "application/json" }, cache: "no-store" });
  if (response.status === 404) return { missing: true };
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  return response.json();
}

async function load(key, path, assign) {
  try {
    const data = await getJSON(path);
    assign(data);
    delete state.errors[key];
    return true;
  } catch (err) {
    state.errors[key] = `${path}: ${err.message}`;
    return false;
  }
}

function route() {
  const [page, arg] = location.hash.replace(/^#\/?/, "").split("/");
  return { page: page || "overview", arg: arg ? decodeURIComponent(arg) : null };
}

function newestOpen() {
  return (state.incidents || []).find((i) => i.status === "open") || null;
}

async function poll(force = false) {
  clearTimeout(timer);
  const r = route();
  const jobs = [
    load("incidents", "/api/v1/incidents?limit=200", (d) => {
      state.incidents = Array.isArray(d) ? d : [];
      state.updatedAt = Date.now();
    }),
  ];
  if (!state.about) jobs.push(load("about", "/api/v1/about", (d) => (state.about = d)));
  if (force || tick % STATUS_EVERY === 0) {
    jobs.push(load("llm", "/api/v1/llm", (d) => (state.llm = d)));
    jobs.push(load("remediation", "/api/v1/remediation", (d) => (state.remediation = d)));
  }
  if (force || tick % BENCHMARK_EVERY === 0 || (r.page === "chaos" && !state.benchmark)) {
    jobs.push(load("benchmark", "/api/v1/benchmark", (d) => (state.benchmark = d)));
  }
  await Promise.allSettled(jobs);
  const ref = r.page === "incidents" && r.arg ? r.arg.toUpperCase() : r.page === "overview" ? newestOpen()?.ref : null;
  if (ref) {
    await load(`incident ${ref}`, `/api/v1/incidents/${encodeURIComponent(ref)}`, (d) => (state.details[ref] = d));
  }
  tick += 1;
  render();
  clearTimeout(timer);
  if (!document.hidden) timer = setTimeout(poll, POLL_MS);
}

// ---------- shared pieces ----------

function liveBadge() {
  const failing = Object.values(state.errors);
  if (failing.length) {
    return h("span", { class: "live bad", id: "live", title: failing.join("\n") }, h("span", { class: "dot bad" }), "Cannot reach Heimdall");
  }
  return h("span", { class: "live", id: "live" }, h("span", { class: "dot ok" }), h("span", { id: "updated" }, updatedText()));
}

function updatedText() {
  if (!state.updatedAt) return "Connecting…";
  const sec = Math.round((Date.now() - state.updatedAt) / 1000);
  return `Live · updated ${sec < 2 ? "just now" : `${sec} s ago`}`;
}

function pageHead(title, subtitle, ...right) {
  return h(
    "header",
    { class: "page-head" },
    h("div", null, h("h1", null, title), subtitle ? h("p", { class: "muted" }, subtitle) : null),
    h("div", { class: "row" }, right, liveBadge())
  );
}

function evidenceRefs(ids, interactive) {
  return (ids || []).map((id) =>
    interactive
      ? h("button", { type: "button", class: "ev", "data-ev": id, "aria-label": `Show evidence ${id}`, onclick: () => showEvidence(id) }, id)
      : h("span", { class: "ev" }, id)
  );
}

function showEvidence(id) {
  const card = document.getElementById(`ev-${id}`);
  if (!card) return;
  card.scrollIntoView({ behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth", block: "center" });
  card.classList.add("flash");
  card.focus({ preventScroll: true });
  setTimeout(() => card.classList.remove("flash"), 1600);
}

function meter(value) {
  const width = Math.max(0, Math.min(1, value || 0)) * 100;
  return h(
    "div",
    { class: "meter", role: "img", "aria-label": `Confidence ${pct(value)}` },
    s("svg", { viewBox: "0 0 100 6", preserveAspectRatio: "none" }, s("rect", { width, height: 6, rx: 3, fill: "#5EEAD4" }))
  );
}

function incidentTable(incidents, empty) {
  if (!incidents.length) return h("p", { class: "muted small" }, empty);
  return h(
    "div",
    { class: "table-wrap" },
    h(
      "table",
      null,
      h(
        "thead",
        null,
        h("tr", null, h("th", { scope: "col" }, "Incident"), h("th", { scope: "col" }, "Opened"), h("th", { scope: "col" }, "Diagnosis"), h("th", { scope: "col" }, "Pull request"), h("th", { scope: "col" }, "Status"))
      ),
      h(
        "tbody",
        null,
        incidents.map((i) =>
          h(
            "tr",
            null,
            h(
              "th",
              { scope: "row" },
              h("div", { class: "cell-stack" }, h("a", { href: `#/incidents/${i.ref}`, class: "mono" }, i.ref), h("span", null, i.title))
            ),
            h("td", { class: "nowrap" }, h("div", { class: "cell-stack" }, h("span", null, dateTime(i.opened_at)), h("span", { class: "muted small" }, i.namespace))),
            h(
              "td",
              null,
              i.diagnosis_action
                ? h(
                    "div",
                    { class: "cell-stack" },
                    h("code", null, i.diagnosis_action),
                    h("span", { class: "row" }, sourceBadge(i.diagnosis_source), h("span", { class: "muted small" }, `${pct(i.diagnosis_confidence)} · ${duration(i.diagnosed_after_seconds)}`))
                  )
                : h("span", { class: "muted" }, (DIAGNOSIS[i.diagnosis_status] || ["–"])[0])
            ),
            h(
              "td",
              null,
              i.pull_request_number
                ? h("div", { class: "cell-stack" }, extLink(i.pull_request, `PR #${i.pull_request_number}`, "mono"), h("code", { class: "muted" }, arrow(i.change)))
                : h("span", { class: "muted" }, "none")
            ),
            h("td", null, h("div", { class: "cell-stack" }, incidentBadge(i), i.fixed_after_seconds ? h("span", { class: "muted small nowrap" }, `fixed in ${duration(i.fixed_after_seconds)}`) : null))
          )
        )
      )
    )
  );
}

// ---------- overview ----------

function overview() {
  const incidents = state.incidents || [];
  const open = incidents.filter((i) => i.status === "open");
  // Only merged pull requests can be verified: the Chaos Lab closes its own unmerged.
  const merged = incidents.filter((i) => MERGED.has(i.remediation_status));
  const declined = incidents.filter((i) => i.remediation_status === "declined").length;
  const verified = incidents.filter((i) => i.remediation_status === "verified");
  const namespaces = state.about?.namespaces?.join(", ") || "…";

  const loop = h(
    "section",
    { class: "panel", "aria-labelledby": "loop-title" },
    h("div", { class: "panel-head" }, h("h2", { id: "loop-title" }, "From alert to verified fix"), h("span", { class: "muted small" }, "Heimdall never writes to the cluster: every change is a pull request a human merges.")),
    h(
      "ol",
      { class: "loop" },
      [
        ["01", "Detect", "Alertmanager webhook"],
        ["02", "Collect evidence", "Prometheus, Loki, Kubernetes"],
        ["03", "Diagnose", "Local model, checked by rules"],
        ["04", "Propose", "Bounded change, pull request"],
        ["05", "Human merge", "Then Argo CD applies it", true],
        ["06", "Verify", "Watched, or reverted"],
      ].map(([n, title, sub, human]) => h("li", null, h("span", { class: ["n", human && "human"] }, n), h("b", null, title), h("span", null, sub)))
    )
  );

  const bench = benchmarkLatest();
  const tiles = h(
    "section",
    { class: "tiles", "aria-label": "Key figures" },
    tile("Open incidents", open.length, `${incidents.length} recorded`),
    tile("Time to diagnosis", duration(median(incidents.map((i) => i.diagnosed_after_seconds))), "median, from the incident's opening"),
    tile(
      "Merged fixes verified",
      `${verified.length} / ${merged.length}`,
      [
        verified.length ? `median ${duration(median(verified.map((i) => i.fixed_after_seconds)))} from alert, merge included` : "verified in the cluster after the merge",
        declined ? ` · ${declined} closed unmerged` : "",
      ].join("")
    ),
    bench
      ? tile("Chaos Lab", `${bench.pr.n} / ${bench.pr.d}`, `pull requests right · Heimdall ${bench.version}`, "#/chaos")
      : tile("Chaos Lab", "–", "no results published yet", "#/chaos")
  );

  const current = newestOpen();
  const detail = current ? state.details[current.ref] : null;
  const recent = incidents.slice(0, 8);

  return [
    pageHead("Overview", `Watching ${namespaces}`),
    loop,
    tiles,
    current ? activeIncident(current, detail) : allQuiet(incidents),
    h(
      "section",
      { class: "panel flat", "aria-labelledby": "recent-title" },
      h("div", { class: "panel-head" }, h("h2", { id: "recent-title" }, "Recent incidents"), h("a", { href: "#/incidents", class: "small" }, "All incidents")),
      incidentTable(recent, "No incident yet. Send one with make demo, or break something with make chaos.")
    ),
  ];
}

function tile(label, value, sub, href) {
  return h(
    "div",
    { class: "tile" },
    h("span", { class: "label" }, label),
    h("span", { class: "value" }, String(value)),
    href ? h("a", { href, class: "sub" }, sub) : h("span", { class: "sub" }, sub)
  );
}

function allQuiet(incidents) {
  const last = incidents[0];
  return h(
    "section",
    { class: "panel good", "aria-label": "Current state" },
    h("div", { class: "row" }, h("span", { class: "dot ok" }), h("h2", null, "All quiet: no open incident")),
    last ? h("p", { class: "muted" }, "Last incident: ", h("a", { href: `#/incidents/${last.ref}` }, `${last.ref} ${last.title}`), `, opened ${ago(last.opened_at)}.`) : null
  );
}

function activeIncident(summary, detail) {
  const d = detail && !detail.missing ? detail.diagnosis : null;
  const r = detail && !detail.missing ? detail.remediation : null;
  return h(
    "section",
    { class: "panel alert", "aria-labelledby": "active-title" },
    h("div", { class: "row" }, severityBadge(summary.severity), incidentBadge(summary), h("span", { class: "mono muted" }, `${summary.ref} · opened ${clock(summary.opened_at)}`)),
    h("h2", { class: "headline", id: "active-title" }, summary.title),
    d
      ? h(
          "div",
          { class: "claim" },
          h("span", { class: "muted small" }, "Root cause · confidence ", h("b", null, pct(d.confidence)), " · ", d.source === "llm" ? d.model : "rules engine"),
          h("p", null, d.root_cause.statement, evidenceRefs(d.root_cause.evidence, false)),
          h("p", { class: "muted small" }, d.summary)
        )
      : h("p", { class: "muted" }, (DIAGNOSIS[summary.diagnosis_status] || ["…"])[0], "…"),
    h(
      "div",
      { class: "row spread" },
      r ? h("code", null, `${r.change.key}: ${r.change.old} → ${r.change.new}`) : h("span", { class: "muted small" }, detail?.remediation_note || ""),
      h(
        "div",
        { class: "row" },
        h("a", { href: `#/incidents/${summary.ref}`, class: "btn ghost" }, "Details"),
        r && r.status === "proposed" ? extLink(r.pull_request.url, `Review PR #${r.pull_request.number} in Gitea`, "btn") : null
      )
    )
  );
}

// ---------- incidents ----------

function incidentsPage() {
  const all = state.incidents || [];
  const shown = state.filter === "all" ? all : all.filter((i) => i.status === state.filter);
  const tabs = h(
    "div",
    { class: "tabs", role: "group", "aria-label": "Filter" },
    [
      ["all", `All (${all.length})`],
      ["open", `Open (${all.filter((i) => i.status === "open").length})`],
      ["resolved", "Resolved"],
    ].map(([key, label]) =>
      h("button", { type: "button", "aria-pressed": String(state.filter === key), onclick: () => { state.filter = key; lastSignature = ""; render(); } }, label)
    )
  );
  return [
    pageHead("Incidents", "Newest first · the last 200"),
    h("section", { class: "panel flat", "aria-label": "Incidents" }, h("div", { class: "panel-head" }, tabs), incidentTable(shown, "No incident matches.")),
  ];
}

function incidentPage(ref) {
  const incident = state.details[ref];
  const crumbs = h("p", { class: "crumbs" }, h("a", { href: "#/incidents" }, "Incidents"), " / ", ref);
  if (!incident) return [crumbs, h("p", { class: "muted" }, "Loading…")];
  if (incident.missing) return [crumbs, pageHead(ref, "No such incident."), h("p", null, h("a", { href: "#/incidents" }, "Back to the incidents"))];

  const firing = incident.alerts.filter((a) => a.status === "firing").length;
  const head = h(
    "header",
    { class: "page-head" },
    h(
      "div",
      null,
      crumbs,
      h("div", { class: "row" }, severityBadge(incident.severity), h("span", { class: ["badge", incident.status === "open" ? "bad" : "plain"] }, incident.status === "open" ? "Open" : "Resolved"), h("span", { class: "mono muted" }, ref)),
      h("h1", { class: "headline" }, incident.title),
      h(
        "p",
        { class: "muted small" },
        `Namespace ${incident.namespace} · opened ${dateTime(incident.opened_at)}`,
        incident.resolved_at ? ` · resolved ${dateTime(incident.resolved_at)}` : "",
        ` · ${firing} of ${incident.alerts.length} alert(s) firing: `,
        incident.alerts.map((a, n) => [n ? ", " : "", h("span", { class: "mono" }, a.alertname)])
      )
    ),
    liveBadge()
  );

  return [
    head,
    h(
      "div",
      { class: "grid-2" },
      h("div", { class: "stack" }, diagnosisPanel(incident), evidencePanel(incident)),
      h("div", { class: "stack" }, remediationPanel(incident), timelinePanel(incident))
    ),
  ];
}

function diagnosisPanel(incident) {
  const d = incident.diagnosis;
  if (!d) {
    const note = {
      pending: "Evidence is being collected; the diagnosis follows.",
      running: "The diagnosis is running.",
      skipped: "No diagnosis: the evidence shows no problem, so there is nothing for the model to explain.",
      failed: "The diagnosis failed: see the timeline.",
    }[incident.diagnosis_status];
    return h("section", { class: "panel", "aria-labelledby": "dx" }, h("h2", { id: "dx" }, "Diagnosis"), h("p", { class: "muted" }, note || incident.diagnosis_status));
  }

  let who;
  if (d.source === "llm") {
    who = [h("b", null, d.model), ` in ${d.duration_seconds.toFixed(1)} s`, d.prompt_tokens ? ` · ${d.prompt_tokens} prompt tokens` : ""];
  } else {
    who = [h("b", null, "Rules engine"), ` (${d.rule} rule)`];
  }
  let check = null;
  if (d.source === "llm") {
    check =
      d.rules_agree === true
        ? h("span", { class: "badge ok" }, "Rules engine agrees")
        : d.rules_agree === false
          ? h("span", { class: "badge warn", title: d.second_opinion || "" }, `Rules engine disagrees: ${d.rules_action || "no rule"}`)
          : h("span", { class: "badge plain" }, "No rule to compare");
  } else if (d.llm_rejections?.length) {
    check = h("span", { class: "badge warn" }, "Model answer refused");
  }

  return h(
    "section",
    { class: "panel", "aria-labelledby": "dx" },
    h("div", { class: "panel-head" }, h("h2", { id: "dx" }, "Diagnosis"), h("span", { class: "row small muted" }, who)),
    h(
      "div",
      { class: "claim good" },
      h("div", { class: "row spread" }, h("b", null, "Root cause"), h("span", { class: "mono" }, pct(d.confidence))),
      meter(d.confidence),
      h("p", null, d.root_cause.statement, evidenceRefs(d.root_cause.evidence, true)),
      h("p", { class: "muted small" }, d.summary)
    ),
    h(
      "dl",
      { class: "facts" },
      h("dt", null, "Action"),
      h("dd", null, h("code", null, `${d.action.kind} ${d.action.target}`.trim()), evidenceRefs(d.action.evidence, true)),
      h("dt", null, "Why"),
      h("dd", null, d.action.rationale),
      h("dt", null, "Cross-check"),
      h("dd", null, check || "–", d.second_opinion ? h("p", { class: "muted small" }, d.second_opinion) : null)
    ),
    d.llm_rejections?.length
      ? h(
          "div",
          { class: "shield" },
          h("div", null, h("b", null, "The model's answer was not used. "), d.llm_rejections.join(" "), d.rejected_answer ? h("p", { class: "muted small" }, `It proposed: ${d.rejected_answer.action.kind} ${d.rejected_answer.action.target}`) : null)
        )
      : null,
    d.hypotheses?.length
      ? h(
          "div",
          null,
          h("h3", { class: "muted small" }, "Hypotheses considered"),
          h(
            "ul",
            { class: "list" },
            d.hypotheses.map((x) =>
              h(
                "li",
                { class: "hyp" },
                h("div", { class: "row" }, h("span", { class: ["badge", x.verdict === "supported" ? "ok" : "plain"] }, x.verdict), h("span", null, x.statement)),
                h("span", { class: "muted small" }, x.reason, evidenceRefs(x.evidence, true))
              )
            )
          )
        )
      : null
  );
}

function seriesOf(ev) {
  const data = ev.data;
  const isPoints = (p) => Array.isArray(p) && p.length > 1 && Array.isArray(p[0]) && p[0].length === 2;
  if (isPoints(data)) return [{ label: "", points: data, limit: null }];
  if (Array.isArray(data)) {
    return data
      .filter((row) => row && isPoints(row.points))
      .slice(0, 3)
      .map((row) => ({ label: row.who || row.pod || "", points: row.points, limit: "peak_ratio" in row ? 1 : null }));
  }
  return [];
}

function sparkline(series) {
  const W = 300;
  const H = 56;
  const xs = series.points.map((p) => p[0]);
  const ys = series.points.map((p) => p[1]);
  const x0 = Math.min(...xs);
  const x1 = Math.max(...xs);
  const top = Math.max(...ys, series.limit ? series.limit * 1.08 : 0) || 1;
  const x = (t) => (x1 === x0 ? 0 : ((t - x0) / (x1 - x0)) * W);
  const y = (v) => H - 4 - (v / top) * (H - 10);
  const path = series.points.map((p, n) => `${n ? "L" : "M"}${x(p[0]).toFixed(1)} ${y(p[1]).toFixed(1)}`).join(" ");
  const peak = Math.max(...ys);
  const label = series.limit ? `peak ${pct(peak)} of the limit` : `peak ${Number(peak.toPrecision(3))}`;
  return h(
    "figure",
    { class: "spark-fig" },
    s(
      "svg",
      { class: "spark", viewBox: `0 0 ${W} ${H}`, preserveAspectRatio: "none", role: "img", "aria-label": `${series.label} ${label}`.trim() },
      s("line", { x1: 0, y1: H - 4, x2: W, y2: H - 4, stroke: "#222C39" }),
      series.limit ? s("line", { x1: 0, y1: y(series.limit), x2: W, y2: y(series.limit), stroke: "#FBBF24", "stroke-dasharray": "4 3" }) : null,
      s("path", { d: path, fill: "none", stroke: "#60A5FA", "stroke-width": 2, "vector-effect": "non-scaling-stroke" })
    ),
    h("figcaption", { class: "muted small" }, `${series.label ? series.label + " · " : ""}${label}${series.limit ? " (dashed: limit)" : ""}`)
  );
}

function logRows(ev) {
  return Array.isArray(ev.data) ? ev.data.filter((row) => row && typeof row.line === "string").slice(0, 8) : [];
}

function evidencePanel(incident) {
  const quarantined = incident.evidence.filter((e) => e.suspicious);
  // A finding the latest collection did not see again stays on record, with its time.
  const latest = Math.max(...incident.evidence.map((e) => new Date(e.collected_at).getTime()));
  const earlier = (ev) => latest - new Date(ev.collected_at).getTime() > 60_000;
  return h(
    "section",
    { class: "panel", "aria-labelledby": "evidence-title" },
    h(
      "div",
      { class: "panel-head" },
      h("h2", { id: "evidence-title" }, "Evidence"),
      h("span", { class: "muted small" }, `${incident.evidence.length} finding(s) · ${incident.evidence_status}`, incident.evidence_errors.length ? ` · ${incident.evidence_errors.length} source error(s)` : "")
    ),
    incident.evidence_errors.length ? h("p", { class: "small muted" }, incident.evidence_errors.join(" · ")) : null,
    quarantined.length
      ? h(
          "div",
          { class: "shield" },
          s("svg", { width: 18, height: 18, viewBox: "0 0 24 24", fill: "none", stroke: "currentColor", "stroke-width": 2, "stroke-linecap": "round", "stroke-linejoin": "round", "aria-hidden": "true" }, s("path", { d: "M12 2l8 4v6c0 5-3.5 8.5-8 10-4.5-1.5-8-5-8-10V6z" })),
          h("span", null, `Prompt-injection shield: ${quarantined.map((e) => e.id).join(", ")} ${quarantined.length > 1 ? "hold" : "holds"} text that reads like instructions to an AI model. It was withheld from the model and never followed. It is shown here as plain text.`)
        )
      : null,
    incident.evidence.length
      ? h(
          "div",
          { class: "evidence" },
          incident.evidence.map((ev) => {
            const series = seriesOf(ev);
            const logs = logRows(ev);
            return h(
              "article",
              { class: ["ev-card", ev.suspicious && "suspicious"], id: `ev-${ev.id}`, tabindex: "-1", "aria-label": `Evidence ${ev.id}: ${ev.title}` },
              h(
                "div",
                { class: "row spread" },
                h("span", { class: "tag" }, `${ev.id} · ${ev.kind} · ${ev.source}`),
                h(
                  "span",
                  { class: "row" },
                  earlier(ev) ? h("span", { class: "badge plain", title: "Found then; the latest collection did not find it again" }, `seen at ${clock(ev.collected_at)}`) : null,
                  ev.suspicious ? h("span", { class: "badge warn" }, "quarantined") : null
                )
              ),
              h("h3", null, ev.title),
              h("p", null, ev.summary),
              series.map(sparkline),
              logs.length
                ? h(
                    "pre",
                    { class: "logs" },
                    logs.map((row) => h("span", { class: row.suspicious ? "q" : null }, `${clock(row.at)} ${row.pod || ""} ${row.line}\n`))
                  )
                : null,
              h("code", { class: "q", title: ev.query }, ev.query)
            );
          })
        )
      : h("p", { class: "muted small" }, "No evidence of a problem was found.")
  );
}

function diffView(change) {
  const lines = (change.diff || "").split("\n").filter((line) => !line.startsWith("+++") && !line.startsWith("---") && line !== "");
  return h(
    "div",
    { class: "diff" },
    h("div", { class: "file" }, change.file),
    h(
      "pre",
      null,
      lines.map((line) => h("span", { class: line.startsWith("@@") ? "hunk" : line.startsWith("+") ? "add" : line.startsWith("-") ? "del" : null }, line))
    )
  );
}

function remediationPanel(incident) {
  const r = incident.remediation;
  const d = incident.diagnosis;
  const about = state.about?.remediation;
  if (!r) {
    return h(
      "section",
      { class: "panel", "aria-labelledby": "fix-title" },
      h("h2", { id: "fix-title" }, "Proposed fix"),
      h("p", { class: "muted" }, incident.remediation_note ? `No pull request: ${incident.remediation_note}.` : "No pull request yet.")
    );
  }
  const verifyMin = about?.verify_minutes ?? 5;
  const rolloutMin = about?.rollout_minutes ?? 10;
  const failedRollout = ["rollout_failed", "revert_proposed", "reverted"].includes(r.status);
  const steps = [
    { title: `Pull request #${r.pull_request.number} opened by Heimdall`, at: r.proposed_at, state: "done" },
    r.status === "declined"
      ? { title: "Closed without merging", at: r.concluded_at, state: "failed" }
      : r.merged_at
        ? { title: `Merged by ${r.merged_by || "a maintainer"}`, at: r.merged_at, state: "done" }
        : { title: "Waiting for a human to review and merge", state: "now" },
  ];
  if (r.merged_at) {
    if (r.applied_at) steps.push({ title: "Applied by Argo CD: new value live, rollout complete", at: r.applied_at, state: "done" });
    else if (failedRollout) steps.push({ title: `The rollout did not complete within ${rolloutMin} min`, at: r.concluded_at, state: "failed" });
    else steps.push({ title: "Waiting for Argo CD to apply it and the rollout to complete", state: "now" });
  }
  if (r.applied_at) {
    if (r.status === "verified") steps.push({ title: `Verified: no restart for ${verifyMin} min`, at: r.concluded_at, state: "done", note: r.verdict });
    else if (r.status === "not_fixed") steps.push({ title: "Not fixed: the symptom came back", at: r.concluded_at, state: "failed", note: r.verdict });
    else steps.push({ title: `Watching for ${verifyMin} min`, state: "now" });
  }
  if (r.revert) {
    steps.push({ title: r.status === "reverted" ? "Reverted" : "Revert proposed", state: r.status === "reverted" ? "done" : "now", link: [r.revert.url, `PR #${r.revert.number}`] });
  }
  const [statusText, tone] = REMEDIATION[r.status] || [r.status, "plain"];

  return h(
    "section",
    { class: ["panel", r.status === "verified" && "good"], "aria-labelledby": "fix-title" },
    h("div", { class: "panel-head" }, h("h2", { id: "fix-title" }, `Pull request #${r.pull_request.number}`), h("span", { class: ["badge", tone] }, statusText)),
    h("p", null, h("code", null, `${r.change.key}: ${r.change.old} → ${r.change.new}`)),
    diffView(r.change),
    h("p", { class: "muted small" }, r.rationale),
    h(
      "ol",
      { class: "steps" },
      steps.map((step) =>
        h(
          "li",
          { class: step.state },
          h("span", { class: "mark", "aria-hidden": "true" }, step.state === "done" ? "✓" : step.state === "failed" ? "✕" : "…"),
          h(
            "div",
            { class: "body" },
            h("span", null, step.title, step.link ? [" · ", extLink(step.link[0], step.link[1])] : null),
            step.at ? h("time", { class: "muted small", datetime: step.at }, dateTime(step.at)) : null,
            step.note ? h("span", { class: "muted small" }, step.note) : null
          )
        )
      )
    ),
    d
      ? h(
          "div",
          null,
          h("h3", { class: "muted small" }, "Checked before the pull request was opened"),
          h(
            "div",
            { class: "checks" },
            h("span", null, `${r.kind} on ${r.target} is in the catalog: one key, in ${r.change.file}`),
            h("span", null, `Confidence ${d.confidence.toFixed(2)}, at least ${(about?.policy?.min_confidence ?? 0.7).toFixed(2)}`),
            d.source === "llm" ? h("span", null, "The model and the rules engine propose the same action") : h("span", null, "Proposed by the rules engine"),
            h("span", null, "The new value comes from a fixed, capped rule, never from the model")
          )
        )
      : null,
    h(
      "div",
      { class: "row" },
      extLink(r.status === "revert_proposed" && r.revert ? r.revert.url : r.pull_request.url, `Open PR #${r.status === "revert_proposed" && r.revert ? r.revert.number : r.pull_request.number} in Gitea`, "btn"),
      h("span", { class: "muted small" }, "Heimdall cannot merge: only a maintainer can, in Gitea.")
    )
  );
}

function timelinePanel(incident) {
  const tone = { alert: "bad", evidence: "plain", diagnosis: "accent", remediation: "info", status: "plain" };
  return h(
    "section",
    { class: "panel", "aria-labelledby": "tl-title" },
    h("h2", { id: "tl-title" }, "Timeline"),
    h(
      "ol",
      { class: "timeline" },
      incident.timeline.map((t) =>
        h("li", null, h("time", { datetime: t.at }, clock(t.at)), h("span", { class: ["badge", tone[t.kind]] }, t.kind), h("span", { class: "msg" }, t.message))
      )
    )
  );
}

// ---------- chaos lab ----------

const QUESTIONS = [
  ["llm_correct", "Model right"],
  ["rules_correct", "Rules right"],
  ["final_correct", "Kept diagnosis right"],
  ["pr_correct", "Pull request right"],
];

function versionKey(v) {
  return v.split(".").map((p) => (/^\d+$/.test(p) ? Number(p) : 0));
}

function compareVersions(a, b) {
  const ka = versionKey(a);
  const kb = versionKey(b);
  for (let n = 0; n < Math.max(ka.length, kb.length); n += 1) {
    if ((ka[n] || 0) !== (kb[n] || 0)) return (ka[n] || 0) - (kb[n] || 0);
  }
  return 0;
}

function rate(values) {
  const known = values.filter((v) => v === true || v === false);
  return { n: known.filter(Boolean).length, d: known.length };
}

function rateText(r) {
  return r.d ? `${r.n}/${r.d}` : "n/a";
}

function rateTone(r) {
  if (!r.d) return "plain";
  return r.n === r.d ? "ok" : r.n === 0 ? "bad" : "warn";
}

function groupRuns(runs) {
  const groups = {};
  for (const run of runs) {
    const version = run.heimdall || "0.3.0";
    ((groups[version] ||= {})[run.scenario] ||= []).push(run);
  }
  return groups;
}

function benchmarkLatest() {
  const b = state.benchmark;
  if (!b?.available || !b.runs.length) return null;
  const groups = groupRuns(b.runs);
  const version = Object.keys(groups).sort(compareVersions).at(-1);
  const runs = Object.values(groups[version]).flat();
  return { version, runs: runs.length, pr: rate(runs.map((r) => r.score?.pr_correct)) };
}

function chaosPage() {
  const b = state.benchmark;
  const head = pageHead("Chaos Lab", "Faults injected on purpose, and what Heimdall did about each one");
  if (!b) return [head, h("p", { class: "muted" }, "Loading…")];
  if (!b.available) {
    return [
      head,
      h(
        "div",
        { class: "empty" },
        h("b", null, "No Chaos Lab results here yet"),
        h("span", null, b.reason),
        h("span", null, "The benchmark runs from the host, then publishes its results to the cluster:"),
        h("span", { class: "code-line" }, "make benchmark RUNS=3      # about 15 min per round\nmake benchmark-publish     # results already recorded")
      ),
    ];
  }
  if (!b.runs.length) {
    return [head, h("div", { class: "empty" }, h("b", null, "No run recorded yet"), h("span", { class: "code-line" }, "make benchmark RUNS=3"))];
  }
  const groups = groupRuns(b.runs);
  const versions = Object.keys(groups).sort(compareVersions);
  const latest = versions.at(-1);
  const scenarios = [...new Set(b.runs.map((r) => r.scenario))].sort();
  const latestRuns = Object.values(groups[latest]).flat();

  const highlight = h(
    "section",
    { class: "tiles", "aria-label": `Heimdall ${latest}` },
    tile(`Pull request right · ${latest}`, rateText(rate(latestRuns.map((r) => r.score?.pr_correct))), `${latestRuns.length} runs, ${Object.keys(groups[latest]).length} scenarios`),
    tile("Model right", rateText(rate(latestRuns.map((r) => r.score?.llm_correct))), "when there was evidence to diagnose"),
    tile("Time to diagnosis", duration(median(latestRuns.map((r) => r.time_to_diagnosis_s))), "median, from the incident"),
    tile("Wrong pull requests", b.runs.filter((r) => r.score?.pr_correct === false && r.incident?.remediation).length, `in all ${b.runs.length} runs recorded`)
  );

  const matrix = h(
    "section",
    { class: "panel flat", "aria-labelledby": "matrix-title" },
    h("div", { class: "panel-head" }, h("h2", { id: "matrix-title" }, "Pull request right, by version"), h("span", { class: "muted small" }, "Each cell: runs where Heimdall proposed the right change, or rightly none")),
    h(
      "div",
      { class: "table-wrap" },
      h(
        "table",
        { class: "matrix" },
        h("thead", null, h("tr", null, h("th", { scope: "col" }, "Scenario"), versions.map((v) => h("th", { scope: "col", class: "center mono" }, v)))),
        h(
          "tbody",
          null,
          scenarios.map((name) =>
            h(
              "tr",
              null,
              h("th", { scope: "row" }, h("code", null, name)),
              versions.map((v) => {
                const runs = groups[v][name];
                if (!runs) return h("td", { class: "cell muted" }, "–");
                const r = rate(runs.map((x) => x.score?.pr_correct));
                return h("td", { class: "cell" }, h("span", { class: ["badge", rateTone(r)] }, rateText(r)));
              })
            )
          )
        )
      )
    )
  );

  const summaryRows = [];
  for (const version of versions) {
    for (const name of Object.keys(groups[version]).sort()) {
      const runs = groups[version][name];
      summaryRows.push(
        h(
          "tr",
          null,
          h("td", { class: "mono" }, version),
          h("th", { scope: "row" }, h("code", null, name)),
          h("td", { class: "num" }, runs.length),
          h("td", { class: "num" }, rateText(rate(runs.map((r) => r.incident !== null && r.incident !== undefined)))),
          QUESTIONS.map(([key]) => {
            const r = rate(runs.map((x) => x.score?.[key]));
            return h("td", { class: "num" }, h("span", { class: ["badge", rateTone(r)] }, rateText(r)));
          }),
          h("td", { class: "num" }, duration(median(runs.map((r) => r.time_to_diagnosis_s))))
        )
      );
    }
  }
  const summary = h(
    "section",
    { class: "panel flat", "aria-labelledby": "summary-title" },
    h("div", { class: "panel-head" }, h("h2", { id: "summary-title" }, "Summary")),
    h(
      "div",
      { class: "table-wrap" },
      h(
        "table",
        null,
        h(
          "thead",
          null,
          h("tr", null, h("th", { scope: "col" }, "Heimdall"), h("th", { scope: "col" }, "Scenario"), h("th", { scope: "col", class: "num" }, "Runs"), h("th", { scope: "col", class: "num" }, "Detected"), QUESTIONS.map(([, t]) => h("th", { scope: "col", class: "num" }, t)), h("th", { scope: "col", class: "num" }, "Time to diagnosis"))
        ),
        h("tbody", null, summaryRows)
      )
    )
  );

  const mark = (v) => (v === true ? h("span", { class: "badge ok" }, "yes") : v === false ? h("span", { class: "badge bad" }, "no") : h("span", { class: "muted" }, "n/a"));
  const runsTable = h(
    "section",
    { class: "panel flat", "aria-labelledby": "runs-title" },
    h("div", { class: "panel-head" }, h("h2", { id: "runs-title" }, "Every run, failures included"), h("span", { class: "muted small" }, b.dropped_runs ? `${b.dropped_runs} older run(s) left out to fit the ConfigMap` : `${b.runs.length} runs`)),
    h(
      "div",
      { class: "table-wrap" },
      h(
        "table",
        null,
        h(
          "thead",
          null,
          h("tr", null, ["When", "Heimdall", "Scenario", "Incident", "Answered by", "Action kept", "Model", "Rules", "Kept", "Pull request"].map((t) => h("th", { scope: "col" }, t)))
        ),
        h(
          "tbody",
          null,
          [...b.runs].reverse().map((run) => {
            const d = run.incident?.diagnosis;
            const fail = Object.values(run.score || {}).includes(false);
            const notes = (run.score?.notes || []).join(" · ");
            return h(
              "tr",
              { class: fail ? "fail" : null },
              h("td", { class: "nowrap" }, dateTime(run.started_at)),
              h("td", { class: "mono" }, run.heimdall || "0.3.0"),
              h("th", { scope: "row" }, h("code", null, run.scenario)),
              h("td", null, run.incident ? h("a", { href: `#/incidents/${run.incident.ref}`, class: "mono" }, run.incident.ref) : "–"),
              h("td", null, d ? (d.source === "llm" ? d.model : "rules engine") : "–"),
              h("td", null, h("div", { class: "cell-stack" }, d ? h("code", null, d.action_label) : h("span", { class: "muted" }, "none"), notes && fail ? h("span", { class: "muted small" }, notes) : null)),
              h("td", null, mark(run.score?.llm_correct)),
              h("td", null, mark(run.score?.rules_correct)),
              h("td", null, mark(run.score?.final_correct)),
              h(
                "td",
                null,
                h(
                  "div",
                  { class: "cell-stack" },
                  mark(run.score?.pr_correct),
                  run.incident?.remediation ? h("code", { class: "muted" }, `#${run.incident.remediation.pull_request} ${run.incident.remediation.key}: ${run.incident.remediation.old} → ${run.incident.remediation.new}`) : null
                )
              )
            );
          })
        )
      )
    )
  );

  const legend = h(
    "section",
    { class: "panel", "aria-labelledby": "scenarios-title" },
    h("h2", { id: "scenarios-title" }, "Scenarios"),
    h("dl", { class: "facts" }, Object.entries(b.scenarios).sort().map(([name, text]) => [h("dt", null, h("code", null, name)), h("dd", null, text)])),
    h("p", { class: "muted small" }, "Run them from the host: ", h("code", null, "make benchmark RUNS=3"), ". The results are published here at the end of the run.")
  );

  return [head, highlight, matrix, summary, runsTable, legend];
}

// ---------- guardrails ----------

function guardrailsPage() {
  const about = state.about;
  const head = pageHead("Guardrails", "What Heimdall may do, and what only a human can");
  if (!about) return [head, h("p", { class: "muted" }, "Loading…")];
  const policy = about.remediation.policy;
  const bot = state.remediation;
  const llm = state.llm;

  const who = h(
    "section",
    { class: "panel", "aria-labelledby": "who-title" },
    h("h2", { id: "who-title" }, "Who can do what"),
    h(
      "dl",
      { class: "facts" },
      h("dt", null, "Heimdall in the cluster"),
      h("dd", null, "Reads only: its Kubernetes role allows get, list and watch, nothing else."),
      h("dt", null, "Heimdall in Git"),
      h(
        "dd",
        null,
        about.remediation.enabled
          ? [
              `Opens pull requests on ${about.remediation.repo}`,
              bot?.reachable
                ? ` as ${bot.bot}, which ${bot.can_push ? "can push branches" : "cannot push (check its access)"} and is ${bot.is_admin ? "an admin: it should not be" : "not an admin"}.`
                : ". Gitea is not reachable right now.",
            ]
          : "Turned off: no Gitea token, so Heimdall diagnoses but proposes nothing."
      ),
      h("dt", null, "A human"),
      h("dd", null, "Reviews and merges the pull request in Gitea. main is protected: the bot cannot merge, nor push to it."),
      h("dt", null, "Argo CD"),
      h("dd", null, "Applies what is merged on main. Nothing else changes the cluster."),
      h("dt", null, "After the merge"),
      h("dd", null, `Heimdall watches the change: verified after ${about.remediation.verify_minutes} min without a restart. If the rollout does not complete within ${about.remediation.rollout_minutes} min, it proposes a revert, again by pull request.`)
    )
  );

  const rules = h(
    "section",
    { class: "panel", "aria-labelledby": "rules-title" },
    h("h2", { id: "rules-title" }, "When a diagnosis may become a pull request"),
    h(
      "div",
      { class: "checks" },
      h("span", null, "The action changes a workload: not investigate, not no_action"),
      h("span", null, `Its confidence is at least ${policy.min_confidence.toFixed(2)}`),
      h("span", null, "A model diagnosis is confirmed by the rules engine: if they disagree, a human decides"),
      h("span", null, "The target and the action are in the catalog below"),
      h("span", null, "The model picks the action; the value comes from a fixed rule, capped:")
    ),
    h(
      "dl",
      { class: "facts" },
      h("dt", null, "Memory limit"),
      h("dd", null, `× ${policy.memory.factor}, rounded up to ${policy.memory.step_mib}Mi, at most ${policy.memory.max}`),
      h("dt", null, "CPU limit"),
      h("dd", null, `× ${policy.cpu.factor}, rounded up to ${policy.cpu.step_millicores}m, at most ${policy.cpu.max}`),
      h("dt", null, "Replicas"),
      h("dd", null, `+1, at most ${policy.max_replicas}`),
      h("dt", null, "Image"),
      h("dd", null, "the previous tag, read from the file's Git history")
    )
  );

  const targets = Object.entries(policy.targets);
  const catalog = h(
    "section",
    { class: "panel flat", "aria-labelledby": "catalog-title" },
    h("div", { class: "panel-head" }, h("h2", { id: "catalog-title" }, "Catalog: the only keys Heimdall may edit")),
    targets.length
      ? h(
          "div",
          { class: "table-wrap" },
          h(
            "table",
            null,
            h("thead", null, h("tr", null, ["Target", "Action", "Key", "File"].map((t) => h("th", { scope: "col" }, t)))),
            h(
              "tbody",
              null,
              targets.flatMap(([name, t]) =>
                Object.entries(t.actions).map(([kind, key]) =>
                  h(
                    "tr",
                    null,
                    h("th", { scope: "row" }, h("code", null, name)),
                    h("td", null, h("code", null, kind)),
                    h("td", null, h("code", null, key)),
                    h("td", null, h("code", { class: "muted" }, t.file))
                  )
                )
              )
            )
          )
        )
      : h("p", { class: "muted small" }, "Empty: Heimdall may not change anything.")
  );

  const model = h(
    "section",
    { class: "panel", "aria-labelledby": "model-title" },
    h("h2", { id: "model-title" }, "The model"),
    h(
      "dl",
      { class: "facts" },
      h("dt", null, "Model"),
      h("dd", null, about.llm.enabled ? `${about.llm.model}, local, through Ollama: ${llm?.reachable ? (llm.model_present ? "ready" : llm.error) : "not reachable, the rules engine answers alone"}` : "Turned off: the rules engine diagnoses alone"),
      h("dt", null, "Its input"),
      h("dd", null, "Numbered evidence only. Text that reads like instructions to a model is withheld from the prompt and kept as quarantined data."),
      h("dt", null, "Its answer"),
      h("dd", null, "Constrained by a JSON schema that lists the allowed evidence ids and targets, then checked: every claim must cite evidence that exists. A refused answer is replaced by the rules engine's.")
    )
  );

  return [head, h("div", { class: "grid-2" }, h("div", { class: "stack" }, who, model), h("div", { class: "stack" }, rules)), catalog];
}

// ---------- side panel ----------

function sideStatus() {
  const about = state.about;
  const llm = state.llm;
  const bot = state.remediation;
  const llmLine = !llm
    ? ["", "Model: checking…"]
    : !llm.enabled
      ? ["warn", "Model: off, rules only"]
      : llm.reachable && llm.model_present
        ? ["ok", `Model: ${llm.model}`]
        : ["bad", `Model: ${llm.model} unreachable`];
  const botLine = !bot
    ? ["", "Pull requests: checking…"]
    : !bot.enabled
      ? ["warn", "Pull requests: off"]
      : bot.reachable
        ? ["ok", `Gitea: ${bot.bot}`]
        : ["bad", "Gitea: unreachable"];
  const links = about?.links || {};
  return [
    h("b", null, `Heimdall ${about?.version || ""}`),
    h("span", { class: "status-line" }, h("span", { class: ["dot", llmLine[0]] }), llmLine[1]),
    h("span", { class: "status-line" }, h("span", { class: ["dot", botLine[0]] }), botLine[1]),
    h("span", null, "Cluster access: ", h("span", { class: "mono" }, "read only")),
    h(
      "span",
      { class: "links" },
      extLink(links.gitea, "Gitea"),
      extLink(links.grafana, "Grafana"),
      extLink(links.argocd, "Argo CD"),
      h("a", { href: "/docs" }, "API")
    ),
  ];
}

// ---------- render ----------

function render() {
  const r = route();
  const routeKey = `${r.page}/${r.arg || ""}`;
  const ref = r.arg ? r.arg.toUpperCase() : null;

  const open = (state.incidents || []).filter((i) => i.status === "open").length;
  const badge = document.getElementById("open-count");
  badge.hidden = open === 0;
  badge.textContent = String(open);
  badge.setAttribute("aria-label", `${open} open`);
  for (const link of document.querySelectorAll(".nav-links a")) {
    if (link.dataset.page === r.page) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }

  const sideKey = JSON.stringify([state.about, state.llm, state.remediation]);
  if (sideKey !== lastSide) {
    document.getElementById("side-status").replaceChildren(...sideStatus());
    lastSide = sideKey;
  }

  // Rebuild the page only when what it shows has changed, so focus and selection stay put.
  const inputs = {
    overview: () => [state.incidents, state.details[newestOpen()?.ref], state.benchmark?.runs?.length, state.about],
    incidents: () => (ref ? [state.details[ref], state.about] : [state.incidents, state.filter]),
    chaos: () => [state.benchmark],
    guardrails: () => [state.about, state.llm, state.remediation],
  }[r.page];
  const signature = JSON.stringify([routeKey, inputs ? inputs() : null, Object.keys(state.errors)]);
  if (signature === lastSignature) {
    const updated = document.getElementById("updated");
    if (updated) updated.textContent = updatedText();
    return;
  }
  lastSignature = signature;

  let nodes;
  let title;
  if (r.page === "incidents" && ref) [nodes, title] = [incidentPage(ref), ref];
  else if (r.page === "incidents") [nodes, title] = [incidentsPage(), "Incidents"];
  else if (r.page === "chaos") [nodes, title] = [chaosPage(), "Chaos Lab"];
  else if (r.page === "guardrails") [nodes, title] = [guardrailsPage(), "Guardrails"];
  else [nodes, title] = [overview(), "Overview"];

  const view = document.getElementById("view");
  view.replaceChildren(...nodes);
  document.title = `${title} · Heimdall`;
  if (routeKey !== lastRoute) {
    if (lastRoute) {
      window.scrollTo(0, 0);
      view.focus({ preventScroll: true });
    }
    lastRoute = routeKey;
  }
}

window.addEventListener("hashchange", () => {
  lastSignature = "";
  render();
  poll(true);
});
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) poll(true);
});
setInterval(() => {
  const updated = document.getElementById("updated");
  if (updated) updated.textContent = updatedText();
}, 1000);
poll(true);
