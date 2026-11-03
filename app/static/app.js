"use strict";

const PALETTE = ["#93c5fd", "#fca5a5", "#86efac", "#fcd34d", "#c4b5fd", "#f9a8d4", "#5eead4", "#fdba74"];
const UNASSIGNED = "#e7e5e4";

const state = {
  monday: null,       // "YYYY-MM-DD"
  draft: null,
  existing: [],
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

async function save() {
  try {
    const monday = state.monday;
    const d = await api("PUT", `/api/week?monday=${monday}`, { blocks: state.draft.blocks });
    if (monday === state.monday) state.draft.updated = d.updated;
    status("saved");
  } catch (e) {
    status(`save failed: ${e.message}`);
  }
}

// --- calendar --------------------------------------------------------------

const calendar = new FullCalendar.Calendar($("calendar"), {
  initialView: "timeGridWeek",
  headerToolbar: false,
  firstDay: 1,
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
  editable: true,
  selectable: true,
  selectMirror: true,
  eventOverlap: true,
  dayHeaderContent: (arg) => dayHeader(arg.date),
  eventContent: (arg) => eventContent(arg.event),
  eventClassNames: (arg) => arg.event.extendedProps.classes || [],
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
      list_id: last.list_id ?? state.projects[0]?.list_id ?? null,
      task_id: last.task_id ?? null,
      task: last.task ?? null,
      repos: [],
      why: "added by hand",
      clickup_id: null,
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
  if (meta?.off) return { html: `${label}<span class="day-off">off</span>` };
  const tot = (state.draft?.blocks || [])
    .filter((b) => isoDate(new Date(b.start)) === iso)
    .reduce((s, b) => s + hours(b), 0);
  return { html: `${label}<span class="day-total">${fmtH(tot)}</span>` };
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
  const submitted = new Set(state.draft.blocks.map((b) => b.clickup_id).filter(Boolean));
  for (const d of state.draft.days) {
    if (d.off) out.push({ start: d.date, allDay: true, title: d.off, display: "background", color: "#fca5a5" });
    for (const [s, e] of d.activity || []) {
      out.push({ start: s, end: e, display: "background", color: getComputedStyle(document.documentElement).getPropertyValue("--activity") });
    }
  }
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
    if (b.clickup_id) classes.push("submitted");
    out.push({
      id: b.id, start: b.start, end: b.end, editable: !b.clickup_id,
      backgroundColor: color(b.list_id), borderColor: b.kind === "meeting" ? "#57534e" : color(b.list_id),
      extendedProps: { blockId: b.id, kind: b.kind, classes },
    });
  }
  return out;
}

// --- rendering ---------------------------------------------------------------

function render() {
  calendar.removeAllEvents();
  calendar.addEventSource(events());
  calendar.setOption("dayHeaderContent", (arg) => dayHeader(arg.date));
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
      return `<tr><td>${label}</td><td class="h">${d.off ? "off" : fmtH(byDay.get(d.date) || 0)}</td></tr>`;
    })
    .join("");
  $("ai-summary-box").hidden = !state.draft.ai_summary;
  $("ai-summary").textContent = state.draft.ai_summary || "";
  const flags = state.draft.days.flatMap((d) => d.flags.map((f) => `${d.date.slice(5)}: ${f}`));
  const unassigned = state.draft.blocks.filter((b) => !b.list_id || !(b.task_id || b.task)).length;
  if (unassigned) flags.unshift(`${unassigned} block(s) without project or task`);
  $("flags").innerHTML = flags.map((f) => `<li>${esc(f)}</li>`).join("") || "<li>none</li>";
}

async function renderEditor() {
  const b = state.selected && block(state.selected);
  $("editor").hidden = !b;
  if (!b) return;
  const s = new Date(b.start), e = new Date(b.end);
  $("ed-time").textContent = `${s.toLocaleDateString([], { weekday: "short", day: "2-digit", month: "2-digit" })} ${fmtTime(s)}–${fmtTime(e)} (${fmtH(hours(b))})${b.clickup_id ? " · submitted" : ""}`;
  const sel = $("ed-project");
  sel.innerHTML = `<option value="">— no project —</option>` +
    state.projects.map((p) => `<option value="${p.list_id}">${esc(p.name)}</option>`).join("");
  sel.value = b.list_id || "";
  if (b.list_id && !project(b.list_id)) {
    sel.insertAdjacentHTML("beforeend", `<option value="${b.list_id}">${b.list_id}</option>`);
    sel.value = b.list_id;
  }
  const inp = $("ed-task");
  if (document.activeElement !== inp) inp.value = b.task || "";
  for (const el of [sel, inp, $("ed-delete")]) el.disabled = !!b.clickup_id;
  $("ed-new").hidden = !(b.task && !b.task_id);
  $("ed-evidence").textContent = [b.ai_reason ? `AI: ${b.ai_reason}` : null, b.title,
    (b.repos || []).length ? `repos: ${b.repos.join(", ")}` : null, b.why]
    .filter(Boolean).join(" · ");
  const ts = await tasksFor(b.list_id);
  if (state.selected !== b.id) return;
  $("ed-tasks").innerHTML = ts.map((t) => `<option value="${esc(t.name)}">${t.recent ? "recent" : ""}</option>`).join("");
}

