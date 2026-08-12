/* ts-view frontend. No dependencies, no build step.
 * Adapted from the ts-webui frontend, cut down to one read-only queue.
 *
 * All dynamic text goes through textContent — commands, labels and file paths
 * come from the queue and must never be parsed as HTML. */
"use strict";

const $ = (sel) => document.querySelector(sel);

let META = { readonly: true, user: "", socket_state: "missing" };
let refreshTimer = null;
let fetchInFlight = false;

/* ---------- tiny DOM helpers ---------- */

function el(tag, attrs, ...children) {
  const n = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "class") n.className = v;
      else if (k === "text") n.textContent = v;
      else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
      else n.setAttribute(k, v);
    }
  }
  for (const c of children) {
    if (c == null) continue;
    n.append(c.nodeType ? c : document.createTextNode(String(c)));
  }
  return n;
}

function clearAndFill(node, ...children) {
  node.replaceChildren(...children.filter(Boolean));
}

function toast(msg, isErr) {
  const t = el("div", { class: "toast" + (isErr ? " err" : ""), text: msg });
  $("#toasts").append(t);
  setTimeout(() => t.remove(), 4000);
}

/* ---------- API ---------- */

async function api(path) {
  const res = await fetch(path);
  let data = null;
  try { data = await res.json(); } catch { /* non-JSON error page */ }
  if (!res.ok) {
    const e = new Error((data && (data.detail || data.error)) || res.statusText);
    e.code = data && data.code;
    e.summary = (data && data.error) || res.statusText;
    throw e;
  }
  return data;
}

/* ---------- formatting ---------- */

function fmtTime(unix) {
  if (!unix) return "—";
  return new Date(unix * 1000).toLocaleString();
}

function fmtAgo(unix) {
  if (!unix) return "—";
  let d = Math.floor(Date.now() / 1000 - unix);
  if (d < 0) d = 0;
  if (d < 60) return d + "s ago";
  if (d < 3600) return Math.floor(d / 60) + "m ago";
  if (d < 86400) return Math.floor(d / 3600) + "h ago";
  return Math.floor(d / 86400) + "d ago";
}

function fmtDur(sec) {
  if (sec == null || isNaN(sec) || sec < 0) return "—";
  sec = Math.round(sec);
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
  if (h) return `${h}h ${m}m ${s}s`;
  if (m) return `${m}m ${s}s`;
  return `${s}s`;
}

function jobRuntime(job) {
  if (job.result) return fmtDur(job.result.real_sec);
  if (job.state === "running" && job.start_time)
    return fmtDur(Date.now() / 1000 - job.start_time);
  return "—";
}

function stateChip(job) {
  let cls = job.state, label = job.state;
  if (job.state === "finished") {
    const lvl = job.result ? job.result.errorlevel : null;
    cls = lvl === 0 ? "finished-ok" : "finished-err";
    label = lvl === 0 ? "finished" : "failed (" + lvl + ")";
    if (job.result && job.result.died_by_signal) label = "signal " + job.result.signal;
  }
  return el("span", { class: "chip " + cls, text: label });
}

function statCard(v, k) {
  return el("div", { class: "card" }, el("div", { class: "v", text: String(v) }), el("div", { class: "k", text: k }));
}

/* ---------- sorting ---------- */

// Sorting by state means the job lifecycle order, not alphabetical: what you
// want at the top is what is happening now.
const STATE_ORDER = { running: 0, allocating: 1, queued: 2, holding_client: 3, finished: 4, skipped: 5 };

// Which direction a column starts in when you first click it. Ids are
// monotonic, so "newest first" is the useful default there.
const FIRST_DIR = { id: -1, state: 1 };

let jobSort = loadSort();
let histSort = { key: "", dir: -1 };   // "" = the server's default, newest first

function loadSort() {
  try {
    const s = JSON.parse(localStorage.getItem("ts-view-sort"));
    if (s && FIRST_DIR[s.key] !== undefined) return s;
  } catch { /* corrupt or absent */ }
  return { key: "state", dir: 1 };
}

function saveSort() {
  localStorage.setItem("ts-view-sort", JSON.stringify(jobSort));
}

