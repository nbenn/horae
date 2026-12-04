"use strict";

const PALETTE = ["#93c5fd", "#fca5a5", "#86efac", "#fcd34d", "#c4b5fd", "#f9a8d4", "#5eead4", "#fdba74"];
const UNASSIGNED = "#e7e5e4";

const state = {
  monday: null,       // "YYYY-MM-DD"
  draft: null,
  existing: [],
  desk: [],           // per day: {date, covered, sessions, away}: desktop use, sleep and sports
  projects: [],
  tasks: {},          // list_id -> [{id, name, recent}]
  selected: null,     // block id
  last: null,         // {list_id, task_id, task} of the last edited block
};

const $ = (id) => document.getElementById(id);

// --- helpers ---------------------------------------------------------------

function isoDate(d) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

// ISO 8601 week number (weeks start on Monday, week 1 holds the first Thursday)
function isoWeek(iso) {
  const d = new Date(iso + "T12:00:00");
  d.setDate(d.getDate() + 3 - ((d.getDay() + 6) % 7)); // Thursday of this week
  const jan4 = new Date(d.getFullYear(), 0, 4);
  return 1 + Math.round(((d - jan4) / 864e5 - 3 + ((jan4.getDay() + 6) % 7)) / 7);
}

function mondayOf(d) {
  const x = new Date(d);
  x.setHours(12, 0, 0, 0);
  x.setDate(x.getDate() - ((x.getDay() + 6) % 7));
  return isoDate(x);
}

function addDays(iso, n) {
  const d = new Date(iso + "T12:00:00");
  d.setDate(d.getDate() + n);
  return isoDate(d);
}

const hours = (b) => (new Date(b.end) - new Date(b.start)) / 3.6e6;
const fmtH = (h) => `${Math.round(h * 100) / 100}h`;
const fmtTime = (d) => d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });

function project(listId) {
  return state.projects.find((p) => p.list_id === listId);
}

function color(listId) {
  if (!listId) return UNASSIGNED;
  const i = state.projects.findIndex((p) => p.list_id === listId);
  return PALETTE[(i < 0 ? 0 : i) % PALETTE.length];
}

function block(id) {
  return state.draft.blocks.find((b) => b.id === id);
}

const dayOf = (b) => isoDate(new Date(b.start));
const isLocked = (iso) => (state.draft?.locked_days || []).includes(iso);
// blocks nobody may change: submitted ones and those on locked days
const frozen = (b) => !!b.entry_id || isLocked(dayOf(b));

