// korapy /next UI shell: hash router, snapshot poll, freshness line.
//
// The shell draws chrome only: the top bar, the phone tab bar, the
// freshness line and an empty placeholder per view, plus the log
// view over the merged activity feed. Data reaches the DOM as text
// nodes only, never as markup strings. Every age on the page derives
// from the snapshot's own now: a tick counter advances the displayed
// age between polls, so old data reads as old instead of passing for
// current.

import { STAGES } from "./words.js";
import {
  buildAgentPane,
  findAgent,
  renderUnknownPane,
  stopPeek,
  ticketRefOf,
  updateAgentPane,
} from "./agent.js";
import {
  ACTIVITY_CAP,
  ACTIVITY_LIMIT_MAX,
  ACTIVITY_PAGE,
  POLL_MS,
  TOKEN_KEY,
  capActivity,
  loadActivity,
} from "../api.js";

const TICK_MS = 1000;

const VIEWS = [
  { id: "home", title: "Home", hash: "#/" },
  { id: "tickets", title: "Tickets", hash: "#/tickets" },
  { id: "limits", title: "Limits", hash: "#/limits" },
  { id: "log", title: "Log", hash: "#/log" },
];

const PLACEHOLDERS = {
  home: "The home view lands in a later ticket.",
  tickets: "The tickets view lands in a later ticket.",
  limits: "The limits view lands in a later ticket.",
  ticket: "The ticket detail lands in a later ticket.",
};

const state = {
  doc: null,
  snapshotNowS: null,
  ageS: 0,
  offline: false,
  needsToken: false,
};

// The open agent pane: the live refs the polls write into, the id
// they belong to, and the row link that opened it for focus return.
let paneRefs = null;
let paneAgentId = null;
let agentOpener = null;
// The log view over the merged activity feed: newest first, every
// entry tagged with its project. The project filter defaults to all
// (a merged feed, never the old per-project picker); "load older"
// grows logLimit by a page, bounded by the route's own maximum, while
// the rendered feed never holds more than the DOM cap.
const logState = {
  entries: [],
  shipped: [],
  total: 0,
  logLimit: ACTIVITY_PAGE,
  loaded: false,
  failed: false,
};

// The load generation: polls and pager clicks overlap, so a slow
// reply must never overwrite a newer feed. Each load takes the next
// number; only the latest number may write state.
let logLoadSeq = 0;