function compareJobs(a, b) {
  if (jobSort.key === "id") return (a.id - b.id) * jobSort.dir;
  const sa = STATE_ORDER[a.state] ?? 9, sb = STATE_ORDER[b.state] ?? 9;
  return (sa - sb) * jobSort.dir || b.id - a.id;  // within a state, newest first
}

// A clickable column header. `sync()` repaints just the indicator, so a table
// that owns local state (the history filters) can re-sort without being
// rebuilt from scratch.
function sortHeader(label, key, st, onSort) {
  const ind = el("span", { class: "sort-ind" });
  const th = el("th", {
    class: "sortable",
    title: "Sort by " + label.toLowerCase(),
    onclick: () => {
      if (st.key === key) st.dir = -st.dir;
      else { st.key = key; st.dir = FIRST_DIR[key]; }
      onSort();
    },
  }, label, ind);
  th.sync = () => {
    const active = st.key === key;
    th.classList.toggle("sorted", active);
    ind.textContent = active ? (st.dir > 0 ? "▲" : "▼") : "";
  };
  th.sync();
  return th;
}

// Fixed column widths keep the command column ellipsised instead of letting a
// long command stretch the table past its container.
function colgroup(widths) {
  return el("colgroup", null,
    ...widths.map((w) => el("col", w ? { style: "width:" + w + "px" } : null)));
}

/* ---------- routing ---------- */

function route() {
  const h = location.hash || "#/jobs";
  const parts = h.slice(2).split("/");
  return { view: parts[0] || "jobs", id: parts[1] || null };
}

// The open job is part of the route, so a job view can be linked, bookmarked
// and reached with the browser's back button.
window.addEventListener("hashchange", () => render());
window.addEventListener("DOMContentLoaded", init);

async function init() {
  try {
    META = await api("/api/meta");
  } catch (e) {
    toast("cannot reach backend: " + e.message, true);
  }
  $("#queue-user").textContent = META.user ? META.user + "'s queue" : "";
  $("#refresh-btn").addEventListener("click", () => render());
  $("#drawer-close").addEventListener("click", dismissDrawer);
  window.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !$("#drawer").classList.contains("hidden")) dismissDrawer();
  });

  const sel = $("#autorefresh");
  sel.value = localStorage.getItem("ts-view-autorefresh") || "0";
  sel.addEventListener("change", () => {
    localStorage.setItem("ts-view-autorefresh", sel.value);
    setupAutoRefresh();
  });
  setupAutoRefresh();
  render();
}

function setupAutoRefresh() {
  clearInterval(refreshTimer);
  const secs = parseInt($("#autorefresh").value, 10);
  if (secs > 0) refreshTimer = setInterval(() => {
    if (!fetchInFlight) render(true);
  }, secs * 1000);
}

async function render(isAuto) {
  const r = route();
  for (const a of document.querySelectorAll("#tabs a"))
    a.classList.toggle("active", a.dataset.tab === r.view);
  fetchInFlight = true;
  try {
    if (r.view === "history") { closeDrawer(); await renderHistory(); }
    else if (r.view === "gpus") { closeDrawer(); await renderGPUs(); }
    else if (r.view === "jobs") await renderJobs(r.id);
    else location.hash = "#/jobs";
    $("#last-updated").textContent = "updated " + new Date().toLocaleTimeString();
  } catch (e) {
    if (!isAuto) {
      closeDrawer();
      clearAndFill($("#content"),
        el("div", { class: "error-box" },
          el("strong", { text: e.summary || "Error" }),
          e.message && e.message !== e.summary ? el("div", { text: e.message }) : null));
    }
  } finally {
    fetchInFlight = false;
  }
}

/* ---------- job list ---------- */