async function api(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function status(msg) {
  $("status").textContent = msg;
  $("status").title = msg;
}

// --- dialogs, busy state, toasts ------------------------------------------
// (native confirm/alert/prompt don't show in embedded browsers and silently
// return "cancel" there)

// Resolves to true (or the input's text when `input` is given) on OK, null
// on cancel. Without `cancel` it is a plain notice.
function dialog({ title, body = "", input = null, ok = "OK", cancel = "Cancel" }) {
  return new Promise((resolve) => {
    $("modal-title").textContent = title;
    $("modal-body").textContent = body;
    const inp = $("modal-input");
    inp.hidden = input === null;
    inp.value = "";
    inp.placeholder = input || "";
    $("modal-ok").textContent = ok;
    $("modal-cancel").hidden = !cancel;
    $("modal-cancel").textContent = cancel || "";
    $("modal").hidden = false;
    (input === null ? $("modal-ok") : inp).focus();
    const done = (value) => {
      $("modal").hidden = true;
      $("modal-ok").onclick = $("modal-cancel").onclick = inp.onkeydown = document.onkeydown = null;
      resolve(value);
    };
    $("modal-ok").onclick = () => done(input === null ? true : inp.value.trim());
    $("modal-cancel").onclick = () => done(null);
    document.onkeydown = (e) => {
      if (e.key === "Escape") done(null);
      if (e.key === "Enter") { e.preventDefault(); $("modal-ok").click(); }
    };
  });
}

function toast(msg, kind = "info") {
  const el = document.createElement("div");
  el.className = `toast ${kind}`;
  el.textContent = msg;
  el.title = "click to dismiss";
  el.onclick = () => el.remove();
  $("toasts").append(el);
  if (kind !== "error") setTimeout(() => el.remove(), 6000); // errors stay until clicked
}

// run `fn` behind a busy overlay that blocks the page
async function busy(msg, fn) {
  $("busy-text").textContent = msg;
  $("busy").hidden = false;
  status(msg);
  try {
    return await fn();
  } finally {
    $("busy").hidden = true;
  }
}

async function tasksFor(listId) {
  if (!listId) return [];
  if (!state.tasks[listId]) state.tasks[listId] = await api("GET", `/api/tasks?list=${listId}`);
  return state.tasks[listId];
}

// --- saving ----------------------------------------------------------------

let saveTimer = null;

function changed() {
  render();
  status("unsaved changes…");
  clearTimeout(saveTimer);
  saveTimer = setTimeout(save, 500);
}

// saves run one after the other, each based on the revision the last one
// stored: the server refuses a save if the week changed elsewhere meanwhile
let saving = Promise.resolve();

function save() {
  saving = saving.then(saveNow);
  return saving;
}

async function saveNow() {
  try {
    const monday = state.monday;
    const d = await api("PUT", `/api/week?monday=${monday}`,
                        { blocks: state.draft.blocks, rev: state.draft.rev });
    if (monday === state.monday) Object.assign(state.draft, { updated: d.updated, rev: d.rev });
    status("saved");
  } catch (e) {
    // the server refused the change: go back to what is stored
    status(`not saved: ${e.message}`);
    if (state.monday) {
      state.draft = await api("GET", `/api/week?monday=${state.monday}`);
      render();
    }
  }
}

// --- calendar --------------------------------------------------------------

const calendar = new FullCalendar.Calendar($("calendar"), {
  initialView: "timeGridWeek",
  headerToolbar: false,
  firstDay: 1,
  weekNumbers: true,
  weekNumberCalculation: "ISO",
  weekText: "W",
  height: "100%",
  allDaySlot: true,
  allDayText: "",
  slotDuration: "00:30:00",
  snapDuration: "00:30:00",
  slotMinTime: "06:00:00",
  slotMaxTime: "24:00:00",
  scrollTime: "07:00:00",
  slotLabelFormat: { hour: "2-digit", minute: "2-digit", hour12: false },
  eventTimeFormat: { hour: "2-digit", minute: "2-digit", hour12: false },
  nowIndicator: true,
  // the default minimum event height is taller than 15 minutes, which makes
  // FullCalendar draw a short block next to the one touching it as if they
  // overlapped
  eventMinHeight: 4,
  eventShortHeight: 20,
  editable: true,
  selectable: true,
  selectMirror: true,
  selectMinDistance: 10, // a plain click must not create a block, only a drag
  dateClick: (arg) => {
    if (arg.jsEvent.target.closest(".desk")) return; // handled by the desk bar
    if (state.selected) select(null);
  },
  // entries must never overlap; the shaded activity in the background doesn't count
  eventOverlap: (still) => still.display === "background",
  selectOverlap: (ev) => ev.display === "background",
  // nothing may land on a locked day
  eventAllow: (drop) => !isLocked(isoDate(drop.start)),
  selectAllow: (sel) => !isLocked(isoDate(sel.start)),
  dayHeaderClassNames: (arg) => (isLocked(isoDate(arg.date)) ? ["locked-day"] : []),
  dayCellClassNames: (arg) => (isLocked(isoDate(arg.date)) ? ["locked-day"] : []),
  dayHeaderContent: (arg) => dayHeader(arg.date),
  eventContent: (arg) => eventContent(arg.event),
  eventClassNames: (arg) => arg.event.extendedProps.classes || [],
  eventDidMount: (arg) => {
    const p = arg.event.extendedProps;
    if (p.desk || p.away) {
      arg.el.addEventListener("mouseenter", (e) => barHover(p, e));
      arg.el.addEventListener("mouseleave", barLeave);
      arg.el.addEventListener("click", (e) => barClick(p, e));
    }
  },
  eventClick: (arg) => {
    if (arg.event.extendedProps.blockId) select(arg.event.extendedProps.blockId);
  },
  eventDrop: (arg) => moved(arg.event),
  eventResize: (arg) => moved(arg.event),
  select: (arg) => {
    calendar.unselect();
    if (arg.allDay) return;
    const last = state.last || {};
    const b = {
      id: Math.random().toString(16).slice(2, 14),
      start: arg.start.toISOString(),
      end: arg.end.toISOString(),
      kind: "work",
      // client of the last edit, task left to you or "AI: fill gaps"
      list_id: last.list_id ?? null,
      task_id: null,
      task: null,
      task_source: null,
      repos: [],
      why: "added by hand",
      entry_id: null,
    };
    state.draft.blocks.push(b);
    state.selected = b.id;
    changed();
  },
});
calendar.render();

function dayHeader(date) {
  const iso = isoDate(date);
  const label = date.toLocaleDateString([], { weekday: "short", day: "2-digit", month: "2-digit" });
  const meta = state.draft?.days.find((d) => d.date === iso);
  const lock = `<button class="lock-btn" data-date="${iso}" title="${isLocked(iso) ? "Unlock" : "Lock"} this day">${isLocked(iso) ? "🔒" : "🔓"}</button>`;
  if (meta?.off) return { html: `${label}<br><span class="day-off">off</span> ${lock}` };
  const tot = (state.draft?.blocks || [])
    .filter((b) => isoDate(new Date(b.start)) === iso)
    .reduce((s, b) => s + hours(b), 0);
  return { html: `${label}<br><span class="day-total">${fmtH(tot)}</span> ${lock}` };
}

function eventContent(ev) {
  const p = ev.extendedProps;
  if (p.kind === "existing") {
    return { html: `<div class="ev-task">${esc(p.task || "?")}</div><div class="ev-sub">${esc(p.list || "")}</div>` };
  }
  if (!p.blockId) return true;
  const b = block(p.blockId);
  const proj = project(b.list_id);
  const task = b.task || "no task";
  const sub = [proj ? proj.name : "no project", fmtH(hours(b)), b.title || (b.repos || []).join(", ")]
    .filter(Boolean).join(" · ");
  return { html: `<div class="ev-task">${esc(task)}${b.task_id || !b.task ? "" : " (new)"}</div><div class="ev-sub">${esc(sub)}</div>` };
}

function esc(s) {
  return String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" })[c]);
}

function moved(ev) {
  const b = block(ev.extendedProps.blockId);
  b.start = ev.start.toISOString();
  b.end = ev.end.toISOString();
  state.selected = b.id;
  changed();
}

function events() {
  const out = [];
  const submitted = new Set(state.draft.blocks.map((b) => b.entry_id).filter(Boolean));
  for (const d of state.draft.days) {
    if (d.off) out.push({ start: d.date, allDay: true, title: d.off, display: "background", color: "#fca5a5" });
    for (const [s, e] of d.activity || []) {
      out.push({ start: s, end: e, display: "background", color: getComputedStyle(document.documentElement).getPropertyValue("--activity") });
    }
  }
  out.push(...deskEvents());
  for (const e of state.existing) {
    if (submitted.has(e.id)) continue;
    out.push({
      id: `x-${e.id}`, start: e.start, end: e.end, editable: false,
      backgroundColor: "#d6d3d1", borderColor: "#a8a29e",
      extendedProps: { kind: "existing", task: e.task, list: e.list, classes: ["existing"] },
    });
  }
  for (const b of state.draft.blocks) {
    const classes = ["block"];
    if (b.id === state.selected) classes.push("selected");
    if (!b.list_id || !(b.task_id || b.task)) classes.push("unassigned");
    if (b.entry_id) classes.push("submitted");
    if (isLocked(dayOf(b))) classes.push("locked");
    out.push({
      id: b.id, start: b.start, end: b.end, editable: !frozen(b),
      backgroundColor: color(b.list_id), borderColor: b.kind === "meeting" ? "#57534e" : color(b.list_id),
      extendedProps: { blockId: b.id, kind: b.kind, classes },
    });
  }
  return out;
}

// desk sessions split into the parts covered by a block or a ClickUp entry
// and the ones nothing is booked for: [{start, end, booked, session}]
function deskSegments() {
  const out = [];
  const booked = obstacles(null).map(([a, b]) => [a, b]);
  for (const d of state.desk) {
    for (const [s, e] of d.sessions) {
      const S = new Date(s), E = new Date(e);
      const cuts = [S, E];
      for (const [a, b] of booked) for (const t of [a, b]) if (t > S && t < E) cuts.push(t);
      cuts.sort((a, b) => a - b);
      for (let i = 0; i + 1 < cuts.length; i++) {
        const [a, b] = [cuts[i], cuts[i + 1]];
        if (b - a < 1000) continue;
        out.push({ start: a, end: b, session: { start: s, end: e },
          booked: booked.some(([x, y]) => x <= a && b <= y) });
      }
    }
  }
  return out;
}

// times away (sleep, sports) split into the parts a block or a ClickUp entry
// overlaps by at least 15 minutes (clash) and the rest: [{start, end, clash, away}];
// shorter overlaps come from rounding to the half hour and are fine
const CLASH_MIN = 15 * 6e4;
function awaySegments() {
  const out = [];
  const booked = obstacles(null);
  for (const d of state.desk) {
    for (const a of d.away || []) {
      const S = new Date(a.start), E = new Date(a.end);
      const cuts = [S, E];
      for (const [x, y] of booked) for (const t of [x, y]) if (t > S && t < E) cuts.push(t);
      cuts.sort((x, y) => x - y);
      for (let i = 0; i + 1 < cuts.length; i++) {
        const [x, y] = [cuts[i], cuts[i + 1]];
        if (y - x < 1000) continue;
        const hit = booked.find(([p, q]) => p <= x && y <= q);
        out.push({ start: x, end: y, away: a, clash: Boolean(hit) && y - x >= CLASH_MIN });
      }
    }
  }
  return out;
}

const AWAY_LABEL = (a) => a.type.replace(/_/g, " ");
// end of a time away: clipped to the day, so midnight is the day's end
const endHm = (d) => hhmm(d, d.getHours() === 0 && d.getMinutes() === 0);

// the desk sessions as a bar at the left edge of each day, times away on top
function deskEvents() {
  return [
    ...deskSegments().map((g) => ({
      start: g.start, end: g.end, display: "background",
      extendedProps: { desk: g.session, classes: ["desk", g.booked ? "booked" : "unbooked"] },
    })),
    ...awaySegments().map((g) => ({
      start: g.start, end: g.end, display: "background",
      extendedProps: { away: g.away, classes: ["desk", "away", ...(g.clash ? ["clash"] : [])] },
    })),
  ];
}

// stored flags that depend on the blocks; they are recomputed on every change
const LIVE_FLAGS = /^(long day|no project for|desk time without work signals)/;

function liveFlags() {
  const flags = [];
  const day = (t) => new Date(t).toLocaleDateString([], { weekday: "short" });
  const at = (b) => `${day(b.start)} ${hhmm(new Date(b.start))}`;
  const clashes = overlapping().filter((b) => !b.entry_id);
  if (clashes.length) flags.push(`${clashes.length} block(s) overlap another entry: ${clashes.map(at).join(", ")}`);
  const unassigned = state.draft.blocks.filter((b) => !b.list_id || !(b.task_id || b.task));
  if (unassigned.length) {
    flags.push(`${unassigned.length} block(s) without project or task: ${
      unassigned.sort((a, b) => new Date(a.start) - new Date(b.start)).map(at).join(", ")}`);
  }
  for (const d of state.draft.days) {
    const total = state.draft.blocks.filter((b) => dayOf(b) === d.date).reduce((h, b) => h + hours(b), 0);
    const stored = d.flags.filter((f) => !LIVE_FLAGS.test(f) || (!state.desk.length && f.startsWith("desk")));
    const own = total > 10 ? [`long day (${fmtH(total)})`] : [];
    for (const g of deskSegments()) {
      if (!g.booked && isoDate(g.start) === d.date && g.end - g.start >= 18e5) {
        own.push(`desk time not booked ${hhmm(g.start)}–${hhmm(g.end)} (${fmtH((g.end - g.start) / 3.6e6)})`);
      }
    }
    for (const g of awaySegments()) {
      if (g.clash && isoDate(g.start) === d.date) {
        own.push(`${AWAY_LABEL(g.away)} ${hhmm(new Date(g.away.start))}–${endHm(new Date(g.away.end))} ` +
          `(${g.away.source}) is booked ${hhmm(g.start)}–${endHm(g.end)}`);
      }
    }
    flags.push(...[...own, ...stored].map((f) => `${d.date.slice(5)}: ${f}`));
  }
  return flags;
}

// the bar's details: shown while the pointer is on a segment or on the box
// itself; a click keeps the box open until it is closed or you click elsewhere
const pop = { pinned: false, showTimer: null, hideTimer: null, token: 0, cache: new Map() };

function hidePop() {
  clearTimeout(pop.showTimer);
  clearTimeout(pop.hideTimer);
  pop.pinned = false;
  $("desk-pop").hidden = true;
}

function barHover(p, ev) {
  if (pop.pinned) return;
  clearTimeout(pop.hideTimer);
  clearTimeout(pop.showTimer);
  const at = { clientX: ev.clientX, clientY: ev.clientY };
  pop.showTimer = setTimeout(() => showBar(p, at), 150);
}

function barLeave() {
  clearTimeout(pop.showTimer);
  if (!pop.pinned) pop.hideTimer = setTimeout(() => { $("desk-pop").hidden = true; }, 250);
}

function barClick(p, ev) {
  ev.stopPropagation();
  clearTimeout(pop.showTimer);
  clearTimeout(pop.hideTimer);
  showBar(p, ev);
  pop.pinned = true;
}

const showBar = (p, at) => (p.desk ? showDesk(p.desk, at) : showAway(p.away, at));

function placePop(at) {
  const box = $("desk-pop");
  box.hidden = false;
  const r = box.getBoundingClientRect();
  box.style.left = `${Math.min(at.clientX + 12, innerWidth - r.width - 8)}px`;
  box.style.top = `${Math.max(8, Math.min(at.clientY - 20, innerHeight - r.height - 8))}px`;
}

// a time away: what and when, nothing to drill into
function showAway(a, at) {
  pop.token++;
  const S = new Date(a.start), E = new Date(a.end);
  $("desk-title").textContent = "Away";
  $("desk-time").textContent = `${hhmm(S)} – ${endHm(E)} · ${fmtH((E - S) / 3.6e6)}`;
  $("desk-body").innerHTML = `<div class="desk-row"><span>${esc(AWAY_LABEL(a))}</span><span>${esc(a.source)}</span></div>`;
  placePop(at);
}

async function showDesk(sess, at) {
  const token = ++pop.token;
  $("desk-title").textContent = "Desktop activity";
  const S = new Date(sess.start), E = new Date(sess.end);
  const fmt = (sec) => (sec >= 3600 ? `${Math.floor(sec / 3600)}h ${Math.round((sec % 3600) / 60)}m` : `${Math.max(1, Math.round(sec / 60))}m`);
  const total = (E - S) / 1000;
  $("desk-time").textContent = `${hhmm(S)} – ${hhmm(E)} · ${fmt(total)}`;
  const key = `${sess.start}|${sess.end}`;
  $("desk-body").innerHTML = pop.cache.get(key) || '<div class="hint">loading…</div>';
  placePop(at);
  if (pop.cache.has(key)) return;
  let html;
  try {
    const d = await api("GET", `/api/desk/detail?start=${encodeURIComponent(sess.start)}&end=${encodeURIComponent(sess.end)}`);
    const apps = d.apps.filter((a) => a.seconds >= 30);
    html =
      `<div class="desk-row"><span>Active</span><span>${fmt(d.active_seconds)} (${Math.round((100 * d.active_seconds) / total)}%)</span></div>` +
      apps.map((a) => `<details><summary class="desk-row"><span>${esc(a.app)}</span><span>${fmt(a.seconds)}</span></summary>` +
        a.titles.filter((t) => t.seconds >= 30).map((t) =>
          `<div class="desk-row sub"><span>${esc(t.title || "(no title)")}</span><span>${fmt(t.seconds)}</span></div>`).join("") +
        "</details>").join("") || '<div class="hint">no window data</div>';
    pop.cache.set(key, html);
  } catch (e) {
    html = `<div class="hint">${esc(e.message)}</div>`;
  }
  if (token !== pop.token) return; // the pointer moved on meanwhile
  $("desk-body").innerHTML = html;
  placePop(at); // its height changed
}

$("desk-close").addEventListener("click", hidePop);
$("desk-pop").addEventListener("mouseenter", () => clearTimeout(pop.hideTimer));
$("desk-pop").addEventListener("mouseleave", barLeave);
document.addEventListener("mousedown", (e) => {
  if (!$("desk-pop").hidden && !e.target.closest("#desk-pop, .desk")) hidePop();
});

// --- rendering ---------------------------------------------------------------

function render() {
  calendar.removeAllEvents();
  calendar.addEventSource(events());
  // fresh functions make FullCalendar redraw headers and day shading
  calendar.setOption("dayHeaderContent", (arg) => dayHeader(arg.date));
  calendar.setOption("dayHeaderClassNames", (arg) => (isLocked(isoDate(arg.date)) ? ["locked-day"] : []));
  calendar.setOption("dayCellClassNames", (arg) => (isLocked(isoDate(arg.date)) ? ["locked-day"] : []));
  renderSummary();
  renderEditor();
}

function renderSummary() {
  const byProject = new Map();
  const byDay = new Map();
  let total = 0;
  for (const b of state.draft.blocks) {
    const h = hours(b);
    total += h;
    byProject.set(b.list_id, (byProject.get(b.list_id) || 0) + h);
    const day = isoDate(new Date(b.start));
    byDay.set(day, (byDay.get(day) || 0) + h);
  }
  $("week-total").textContent = `· ${fmtH(total)}`;
  $("by-project").innerHTML = [...byProject.entries()]
    .sort((a, b) => b[1] - a[1])
    .map(([l, h]) => `<tr><td><span class="swatch" style="background:${color(l)}"></span>${esc(project(l)?.name || "unassigned")}</td><td class="h">${fmtH(h)}</td></tr>`)
    .join("");
  $("by-day").innerHTML = state.draft.days
    .map((d) => {
      const label = new Date(d.date + "T12:00:00").toLocaleDateString([], { weekday: "short", day: "2-digit", month: "2-digit" });
      const lock = `<button class="lock-btn" data-date="${d.date}" title="${isLocked(d.date) ? "Unlock" : "Lock"} this day">${isLocked(d.date) ? "🔒" : "🔓"}</button>`;
      return `<tr class="${isLocked(d.date) ? "locked-row" : ""}"><td>${lock} ${label}</td><td class="h">${d.off ? "off" : fmtH(byDay.get(d.date) || 0)}</td></tr>`;
    })
    .join("");
  $("ai-summary-box").hidden = !state.draft.ai_summary;
  $("ai-summary").textContent = state.draft.ai_summary || "";
  const flags = liveFlags();
  $("flags").innerHTML = flags.map((f) => `<li>${esc(f)}</li>`).join("") || "<li>none</li>";
}

async function renderEditor() {
  const b = state.selected && block(state.selected);
  $("editor").hidden = !b;
  if (!b) return;
  const s = new Date(b.start), e = new Date(b.end);
  $("ed-time").textContent = `${s.toLocaleDateString([], { weekday: "long", day: "2-digit", month: "2-digit" })}${
    b.entry_id ? " · submitted" : isLocked(dayOf(b)) ? " · day locked 🔒" : ""}`;
  for (const [id, d] of [["ed-start", s], ["ed-end", e]]) {
    const el = $(id);
    if (document.activeElement !== el) { el.value = hhmm(d, id === "ed-end" && d.getDate() !== s.getDate()); el.classList.remove("invalid"); }
    el.disabled = frozen(b);
  }
  $("ed-dur").textContent = fmtH(hours(b));
  const proj = $("ed-project"), inp = $("ed-task");
  if (document.activeElement !== proj) proj.value = b.list_id ? (project(b.list_id)?.name || b.list_id) : "";
  if (document.activeElement !== inp) inp.value = b.task || "";
  for (const el of [proj, inp, $("ed-delete"), $("ed-ai"), $("ed-split")]) el.disabled = frozen(b);
  $("ed-split").disabled ||= hours(b) < 1;
  // a copy of a submitted block is a new draft block, unless its day is locked
  $("ed-duplicate").disabled = isLocked(dayOf(b));
  $("ed-new").hidden = !(b.task && !b.task_id);
  $("ed-new").textContent = `New task "${b.task}" will be created in ${project(b.list_id)?.name || "the chosen list"} on submit.`;
  $("ed-evidence").textContent = [b.ai_reason ? `AI: ${b.ai_reason}` : null, b.title,
    (b.repos || []).length ? `repos: ${b.repos.join(", ")}` : null, b.why]
    .filter(Boolean).join(" · ");
  tasksFor(b.list_id); // warm the cache for the task picker
}

// --- picker ------------------------------------------------------------------

// A text input with an in-page option list. `options(query)` returns
// [{value, label, tag}], `pick(option)` gets the chosen option, or
// {free: text} when the user confirms text that isn't an option.
function makePicker(input, list, options, pick) {
  let items = [], active = -1, typed = false;

  async function open() {
    const q = typed ? input.value.trim().toLowerCase() : "";
    items = (await options(q)).slice(0, 60);
    active = items.length ? 0 : -1;
    list.innerHTML = items.map((o, i) =>
      `<li data-i="${i}" class="${i === active ? "active" : ""}"><span>${esc(o.label)}</span>${o.tag ? `<span class="tag">${esc(o.tag)}</span>` : ""}</li>`).join("");
    list.hidden = !items.length;
  }

  function close() {
    list.hidden = true;
    typed = false;
  }

  function highlight(i) {
    active = i;
    [...list.children].forEach((li, j) => li.classList.toggle("active", j === i));
    list.children[i]?.scrollIntoView({ block: "nearest" });
  }

  function choose(o) {
    close();
    input.blur();
    pick(o);
  }

  input.addEventListener("focus", () => { typed = false; open(); input.select(); });
  input.addEventListener("input", () => { typed = true; open(); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); highlight(Math.min(active + 1, items.length - 1)); }
    else if (e.key === "ArrowUp") { e.preventDefault(); highlight(Math.max(active - 1, 0)); }
    else if (e.key === "Enter") {
      e.preventDefault();
      if (typed && (active < 0 || !items[active].label.toLowerCase().includes(input.value.trim().toLowerCase())))
        choose({ free: input.value.trim() });
      else if (active >= 0) choose(items[active]);
      else choose({ free: input.value.trim() });
    } else if (e.key === "Escape") { close(); input.blur(); render(); }
  });
  // mousedown instead of click so the input's blur doesn't close the list first
  list.addEventListener("mousedown", (e) => {
    const li = e.target.closest("li");
    if (!li) return;
    e.preventDefault();
    choose(items[+li.dataset.i]);
  });
  input.addEventListener("blur", () => {
    if (list.hidden) return;
    const text = input.value.trim();
    const wasTyped = typed;
    close();
    if (wasTyped) pick({ free: text });
    else render();
  });
}