function select(id) {
  state.selected = id;
  render();
}

// --- editor events -------------------------------------------------------

$("ed-project").addEventListener("change", (e) => {
  const b = block(state.selected);
  b.list_id = e.target.value || null;
  b.task_id = null;
  b.task = null;
  b.task_source = "user";
  $("ed-task").value = "";
  state.last = { list_id: b.list_id, task_id: null, task: null };
  changed();
});

$("ed-task").addEventListener("input", async (e) => {
  const b = block(state.selected);
  const name = e.target.value.trim();
  const match = (await tasksFor(b.list_id)).find((t) => t.name.trim().toLowerCase() === name.toLowerCase());
  b.task = match ? match.name : name || null;
  b.task_id = match ? match.id : null;
  b.task_source = "user";
  state.last = { list_id: b.list_id, task_id: b.task_id, task: b.task };
  changed();
});

function deleteSelected() {
  const b = state.selected && block(state.selected);
  if (!b || b.clickup_id) return;
  state.draft.blocks = state.draft.blocks.filter((x) => x.id !== b.id);
  state.selected = null;
  changed();
}

$("ed-delete").addEventListener("click", deleteSelected);

document.addEventListener("keydown", (e) => {
  if (["INPUT", "SELECT", "TEXTAREA"].includes(document.activeElement.tagName)) return;
  if (e.key === "Delete" || e.key === "Backspace") deleteSelected();
  if (e.key === "Escape") select(null);
});

// --- week navigation and actions ------------------------------------------

async function load(monday) {
  state.monday = monday;
  state.selected = null;
  $("week-label").textContent = `${monday} – ${addDays(monday, 6)}`;
  calendar.gotoDate(monday);
  status("loading…");
  try {
    state.draft = await api("GET", `/api/week?monday=${monday}`);
    state.existing = [];
    render();
    status(state.draft.submitted ? `submitted ${state.draft.submitted.slice(0, 10)}` : "draft");
    api("GET", `/api/existing?monday=${monday}`)
      .then((x) => { if (state.monday === monday) { state.existing = x; render(); } })
      .catch((e) => status(`could not load ClickUp entries: ${e.message}`));
  } catch (e) {
    status(`failed: ${e.message}`);
  }
}

$("prev").addEventListener("click", () => load(addDays(state.monday, -7)));
$("next").addEventListener("click", () => load(addDays(state.monday, 7)));
$("today").addEventListener("click", () => load(mondayOf(new Date())));

$("regenerate").addEventListener("click", async () => {
  if (!confirm("Discard your edits for this week and rebuild the suggestions from the raw data?")) return;
  try {
    state.draft = await api("POST", `/api/regenerate?monday=${state.monday}`);
    state.selected = null;
    render();
    status("regenerated");
  } catch (e) {
    status(`failed: ${e.message}`);
  }
});

$("ai").addEventListener("click", async () => {
  clearTimeout(saveTimer);
  await save();
  const btn = $("ai");
  btn.disabled = true;
  status("asking the model for tasks… (takes a few minutes)");
  try {
    const res = await api("POST", `/api/ai?monday=${state.monday}`);
    state.draft = res.draft;
    for (const b of state.draft.blocks) if (b.list_id) delete state.tasks[b.list_id];
    render();
    status(`AI assigned tasks to ${res.assigned} block(s); blocks you edited by hand were kept`);
  } catch (e) {
    status(`AI step failed: ${e.message}`);
  } finally {
    btn.disabled = false;
  }
});

$("submit").addEventListener("click", async () => {
  const todo = state.draft.blocks.filter((b) => !b.clickup_id);
  if (!todo.length) return alert("Nothing to submit.");
  const bad = todo.filter((b) => !b.list_id || !(b.task_id || b.task));
  if (bad.length) return alert(`${bad.length} block(s) still need a project and task.`);
  const byProject = new Map();
  for (const b of todo) byProject.set(b.list_id, (byProject.get(b.list_id) || 0) + hours(b));
  const newTasks = new Set(todo.filter((b) => !b.task_id).map((b) => `${project(b.list_id)?.name}: ${b.task}`));
  const lines = [...byProject.entries()].map(([l, h]) => `  ${project(l)?.name || l}: ${fmtH(h)}`);
  const msg = `Create ${todo.length} time entries in ClickUp for ${state.monday} – ${addDays(state.monday, 6)}?\n\n` +
    lines.join("\n") +
    (newTasks.size ? `\n\nNew tasks to create:\n  ${[...newTasks].join("\n  ")}` : "");
  if (!confirm(msg)) return;
  clearTimeout(saveTimer);
  await save();
  status("submitting…");
  try {
    const res = await api("POST", `/api/submit?monday=${state.monday}`);
    state.draft = res.draft;
    render();
    status(`submitted ${res.created} entries, created ${res.new_tasks} task(s)`);
    load(state.monday);
  } catch (e) {
    status(`submit failed: ${e.message}`);
    state.draft = await api("GET", `/api/week?monday=${state.monday}`);
    render();
  }
});

(async function init() {
  state.projects = await api("GET", "/api/projects");
  api("GET", "/api/notes").then((n) => ($("notes").textContent = n.text));
  const params = new URLSearchParams(location.search);
  await load(params.get("week") || addDays(mondayOf(new Date()), -7));
})();