async function renderJobs(openJobId) {
  const data = await api("/api/jobs");
  const q = data.queue || {};
  const jobs = data.jobs || [];
  jobs.sort(compareJobs);

  const c = data.counts || {};
  const cards = el("div", { class: "cards" },
    statCard(c.running ?? 0, "running"),
    statCard((c.queued ?? 0) + (c.allocating ?? 0), "queued"),
    statCard(c.finished ?? 0, "finished"),
    statCard(c.skipped ?? 0, "skipped"));

  const head = el("div", { class: "qhead" },
    el("span", { class: "dot " + (q.socket_state || "missing") }),
    el("span", { class: "title", text: "Jobs" }),
    el("span", { class: "meta", title: q.socket || "", text: sockLabel(q.socket_state) }));

  const panel = el("div", { class: "panel" }, head);
  if (q.socket_state !== "alive")
    panel.append(el("div", { class: "notice", text:
      "No ts server is running. This is the last saved state — job list and logs "
      + "are still readable, they just will not change until a server comes back." }));
  if (data.source === "live")
    panel.append(el("div", { class: "notice", text:
      "State file unavailable — degraded live view (no labels or timestamps)." }));
  for (const n of data.notes || [])
    panel.append(el("div", { class: "notice", text: n }));

  const resort = () => { saveSort(); render(); };
  const rows = jobs.map(jobRow);
  panel.append(rows.length
    ? el("div", { class: "table-wrap" },
        el("table", { class: "grid" },
          colgroup([64, 108, 130, 0, 118, 96, 74]),
          el("thead", null, el("tr", null,
            sortHeader("ID", "id", jobSort, resort),
            sortHeader("State", "state", jobSort, resort),
            el("th", { text: "Label" }),
            el("th", { text: "Command" }), el("th", { text: "Enqueued" }),
            el("th", { text: "Runtime" }), el("th", { text: "GPUs" }))),
          el("tbody", null, ...rows)))
    : el("div", { class: "empty", text: "No jobs in this queue." }));
  clearAndFill($("#content"), cards, panel);

  if (openJobId != null) {
    const job = jobs.find((j) => String(j.id) === String(openJobId));
    if (job) openDrawer(job);
    else closeDrawer();
  } else {
    closeDrawer();
  }
}

function sockLabel(state) {
  switch (state) {
    case "alive": return "server online";
    case "stale": return "server offline (stale socket)";
    default: return "server offline";
  }
}

function jobRow(j) {
  return el("tr", { class: "clickable", onclick: () => (location.hash = `#/jobs/${j.id}`) },
    el("td", { class: "num", text: String(j.id) }),
    el("td", null, stateChip(j)),
    el("td", { text: j.label || "" }),
    el("td", { class: "cmd", title: j.command, text: j.command }),
    el("td", { title: fmtTime(j.enqueue_time), text: fmtAgo(j.enqueue_time) }),
    el("td", { text: jobRuntime(j) }),
    el("td", { text: (j.gpu_ids || []).join(",") || (j.num_gpus ? String(j.num_gpus) : "") }));
}

/* ---------- job drawer ---------- */

function closeDrawer() {
  $("#drawer").classList.add("hidden");
}

function dismissDrawer() {
  if (route().view === "jobs" && route().id) location.hash = "#/jobs";
  else closeDrawer();
}

// Mirrors no_output_reason() in ts-view.py. A queued job has store_output set
// but no filename yet — the server only creates the log when the job starts —
// so it must not be reported as "does not store output".
function noOutputReason(job) {
  if (!job.store_output) return "This job does not store output (-n).";
  if (["queued", "allocating", "holding_client"].includes(job.state))
    return "No output yet — the log file is created when the job starts.";
  return "The output filename is not recorded for this job.";
}