function select(id) {
  state.selected = id;
  render();
}

// --- editor events -------------------------------------------------------

function addProject(listId, name) {
  if (!project(listId)) state.projects.push({ list_id: listId, name, key: null });
}

// --- start / end times -------------------------------------------------------

function hhmm(d, midnight = false) {
  if (midnight) return "24:00"; // block ending at midnight of the next day
  return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
}

// minutes since midnight from "9", "930", "9:30", "09:30" or "24:00"; null if invalid
function parseTime(text) {
  const m = text.trim().match(/^(\d{1,2})(?::?(\d{2}))?$/);
  if (!m) return null;
  const h = +m[1], min = +(m[2] || 0);
  if (min > 59 || h > 24 || (h === 24 && min)) return null;
  return h * 60 + min;
}

// every other entry of the week as [start, end, label]: draft blocks and
// entries already in ClickUp
function obstacles(exceptId) {
  const submitted = new Set(state.draft.blocks.map((b) => b.entry_id).filter(Boolean));
  return [
    ...state.draft.blocks.filter((b) => b.id !== exceptId)
      .map((b) => [new Date(b.start), new Date(b.end), b.task || b.title || "another block"]),
    ...state.existing.filter((e) => !submitted.has(e.id))
      .map((e) => [new Date(e.start), new Date(e.end), `${e.task || "an entry"} in ClickUp`]),
  ];
}