function textEl(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function parseLogQuery(raw) {
  const query = (raw || "").split("?")[1] || "";
  const params = new URLSearchParams(query);
  const project = params.get("project");
  const kind = params.get("kind");
  return {
    view: "log",
    logProject: project === null || project === "" ? null : project,
    logKind: kind === null || kind === "" ? null : kind,
  };
}

function parseRoute(raw) {
  const hash = (raw || "").split("?")[0];
  if (hash === "" || hash === "#" || hash === "#/") {
    return { view: "home" };
  }
  if (hash === "#/tickets") {
    return { view: "tickets" };
  }
  if (hash === "#/limits") {
    return { view: "limits" };
  }
  if (hash === "#/log") {
    return parseLogQuery(raw);
  }
  if (hash.startsWith("#/t/")) {
    const parts = hash.slice("#/t/".length).split("/");
    if (parts.length === 1 && /^\d+$/.test(parts[0])) {
      return { view: "ticket", repo: null, number: parts[0] };
    }
    if (parts.length === 2 && parts[0] !== "" && /^\d+$/.test(parts[1])) {
      return { view: "ticket", repo: parts[0], number: parts[1] };
    }
  }
  if (hash.startsWith("#/a/")) {
    const id = hash.slice("#/a/".length);
    if (id !== "" && id.indexOf("/") === -1) {
      return { view: "agent", id };
    }
  }
  return { view: "home", notice: "Unknown view. Showing Home instead." };
}

function snapshotNow(header) {
  if (!header || typeof header !== "object") {
    return null;
  }
  if (typeof header.now === "number" && Number.isFinite(header.now)) {
    return header.now;
  }
  if (typeof header.now_iso === "string") {
    const ms = Date.parse(header.now_iso);
    if (Number.isFinite(ms)) {
      return Math.floor(ms / 1000);
    }
  }
  return null;
}

function readToken() {
  try {
    return window.localStorage.getItem(TOKEN_KEY) || null;
  } catch {
    return null;
  }
}

function formatTime(nowS) {
  const date = new Date(nowS * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return pad(date.getHours()) + ":" + pad(date.getMinutes()) + ":" + pad(date.getSeconds());
}

function formatAge(ageS) {
  if (ageS < 60) {
    return ageS + " s";
  }
  const mins = Math.floor(ageS / 60);
  if (mins < 60) {
    return mins + " min";
  }
  const hours = Math.floor(mins / 60);
  if (hours < 48) {
    return hours + " h";
  }
  return Math.floor(hours / 24) + " d";
}

function freshnessText() {
  if (state.snapshotNowS === null) {
    return "data as of --";
  }
  return "data as of " + formatTime(state.snapshotNowS) + ", " + formatAge(state.ageS) + " old";
}

function renderFreshness() {
  document.getElementById("freshness").textContent = freshnessText();
}

function renderOffline() {
  const banner = document.getElementById("banner");
  if (!state.offline) {
    document.documentElement.removeAttribute("data-offline");
    banner.hidden = true;
    banner.textContent = "";
    return;
  }
  document.documentElement.setAttribute("data-offline", "true");
  banner.hidden = false;
  if (state.needsToken) {
    banner.textContent = "This server needs a token. Showing the shell without data.";
  } else if (state.snapshotNowS === null) {
    banner.textContent = "Cannot reach the server; no data yet.";
  } else {
    banner.textContent =
      "Cannot reach the server; showing data from " + formatAge(state.ageS) + " ago.";
  }
}

function renderNav(route) {
  const tab = route.view === "ticket" ? "tickets" : route.view;
  for (const link of document.querySelectorAll("[data-view]")) {
    if (link.getAttribute("data-view") === tab) {
      link.setAttribute("aria-current", "page");
    } else {
      link.removeAttribute("aria-current");
    }
  }
}

function renderNotice(route) {
  const notice = document.getElementById("notice");
  if (route.notice) {
    notice.hidden = false;
    notice.textContent = route.notice;
  } else {
    notice.hidden = true;
    notice.textContent = "";
  }
}

function effectiveNowS() {
  if (state.snapshotNowS === null) {
    return null;
  }
  return state.snapshotNowS + state.ageS;
}

// The agent route: the pane for a listed id, the miss wording for an
// unknown one, a loading card until the first snapshot arrives. A
// snapshot refresh writes the facts in place, so focus never moves;
// only a new id rebuilds the pane and restarts the peek.
function renderAgentRoute(route) {
  document.title = "Agent " + route.id + " - korapy";
  const holder = document.getElementById("view");
  if (state.doc === null) {
    stopPeek();
    paneRefs = null;
    paneAgentId = null;
    holder.replaceChildren();
    const section = document.createElement("section");
    section.className = "card";
    section.setAttribute("aria-label", "Agent");
    const heading = textEl("h1", "Agent");
    heading.className = "visually-hidden";
    section.appendChild(heading);
    section.appendChild(textEl("p", "Loading agent " + route.id + "."));
    holder.appendChild(section);
    return;
  }
  const agent = findAgent(state.doc, route.id);
  if (agent === null) {
    stopPeek();
    paneRefs = null;
    paneAgentId = null;
    renderUnknownPane(holder, route.id);
    return;
  }
  if (paneAgentId !== route.id || paneRefs === null) {
    stopPeek();
    holder.replaceChildren();
    const opener = document.activeElement;
    agentOpener =
      opener instanceof HTMLElement && opener.tagName === "A" ? opener : null;
    paneRefs = buildAgentPane(holder, {
      agent,
      doc: state.doc,
      nowS: effectiveNowS(),
      token: readToken(),
    });
    paneAgentId = route.id;
    return;
  }
  updateAgentPane(paneRefs, { agent, doc: state.doc, nowS: effectiveNowS() });
}

function leaveAgentPane() {
  if (paneRefs !== null) {
    stopPeek();
    paneRefs = null;
    paneAgentId = null;
  }
}

function renderView(route) {
  const titles = {
    home: "Home",
    tickets: "Tickets",
    limits: "Limits",
    log: "Log",
    ticket: "Ticket",
  };
  const title = titles[route.view] || "Home";
  document.title = title + " - korapy";
  const holder = document.getElementById("view");
  holder.replaceChildren();
  const section = document.createElement("section");
  section.className = "card";
  section.setAttribute("aria-label", title);
  if (route.view === "log") {
    renderLogInto(section, route);
    holder.appendChild(section);
    if (!logState.loaded && !logState.failed) {
      refreshLog();
    }
    return;
  }
  const heading = textEl("h1", title);
  heading.className = route.view === "home" ? "visually-hidden" : "card__title";
  section.appendChild(heading);
  if (route.view === "ticket") {
    const named = ticketRefOf(route.repo, route.number);
    const ref = textEl("p", named === null ? "#" + route.number : named);
    ref.className = "ref";
    section.appendChild(ref);
  }
  section.appendChild(textEl("p", PLACEHOLDERS[route.view] || PLACEHOLDERS.home));
  if (route.view === "tickets") {
    const list = document.createElement("ul");
    for (const stage of STAGES) {
      list.appendChild(textEl("li", stage));
    }
    section.appendChild(list);
  }
  holder.appendChild(section);
}

function logHash(project, kind) {
  const params = new URLSearchParams();
  if (project !== null && project !== undefined) {
    params.set("project", project);
  }
  if (kind !== null && kind !== undefined) {
    params.set("kind", kind);
  }
  const query = params.toString();
  return query === "" ? "#/log" : "#/log?" + query;
}

// One entry's clock reading: the short clock off an ISO stamp, or
// the raw stamp when it has no clock to take.
function logTime(row) {
  const at = row && row.at !== null && row.at !== undefined ? String(row.at) : "";
  if (/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}/.test(at)) {
    return at.slice(11, 19);
  }
  return at === "" ? "no time" : at;
}

function logProject(row) {
  const project = row && row.project !== null && row.project !== undefined ? String(row.project) : "";
  return project === "" ? "no project" : project;
}

function logKind(row) {
  const kind = row && row.kind !== null && row.kind !== undefined ? String(row.kind) : "";
  return kind === "" ? "unknown" : kind;
}

// The ticket an entry is about: every journal ref, or the event's
// own ref. Shown with the sheet's ticket style, never as markup.
function logTicket(row) {
  if (row && Array.isArray(row.refs)) {
    const refs = row.refs.map((ref) => String(ref)).filter((ref) => ref !== "");
    if (refs.length > 0) {
      return refs.join(", ");
    }
  }
  if (row && row.ref !== null && row.ref !== undefined && String(row.ref) !== "") {
    return String(row.ref);
  }
  return "no ticket";
}

// The one line an entry is about: the journal text, or the resolved
// event's evidence and state. Empty journal text says so in words.
function logText(row) {
  if (row && row.source === "event") {
    const evidence = row.evidence !== null && row.evidence !== undefined ? String(row.evidence) : "";
    const stateText = row.state !== null && row.state !== undefined ? String(row.state) : "";
    if (evidence !== "" && stateText !== "") {
      return evidence + " (" + stateText + ")";
    }
    if (evidence !== "") {
      return evidence;
    }
    if (stateText !== "") {
      return stateText;
    }
    return "no evidence";
  }
  const text = row && row.text !== null && row.text !== undefined ? String(row.text) : "";
  return text === "" ? "(empty entry)" : text;
}

function sortedNames(values) {
  return [...new Set(values)].sort();
}

// The project filter offers the projects the loaded entries carry,
// so a project missing from the route still appears once it logs.
// The Tickets view uses this same segmented-control shape.
function logProjects(entries) {
  return sortedNames(
    entries.map((row) => (row && typeof row.project === "string" ? row.project : "")),
  ).filter((name) => name !== "");
}

function logKinds(entries) {
  return sortedNames(
    entries.map((row) => (row && typeof row.kind === "string" ? row.kind : "")),
  ).filter((name) => name !== "");
}

function segButton(label, pressed, focusKey, onClick) {
  const button = document.createElement("button");
  button.setAttribute("type", "button");
  button.setAttribute("aria-pressed", pressed ? "true" : "false");
  button.setAttribute("data-log-focus", focusKey);
  button.textContent = label;
  button.addEventListener("click", onClick);
  return button;
}

function logFilterGroup(label, names, selected, focusPrefix, onPick) {
  const block = document.createElement("div");
  const caption = textEl("p", label);
  caption.setAttribute("class", "eyebrow");
  block.appendChild(caption);
  const group = document.createElement("div");
  group.setAttribute("class", "seg");
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", label);
  group.appendChild(
    segButton("All", selected === null, focusPrefix + "-all", () => onPick(null)),
  );
  names.forEach((name, index) => {
    group.appendChild(
      segButton(name, selected === name, focusPrefix + "-" + String(index), () => onPick(name)),
    );
  });
  block.appendChild(group);
  return block;
}

function emptyBlock(title, detail) {
  const box = document.createElement("div");
  box.setAttribute("class", "empty");
  const mark = document.createElement("span");
  mark.setAttribute("class", "empty__mark");
  box.appendChild(mark);
  const heading = textEl("p", title);
  heading.setAttribute("class", "empty__title");
  box.appendChild(heading);
  const small = textEl("p", detail);
  small.setAttribute("class", "small");
  box.appendChild(small);
  return box;
}

function logEntryNode(row) {
  const item = document.createElement("li");
  item.setAttribute("class", "timeline__item");
  const time = document.createElement("time");
  time.textContent = logTime(row);
  item.appendChild(time);
  const dot = document.createElement("span");
  dot.setAttribute("class", "timeline__dot");
  item.appendChild(dot);
  const body = document.createElement("span");
  body.setAttribute("class", "timeline__text");
  const project = document.createElement("span");
  project.setAttribute("class", "chip");
  project.textContent = logProject(row);
  body.appendChild(project);
  body.appendChild(document.createTextNode(" "));
  const kind = document.createElement("span");
  kind.setAttribute("class", "chip");
  kind.textContent = logKind(row);
  body.appendChild(kind);
  body.appendChild(document.createTextNode(" "));
  const ticket = document.createElement("span");
  ticket.setAttribute("class", "ref");
  ticket.textContent = logTicket(row);
  body.appendChild(ticket);
  body.appendChild(document.createTextNode(" "));
  const text = document.createElement("span");
  text.textContent = logText(row);
  body.appendChild(text);
  item.appendChild(body);
  return item;
}

// Shipped tickets carry the sheet's check glyph with its word (never
// colour alone) plus the ticket, its title and its review rounds.
function logShippedCard(shipped) {
  const card = document.createElement("section");
  card.setAttribute("class", "card");
  card.setAttribute("aria-label", "Shipped recently");
  const head = document.createElement("div");
  head.setAttribute("class", "card__head");
  const heading = textEl("h2", "Shipped recently");
  heading.setAttribute("class", "card__title");
  head.appendChild(heading);
  card.appendChild(head);
  const list = document.createElement("ul");
  list.setAttribute("class", "rows");
  for (const row of shipped) {
    const item = document.createElement("li");
    item.setAttribute("class", "row");
    const label = textEl("span", String(row.repo) + "#" + String(row.number));
    label.setAttribute("class", "row__label ref");
    item.appendChild(label);
    const text = document.createElement("span");
    text.setAttribute("class", "row__text");
    const mark = textEl("span", "shipped");
    mark.setAttribute("class", "status");
    mark.setAttribute("data-status", "ok");
    text.appendChild(mark);
    text.appendChild(document.createTextNode(" " + String(row.title)));
    item.appendChild(text);
    const rawRounds = Number(row.rounds);
    const roundsLabel = Number.isFinite(rawRounds)
      ? String(rawRounds) + (rawRounds === 1 ? " round" : " rounds")
      : "no rounds";
    const value = textEl("span", roundsLabel);
    value.setAttribute("class", "row__value");
    item.appendChild(value);
    list.appendChild(item);
  }
  card.appendChild(list);
  return card;
}

function renderLogInto(section, route) {
  const active = document.activeElement;
  const focusKey =
    active !== null && active !== undefined && typeof active.getAttribute === "function"
      ? active.getAttribute("data-log-focus")
      : null;
  section.replaceChildren();
  const head = document.createElement("div");
  head.setAttribute("class", "card__head");
  const heading = textEl("h1", "Log");
  heading.setAttribute("class", "card__title");
  head.appendChild(heading);
  section.appendChild(head);
  const sub = textEl("p", "What happened, merged across projects, newest first.");
  sub.setAttribute("class", "card__sub");
  section.appendChild(sub);
  const body = document.createElement("div");
  body.setAttribute("class", "card__body");
  section.appendChild(body);
  if (!logState.loaded && !logState.failed) {
    const loading = document.createElement("div");
    loading.setAttribute("class", "skeleton-stack");
    loading.setAttribute("aria-busy", "true");
    loading.setAttribute("aria-label", "Loading");
    for (const cls of ["skeleton skeleton--title", "skeleton skeleton--line", "skeleton skeleton--short"]) {
      const bar = document.createElement("span");
      bar.setAttribute("class", cls);
      loading.appendChild(bar);
    }
    body.appendChild(loading);
    return;
  }
  if (logState.failed && !logState.loaded) {
    body.appendChild(textEl("p", "Cannot load the log right now; the next poll retries."));
    return;
  }
  const projects = logProjects(logState.entries);
  body.appendChild(
    logFilterGroup("Project", projects, route.logProject || null, "project", (name) => {
      window.location.hash = logHash(name, route.logKind || null);
    }),
  );
  if (route.logProject !== null && route.logProject !== undefined && !projects.includes(route.logProject)) {
    body.appendChild(textEl("p", "Unknown project " + route.logProject + "."));
  } else {
    const inProject = logState.entries.filter(
      (row) => route.logProject === null || route.logProject === undefined || logProject(row) === route.logProject,
    );
    body.appendChild(
      logFilterGroup("Kind", logKinds(inProject), route.logKind || null, "kind", (name) => {
        window.location.hash = logHash(route.logProject || null, name);
      }),
    );
    const shown = inProject.filter(
      (row) => route.logKind === null || route.logKind === undefined || logKind(row) === route.logKind,
    );
    // Window after filtering: a narrow filter over a wide fetched
    // window stays under the DOM cap while older matches beyond the
    // newest window stay reachable through the pager.
    const windowed = capActivity(shown);
    if (logState.total === 0) {
      body.appendChild(emptyBlock("No log entries yet.", "Logged activity will appear here."));
    } else if (shown.length === 0) {
      body.appendChild(
        emptyBlock("No entries match these filters.", "Try another project or kind."),
      );
    } else {
      const list = document.createElement("ol");
      list.setAttribute("class", "timeline");
      list.setAttribute("aria-label", "Log entries");
      for (const row of windowed) {
        list.appendChild(logEntryNode(row));
      }
      body.appendChild(list);
    }
    const foot = document.createElement("div");
    foot.setAttribute("class", "card__foot");
    const filtersActive =
      (route.logProject !== null && route.logProject !== undefined) ||
      (route.logKind !== null && route.logKind !== undefined);
    const matchCount = filtersActive ? shown.length : logState.total;
    foot.appendChild(
      textEl("p", "Showing " + String(windowed.length) + " of " + String(matchCount) + "."),
    );
    if (
      logState.logLimit < logState.total &&
      logState.logLimit < ACTIVITY_LIMIT_MAX &&
      windowed.length < ACTIVITY_CAP
    ) {
      const older = document.createElement("button");
      older.setAttribute("type", "button");
      older.setAttribute("class", "btn");
      older.setAttribute("data-log-focus", "older");
      older.textContent = "load older";
      older.addEventListener("click", () => {
        logState.logLimit = Math.min(logState.logLimit + ACTIVITY_PAGE, ACTIVITY_LIMIT_MAX);
        refreshLog();
      });
      foot.appendChild(older);
    } else if (windowed.length >= ACTIVITY_CAP && logState.logLimit < logState.total) {
      foot.appendChild(
        textEl(
          "p",
          "Showing the newest " +
            String(ACTIVITY_CAP) +
            " entries; narrow the filters to see older ones.",
        ),
      );
    }
    section.appendChild(foot);
  }
  if (
    (route.logProject === null || route.logProject === undefined) &&
    logState.shipped.length > 0
  ) {
    section.appendChild(logShippedCard(logState.shipped));
  }
  if (focusKey !== null && focusKey !== undefined) {
    const again = section.querySelector('[data-log-focus="' + focusKey + '"]');
    if (again !== null) {
      again.focus({ preventScroll: true });
    }
  }
}

async function refreshLog() {
  const token = readToken();
  const limit = Math.min(logState.logLimit, ACTIVITY_LIMIT_MAX);
  const seq = ++logLoadSeq;
  let reply;
  try {
    reply = await loadActivity(token, { limit });
  } catch {
    reply = { status: 0, data: null };
  }
  if (seq !== logLoadSeq) {
    return;
  }
  if (reply.status === 401) {
    markOffline(true);
    return;
  }
  if (reply.status !== 200 || !reply.data || !Array.isArray(reply.data.entries)) {
    logState.failed = true;
    if (parseRoute(window.location.hash).view === "log") {
      render();
    }
    return;
  }
  // Keep the whole fetched window (the route bounds it): the DOM
  // cap applies at render, after the project and kind filters, so a
  // narrow filter keeps paging into older matches.
  logState.entries = reply.data.entries.slice(0, ACTIVITY_LIMIT_MAX);
  logState.shipped = Array.isArray(reply.data.shipped) ? reply.data.shipped : [];
  logState.total =
    typeof reply.data.total === "number" ? reply.data.total : logState.entries.length;
  logState.loaded = true;
  logState.failed = false;
  if (parseRoute(window.location.hash).view === "log") {
    render();
  }
}

function markOffline(needsToken) {
  state.offline = true;
  state.needsToken = needsToken;
  renderFreshness();
  renderOffline();
}

async function poll() {
  let res;
  try {
    const headers = {};
    const token = readToken();
    if (token) {
      headers["Authorization"] = "Bearer " + token;
    }
    res = await fetch("/v1/snapshot", { headers });
  } catch {
    markOffline(false);
    return;
  }
  if (res.status === 401) {
    markOffline(true);
    return;
  }
  if (!res.ok) {
    markOffline(false);
    return;
  }
  let doc;
  try {
    doc = await res.json();
  } catch {
    markOffline(false);
    return;
  }
  const nowS = snapshotNow(doc ? doc.fleet_header : null);
  if (nowS === null) {
    markOffline(false);
    return;
  }
  state.doc = doc;
  state.snapshotNowS = nowS;
  state.ageS = 0;
  state.offline = false;
  state.needsToken = false;
  renderFreshness();
  renderOffline();
  if (parseRoute(window.location.hash).view === "agent") {
    renderAgentRoute(parseRoute(window.location.hash));
  }
  if (
    parseRoute(window.location.hash).view === "log" &&
    (logState.loaded || logState.failed)
  ) {
    refreshLog();
  }
}

function tick() {
  if (state.snapshotNowS === null) {
    return;
  }
  state.ageS += 1;
  renderFreshness();
  if (state.offline) {
    renderOffline();
  }
  if (parseRoute(window.location.hash).view === "agent" && paneRefs !== null) {
    renderAgentRoute(parseRoute(window.location.hash));
  }
}

function render() {
  const route = parseRoute(window.location.hash);
  renderNav(route);
  renderNotice(route);
  if (route.view === "agent") {
    renderAgentRoute(route);
  } else {
    leaveAgentPane();
    renderView(route);
  }
  renderFreshness();
  renderOffline();
}

// Escape closes the agent pane and returns focus to the row link
// that opened it. Polling never moves focus; only this hand press
// does, back to where the hand was.
window.addEventListener("keydown", (event) => {
  if (event.key !== "Escape") {
    return;
  }
  if (event.target instanceof HTMLElement && (event.target.tagName === "INPUT" || event.target.tagName === "TEXTAREA")) {
    return;
  }
  if (parseRoute(window.location.hash).view !== "agent") {
    return;
  }
  event.preventDefault();
  const opener = agentOpener;
  agentOpener = null;
  window.location.hash = "#/";
  if (opener !== null && opener.isConnected) {
    opener.focus();
  }
});

window.addEventListener("hashchange", render);
render();
poll();
window.setInterval(poll, POLL_MS);
window.setInterval(tick, TICK_MS);