function openDrawer(job) {
  $("#drawer-title").textContent = `Job ${job.id} — ${job.state}`;
  const kv = el("table", { class: "kv" });
  const row = (k, v, mono) => kv.append(el("tr", null,
    el("td", { text: k }), el("td", { class: mono ? "mono" : "", text: v })));
  row("Command", job.command, true);
  if (job.label) row("Label", job.label);
  row("State", job.state);
  if (job.result) {
    row("Exit code", String(job.result.errorlevel) + (job.result.died_by_signal ? ` (signal ${job.result.signal})` : ""));
    row("Real time", fmtDur(job.result.real_sec));
    row("CPU time", `user ${fmtDur(job.result.user_sec)} / sys ${fmtDur(job.result.system_sec)}`);
  }
  if (job.pid) row("PID", String(job.pid));
  row("Enqueued", fmtTime(job.enqueue_time));
  row("Started", fmtTime(job.start_time));
  row("Ended", fmtTime(job.end_time));
  if (job.num_slots > 1) row("Slots", String(job.num_slots));
  if (job.num_gpus) row("GPUs", `${job.num_gpus} [${(job.gpu_ids || []).join(", ")}]`);
  if ((job.depend_on || []).length) row("Depends on", job.depend_on.join(", "));
  if (job.output) row("Output file", job.output, true);

  const body = $("#drawer-body");
  clearAndFill(body, kv);

  if (job.output) {
    const streamSel = el("select", null,
      el("option", { value: "stdout", text: "stdout" }),
      el("option", { value: "stderr", text: "stderr (-E)" }));
    const tailSel = el("select", null,
      el("option", { value: "16", text: "last 16 KB" }),
      el("option", { value: "64", text: "last 64 KB", selected: "" }),
      el("option", { value: "256", text: "last 256 KB" }),
      el("option", { value: "1024", text: "last 1 MB" }));
    const pre = el("pre", { class: "output", text: "" });
    const note = el("div", { class: "out-note" });
    const load = async () => {
      const url = `/api/jobs/${job.id}/output?stream=${streamSel.value}&tail_kb=${tailSel.value}`;
      try {
        const snap = await api(url);
        const bits = [];
        if (snap.truncated) bits.push(`showing tail of ${snap.size} bytes`);
        if (snap.note) bits.push(snap.note);
        if (snap.mtime) bits.push("file updated " + fmtAgo(snap.mtime));
        note.textContent = bits.join(" · ");
        pre.textContent = snap.exists && !snap.binary ? (snap.content || "(empty)") : "";
        pre.classList.toggle("hidden", !snap.exists || snap.binary);
      } catch (e) {
        note.textContent = "error: " + e.message;
        pre.classList.add("hidden");
      }
    };
    const dl = el("a", { href: `/api/jobs/${job.id}/output/download?stream=stdout`, text: "download" });
    streamSel.addEventListener("change", () => {
      dl.href = `/api/jobs/${job.id}/output/download?stream=${streamSel.value}`;
      load();
    });
    tailSel.addEventListener("change", load);
    body.append(
      el("div", { class: "outbar" },
        streamSel, tailSel,
        el("button", { text: "↻ Refresh output", onclick: load }),
        el("span", { class: "grow" }), dl),
      pre, note);
    load();
  } else {
    body.append(el("div", { class: "out-note", text: noOutputReason(job) }));
  }
  $("#drawer").classList.remove("hidden");
}

/* ---------- GPUs ---------- */

function bar(pct) {
  const i = document.createElement("i");
  const v = Math.max(0, Math.min(100, pct < 0 ? 0 : pct));
  i.style.width = v + "%";
  if (v >= 90) i.className = "hot";
  const b = el("div", { class: "bar" });
  b.append(i);
  return b;
}

function gpuJobLine(j) {
  return el("li", { class: "clickable", onclick: () => (location.hash = `#/jobs/${j.job_id}`) },
    el("span", { class: "chip " + (j.state === "running" ? "running" : "queued"),
                 text: j.state === "running" ? "running" : "waiting" }),
    " ",
    el("span", { class: "gpu-jobid", text: "job " + j.job_id }),
    j.label ? el("span", { class: "gpu-label", text: "[" + j.label + "]" }) : null,
    " ",
    el("span", { class: "gpu-cmd", title: j.command, text: j.command }));
}