// blocks that overlap any other entry
function overlapping() {
  return state.draft.blocks.filter((b) => {
    const s = new Date(b.start), e = new Date(b.end);
    return obstacles(b.id).some(([os, oe]) => os < e && oe > s);
  });
}

function commitTime(which) {
  const b = block(state.selected);
  const el = $(which === "start" ? "ed-start" : "ed-end");
  if (!b || frozen(b)) return;
  const mins = parseTime(el.value);
  const day = new Date(b.start);
  day.setHours(0, 0, 0, 0);
  const t = mins === null ? null : new Date(day.getTime() + mins * 6e4);
  const start = which === "start" ? t : new Date(b.start);
  const end = which === "end" ? t : new Date(b.end);
  const clash = t && end > start && obstacles(b.id).find(([s, e]) => s < end && e > start);
  if (!t || end <= start || clash) {
    el.classList.add("invalid");
    status(mins === null ? "times are HH:MM, e.g. 9:30 or 1400"
      : end <= start ? "the end has to be after the start"
      : `that would overlap ${clash[2]} (${fmtTime(clash[0])}–${fmtTime(clash[1])})`);
    return;
  }
  el.classList.remove("invalid");
  el.value = hhmm(t, mins === 24 * 60);
  b.start = start.toISOString();
  b.end = end.toISOString();
  changed();
}