async function renderGPUs() {
  const rep = await api("/api/gpus");
  const panel = el("div", { class: "panel" },
    el("div", { class: "qhead" },
      el("span", { class: "title", text: "GPUs" }),
      el("span", { class: "meta", text: "assignments from " + (rep.source || "state file") })));
  // A snapshot that disagrees with the running server is worth saying out loud
  // rather than quietly resolving.
  if (rep.stale_note)
    panel.append(el("div", { class: "notice", text: rep.stale_note }));

  if (!rep.available) {
    panel.append(el("div", { class: "empty", text: rep.note || "No GPUs reported." }));
  } else {
    const busy = rep.gpus.filter((g) => g.jobs.some((j) => j.state === "running")).length;
    const cards = el("div", { class: "cards" },
      statCard(rep.gpus.length, "GPUs"),
      statCard(busy, "with a ts job"),
      statCard(rep.gpus.length - busy, "free of ts"),
      statCard(rep.waiting.length, "jobs waiting"));

    for (const g of rep.gpus) {
      const memPct = g.mem_total_mb > 0 ? Math.round((g.mem_used_mb / g.mem_total_mb) * 100) : 0;
      const card = el("div", { class: "gpu-card" },
        el("div", { class: "gpu-title" },
          el("span", { text: `GPU ${g.index} — ${g.name}` }),
          el("span", { class: "grow" }),
          el("span", { class: "meta", text: g.jobs.length
            ? `${g.jobs.filter((j) => j.state === "running").length} running · ${g.jobs.filter((j) => j.state !== "running").length} pinned & waiting`
            : "no ts job" })),
        el("div", { class: "bar-label", text: "utilization " + (g.util_pct < 0 ? "n/a" : g.util_pct + "%") }),
        bar(g.util_pct),
        el("div", { class: "bar-label", text: g.mem_total_mb < 0
          ? "memory n/a"
          : `memory ${g.mem_used_mb} / ${g.mem_total_mb} MB (${memPct}%)` }),
        bar(memPct));
      if (g.jobs.length) {
        card.append(el("ul", { class: "gpu-jobs" }, ...g.jobs.map(gpuJobLine)));
      } else {
        card.append(el("div", { class: "bar-label", text:
          "No ts job is on this GPU. Memory in use here belongs to something else — "
          + "another user, a non-ts process, or a GPU ts cannot see (TS_VISIBLE_DEVICES)." }));
      }
      panel.append(card);
    }
    clearAndFill($("#content"), cards, panel);
    if (rep.waiting.length) $("#content").append(waitingPanel(rep.waiting));
    return;
  }
  clearAndFill($("#content"), panel);
  if (rep.waiting && rep.waiting.length) $("#content").append(waitingPanel(rep.waiting));
}

// Two kinds of job belong to no card: one that asked for "any N free GPUs"
// (ts has not picked devices for it yet) and one pinned to a GPU nvidia-smi
// does not report. Putting either on a card would be a guess presented as
// fact; dropping them would hide a job that exists.
function waitingPanel(waiting) {
  const ghosts = waiting.some((w) => w.gpu_ids);
  return el("div", { class: "panel" },
    el("h2", { text: "Not on any GPU yet" }),
    el("div", { class: "notice", text:
      "These jobs asked for a number of GPUs rather than naming them, so ts has "
      + "not picked devices for them yet. They start as soon as enough GPUs are free."
      + (ghosts ? " Rows marked \"not reported\" are pinned to a GPU nvidia-smi "
                + "does not list — hidden by TS_VISIBLE_DEVICES, or gone from the bus." : "") }),
    el("div", { class: "table-wrap" },
      el("table", { class: "grid" },
        colgroup([64, 96, 190, 130, 0]),
        el("thead", null, el("tr", null,
          el("th", { text: "ID" }), el("th", { text: "State" }),
          el("th", { text: "Wants" }), el("th", { text: "Label" }),
          el("th", { text: "Command" }))),
        el("tbody", null, ...waiting.map((w) =>
          el("tr", { class: "clickable", onclick: () => (location.hash = `#/jobs/${w.job_id}`) },
            el("td", { class: "num", text: String(w.job_id) }),
            el("td", null, el("span", { class: "chip " + w.state, text: w.state })),
            el("td", { text: w.gpu_ids
              ? `GPU ${w.gpu_ids.join(",")} — not reported`
              : `any ${w.num_gpus}` }),
            el("td", { text: w.label || "" }),
            el("td", { class: "cmd", title: w.command, text: w.command })))))));
}

/* ---------- history ---------- */