for (const which of ["start", "end"]) {
  const el = $(which === "start" ? "ed-start" : "ed-end");
  el.addEventListener("change", () => commitTime(which));
  el.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); commitTime(which); el.select(); }
    if (e.key === "Escape") { el.blur(); render(); }
    if (e.key === "ArrowUp" || e.key === "ArrowDown") {
      e.preventDefault();
      const mins = parseTime(el.value);
      if (mins === null) return;
      // snap to the 30 minute grid, then step
      const step = e.key === "ArrowUp" ? 30 : -30;
      const snapped = mins % 30 ? (step > 0 ? Math.ceil(mins / 30) * 30 : Math.floor(mins / 30) * 30) : mins + step;
      const v = Math.max(0, Math.min(24 * 60, snapped));
      el.value = `${String(Math.floor(v / 60)).padStart(2, "0")}:${String(v % 60).padStart(2, "0")}`;
      commitTime(which);
    }
  });
  el.addEventListener("focus", () => el.select());
}

function setProject(b, listId) {
  if (b.list_id === listId) return render();
  b.list_id = listId;
  b.task_id = null;
  b.task = null;
  b.task_source = null; // project chosen, task still open for the AI
  b.ai_reason = null;
  state.last = { list_id: b.list_id, task_id: null, task: null };
  changed();
}