async function renderHistory() {
  const state = { cursor: "" };
  const content = $("#content");

  const search = el("input", { type: "text", placeholder: "filter command or label…" });
  const stateSel = el("select", null,
    el("option", { value: "", text: "all states" }),
    el("option", { value: "finished", text: "finished" }),
    el("option", { value: "skipped", text: "skipped" }));
  const failedOnly = el("input", { type: "checkbox" });

  const cards = el("div", { class: "cards" });
  const tbody = el("tbody");
  const moreBtn = el("button", { text: "Load more", onclick: () => load(false) });
  const notice = el("div", { class: "notice hidden" });

  let searchTimer = null;
  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => load(true), 300);
  });
  stateSel.addEventListener("change", () => load(true));
  failedOnly.addEventListener("change", () => load(true));

  async function load(reset) {
    if (reset) { state.cursor = ""; tbody.replaceChildren(); }
    const params = new URLSearchParams({ limit: "100" });
    if (search.value) params.set("q", search.value);
    if (stateSel.value) params.set("state", stateSel.value);
    if (failedOnly.checked) params.set("errorlevel", "nonzero");
    if (state.cursor) params.set("cursor", state.cursor);
    // Sorted server-side: sorting only the loaded page would reorder a window
    // of the history and look like the whole thing.
    if (histSort.key) {
      params.set("sort", histSort.key);
      params.set("dir", histSort.dir > 0 ? "asc" : "desc");
    }
    const page = await api("/api/history?" + params);
    for (const j of page.jobs || []) {
      // Not clickable: the history outlives the live list (which only keeps
      // TS_MAXFINISHED jobs), so most of these ids no longer resolve to a job
      // the drawer could open.
      tbody.append(el("tr", null,
        el("td", { class: "num", text: String(j.id) }),
        el("td", null, stateChip(j)),
        el("td", { text: j.label || "" }),
        el("td", { class: "cmd", title: j.command, text: j.command }),
        el("td", { title: fmtTime(j.end_time), text: fmtAgo(j.end_time) }),
        el("td", { text: j.result ? fmtDur(j.result.real_sec) : "—" })));
    }
    if (!tbody.childElementCount)
      tbody.append(el("tr", null, el("td", { colspan: "6", class: "empty-cell",
        text: "Nothing in the permanent history yet." })));
    state.cursor = page.next_cursor || "";
    moreBtn.classList.toggle("hidden", !state.cursor);
    notice.classList.toggle("hidden", !page.truncated_scan);
    notice.textContent = "Large history: only the most recent part was scanned.";
    if (page.stats) {
      const s = page.stats;
      const rate = s.count - s.skipped > 0 ? Math.round((s.ok / (s.count - s.skipped)) * 100) + "%" : "—";
      clearAndFill(cards,
        statCard(s.count, "jobs"),
        statCard(s.ok, "succeeded"),
        statCard(s.failed, "failed"),
        statCard(s.skipped, "skipped"),
        statCard(rate, "success rate"),
        statCard(fmtDur(s.avg_real_sec), "avg runtime"),
        statCard(fmtDur(s.total_real_sec), "total runtime"));
    }
  }

  // Re-sorting must not rebuild the panel: the filter inputs above hold live
  // state. Repaint the indicators and refetch instead.
  const heads = [];
  const onSort = () => { heads.forEach((h) => h.sync()); load(true); };
  const head = (label, key) => {
    const th = sortHeader(label, key, histSort, onSort);
    heads.push(th);
    return th;
  };

  const panel = el("div", { class: "panel" },
    el("h2", { text: "History" }),
    el("div", { class: "filters" },
      search, stateSel,
      el("label", null, failedOnly, "failed only")),
    notice,
    el("div", { class: "table-wrap" },
      el("table", { class: "grid" },
        colgroup([64, 108, 130, 0, 118, 96]),
        el("thead", null, el("tr", null,
          head("ID", "id"), head("Result", "state"),
          el("th", { text: "Label" }), el("th", { text: "Command" }),
          el("th", { text: "Ended" }), el("th", { text: "Runtime" }))),
        tbody)),
    el("div", { class: "empty" }, moreBtn));
  clearAndFill(content, cards, panel);
  await load(true);
}