makePicker($("ed-project"), $("ed-project-list"),
  (q) => [
    { value: "", label: "— let AI pick —" },
    ...state.projects.map((p) => ({ value: p.list_id, label: p.name, tag: p.key ? "" : "history" })),
  ].filter((o) => !q || o.label.toLowerCase().includes(q))
    .concat([{ value: "__other", label: "Other list: paste ID or link…" }]),
  async (o) => {
    const b = block(state.selected);
    if (!b) return;
    let ref = o.free ?? null;
    if (o.value === "__other") {
      ref = await dialog({ title: "Other ClickUp list", body: "Paste the list's ID or a link to it.", input: "e.g. 901234567890", ok: "Use list" });
      if (!ref) return render(); // cancelled: keep the current project
    }
    if (ref === null) return setProject(b, o.value || null);
    if (!ref) return setProject(b, null);
    try {
      const l = await api("GET", `/api/resolve?kind=list&ref=${encodeURIComponent(ref)}`);
      addProject(l.list_id, l.name);
      setProject(b, l.list_id);
    } catch (err) {
      status(`no ClickUp list found for "${ref}"`);
      render();
    }
  });

makePicker($("ed-task"), $("ed-task-list"),
  async (q) => {
    const b = block(state.selected);
    const ts = b ? await tasksFor(b.list_id) : [];
    return ts.filter((t) => !q || t.name.toLowerCase().includes(q))
      .map((t) => ({ value: t.id, label: t.name, tag: t.recent ? "recent" : "" }));
  },
  async (o) => {
    const b = block(state.selected);
    if (!b) return;
    if (!("free" in o)) {
      Object.assign(b, { task_id: o.value, task: o.label, task_source: "user" });
    } else if (!o.free) {
      Object.assign(b, { task_id: null, task: null, task_source: null }); // AI picks
    } else {
      const ref = o.free;
      const match = (await tasksFor(b.list_id)).find((t) => t.name.trim().toLowerCase() === ref.toLowerCase());
      const looksLikeId = /clickup\.com\/t\//.test(ref) || (/^#?[a-z0-9]{6,12}$/.test(ref) && /\d/.test(ref));
      let resolved = null;
      if (!match && looksLikeId) {
        try {
          resolved = await api("GET", `/api/resolve?kind=task&ref=${encodeURIComponent(ref)}`);
        } catch {
          // not a task id after all: keep it as the name of a new task
        }
      }
      if (resolved) {
        addProject(resolved.list_id, resolved.list_name);
        Object.assign(b, { list_id: resolved.list_id, task_id: resolved.id, task: resolved.name });
      } else {
        Object.assign(b, { task_id: match?.id ?? null, task: match?.name ?? ref });
      }
      b.task_source = "user";
    }
    state.last = { list_id: b.list_id, task_id: b.task_id, task: b.task };
    changed();
  });

$("ed-ai").addEventListener("click", () => {
  const b = block(state.selected);
  Object.assign(b, { task: null, task_id: null, task_source: null, ai_reason: null });
  $("ed-task").value = "";
  changed();
});

$("ed-split").addEventListener("click", () => {
  const b = block(state.selected);
  const s = new Date(b.start).getTime(), e = new Date(b.end).getTime();
  const mid = s + Math.round((e - s) / 2 / 18e5) * 18e5; // middle, on the 30 minute grid
  const other = { ...b, id: Math.random().toString(16).slice(2, 14), start: new Date(mid).toISOString() };
  b.end = other.start;
  state.draft.blocks.push(other);
  changed();
});

// a copy in the first free slot of the same length after the block, same day
$("ed-duplicate").addEventListener("click", () => {
  const b = block(state.selected);
  const len = new Date(b.end) - new Date(b.start);
  const midnight = new Date(b.start);
  midnight.setHours(24, 0, 0, 0);
  const taken = obstacles(null);
  for (let s = new Date(b.end).getTime(); s + len <= midnight.getTime(); s += 18e5) {
    const S = new Date(s), E = new Date(s + len);
    if (taken.some(([os, oe]) => os < E && oe > S)) continue;
    const copy = { ...b, id: Math.random().toString(16).slice(2, 14), start: S.toISOString(),
      end: E.toISOString(), entry_id: null, task_source: "user" };
    state.draft.blocks.push(copy);
    state.selected = copy.id;
    changed();
    return;
  }
  status(`no free ${fmtH(len / 3.6e6)} slot left after this block on that day`);
});

async function toggleLock(iso) {
  clearTimeout(saveTimer);
  await save();
  try {
    state.draft = await api("POST", `/api/lock?monday=${state.monday}&date=${iso}&locked=${isLocked(iso) ? 0 : 1}`);
    render();
    status(`${iso} ${isLocked(iso) ? "locked" : "unlocked"}`);
  } catch (e) {
    status(`failed: ${e.message}`);
  }
}

// padlocks live in FullCalendar's headers and the per-day table
document.addEventListener("click", (e) => {
  const btn = e.target.closest(".lock-btn");
  if (!btn) return;
  e.preventDefault();
  e.stopPropagation();
  toggleLock(btn.dataset.date);
}, true);

function deleteSelected() {
  const b = state.selected && block(state.selected);
  if (!b || frozen(b)) return;
  state.draft.blocks = state.draft.blocks.filter((x) => x.id !== b.id);
  state.selected = null;
  changed();
}

$("ed-delete").addEventListener("click", deleteSelected);

document.addEventListener("keydown", (e) => {
  if (["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName)) return;
  if (e.key === "Delete" || e.key === "Backspace") deleteSelected();
  if (e.key === "Escape") { hidePop(); select(null); }
});

// --- week navigation and actions ------------------------------------------

async function load(monday) {
  state.monday = monday;
  state.selected = null;
  $("week-label").textContent = `W${String(isoWeek(monday)).padStart(2, "0")} · ${monday} – ${addDays(monday, 6)}`;
  calendar.gotoDate(monday);
  status("loading…");
  try {
    state.draft = await api("GET", `/api/week?monday=${monday}`);
    state.existing = [];
    state.desk = [];
    hidePop();
    pop.cache.clear();
    render();
    status(state.draft.submitted ? `submitted ${state.draft.submitted.slice(0, 10)}` : "draft");
    api("GET", `/api/existing?monday=${monday}`)
      .then((x) => { if (state.monday === monday) { state.existing = x; render(); } })
      .catch((e) => status(`could not load ClickUp entries: ${e.message}`));
    api("GET", `/api/desk?monday=${monday}`)
      .then((x) => { if (state.monday === monday) { state.desk = x; render(); } })
      .catch(() => {}); // no desktop or Garmin data: no bar
  } catch (e) {
    status(`failed: ${e.message}`);
  }
}

$("prev").addEventListener("click", () => load(addDays(state.monday, -7)));
$("next").addEventListener("click", () => load(addDays(state.monday, 7)));
$("today").addEventListener("click", () => load(mondayOf(new Date())));

// a server action behind the busy overlay, ending in a toast either way
async function serverPass(path, busyMsg, done) {
  clearTimeout(saveTimer);
  await save();
  await busy(busyMsg, async () => {
    try {
      const res = await api("POST", `${path}?monday=${state.monday}`);
      state.draft = res.draft || res;
      if (state.selected && !block(state.selected)) state.selected = null;
      render();
      const msg = done(res);
      status(msg);
      toast(msg, "ok");
    } catch (e) {
      status(`failed: ${e.message}`);
      toast(`Failed: ${e.message}`, "error");
    }
  });
}

$("regenerate").addEventListener("click", async () => {
  const ok = await dialog({
    title: "Regenerate this week?",
    body: "Rebuilds the suggestions from the raw data and discards your edits on all unlocked days. Locked days and submitted entries stay as they are.",
    ok: "Regenerate",
  });
  if (ok) serverPass("/api/regenerate", "rebuilding the week…", () => "week regenerated");
});

$("refresh").addEventListener("click", async () => {
  let job;
  await busy("Collecting new data…", async () => {
    try {
      job = await api("POST", "/api/refresh");
      while (job.state === "running") {
        if (job.total != null) $("busy-text").textContent =
          `Collecting new data… ${job.current ? `(${job.current}, ` : "("}${job.done}/${job.total})`;
        await new Promise((r) => setTimeout(r, 500));
        job = await api("GET", "/api/refresh");
      }
      if (job.state === "error") throw new Error(job.error);
    } catch (e) {
      job = null;
      status(`refresh failed: ${e.message}`);
      toast(`Refresh failed: ${e.message}`, "error");
    }
  });
  if (!job) return;
  const done = job.results.filter((r) => r.state === "done").map((r) => r.name);
  const failed = job.results.filter((r) => r.state === "error");
  status(`collected ${done.join(", ") || "nothing"}`);
  if (failed.length) toast(`Couldn't collect:\n${failed.map((r) => `${r.name}: ${r.error}`).join("\n")}`, "error");
  const ok = await dialog({
    title: "New data collected",
    body: `Collected: ${done.join(", ") || "nothing"}.` +
      (failed.length ? ` Failed: ${failed.map((r) => r.name).join(", ")}.` : "") +
      "\n\nThe week only uses the new data once it is regenerated, which discards your edits on unlocked days.",
    ok: "Regenerate now",
    cancel: "Later",
  });
  if (ok) serverPass("/api/regenerate", "rebuilding the week…", () => "week regenerated");
});

$("tidy").addEventListener("click", () =>
  serverPass("/api/tidy", "tidying…", () => "Merged touching blocks on the same task, split blocks over 5h"));

for (const [id, scope] of [["ai-gaps", "gaps"], ["ai-all", "all"]]) {
  $(id).addEventListener("click", () => {
    const gaps = state.draft.blocks.filter((b) => !frozen(b) && (!b.list_id || !(b.task_id || b.task))).length;
    if (scope === "gaps" && !gaps) return toast("No blocks without project or task.");
    serverPass(`/api/ai/${scope}`,
      scope === "gaps" ? `Asking the model about ${gaps} block(s)…` : "Asking the model for tasks… (takes a few minutes)",
      (res) => `AI assigned ${res.assigned} block(s); blocks you set by hand were kept`);
  });
}

// sign off: every unsubmitted block of the week (then the week is locked),
// or with onlyLocked just those on locked days (the other days stay open)
async function signOff(onlyLocked) {
  const stop = (body) => dialog({ title: "Can't submit yet", body, cancel: null });
  const locked = state.draft.locked_days || [];
  if (onlyLocked && !locked.length) return stop("No day is locked. Lock the days to submit with the padlock in their header.");
  const todo = state.draft.blocks.filter((b) => !b.entry_id && (!onlyLocked || isLocked(dayOf(b))));
  if (!todo.length) {
    return stop(onlyLocked ? "Everything on the locked days is already in ClickUp."
      : "Everything in this week is already in ClickUp.");
  }
  const bad = todo.filter((b) => !b.list_id || !(b.task_id || b.task));
  if (bad.length) return stop(`${bad.length} block(s) still need a project and task.`);
  const clashes = overlapping().filter((b) => !b.entry_id);
  if (clashes.length) return stop(`${clashes.length} block(s) overlap another entry. Fix them (or press Tidy) first.`);
  const byProject = new Map();
  for (const b of todo) byProject.set(b.list_id, (byProject.get(b.list_id) || 0) + hours(b));
  const newTasks = new Set(todo.filter((b) => !b.task_id).map((b) => `${project(b.list_id)?.name}: ${b.task}`));
  const lines = [...byProject.entries()].map(([l, h]) => `  ${project(l)?.name || l}: ${fmtH(h)}`);
  const ok = await dialog({
    title: `Submit W${String(isoWeek(state.monday)).padStart(2, "0")} to ClickUp?`,
    body: `${todo.length} time entries, ${onlyLocked ? daysText(todo) : `${state.monday} – ${addDays(state.monday, 6)}`}:\n\n` +
      lines.join("\n") +
      (newTasks.size ? `\n\nNew tasks to create:\n  ${[...newTasks].join("\n  ")}` : "") +
      (onlyLocked ? "\n\nOnly locked days are submitted; the other days stay open."
        : "\n\nAll days of the week will be locked afterwards."),
    ok: "Submit",
  });
  if (!ok) return;
  clearTimeout(saveTimer);
  await save();
  const monday = state.monday;
  await busy(`Submitting 0/${todo.length} entries to ClickUp…`, async () => {
    try {
      // the server submits in the background; poll its progress
      let job = await api("POST", `/api/submit?monday=${monday}${onlyLocked ? "&scope=locked" : ""}`);
      while (job.state === "running") {
        if (job.total != null) $("busy-text").textContent = `Submitting ${job.done}/${job.total} entries to ClickUp…`;
        await new Promise((r) => setTimeout(r, 400));
        job = await api("GET", `/api/submit?monday=${monday}`);
      }
      if (job.state === "error") throw new Error(job.error);
      const res = job.result;
      state.draft = res.draft;
      render();
      const msg = `Submitted ${res.created} entries${res.new_tasks ? ` and created ${res.new_tasks} task(s)` : ""}.` +
        (onlyLocked ? "" : " Week locked.");
      status(msg);
      toast(msg, "ok");
      load(state.monday);
    } catch (e) {
      status(`submit failed: ${e.message}`);
      toast(`Submit failed: ${e.message}\nEntries created before the error are kept and marked submitted.`, "error");
      state.draft = await api("GET", `/api/week?monday=${state.monday}`);
      render();
    }
  });
}

// "Mon 30.11., Tue 01.12." for the days the blocks are on
function daysText(blocks) {
  return [...new Set(blocks.map(dayOf))].sort().map((d) =>
    new Date(`${d}T12:00`).toLocaleDateString([], { weekday: "short", day: "2-digit", month: "2-digit" })).join(", ");
}

const submitMenu = (open) => {
  $("submit-menu").hidden = !open;
  $("submit-more").setAttribute("aria-expanded", String(open));
};
$("submit").addEventListener("click", () => signOff(false));
$("submit-more").addEventListener("click", (e) => { e.stopPropagation(); submitMenu($("submit-menu").hidden); });
$("submit-locked").addEventListener("click", () => { submitMenu(false); signOff(true); });
document.addEventListener("click", (e) => { if (!e.target.closest(".split")) submitMenu(false); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") submitMenu(false); });

(async function init() {
  state.projects = await api("GET", "/api/projects");
  api("GET", "/api/notes").then((n) => ($("notes").textContent = n.text));
  const params = new URLSearchParams(location.search);
  await load(params.get("week") || addDays(mondayOf(new Date()), -7));
})();
