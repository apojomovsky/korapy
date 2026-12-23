// korapy /next UI shell: hash router, snapshot poll, freshness line.
//
// The shell draws chrome only: the top bar, the phone tab bar, the
// freshness line, the Tickets view (lanes plus the ticket detail)
// and the log view over the merged activity feed. Every other view
// keeps an empty placeholder until its ticket lands. Data reaches the
// DOM as text nodes only, never as markup strings. Every age on the
// page derives from the snapshot's own now: a tick counter advances
// the displayed age between polls, so old data reads as old instead
// of passing for current. A poll never steals focus: while focus sits
// inside the view the refresh waits for it to leave.

import { PROJECT_MODES, STAGES, STUCK_AFTER_S } from "./words.js";
import {
  buildAgentPane,
  findAgent,
  formatSpan,
  renderUnknownPane,
  rowStatus,
  stampAgo,
  stopPeek,
  ticketHash,
  ticketRefOf,
  updateAgentPane,
} from "./agent.js";
import { renderHome } from "./home.js";
import {
  ACTIVITY_CAP,
  ACTIVITY_LIMIT_MAX,
  ACTIVITY_PAGE,
  TOKEN_KEY,
  capActivity,
  forgetToken,
  isErrorSection,
  loadActivity,
  loadVersion,
  nextDelay,
  saveToken,
} from "../api.js";
import {
  canonicalJson,
  formatBytes,
  formatClock as formatLimitClock,
  formatCountdown,
  parseEpoch,
  parseIso,
  stripVolatile,
} from "../fmt.js";

const TICK_MS = 1000;

// The SVG namespace for meters and ticks. It names the XML dialect
// for element creation only; no request ever uses it.
const SVG_NS = "http://www.w3.org/2000/svg";

const VIEWS = [
  { id: "home", title: "Home", hash: "#/" },
  { id: "tickets", title: "Tickets", hash: "#/tickets" },
  { id: "limits", title: "Limits", hash: "#/limits" },
  { id: "log", title: "Log", hash: "#/log" },
];

const PLACEHOLDERS = {
  home: "The home view lands in a later ticket.",
  tickets: "The tickets view lands in a later ticket.",
  ticket: "The ticket detail lands in a later ticket.",
};

// Every shortcut the shell handles, in one table. The help overlay
// text and the keydown handler below both read this list: a key that
// is handled is always documented, and a documented key is always
// handled. Combos name the key value the handler matches on, except
// "Esc", which matches the "Escape" key value. Entries with `go`
// navigate; the rest dispatch by combo in the handler.
export const KEYS = [
  { combo: "g h", help: "Home", go: "#/" },
  { combo: "g t", help: "Tickets", go: "#/tickets" },
  { combo: "g l", help: "Limits", go: "#/limits" },
  { combo: "g o", help: "Log", go: "#/log" },
  { combo: "j", help: "Move the selection to the next row" },
  { combo: "k", help: "Move the selection to the previous row" },
  { combo: "Enter", help: "Open the selection" },
  { combo: "p", help: "Open or close the peek of the selected agent" },
  { combo: "n", help: "Jump to the first Needs you item" },
  { combo: "/", help: "Filter the current view's list by text" },
  { combo: ":", help: "Go to a ticket, agent or view" },
  { combo: "Esc", help: "Close the pane, palette or help" },
  { combo: "?", help: "This help" },
];

function keyEntry(combo) {
  return KEYS.find((entry) => entry.combo === combo) || null;
}

// The key value as a combo: "Escape" reads "Esc" like the table,
// a pending "g" prefixes its follower, everything else is itself.
function shortcutFor(event, pendingG) {
  if (event.key === "Escape") {
    return "Esc";
  }
  if (pendingG && event.key.length === 1) {
    return "g " + event.key;
  }
  return event.key;
}

const STAGE_LABELS = {
  queued: "Queued",
  blocked: "Blocked",
  working: "Working",
  "in review": "In review",
  fixing: "Fixing",
  shipping: "Shipping",
  merged: "Merged today",
};

const TIMELINE_TONES = {
  action: "run",
  done: "ok",
  incident: "warn",
  "held-merge": "warn",
  followup: "warn",
};

const state = {
  doc: null,
  snapshotNowS: null,
  ageS: 0,
  offline: false,
  needsToken: false,
  focusInside: false,
  activity: { key: null, status: "idle", entries: [], seq: 0 },
  folded: new Set(),
  homePrint: null,
};

// The open agent pane: the live refs the polls write into and the id
// they belong to. Escape returns focus by id, never by node: the old
// view is destroyed on navigation, so a stored node is always detached.
// The id is re-queried as a row link carrying data-agent-id in the
// fresh view (a no-op until the home and tickets views list rows).
let paneRefs = null;
let paneAgentId = null;
let agentOpenerId = null;
// The Escape handoff: the key press stores the pane's id here and
// navigates home; the home render below hands focus to the row link.
let pendingAgentFocus = null;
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

// The timeline generation: revisiting a ticket restarts its fetch,
// so two fetches for one key can overlap (A, then B, then back to
// A starts a second A fetch while the first is still in flight).
// Each fetch takes the next number; only the latest may write, so
// the stale first answer never overwrites the fresh one.
let timelineSeq = 0;

function textEl(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function linkEl(text, href) {
  const node = document.createElement("a");
  node.setAttribute("href", href);
  node.textContent = text;
  return node;
}

function statusEl(word, status) {
  const node = document.createElement("span");
  node.className = "status";
  node.setAttribute("data-status", status);
  node.textContent = word;
  return node;
}

// The one hash-query reader: every route parses its `?` pairs here,
// so a repeated key resolves the same way on every view (first wins).
function hashQuery(raw) {
  const query = {};
  const at = (raw || "").indexOf("?");
  if (at === -1) {
    return query;
  }
  for (const part of raw.slice(at + 1).split("&")) {
    if (!part) {
      continue;
    }
    const eq = part.indexOf("=");
    const name = decodeURIComponent(eq === -1 ? part : part.slice(0, eq));
    const value = eq === -1 ? "" : decodeURIComponent(part.slice(eq + 1));
    if (name && !(name in query)) {
      query[name] = value;
    }
  }
  return query;
}

function queryParam(query, name) {
  const value = query[name];
  return value === undefined || value === "" ? null : value;
}

function parseLogQuery(raw) {
  const query = hashQuery(raw);
  return {
    view: "log",
    logProject: queryParam(query, "project"),
    logKind: queryParam(query, "kind"),
  };
}

// One id segment off the hash (an agent id, a ticket's repo): the
// link builders encode it, so the router decodes it back. A
// hand-typed hash no encoder ever wrote keeps its raw slice instead
// of missing its view.
function decodeSegment(raw) {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

function parseRoute(raw) {
  const query = hashQuery(raw);
  const hash = (raw || "").split("?")[0];
  if (hash === "" || hash === "#" || hash === "#/") {
    return { view: "home" };
  }
  if (hash === "#needs" || hash === "#running" || hash === "#ended") {
    return { view: "home" };
  }
  if (hash === "#/tickets") {
    return { view: "tickets", project: queryParam(query, "project") };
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
      return { view: "ticket", repo: null, number: parts[0], project: queryParam(query, "project") };
    }
    if (parts.length === 2 && parts[0] !== "" && /^\d+$/.test(parts[1])) {
      return { view: "ticket", repo: decodeSegment(parts[0]), number: parts[1], project: queryParam(query, "project") };
    }
  }
  if (hash.startsWith("#/a/")) {
    const raw = hash.slice("#/a/".length);
    if (raw !== "" && raw.indexOf("/") === -1) {
      return { view: "agent", id: decodeSegment(raw) };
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

// A page-only token for browsers that refuse storage (private
// mode): readToken prefers it, so a verified token still polls
// until the reload. Forget clears it beside the stored copy.
let memoryToken = null;

function readToken() {
  if (memoryToken !== null) {
    return memoryToken;
  }
  try {
    return window.localStorage.getItem(TOKEN_KEY) || null;
  } catch {
    return null;
  }
}

// The token panel: unhidden on 401 and on the Token button, hidden
// on the first good poll. It never moves focus itself: a poll that
// opens it while the reader types elsewhere would steal the page.
function showToken(message) {
  document.getElementById("token").hidden = false;
  const msg = document.getElementById("token-msg");
  msg.textContent = "";
  if (message) {
    msg.appendChild(document.createTextNode(message));
  }
}

function hideToken() {
  document.getElementById("token").hidden = true;
  document.getElementById("token-msg").textContent = "";
}

function bindToken() {
  const save = document.getElementById("token-save");
  const forget = document.getElementById("token-forget");
  const input = document.getElementById("token-input");
  save.addEventListener("click", async () => {
    const value = input.value.trim();
    if (!value) {
      showToken("Paste a token first.");
      return;
    }
    let reply = null;
    try {
      reply = await loadVersion(value);
    } catch {
      reply = null;
    }
    if (reply && reply.status === 200) {
      const kept = saveToken(value);
      if (!kept) {
        memoryToken = value;
      } else {
        memoryToken = null;
      }
      input.value = "";
      hideToken();
      await pollTick();
      if (!kept) {
        showToken(
          "This device cannot keep this token, so it works for this page only. Paste it again after a reload.",
        );
      }
    } else if (reply && reply.status === 401) {
      showToken("Wrong token: this server answered 401.");
    } else {
      showToken("Cannot reach the API. Showing nothing yet.");
    }
  });
  forget.addEventListener("click", () => {
    // A private-mode browser can refuse the remove: reloading then
    // would resurrect the token through readToken, so a failed
    // forget says so on screen instead of reloading.
    memoryToken = null;
    if (forgetToken()) {
      input.value = "";
      window.location.reload();
    } else {
      showToken(
        "This device cannot forget this token, so it stays saved here. Clear this site's storage by hand to remove it.",
      );
    }
  });
  document.getElementById("token-btn").addEventListener("click", () => {
    const panel = document.getElementById("token");
    if (panel.hidden) {
      showToken(null);
    } else {
      hideToken();
    }
  });
}

function formatTime(nowS) {
  const date = new Date(nowS * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return (
    pad(date.getUTCHours()) + ":" + pad(date.getUTCMinutes()) + ":" + pad(date.getUTCSeconds())
  );
}

// An optional epoch-seconds stamp as a stage age in words, or null
// when the stamp is missing: the words come from agent.js formatSpan,
// so this only decides whether there is an age to show.
function stageAge(nowS, stamp) {
  if (typeof nowS !== "number" || !Number.isFinite(nowS)) {
    return null;
  }
  if (typeof stamp !== "number" || !Number.isFinite(stamp)) {
    return null;
  }
  return formatSpan(Math.max(0, Math.floor(nowS - stamp)));
}

function renderFreshness() {
  // The clock time is bold, as the mockups draw it (`.freshness b`):
  // text nodes only, so the shipped content-security-policy holds.
  // The clock is UTC so every timezone reads the same fixture time.
  const node = document.getElementById("freshness");
  node.replaceChildren();
  if (state.snapshotNowS === null) {
    node.textContent = "data as of --";
    return;
  }
  node.appendChild(document.createTextNode("data as of "));
  const time = document.createElement("b");
  time.textContent = formatTime(state.snapshotNowS) + " UTC";
  node.appendChild(time);
  node.appendChild(document.createTextNode(", " + formatSpan(state.ageS) + " old"));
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
    // A 401 after good polls leaves the last snapshot on screen,
    // so the banner names its age instead of reading as no data.
    if (state.snapshotNowS === null) {
      banner.textContent = "This server needs a token. Choose Token to paste it.";
    } else {
      banner.textContent =
        "This server needs a token. Showing data from " +
        formatSpan(state.ageS) +
        " ago; choose Token to refresh.";
    }
  } else if (state.snapshotNowS === null) {
    banner.textContent = "Cannot reach the server; no data yet.";
  } else {
    banner.textContent =
      "Cannot reach the server; showing data from " + formatSpan(state.ageS) + " ago.";
  }
}

// The last main tab, kept marked while the agent pane is open: the
// agent route has no tab of its own, so it borrows this one. Home is
// the default for a direct load on #/a/<id> with no prior tab.
let lastNavTab = "home";

function renderNav(route) {
  let tab;
  if (route.view === "ticket") {
    tab = "tickets";
    lastNavTab = tab;
  } else if (route.view === "agent") {
    tab = lastNavTab;
  } else {
    tab = route.view;
    lastNavTab = tab;
  }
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
    agentOpenerId = null;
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
    agentOpenerId = null;
    renderUnknownPane(holder, route.id);
    return;
  }
  if (paneAgentId !== route.id || paneRefs === null) {
    stopPeek();
    holder.replaceChildren();
    agentOpenerId = route.id;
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
  agentOpenerId = null;
}

function sectionList(doc, name) {
  if (!doc || typeof doc !== "object") {
    return [];
  }
  const section = doc[name];
  return Array.isArray(section) ? section : [];
}

function ticketsOf(doc) {
  return sectionList(doc, "tickets").filter((row) => row && typeof row === "object");
}

function agentsOf(doc) {
  return sectionList(doc, "agents").filter((row) => row && typeof row === "object");
}

function projectsOf(doc) {
  if (!doc || typeof doc !== "object") {
    return new Map();
  }
  const modes = new Map();
  for (const row of sectionList(doc, "projects")) {
    if (row && typeof row === "object" && typeof row.name === "string") {
      modes.set(row.name, typeof row.mode === "string" ? row.mode : null);
    }
  }
  return modes;
}

function holdsOf(doc) {
  if (!doc || typeof doc !== "object") {
    return new Set();
  }
  const holds = doc.holds;
  if (!holds || typeof holds !== "object" || Array.isArray(holds)) {
    return new Set();
  }
  return new Set(
    sectionList(holds, "tickets")
      .map((held) => (held && typeof held.ref === "string" ? held.ref : null))
      .filter((ref) => ref !== null),
  );
}

function needsFor(doc, ref) {
  if (!doc || typeof doc !== "object") {
    return [];
  }
  const section = doc.needs_you;
  if (!section || typeof section !== "object" || Array.isArray(section)) {
    return [];
  }
  return sectionList(section, "items").filter(
    (item) => item && typeof item === "object" && item.ref === ref,
  );
}

// The agent-role wire spellings. Snapshot agent rows carry the
// server's roles verbatim (`prompts.ROLES`, with the reviewer
// spelling pinned to `reviewrecord.REVIEWER_ROLE` by
// `test_reviewrecord`): the ticket views read the wire strings
// through these names, never their own copy, so a rename fails in
// the suite (`test_web_tickets_view`) instead of silently resolving
// a reviewer-only ticket to a reviewer row.
const WORKER_ROLE = "worker";
const REVIEWER_ROLE = "reviewer";

function agentFor(doc, repo, number) {
  const rows = agentsOf(doc).filter((row) => row.repo === repo && row.number === number);
  return (
    rows.find((row) => row.role === WORKER_ROLE) ||
    rows.find((row) => row.role !== REVIEWER_ROLE) ||
    rows[0] ||
    null
  );
}

// The agent noun follows the row's role: a reviewer-only ticket must
// never read as held by a worker, so only a worker row earns "Worker".
function agentNoun(agent, capital) {
  if (agent && agent.role === WORKER_ROLE) {
    return capital ? "Worker" : "worker";
  }
  return capital ? "Agent" : "agent";
}

// The status word for a snapshot agent row comes from the server,
// read through the shared reader in the agent pane module, so cards,
// Home and detail never disagree. A needs-you item (lost, failed)
// outranks the row: the caller checks it first.

function ticketProjects(doc) {
  const names = new Set();
  for (const row of ticketsOf(doc)) {
    if (typeof row.project === "string" && row.project !== "") {
      names.add(row.project);
    }
  }
  return [...names].sort();
}

function focusBands(doc) {
  if (!doc || typeof doc !== "object") {
    return [];
  }
  const focus = doc.focus;
  if (!focus || typeof focus !== "object" || Array.isArray(focus)) {
    return [];
  }
  const bands = [];
  for (const [project, band] of Object.entries(focus)) {
    if (!band || typeof band !== "object" || Array.isArray(band)) {
      continue;
    }
    if (typeof band.ticket !== "string" || !Array.isArray(band.chain) || !band.chain.length) {
      continue;
    }
    bands.push({ project, ticket: band.ticket, chain: band.chain, merged: band.merged });
  }
  return bands;
}

function blockerRef(repo, ref) {
  if (typeof ref !== "string") {
    return null;
  }
  if (ref.startsWith("#")) {
    return { repo, number: ref.slice(1) };
  }
  const at = ref.indexOf("#");
  if (at > 0 && /^\d+$/.test(ref.slice(at + 1))) {
    return { repo: ref.slice(0, at), number: ref.slice(at + 1) };
  }
  return null;
}

function blockerStage(rowsByKey, repo, ref) {
  const parsed = blockerRef(repo, ref);
  if (parsed === null) {
    return null;
  }
  const row = rowsByKey.get(parsed.repo + "#" + parsed.number);
  return row ? row.stage : null;
}

// A stale row reads lost straight from the server word, so a working
// ticket whose agent is gone renders the error tone even before its
// needs-you item arrives.
function cardTone(row, agent, needs) {
  if (row.stage === "merged") {
    return "ok";
  }
  if (needs.some((item) => item.kind === "stuck")) {
    return "warn";
  }
  if (needs.length > 0) {
    return "you";
  }
  if (agent && (rowStatus(agent) === "lost" || rowStatus(agent) === "failed")) {
    return "err";
  }
  return null;
}

function cardMeta(doc, rowsByKey, held, row, nowS) {
  const meta = textEl("span", "");
  meta.className = "tcard__meta";
  const agent = agentFor(doc, row.repo, row.number);
  const needs = needsFor(doc, row.repo + "#" + row.number);
  const lost = needs.find((item) => item.kind === "agent-lost");
  const failed = needs.find((item) => item.kind === "agent-failed");
  let status = null;
  let words = null;
  if (lost) {
    status = "lost";
    words = "lost" + (stageAge(nowS, lost.since) ? " " + stageAge(nowS, lost.since) : "");
  } else if (failed) {
    status = "failed";
    words = "failed" + (stageAge(nowS, failed.since) ? " " + stageAge(nowS, failed.since) : "");
  } else if (agent && row.stage === "working") {
    status = rowStatus(agent);
    const age = stageAge(nowS, agent.started_at) || stageAge(nowS, agent.last_seen);
    words = status + (age ? " " + age : "");
  }
  if (row.stage === "merged") {
    const age = stageAge(nowS, row.since);
    meta.appendChild(statusEl("merged" + (age ? " " + age + " ago" : ""), "ok"));
    return meta;
  }
  const appendHeld = () => {
    if (held.has(row.repo + "#" + row.number)) {
      meta.appendChild(textEl("span", " "));
      meta.appendChild(statusEl("held", "held"));
    }
  };
  if (row.wait !== null && row.wait !== undefined && row.wait !== "") {
    if (words !== null) {
      meta.appendChild(statusEl(words, status));
      meta.appendChild(textEl("span", " " + row.wait));
    } else {
      meta.appendChild(textEl("span", row.wait));
    }
    appendHeld();
    return meta;
  }
  if (words !== null) {
    meta.appendChild(statusEl(words, status));
    appendHeld();
    return meta;
  }
  if (
    row.stage === "blocked" &&
    Array.isArray(row.blocked_by) &&
    row.blocked_by.length > 0
  ) {
    meta.appendChild(textEl("span", "by " + row.blocked_by[0]));
    const stage = blockerStage(rowsByKey, row.repo, row.blocked_by[0]);
    if (stage) {
      meta.appendChild(textEl("span", ", " + stage));
    }
    appendHeld();
    return meta;
  }
  if ((row.stage === "in review" || row.stage === "fixing") && row.round > 0) {
    meta.textContent = "round " + row.round;
    appendHeld();
    return meta;
  }
  if (row.stage === "shipping") {
    meta.textContent = row.pull ? "PR #" + row.pull + ", round " + row.round : "round " + row.round;
    appendHeld();
    return meta;
  }
  const age = stageAge(nowS, row.since);
  meta.appendChild(textEl("span", age ? row.stage + " " + age : row.stage));
  appendHeld();
  return meta;
}

function ticketCards(doc, rowsByKey, held, holder, rows, nowS, selected) {
  for (const row of rows) {
    const card = document.createElement("a");
    card.className = "tcard";
    card.setAttribute("href", ticketHash(row.repo, row.number));
    const agent = agentFor(doc, row.repo, row.number);
    const tone = cardTone(row, agent, needsFor(doc, row.repo + "#" + row.number));
    if (tone) {
      card.setAttribute("data-tone", tone);
    }
    if (selected && selected.repo === row.repo && selected.number === row.number) {
      card.setAttribute("aria-selected", "true");
    }
    const ref = textEl("span", "#" + row.number);
    ref.className = "tcard__ref";
    const title = textEl("span", row.title || "");
    title.className = "tcard__title";
    card.appendChild(ref);
    card.appendChild(title);
    card.appendChild(cardMeta(doc, rowsByKey, held, row, nowS));
    holder.appendChild(card);
  }
}

function stageColumn(doc, rowsByKey, held, project, rows, stage, nowS, selected) {
  const column = document.createElement("div");
  column.className = "stage" + (rows.length === 0 ? " is-empty" : "");
  column.setAttribute("data-stage", stage);
  // Folds are a phone affordance kept in module state, so a poll that
  // rebuilds the columns never unfolds what the user folded. The set
  // only ever fills from a visible toggle, so it stays empty (and is
  // ignored) on desktop widths.
  const key = (project || "") + "|" + stage;
  const narrow =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(max-width: 760px)").matches;
  const folded = narrow && state.folded.has(key);
  const head = document.createElement("div");
  head.className = "stage__head";
  const name = textEl("span", STAGE_LABELS[stage] || stage);
  name.className = "eyebrow";
  const count = textEl("span", String(rows.length));
  count.className = "num";
  head.appendChild(name);
  head.appendChild(count);
  const toggle = document.createElement("button");
  toggle.className = "btn btn--sm btn--ghost stage__toggle";
  toggle.type = "button";
  toggle.hidden = true;
  toggle.setAttribute("aria-expanded", folded ? "false" : "true");
  toggle.textContent = folded ? "Unfold" : "Fold";
  toggle.addEventListener("click", () => {
    const unfolded = toggle.getAttribute("aria-expanded") === "false";
    if (unfolded) {
      state.folded.delete(key);
    } else {
      state.folded.add(key);
    }
    toggle.setAttribute("aria-expanded", unfolded ? "true" : "false");
    toggle.textContent = unfolded ? "Fold" : "Unfold";
    for (const child of [...column.children]) {
      if (child !== head) {
        child.hidden = unfolded ? false : true;
      }
    }
  });
  head.appendChild(toggle);
  column.appendChild(head);
  if (rows.length === 0) {
    const empty = textEl("p", "Nothing here");
    empty.className = "stage__empty";
    column.appendChild(empty);
  } else {
    ticketCards(doc, rowsByKey, held, column, rows, nowS, selected);
  }
  if (folded) {
    for (const child of [...column.children]) {
      if (child !== head) {
        child.hidden = true;
      }
    }
  }
  return column;
}

function syncStageToggles(root) {
  const narrow =
    typeof window.matchMedia === "function" &&
    window.matchMedia("(max-width: 760px)").matches;
  for (const toggle of root.querySelectorAll(".stage__toggle")) {
    toggle.hidden = !narrow;
  }
}

function projectLane(doc, rowsByKey, held, project, rows, nowS, selected, mode) {
  const lane = document.createElement("section");
  lane.className = "project";
  lane.setAttribute("aria-label", project || "No project");
  const head = document.createElement("div");
  head.className = "project__head";
  head.appendChild(textEl("h2", project || "No project"));
  const open = rows.filter((row) => row.stage !== "merged").length;
  const merged = rows.filter((row) => row.stage === "merged").length;
  const counts = open + " open" + (merged > 0 ? ", " + merged + " merged today" : "");
  const word = typeof mode === "string" && mode !== "" ? PROJECT_MODES[mode] || mode : null;
  head.appendChild(textEl("span", word === null ? counts : word + ", " + counts));
  lane.appendChild(head);
  const board = document.createElement("div");
  board.className = "board";
  for (const stage of STAGES) {
    board.appendChild(
      stageColumn(
        doc,
        rowsByKey,
        held,
        project,
        rows.filter((row) => row.stage === stage),
        stage,
        nowS,
        selected,
      ),
    );
  }
  lane.appendChild(board);
  // Rows with a stage outside the enum never match a column above, so
  // name them here instead of dropping them while the head counts them
  // as open: a future server stage stays visible instead of vanishing.
  const unknown = rows.filter((row) => !STAGES.includes(row.stage));
  if (unknown.length > 0) {
    const names = [...new Set(unknown.map((row) => String(row.stage)))].sort();
    const noun = unknown.length === 1 ? "ticket" : "tickets";
    lane.appendChild(
      textEl("p", unknown.length + " " + noun + " in an unexpected stage: " + names.join(", ")),
    );
    lane.lastChild.className = "stage__fold";
  }
  const empty = STAGES.filter(
    (stage) => !rows.some((row) => row.stage === stage),
  ).map((stage) => (STAGE_LABELS[stage] || stage) + " 0");
  if (empty.length > 0) {
    lane.appendChild(textEl("p", empty.join(", ")));
    lane.lastChild.className = "stage__fold";
  }
  return lane;
}

function projectSwitcher(current, projects) {
  const group = document.createElement("div");
  group.className = "seg";
  group.setAttribute("role", "group");
  group.setAttribute("aria-label", "Project");
  const options = [null, ...projects];
  for (const project of options) {
    const button = document.createElement("button");
    button.type = "button";
    const active = (current || null) === project;
    button.setAttribute("aria-pressed", active ? "true" : "false");
    button.textContent = project === null ? "All projects" : project;
    if (!active) {
      button.addEventListener("click", () => {
        window.location.hash = project === null ? "#/tickets" : "#/tickets?project=" + encodeURIComponent(project);
      });
    }
    group.appendChild(button);
  }
  return group;
}

function focusBand(doc) {
  const bands = focusBands(doc);
  if (bands.length === 0) {
    return null;
  }
  const rowsByKey = new Map(ticketsOf(doc).map((row) => [row.repo + "#" + row.number, row]));
  const section = document.createElement("section");
  section.className = "card focus-band";
  section.setAttribute("aria-label", "Focus");
  for (const band of bands) {
    const row = rowsByKey.get(band.ticket);
    const label = document.createElement("div");
    label.className = "focus-band__label";
    label.appendChild(textEl("span", "Focus"));
    label.lastChild.className = "eyebrow";
    const title = document.createElement("strong");
    const parsed = blockerRef(band.project, band.ticket);
    title.appendChild(
      parsed === null
        ? textEl("span", band.ticket)
        : linkEl(band.ticket, ticketHash(parsed.repo, parsed.number)),
    );
    if (row && row.title) {
      title.appendChild(textEl("span", " " + row.title));
    }
    label.appendChild(title);
    section.appendChild(label);
    const chain = document.createElement("ol");
    chain.className = "chain";
    const merged = typeof band.merged === "number" ? band.merged : 0;
    chain.setAttribute(
      "aria-label",
      "Dependency chain, " + merged + " of " + band.chain.length + " merged",
    );
    band.chain.forEach((step, index) => {
      const item = document.createElement("li");
      item.className = "chain__step";
      const node = textEl("span", "");
      node.className = "chain__node";
      const text = textEl("span", "#" + step.number + (index >= merged && step.stage ? " " + step.stage : ""));
      text.className = "chain__label mono";
      item.appendChild(node);
      item.appendChild(text);
      item.setAttribute(
        "data-state",
        index < merged ? "done" : index === merged ? "now" : "next",
      );
      chain.appendChild(item);
    });
    section.appendChild(chain);
    section.appendChild(textEl("span", merged + " of " + band.chain.length + " merged"));
    section.lastChild.className = "focus-band__progress";
  }
  return section;
}

function resolveTicket(doc, route) {
  const rows = ticketsOf(doc);
  if (route.repo !== null) {
    const found = rows.find(
      (row) => row.repo === route.repo && String(row.number) === route.number,
    );
    return { row: found || null, candidates: [] };
  }
  const matches = rows.filter((row) => String(row.number) === route.number);
  if (matches.length === 1) {
    return { row: matches[0], candidates: [] };
  }
  return { row: null, candidates: matches };
}

function usualUnder(stage) {
  const seconds = STUCK_AFTER_S[stage];
  if (typeof seconds !== "number") {
    return null;
  }
  return formatSpan(seconds);
}

// The one-sentence answer to "why is it stuck", drawn from the row's
// wait and stage. Every cause it names is a link: a blocking ticket
// goes to that ticket, a drive wait goes to the limit, an agent on
// the ticket goes to the agent pane, board drift goes to the tickets
// view where the evidence sits.
function whyAnswer(doc, rowsByKey, row, nowS) {
  const answer = document.createElement("p");
  let empty = true;
  const sentence = (nodes) => {
    if (!empty) {
      answer.appendChild(textEl("span", " "));
    }
    for (const node of nodes) {
      answer.appendChild(node);
    }
    empty = false;
  };
  const blocked = Array.isArray(row.blocked_by) ? row.blocked_by : [];
  if (blocked.length > 0) {
    const nodes = [textEl("span", "Blocked by ")];
    blocked.forEach((ref, index) => {
      if (index > 0) {
        nodes.push(textEl("span", ", "));
      }
      const parsed = blockerRef(row.repo, ref);
      if (parsed !== null) {
        nodes.push(linkEl(ref, ticketHash(parsed.repo, parsed.number)));
      } else {
        nodes.push(textEl("span", ref));
      }
    });
    nodes.push(textEl("span", "."));
    sentence(nodes);
  }
  if (row.wait !== null && row.wait !== undefined && row.wait !== "") {
    sentence([
      textEl("span", row.wait + " "),
      linkEl("See the limit that said no.", "#/limits"),
    ]);
  }
  const agent = agentFor(doc, row.repo, row.number);
  if (agent && agent.id !== null && agent.id !== undefined && agent.id !== "") {
    sentence([
      textEl("span", agentNoun(agent, true) + " " + agent.id + " is on this ticket. "),
      linkEl("Open the agent pane.", "#/a/" + agent.id),
    ]);
  }
  if (row.board_matches === false) {
    sentence([
      textEl(
        "span",
        "Board says " + (row.board_status || "nothing") + ", evidence says " + row.stage + ". ",
      ),
      linkEl("See the evidence.", "#/tickets"),
    ]);
  }
  const age = stageAge(nowS, row.since);
  const threshold = usualUnder(row.stage);
  const stuck =
    age !== null &&
    threshold !== null &&
    typeof row.since === "number" &&
    nowS - row.since > STUCK_AFTER_S[row.stage];
  if (row.stage === "merged") {
    sentence([textEl("span", "Merged" + (age ? " " + age + " ago" : "") + ".")]);
  } else if (stuck && threshold) {
    sentence([
      textEl(
        "span",
        "In " + row.stage + " for " + age + "; tickets usually leave " + row.stage + " in under " + threshold + ".",
      ),
    ]);
  } else if (empty) {
    sentence([
      textEl(
        "span",
        row.stage === "queued"
          ? "Queued and eligible for the next pass."
          : "In " + row.stage + (age ? " for " + age : "") + ".",
      ),
    ]);
  }
  return answer;
}

function detailTone(row) {
  if (row.stage === "merged") {
    return "ok";
  }
  return null;
}

function factRow(term, nodes) {
  const dt = textEl("dt", term);
  const dd = document.createElement("dd");
  for (const node of nodes) {
    dd.appendChild(node);
  }
  const pair = document.createDocumentFragment();
  pair.appendChild(dt);
  pair.appendChild(dd);
  return pair;
}

function renderFacts(doc, row) {
  const facts = document.createElement("dl");
  facts.className = "facts";
  facts.appendChild(
    factRow("Pull request", [textEl("span", row.pull ? "#" + row.pull : "none")]),
  );
  facts.appendChild(
    factRow("Rounds", [
      textEl("span", row.round === 0 ? "0 reviews so far" : "round " + row.round),
    ]),
  );
  const agent = agentFor(doc, row.repo, row.number);
  if (agent && agent.id !== null && agent.id !== undefined && agent.id !== "") {
    facts.appendChild(
      factRow("Claim", [
        textEl("span", "held by "),
        linkEl(agentNoun(agent, false) + " " + agent.id, "#/a/" + agent.id),
      ]),
    );
  } else {
    facts.appendChild(factRow("Claim", [textEl("span", "none")]));
  }
  if (row.board_status === null || row.board_status === undefined) {
    facts.appendChild(factRow("Board status", [textEl("span", "not recorded")]));
  } else {
    const chip = textEl("span", row.board_matches ? "matches" : "differs");
    chip.className = "chip";
    chip.setAttribute("data-tone", row.board_matches ? "ok" : "warn");
    facts.appendChild(
      factRow("Board status", [textEl("span", row.board_status + " "), chip]),
    );
  }
  return facts;
}

function timelineMatches(entry, key, number, project) {
  if (!entry || typeof entry !== "object") {
    return false;
  }
  if (entry.ref === key) {
    return true;
  }
  const refs = Array.isArray(entry.refs) ? entry.refs : [];
  for (const ref of refs) {
    if (ref === key) {
      return true;
    }
    if (ref === "#" + number && entry.project === project) {
      return true;
    }
  }
  return false;
}

function timelineText(entry) {
  if (typeof entry.text === "string" && entry.text !== "") {
    return entry.text;
  }
  const bits = [];
  if (typeof entry.kind === "string" && entry.kind !== "") {
    bits.push(entry.kind);
  }
  if (typeof entry.evidence === "string" && entry.evidence !== "") {
    bits.push(entry.evidence);
  } else if (typeof entry.ref === "string" && entry.ref !== "") {
    bits.push(entry.ref);
  }
  return bits.length > 0 ? bits.join(": ") : "entry";
}

function renderTimelineList(entries) {
  const list = document.createElement("ol");
  list.className = "timeline";
  const ordered = [...entries].reverse();
  for (const entry of ordered) {
    const item = document.createElement("li");
    item.className = "timeline__item";
    const tone = TIMELINE_TONES[entry.kind];
    if (tone) {
      item.setAttribute("data-tone", tone);
    }
    const clockMs = parseIso(entry.at);
    const time = textEl("time", typeof clockMs === "number" ? formatLimitClock(clockMs) : "not reported");
    const dot = textEl("span", "");
    dot.className = "timeline__dot";
    dot.setAttribute("aria-hidden", "true");
    const text = textEl("span", timelineText(entry));
    text.className = "timeline__text";
    item.appendChild(time);
    item.appendChild(dot);
    item.appendChild(text);
    list.appendChild(item);
  }
  return list;
}

async function loadTimeline(token) {
  const headers = {};
  if (token) {
    headers["Authorization"] = "Bearer " + token;
  }
  const res = await fetch("/v1/activity?limit=200", { headers });
  if (!res.ok) {
    throw new Error("activity " + res.status);
  }
  return res.json();
}

function refreshTimeline(pane, doc, row) {
  const key = row.repo + "#" + row.number;
  if (state.activity.key !== key || state.activity.status === "idle") {
    const seq = (timelineSeq += 1);
    state.activity = { key, status: "loading", entries: [], seq };
    loadTimeline(readToken()).then(
      (data) => {
        if (state.activity.key !== key || state.activity.seq !== seq) {
          return;
        }
        const entries = data && Array.isArray(data.entries) ? data.entries : [];
        state.activity = {
          key,
          status: "ready",
          entries: entries.filter((entry) =>
            timelineMatches(entry, key, String(row.number), row.project),
          ),
          seq,
        };
        if (!state.focusInside) {
          render();
        }
      },
      () => {
        if (state.activity.key !== key || state.activity.seq !== seq) {
          return;
        }
        state.activity = { key, status: "failed", entries: [], seq };
        if (!state.focusInside) {
          render();
        }
      },
    );
  }
  const section = document.createElement("div");
  section.className = "pane__section";
  const heading = textEl("h3", "Timeline");
  heading.className = "eyebrow";
  section.appendChild(heading);
  if (state.activity.key === key && state.activity.status === "ready") {
    if (state.activity.entries.length === 0) {
      const empty = textEl("p", "No timeline entries yet.");
      empty.className = "t3";
      section.appendChild(empty);
    } else {
      section.appendChild(renderTimelineList(state.activity.entries));
    }
  } else if (state.activity.key === key && state.activity.status === "failed") {
    const empty = textEl("p", "The timeline could not be read.");
    empty.className = "t3";
    section.appendChild(empty);
  } else {
    const loading = textEl("p", "Reading the timeline.");
    loading.className = "t3";
    loading.setAttribute("role", "status");
    section.appendChild(loading);
  }
  pane.appendChild(section);
}

function copyLinkButton() {
  const button = document.createElement("button");
  button.className = "btn btn--sm btn--ghost";
  button.type = "button";
  button.textContent = "Copy link";
  button.addEventListener("click", async () => {
    try {
      await window.navigator.clipboard.writeText(window.location.href);
      button.textContent = "Copied";
    } catch {
      button.textContent = "Copy failed";
    }
  });
  return button;
}

function renderTicketDetail(layout, doc, rowsByKey, route, nowS) {
  const resolved = resolveTicket(doc, route);
  if (resolved.candidates.length > 1) {
    const section = document.createElement("section");
    section.className = "card pane";
    section.setAttribute("aria-label", "Ticket candidates");
    section.appendChild(textEl("h2", "#" + route.number + " matches more than one ticket"));
    section.lastChild.className = "pane__title";
    const list = document.createElement("ul");
    for (const row of resolved.candidates) {
      const item = document.createElement("li");
      item.appendChild(linkEl(row.repo + "#" + row.number + " " + (row.title || ""), ticketHash(row.repo, row.number)));
      list.appendChild(item);
    }
    section.appendChild(list);
    const note = textEl("p", "Pick one of the candidates above.");
    note.className = "t3";
    section.appendChild(note);
    layout.appendChild(section);
    return { repo: null, number: null };
  }
  const row = resolved.row;
  if (!row) {
    const section = document.createElement("section");
    section.className = "card pane";
    section.setAttribute("aria-label", "Ticket not found");
    const missing = ticketRefOf(route.repo, route.number);
    section.appendChild(
      textEl("h2", "No ticket " + (missing === null ? "#" + route.number : missing) + " yet"),
    );
    section.lastChild.className = "pane__title";
    section.appendChild(linkEl("Back to all tickets.", "#/tickets"));
    layout.appendChild(section);
    return { repo: null, number: null };
  }
  const pane = document.createElement("aside");
  pane.className = "card pane";
  pane.setAttribute("aria-labelledby", "why-h");
  const head = document.createElement("div");
  head.className = "pane__head";
  const top = document.createElement("div");
  top.className = "pane__top";
  top.appendChild(textEl("span", row.repo + "#" + row.number));
  top.lastChild.className = "pane__ref";
  const pill = textEl(
    "span",
    row.stage + (stageAge(nowS, row.since) ? " " + stageAge(nowS, row.since) : ""),
  );
  pill.className = "pill status";
  if (row.stage === "merged") {
    pill.setAttribute("data-status", "ok");
  } else if (needsFor(doc, row.repo + "#" + row.number).length > 0) {
    pill.setAttribute("data-status", "you");
    pill.textContent += " needs you";
  } else if (
    typeof row.since === "number" &&
    typeof STUCK_AFTER_S[row.stage] === "number" &&
    nowS - row.since > STUCK_AFTER_S[row.stage]
  ) {
    pill.setAttribute("data-status", "warn");
  }
  top.appendChild(pill);
  head.appendChild(top);
  const title = textEl("h2", row.title || "");
  title.className = "pane__title";
  title.id = "why-h";
  head.appendChild(title);
  const sub = textEl(
    "p",
    (row.project || "no project") +
      (usualUnder(row.stage) ? "; usual time in " + row.stage + ": under " + usualUnder(row.stage) : ""),
  );
  sub.className = "t3 small";
  head.appendChild(sub);
  pane.appendChild(head);
  const answer = document.createElement("div");
  answer.className = "answer";
  const tone = detailTone(row);
  if (tone) {
    answer.setAttribute("data-tone", tone);
  }
  const eyebrow = textEl("span", "Why it waits");
  eyebrow.className = "eyebrow";
  answer.appendChild(eyebrow);
  answer.appendChild(whyAnswer(doc, rowsByKey, row, nowS));
  pane.appendChild(answer);
  pane.appendChild(renderFacts(doc, row));
  refreshTimeline(pane, doc, row);
  const row2 = document.createElement("div");
  row2.className = "btn-row";
  const back = linkEl("Back to all tickets.", "#/tickets");
  back.className = "btn btn--sm btn--ghost";
  row2.appendChild(back);
  row2.appendChild(copyLinkButton());
  pane.appendChild(row2);
  layout.appendChild(pane);
  return { repo: row.repo, number: row.number };
}

function renderTickets(holder, doc, route, nowS) {
  const titles = { tickets: "Tickets", ticket: "Ticket" };
  const title = titles[route.view] || "Tickets";
  document.title = title + " - korapy";
  const head = document.createElement("div");
  head.className = "view-head";
  const heading = textEl("h1", "Tickets");
  heading.className = "view-title";
  head.appendChild(heading);
  const projects = ticketProjects(doc);
  let project = route.project || null;
  if (project !== null && !projects.includes(project)) {
    project = null;
  }
  if (project === null && typeof window.matchMedia === "function") {
    const narrow = window.matchMedia("(max-width: 760px)").matches;
    if (narrow && projects.length > 0) {
      project = projects[0];
    }
  }
  head.appendChild(projectSwitcher(project, projects));
  holder.appendChild(head);
  const band = focusBand(doc);
  if (band !== null) {
    holder.appendChild(band);
  }
  const rows = ticketsOf(doc);
  const rowsByKey = new Map(rows.map((row) => [row.repo + "#" + row.number, row]));
  const held = holdsOf(doc);
  const modes = projectsOf(doc);
  const layout = document.createElement("div");
  layout.className = "layout";
  const stack = document.createElement("div");
  stack.className = "stack";
  // The highlighted card follows the resolved row, so a uniquely
  // resolved bare number highlights the same card as the full ref.
  const resolved =
    route.view === "ticket" ? resolveTicket(doc, route).row : null;
  const selected =
    resolved !== null ? { repo: resolved.repo, number: resolved.number } : null;
  // Rows without a project still need a lane: on a partially mapped
  // host the unmapped repos would otherwise lose every card.
  const unmapped = rows.some(
    (row) => !(typeof row.project === "string" && row.project !== ""),
  );
  const lanes = projects.length > 0 ? (unmapped ? [...projects, null] : projects) : [null];
  for (const name of lanes) {
    if (project !== null && name !== project) {
      continue;
    }
    stack.appendChild(
      projectLane(
        doc,
        rowsByKey,
        held,
        name,
        rows.filter((row) => (row.project || null) === name),
        nowS,
        selected,
        name === null ? null : modes.get(name) || null,
      ),
    );
  }
  if (stack.children.length === 0) {
    const empty = document.createElement("section");
    empty.className = "card";
    empty.setAttribute("aria-label", "No tickets");
    empty.appendChild(textEl("p", "No tickets in the snapshot yet."));
    stack.appendChild(empty);
  }
  layout.appendChild(stack);
  if (route.view === "ticket") {
    renderTicketDetail(layout, doc, rowsByKey, route, nowS);
  }
  holder.appendChild(layout);
  syncStageToggles(holder);
}

function placeholderView(holder, route) {
  const titles = {
    home: "Home",
    tickets: "Tickets",
    limits: "Limits",
    log: "Log",
    ticket: "Ticket",
  };
  const title = titles[route.view] || "Home";
  document.title = title + " - korapy";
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
    ref.id = "agent-ref";
    section.appendChild(ref);
  }
  section.appendChild(textEl("p", PLACEHOLDERS[route.view] || PLACEHOLDERS.home));
  holder.appendChild(section);
}

function fingerprint(doc) {
  try {
    return canonicalJson(stripVolatile(doc));
  } catch {
    return null;
  }
}

// The focused in-page link, if any: a poll or an anchor hop rebuilds
// the view from scratch, so the focused link is found again by its
// href and given focus back instead of dropping it to the body.
function homeFocusKey(holder) {
  const active = document.activeElement;
  if (active && holder.contains(active) && active.getAttribute) {
    return active.getAttribute("href");
  }
  return null;
}

function restoreHomeFocus(holder, key) {
  if (!key) {
    return;
  }
  const next = holder.querySelector('[href="' + CSS.escape(key) + '"]');
  if (next) {
    next.focus({ preventScroll: true });
  }
}

// The home rebuild key: the volatile-stripped print plus the minute
// the snapshot now falls in. Ages render from the snapshot now, so
// an idle fleet re-renders at most once a minute instead of freezing
// its ages until the next content change.
function homeKey() {
  const print = fingerprint(state.doc);
  if (print === null) {
    return null;
  }
  const nowS = state.snapshotNowS;
  const minute =
    typeof nowS === "number" && Number.isFinite(nowS) ? Math.floor(nowS / 60) : "none";
  return print + "|" + String(minute);
}

function renderHomeView() {
  const holder = document.getElementById("view");
  const key = homeFocusKey(holder);
  renderHome(holder, state.doc, state.snapshotNowS);
  state.homePrint = homeKey();
  restoreHomeFocus(holder, key);
}

function refreshHomeView() {
  const holder = document.getElementById("view");
  const print = homeKey();
  // An unchanged key skips the rebuild, so the verdict live region
  // survives idle polls; the minute bucket re-renders at most once
  // a minute so displayed ages keep advancing on a quiet fleet.
  // Any real change or view switch re-renders.
  if (print !== null && print === state.homePrint) {
    return;
  }
  const key = homeFocusKey(holder);
  renderHome(holder, state.doc, state.snapshotNowS);
  state.homePrint = print;
  restoreHomeFocus(holder, key);
}

function renderView(route, nowS) {
  const holder = document.getElementById("view");
  const top = window.scrollY;
  holder.replaceChildren();
  if (route.view === "tickets" || route.view === "ticket") {
    renderTickets(holder, state.doc, route, nowS);
  } else if (route.view === "limits") {
    renderLimits(holder);
  } else if (route.view === "home") {
    document.title = "Home - korapy";
    renderHomeView();
  } else {
    placeholderView(holder, route);
    if (route.view === "agent") {
      const ref = document.getElementById("agent-ref");
      if (ref) {
        ref.textContent = route.id;
      }
    }
  }
  if (window.scrollY !== top) {
    window.scrollTo(0, top);
  }
}

function svgEl(name, attrs) {
  const node = document.createElementNS(SVG_NS, name);
  for (const [key, value] of Object.entries(attrs)) {
    node.setAttribute(key, value);
  }
  return node;
}

function clampPct(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return null;
  }
  return Math.min(100, Math.max(0, value));
}

// One thin meter: the widths ride SVG attributes, never style writes,
// so the content-security-policy holds. The value always reads beside
// the bar in words; the bar is never the only signal.
function meter(fillPct, tone, tickPct) {
  const svg = svgEl("svg", {
    class: "meter",
    viewBox: "0 0 100 6",
    preserveAspectRatio: "none",
  });
  svg.setAttribute("aria-hidden", "true");
  svg.appendChild(
    svgEl("rect", { class: "meter__track", width: "100", height: "6", rx: "3" }),
  );
  const fill = clampPct(fillPct);
  if (fill !== null) {
    const bar = svgEl("rect", {
      class: "meter__fill",
      width: String(Math.round(fill)),
      height: "6",
      rx: "3",
    });
    if (tone) {
      bar.setAttribute("data-tone", tone);
    }
    svg.appendChild(bar);
  }
  const tick = clampPct(tickPct);
  if (tick !== null && tick !== undefined) {
    svg.appendChild(
      svgEl("rect", {
        class: "meter__tick",
        x: String(Math.round(tick)),
        width: "1",
        height: "6",
      }),
    );
  }
  return svg;
}

function limitCard(id, title, sub) {
  const card = document.createElement("section");
  card.className = "card limit-card";
  card.setAttribute("aria-labelledby", id);
  const head = document.createElement("div");
  head.className = "card__head";
  const heading = textEl("h2", title);
  heading.className = "card__title";
  heading.id = id;
  head.appendChild(heading);
  card.appendChild(head);
  const subEl = textEl("p", sub);
  subEl.className = "card__sub";
  card.appendChild(subEl);
  return card;
}

function limitRows(card) {
  const list = document.createElement("ul");
  list.className = "rows";
  card.appendChild(list);
  return list;
}

function rowLabel(text, small) {
  const label = textEl("span", text);
  label.className = "row__label";
  if (small) {
    label.appendChild(textEl("small", small));
  }
  return label;
}

function rowValueText(text) {
  const value = textEl("span", text);
  value.className = "row__value";
  return value;
}

function rowValuePill(word, tone) {
  const value = document.createElement("span");
  value.className = "row__value";
  const pill = textEl("span", word);
  pill.className = "status";
  pill.setAttribute("data-status", tone);
  value.appendChild(pill);
  return value;
}

function sowhat(card, text) {
  if (typeof text !== "string" || text === "") {
    return;
  }
  const line = textEl("p", text);
  line.className = "sowhat";
  card.appendChild(line);
}

// A failed section's error body in words: the grey dashed notice, so
// a card that cannot read its section never renders as fine.
function dataNote(text) {
  const note = document.createElement("p");
  note.className = "notice";
  const span = document.createElement("span");
  span.appendChild(textEl("strong", "Data problem: "));
  span.appendChild(document.createTextNode(text));
  note.appendChild(span);
  return note;
}

function sectionNote(card, name, section) {
  let text = "The " + name + " section could not be read.";
  if (section !== null && typeof section === "object" && typeof section.error === "string" && section.error !== "") {
    text = "The " + name + " section could not be read: " + section.error;
  }
  card.appendChild(dataNote(text));
}

function groupDigits(value) {
  return Number(value).toLocaleString("en-US");
}

function renderVerdict(holder, verdict) {
  const chips = Array.isArray(verdict) ? verdict : [];
  const shown = chips.filter(
    (chip) =>
      chip !== null &&
      typeof chip === "object" &&
      typeof chip.text === "string" &&
      (chip.tone === "ok" || chip.tone === "warn" || chip.tone === "held"),
  );
  if (shown.length === 0) {
    return;
  }
  const section = document.createElement("section");
  section.className = "verdict";
  section.setAttribute("role", "status");
  section.setAttribute("aria-label", "Limits verdict");
  const list = document.createElement("ul");
  list.className = "verdict__chips";
  for (const chip of shown) {
    const item = document.createElement("li");
    const pill = textEl("span", chip.text);
    pill.className = "pill status";
    pill.setAttribute("data-status", chip.tone);
    item.appendChild(pill);
    list.appendChild(item);
  }
  section.appendChild(list);
  holder.appendChild(section);
}

function providerWindows(info) {
  if (info === null || typeof info !== "object") {
    return {};
  }
  const windows = info.windows;
  return windows !== null && typeof windows === "object" && !Array.isArray(windows)
    ? windows
    : {};
}

function providerTightest(info) {
  let tightest = null;
  for (const window of Object.values(providerWindows(info))) {
    const used = window !== null && typeof window === "object" ? window.used_pct : null;
    if (typeof used === "number" && Number.isFinite(used)) {
      tightest = tightest === null ? used : Math.max(tightest, used);
    }
  }
  return tightest;
}

function providerResetNote(window, nowMs) {
  if (window === null || typeof window !== "object") {
    return "Reset time not reported.";
  }
  const resetsAt = window.resets_at;
  if (typeof resetsAt !== "number" || !Number.isFinite(resetsAt)) {
    return "Reset time not reported.";
  }
  const line = formatCountdown(resetsAt * 1000, nowMs);
  return "Resets " + formatLimitClock(resetsAt) + " local, " + line + ".";
}

// Stamped readings share the pane age words through agent.js stampAgo.
function providerReadNote(info, tightest, nowMs) {
  if (info.stale) {
    if (info.stale_reason === "reader failed") {
      const detail = typeof info.error === "string" && info.error !== "" ? ": " + info.error : "";
      return "Reader failed" + detail + ". Run korapy quota refresh.";
    }
    const readAt = parseEpoch(info.read_at);
    if (typeof readAt !== "number") {
      return "No reading recorded. Run korapy quota refresh.";
    }
    const then = tightest === null ? "" : " (" + Math.round(tightest) + "% then)";
    return "Read " + stampAgo(readAt, nowMs) + then + ". The reading is too old to trust. Run korapy quota refresh.";
  }
  const readAt = parseEpoch(info.read_at);
  if (typeof readAt !== "number") {
    return "No reading recorded.";
  }
  return "Read " + stampAgo(readAt, nowMs) + ".";
}

function providerRow(name, windowId, info, window, tightest, lowPct, nowMs) {
  const row = document.createElement("li");
  row.className = "row";
  row.appendChild(rowLabel(name, windowId));
  const used = window !== null && typeof window === "object" ? window.used_pct : null;
  const share = typeof used === "number" && Number.isFinite(used) ? used : null;
  let tone = null;
  if (info.stale) {
    tone = "idle";
  } else if (info.state === "exhausted") {
    tone = "err";
  } else if (info.state === "low") {
    tone = "warn";
  }
  row.appendChild(meter(share, tone, lowPct));
  if (info.stale) {
    row.appendChild(rowValuePill("too old", "warn"));
  } else if (share === null) {
    row.appendChild(rowValueText("not reported"));
  } else {
    row.appendChild(rowValueText(Math.round(share) + "% used"));
  }
  const reset = providerResetNote(info.stale ? null : window, nowMs);
  const read = providerReadNote(info, tightest, nowMs);
  const note = textEl("span", info.stale ? read : reset + " " + read);
  note.className = "row__note";
  row.appendChild(note);
  return row;
}

function renderProviderCard(quota, limitsProvider, nowMs) {
  const card = limitCard(
    "prov-h",
    "Agent provider allowance",
    "What the providers allow before the gate stops new starts.",
  );
  const low =
    limitsProvider !== null &&
    typeof limitsProvider === "object" &&
    typeof limitsProvider.low_pct === "number" &&
    Number.isFinite(limitsProvider.low_pct)
      ? Math.min(100, Math.max(0, limitsProvider.low_pct))
      : null;
  if (isErrorSection(quota) || quota === null || typeof quota !== "object") {
    sectionNote(card, "quota", quota);
  } else {
    const providers =
      quota.providers !== null && typeof quota.providers === "object" && !Array.isArray(quota.providers)
        ? quota.providers
        : {};
    const names = Object.keys(providers).sort();
    if (names.length === 0) {
      const empty = textEl("p", "No providers configured.");
      empty.className = "row__text";
      card.appendChild(empty);
    }
    const rows = limitRows(card);
    for (const name of names) {
      const info =
        providers[name] !== null && typeof providers[name] === "object" ? providers[name] : {};
      const windows = providerWindows(info);
      const ids = Object.keys(windows).sort();
      const tightest = providerTightest(info);
      if (ids.length === 0) {
        rows.appendChild(providerRow(name, null, info, null, tightest, low, nowMs));
      } else {
        for (const id of ids) {
          const window = windows[id] !== null && typeof windows[id] === "object" ? windows[id] : null;
          rows.appendChild(providerRow(name, id, info, window, tightest, low, nowMs));
        }
      }
    }
  }
  sowhat(card, limitsProvider !== null && typeof limitsProvider === "object" ? limitsProvider.so_what : null);
  return card;
}

function recordedBucket(bucket) {
  if (bucket === null || typeof bucket !== "object") {
    return false;
  }
  return (
    (typeof bucket.remaining === "number" && Number.isFinite(bucket.remaining)) ||
    (typeof bucket.limit === "number" && Number.isFinite(bucket.limit))
  );
}

function renderGithubCard(github, limitsGithub) {
  const card = limitCard(
    "gh-h",
    "GitHub request budget",
    "Shared by every project on this host; the pacer slows calls before it runs out.",
  );
  if (isErrorSection(github) || github === null || typeof github !== "object") {
    sectionNote(card, "github", github);
  } else {
    const buckets =
      github.buckets !== null && typeof github.buckets === "object" ? github.buckets : {};
    const rest = recordedBucket(buckets.rest) ? buckets.rest : null;
    const graphql = recordedBucket(buckets.graphql) ? buckets.graphql : null;
    const first = rest !== null ? rest : graphql;
    const left = first !== null ? numberOrNull(first.remaining) : null;
    const cap = first !== null ? numberOrNull(first.limit) : null;
    const big = document.createElement("p");
    big.className = "big-num";
    if (left === null) {
      big.textContent = "No reading yet";
    } else {
      big.appendChild(document.createTextNode(groupDigits(left) + " "));
      const small = textEl(
        "small",
        cap === null ? "left (limit not reported)" : "of " + groupDigits(cap) + " left",
      );
      big.appendChild(small);
    }
    card.appendChild(big);
    const names = [
      ["REST", buckets.rest],
      ["GraphQL", buckets.graphql],
    ];
    const rows = limitRows(card);
    for (const [label, bucket] of names) {
      if (!recordedBucket(bucket)) {
        continue;
      }
      const row = document.createElement("li");
      row.className = "row";
      row.appendChild(rowLabel(label, null));
      let fill = null;
      if (
        typeof bucket.remaining === "number" &&
        typeof bucket.limit === "number" &&
        Number.isFinite(bucket.remaining) &&
        Number.isFinite(bucket.limit) &&
        bucket.limit > 0
      ) {
        fill = ((bucket.limit - bucket.remaining) / bucket.limit) * 100;
        if (bucket.remaining < 0) {
          fill = 100;
        }
      }
      let tone = null;
      if (bucket.remaining === 0) {
        tone = "err";
      }
      row.appendChild(meter(fill, tone, null));
      const resetsAt = bucket.resets_at;
      const value =
        typeof resetsAt === "number" && Number.isFinite(resetsAt)
          ? "resets " + formatLimitClock(resetsAt)
          : "reset time not reported";
      row.appendChild(rowValueText(value));
      rows.appendChild(row);
    }
  }
  sowhat(card, limitsGithub !== null && typeof limitsGithub === "object" ? limitsGithub.so_what : null);
  return card;
}

function numberOrNull(value) {
  return typeof value === "number" && Number.isFinite(value) ? value : null;
}

function hasStr(row, key) {
  return row !== null && typeof row === "object" && typeof row[key] === "string";
}

function renderSlotsCard(capacity, drive, resources, limitsSlots) {
  const card = limitCard(
    "host-h",
    "Slots and host",
    "How many agents may run, and what the host can take.",
  );
  const rows = limitRows(card);
  const cap =
    !isErrorSection(capacity) && capacity !== null && typeof capacity === "object"
      ? capacity
      : null;
  const drv =
    !isErrorSection(drive) && drive !== null && typeof drive === "object" ? drive : null;
  const res =
    !isErrorSection(resources) && resources !== null && typeof resources === "object"
      ? resources
      : null;
  if (cap === null) {
    sectionNote(card, "capacity", capacity);
  } else {
    const total = numberOrNull(cap.total_cap);
    const live = numberOrNull(cap.live);
    const row = document.createElement("li");
    row.className = "row";
    row.appendChild(rowLabel("Agent slots", null));
    row.appendChild(meter(total !== null && total > 0 && live !== null ? (live / total) * 100 : null, null, null));
    row.appendChild(
      rowValueText(total !== null && live !== null ? live + " of " + total : "not reported"),
    );
    rows.appendChild(row);
  }
  if (drv === null) {
    sectionNote(card, "drive", drive);
  } else {
    const today = numberOrNull(drv.starts_today);
    const max = numberOrNull(drv.max_starts_per_day);
    const row = document.createElement("li");
    row.className = "row";
    row.appendChild(rowLabel("Daily starts", null));
    row.appendChild(meter(today !== null && max !== null && max > 0 ? (today / max) * 100 : null, null, null));
    row.appendChild(
      rowValueText(today !== null && max !== null ? today + " of " + max : "not reported"),
    );
    rows.appendChild(row);
  }
  if (res === null) {
    sectionNote(card, "resources", resources);
  } else {
    const pressure =
      res.pressure !== null && typeof res.pressure === "object" ? res.pressure : {};
    const load = numberOrNull(pressure.load_per_cpu);
    const cpuTick =
      limitsSlots !== null && typeof limitsSlots === "object" ? limitsSlots.cpu_tick : null;
    const cpuRow = document.createElement("li");
    cpuRow.className = "row";
    cpuRow.appendChild(rowLabel("CPU", null));
    let cpuTone = null;
    if (pressure.saturated === true) {
      cpuTone = "err";
    }
    cpuRow.appendChild(meter(load === null ? null : load * 100, cpuTone, cpuTick));
    cpuRow.appendChild(
      rowValueText(load === null ? "not reported" : Math.round(load * 100) + "% busy"),
    );
    rows.appendChild(cpuRow);
    const memTick =
      limitsSlots !== null && typeof limitsSlots === "object" ? limitsSlots.mem_tick : null;
    const totalMb = numberOrNull(pressure.mem_total_mb);
    const availMb = numberOrNull(pressure.mem_available_mb);
    const saneMem =
      totalMb !== null && totalMb > 0 && availMb !== null && availMb >= 0 && availMb <= totalMb;
    const memRow = document.createElement("li");
    memRow.className = "row";
    memRow.appendChild(rowLabel("Memory", null));
    let memTone = null;
    if (pressure.saturated === true) {
      memTone = "err";
    }
    memRow.appendChild(
      meter(saneMem ? ((totalMb - availMb) / totalMb) * 100 : null, memTone, memTick),
    );
    memRow.appendChild(
      rowValueText(
        saneMem ? Math.round(((totalMb - availMb) / totalMb) * 100) + "% used" : "not reported",
      ),
    );
    rows.appendChild(memRow);
  }
  if (cap !== null) {
    const byProject =
      cap.by_project !== null && typeof cap.by_project === "object" && !Array.isArray(cap.by_project)
        ? cap.by_project
        : {};
    const names = Object.keys(byProject).sort();
    if (names.length > 0) {
      const shares =
        Array.isArray(cap.shares) ? cap.shares.filter((row) => row !== null && typeof row === "object") : [];
      const ceilingFor = (name) => {
        const found = shares.find((row) => row.name === name);
        const ceiling = found !== undefined ? found.ceiling : null;
        return typeof ceiling === "number" && Number.isInteger(ceiling) ? ceiling : null;
      };
      const row = document.createElement("li");
      row.className = "row";
      row.appendChild(rowLabel("Shares", null));
      const text = textEl(
        "span",
        names
          .map((name) => {
            const live = numberOrNull(byProject[name]);
            const ceiling = ceilingFor(name);
            if (live === null) {
              return name + " not reported";
            }
            return ceiling === null ? name + " " + live : name + " " + live + " of " + ceiling;
          })
          .join(", "),
      );
      text.className = "row__text small";
      row.appendChild(text);
      row.appendChild(rowValueText(""));
      rows.appendChild(row);
    }
  }
  sowhat(card, limitsSlots !== null && typeof limitsSlots === "object" ? limitsSlots.so_what : null);
  return card;
}

function renderDiskCard(disk, limitsDisk) {
  const card = limitCard("disk-h", "Disk", "The state and cache disks korapy writes to.");
  if (isErrorSection(disk) || disk === null || typeof disk !== "object") {
    sectionNote(card, "disk", disk);
  } else {
    const paths = Array.isArray(disk.paths) ? disk.paths : null;
    if (paths === null) {
      card.appendChild(dataNote("The disk section carries no path list."));
    } else {
      const rows = limitRows(card);
      for (const entry of paths) {
        const row = document.createElement("li");
        row.className = "row";
        const path = entry !== null && typeof entry === "object" && typeof entry.path === "string" ? entry.path : null;
        const label = textEl("span", path === null ? "unknown path" : path);
        label.className = "row__label mono";
        row.appendChild(label);
        if (entry !== null && typeof entry === "object" && typeof entry.error === "string") {
          const text = textEl("span", "could not be read: " + entry.error);
          text.className = "row__text";
          row.appendChild(text);
          row.appendChild(rowValueText(""));
          rows.appendChild(row);
          continue;
        }
        const total = entry !== null && typeof entry === "object" ? numberOrNull(entry.total) : null;
        const used = entry !== null && typeof entry === "object" ? numberOrNull(entry.used) : null;
        const free = entry !== null && typeof entry === "object" ? numberOrNull(entry.free) : null;
        const sane = total !== null && total > 0 && used !== null && used >= 0 && free !== null && free >= 0;
        const full = sane && (free === 0 || used >= total);
        row.appendChild(meter(sane ? (used / total) * 100 : null, full ? "err" : null, null));
        row.appendChild(rowValueText(sane ? formatBytes(free) + " free" : "not reported"));
        rows.appendChild(row);
      }
    }
  }
  sowhat(card, limitsDisk !== null && typeof limitsDisk === "object" ? limitsDisk.so_what : null);
  return card;
}

function loopStatusWord(holds) {
  const loop = holds !== null && typeof holds === "object" ? holds.loop : null;
  if (loop === null || typeof loop !== "object") {
    return null;
  }
  if (loop.paused === true) {
    return "paused";
  }
  if (loop.frozen === true) {
    return "frozen";
  }
  if (loop.paused === false && loop.frozen === false) {
    return "running";
  }
  return null;
}

function renderHeldCard(holds, drive, nowMs) {
  const card = limitCard("held-h", "Held and paused", "Everything a person stopped on purpose, and why.");
  if (isErrorSection(drive)) {
    sectionNote(card, "drive", drive);
  }
  if (isErrorSection(holds)) {
    sectionNote(card, "holds", holds);
  }
  const rows = limitRows(card);
  const status = loopStatusWord(holds);
  const loopRow = document.createElement("li");
  loopRow.className = "row";
  loopRow.appendChild(rowLabel("Loop", null));
  const loop =
    holds !== null && typeof holds === "object" && holds.loop !== null && typeof holds.loop === "object"
      ? holds.loop
      : {};
  let text = "No pass recorded.";
  if (typeof loop.reason === "string" && loop.reason !== "" && status !== "running") {
    text = loop.reason;
  } else if (!isErrorSection(drive) && drive !== null && typeof drive === "object") {
    const lastPass = parseEpoch(drive.last_pass_at);
    if (typeof lastPass === "number") {
      const exit = drive.last_exit;
      const outcome = exit === 0 ? "finished cleanly" : "exit " + String(exit);
      text = "last pass " + stampAgo(lastPass, nowMs) + ", " + outcome;
    }
  }
  const body = textEl("span", text);
  body.className = "row__text";
  loopRow.appendChild(body);
  if (status === "paused" || status === "frozen") {
    loopRow.appendChild(rowValuePill(status, "held"));
  } else if (status === "running") {
    loopRow.appendChild(rowValuePill("running", "ok"));
  } else {
    loopRow.appendChild(rowValueText("unknown"));
  }
  rows.appendChild(loopRow);
  const tickets =
    holds !== null && typeof holds === "object" && Array.isArray(holds.tickets) ? holds.tickets : [];
  for (const ticket of tickets) {
    if (!hasStr(ticket, "ref")) {
      continue;
    }
    const row = document.createElement("li");
    row.className = "row";
    const ref = textEl("span", ticket.ref);
    ref.className = "row__label mono";
    row.appendChild(ref);
    const parts = [];
    if (typeof ticket.reason === "string" && ticket.reason !== "") {
      parts.push(ticket.reason);
    }
    if (typeof ticket.by === "string" && ticket.by !== "") {
      parts.push("by " + ticket.by);
    }
    if (typeof ticket.since === "number" && Number.isFinite(ticket.since)) {
      parts.push(stampAgo(ticket.since * 1000, nowMs));
    }
    const detail = textEl("span", parts.length > 0 ? parts.join(", ") : "hold label");
    detail.className = "row__text";
    row.appendChild(detail);
    row.appendChild(rowValuePill("held", "held"));
    rows.appendChild(row);
  }
  const locks =
    holds !== null && typeof holds === "object" && Array.isArray(holds.area_locks) ? holds.area_locks : [];
  for (const lock of locks) {
    if (lock === null || typeof lock !== "object" || typeof lock.area !== "string" || typeof lock.holder !== "string") {
      continue;
    }
    const row = document.createElement("li");
    row.className = "row";
    row.appendChild(rowLabel("Area lock", null));
    const detail = textEl("span", lock.area + " locked by " + lock.holder);
    detail.className = "row__text";
    row.appendChild(detail);
    row.appendChild(rowValueText(""));
    rows.appendChild(row);
  }
  return card;
}

function renderWaitingCard(drive, plan) {
  const card = limitCard(
    "wait-h",
    "Waiting on a limit",
    "Tickets the loop wanted to start but did not, with the limit that said no.",
  );
  if (isErrorSection(drive) || drive === null || typeof drive !== "object") {
    sectionNote(card, "drive", drive);
    return card;
  }
  const waits = Array.isArray(drive.waits) ? drive.waits : null;
  if (waits === null) {
    card.appendChild(dataNote("The waiting list is unreadable."));
    return card;
  }
  const shown = waits.filter((entry) => hasStr(entry, "ticket"));
  if (shown.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty";
    const mark = document.createElement("span");
    mark.className = "empty__mark";
    empty.appendChild(mark);
    const title = textEl("p", "Nothing waits on a limit");
    title.className = "empty__title";
    empty.appendChild(title);
    let small = "A ticket that waits shows here with the limit that stopped it.";
    const nextIn =
      plan !== null && typeof plan === "object" ? plan.next_pass_in_s : null;
    // The same wait the Home chip names: the pane's formatSpan is
    // the one resolver, never the epoch-target countdown fed a bare
    // duration (which always read past and said "due now"). A wait
    // at or past zero reads due, matching the chip's word.
    if (typeof nextIn === "number" && Number.isFinite(nextIn)) {
      small =
        (nextIn <= 0 ? "Next pass due now. " : "Next pass in " + formatSpan(nextIn) + ". ") +
        small;
    }
    const note = textEl("p", small);
    note.className = "small";
    empty.appendChild(note);
    card.appendChild(empty);
    return card;
  }
  const rows = limitRows(card);
  for (const entry of shown) {
    const row = document.createElement("li");
    row.className = "row";
    const ref = textEl("span", entry.ticket);
    ref.className = "row__label mono";
    row.appendChild(ref);
    const reason = textEl(
      "span",
      typeof entry.reason === "string" && entry.reason !== "" ? entry.reason : "no reason recorded",
    );
    reason.className = "row__text";
    row.appendChild(reason);
    row.appendChild(rowValueText(""));
    rows.appendChild(row);
  }
  return card;
}

function renderLimits(holder) {
  const head = document.createElement("div");
  head.className = "view-head";
  const title = textEl("h1", "Limits");
  title.className = "view-title";
  head.appendChild(title);
  const sub = textEl("span", "Every allowance and cap that can make work wait, and what it means now.");
  sub.className = "t3 small";
  head.appendChild(sub);
  holder.appendChild(head);
  const doc = state.doc;
  if (doc === null || typeof doc !== "object") {
    const pending = textEl("p", "No snapshot yet.");
    pending.className = "row__text";
    holder.appendChild(pending);
    return;
  }
  const nowMs = state.snapshotNowS * 1000;
  const limits = doc.limits !== null && typeof doc.limits === "object" ? doc.limits : {};
  renderVerdict(holder, limits.verdict);
  const grid = document.createElement("div");
  grid.className = "limit-grid";
  grid.appendChild(renderProviderCard(doc.quota, limits.provider, nowMs));
  grid.appendChild(renderGithubCard(doc.github, limits.github));
  grid.appendChild(renderSlotsCard(doc.capacity, doc.drive, doc.resources, limits.slots));
  grid.appendChild(renderDiskCard(doc.disk, limits.disk));
  grid.appendChild(renderHeldCard(doc.holds, doc.drive, nowMs));
  grid.appendChild(renderWaitingCard(doc.drive, doc.plan));
  holder.appendChild(grid);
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
    // A filter over a partial window cannot count the whole feed:
    // older matches past the fetched window stay reachable through
    // the pager, so the count admits more until the limit covers all.
    const filtersPartial = filtersActive && logState.logLimit < logState.total;
    if (filtersPartial) {
      foot.appendChild(
        textEl("p", "Showing " + String(windowed.length) + " matches so far."),
      );
    } else {
      const matchCount = filtersActive ? shown.length : logState.total;
      foot.appendChild(
        textEl("p", "Showing " + String(windowed.length) + " of " + String(matchCount) + "."),
      );
    }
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
    const again = section.querySelector('[data-log-focus="' + CSS.escape(focusKey) + '"]');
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
    logState.failed = true;
    if (parseRoute(window.location.hash).view === "log") {
      render();
    }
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

// Consecutive snapshot-poll failures, for the capped backoff in
// api.js: a good poll resets, every other outcome counts, so a down
// server or a wrong token polls less often until it recovers. The
// last served ETag rides the next poll, so an unchanged snapshot
// answers 304 with no body; a warming server (503 before the first
// build lands) counts as neither success nor failure.
let pollFailures = 0;
let pollTimer = null;
let snapshotEtag = null;

function schedulePoll() {
  if (pollTimer !== null) {
    window.clearTimeout(pollTimer);
  }
  pollTimer = window.setTimeout(() => {
    void pollTick();
  }, nextDelay(pollFailures));
}

async function pollTick() {
  // A render throw below must never kill the loop: the next poll is
  // always rescheduled, so the last good data stays under its banner.
  try {
    await poll();
  } finally {
    schedulePoll();
  }
}

// The served build's age in whole seconds, from the `Age`
// header the server stamps on every snapshot answer, so old builds
// read as old instead of passing for current.
function servedAge(res) {
  const raw = res.headers.get("Age");
  const age = Number.parseInt(raw, 10);
  return Number.isFinite(age) && age >= 0 ? age : 0;
}

async function poll() {
  let res;
  try {
    const headers = {};
    const token = readToken();
    if (token) {
      headers["Authorization"] = "Bearer " + token;
    }
    if (snapshotEtag !== null) {
      headers["If-None-Match"] = snapshotEtag;
    }
    res = await fetch("/v1/snapshot", { headers });
  } catch {
    pollFailures += 1;
    markOffline(false);
    return;
  }
  if (res.status === 401) {
    pollFailures += 1;
    markOffline(true);
    showToken("This server needs a token.");
    return;
  }
  // Warming means the server is up but has no build yet: keep the
  // waiting screen without counting a failure, exactly like the
  // TUI keeps waiting instead of reading down.
  if (res.status === 503) {
    return;
  }
  // An unchanged snapshot keeps the screen: reset the failures,
  // take the served age, and skip the body there is none of.
  if (res.status === 304) {
    pollFailures = 0;
    state.ageS = servedAge(res);
    state.offline = false;
    state.needsToken = false;
    renderFreshness();
    renderOffline();
    return;
  }
  if (!res.ok) {
    pollFailures += 1;
    markOffline(false);
    return;
  }
  let doc;
  try {
    doc = await res.json();
  } catch {
    pollFailures += 1;
    markOffline(false);
    return;
  }
  const nowS = snapshotNow(doc ? doc.fleet_header : null);
  if (nowS === null) {
    pollFailures += 1;
    markOffline(false);
    return;
  }
  pollFailures = 0;
  const etag = res.headers.get("ETag");
  if (typeof etag === "string" && etag !== "") {
    snapshotEtag = etag;
  }
  state.doc = doc;
  state.snapshotNowS = nowS;
  state.ageS = servedAge(res);
  state.offline = false;
  state.needsToken = false;
  hideToken();
  // A failed timeline retries on the next good poll instead of
  // sticking on its error until the ticket changes, and a ready one
  // refetches while its ticket detail stays open so the entries never
  // freeze. Both wait for focus to leave: the render below is skipped
  // while focus sits inside the view.
  if (state.activity.status === "failed") {
    state.activity = { key: null, status: "idle", entries: [], seq: 0 };
  }
  if (
    parseRoute(window.location.hash).view === "ticket" &&
    state.activity.status === "ready"
  ) {
    state.activity = { key: null, status: "idle", entries: [], seq: 0 };
  }
  renderFreshness();
  renderOffline();
  // A snapshot refresh re-matches the open palette, so its groups
  // never name tickets or agents the poll just dropped.
  if (paletteRefs !== null) {
    renderPaletteResults();
  }
  const route = parseRoute(window.location.hash);
  if (route.view === "agent") {
    renderAgentRoute(route);
  }
  // A fresh snapshot redraws every other view, including the limits
  // cards, unless focus sits inside the view: polling never steals
  // focus. This also subsumes the limits-only redraw: one guard.
  // Home compares a volatile-stripped print first, so an idle fleet
  // leaves the verdict live region alone; a real change rebuilds and
  // hands focus back to the link that had it.
  if (route.view === "home") {
    refreshHomeView();
  } else if (route.view !== "agent" && !state.focusInside) {
    renderView(route, nowS);
  }
  if (route.view === "log" && (logState.loaded || logState.failed)) {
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

// The focus handoff: after Escape navigates home, the fresh view
// hands focus to the row link carrying the pane's agent id. A view
// with no such row (today: every view) is a silent no-op.
function focusAgentRow() {
  if (pendingAgentFocus === null) {
    return;
  }
  const id = pendingAgentFocus;
  pendingAgentFocus = null;
  const row = document.querySelector('[data-agent-id="' + CSS.escape(id) + '"]');
  if (row instanceof HTMLElement) {
    row.focus();
  }
}

function render() {
  const route = parseRoute(window.location.hash);
  pendingG = false;
  renderNav(route);
  renderNotice(route);
  if (route.view === "agent") {
    renderAgentRoute(route);
  } else {
    leaveAgentPane();
    renderView(route, state.snapshotNowS);
    focusAgentRow();
    focusPendingNeed();
  }
  renderFreshness();
  renderOffline();
}

document.addEventListener("focusin", (event) => {
  if (document.getElementById("view").contains(event.target)) {
    state.focusInside = true;
  }
});

document.addEventListener("focusout", (event) => {
  const holder = document.getElementById("view");
  if (
    holder.contains(event.target) &&
    !(event.relatedTarget && holder.contains(event.relatedTarget))
  ) {
    state.focusInside = false;
    if (state.doc !== null && state.snapshotNowS !== null) {
      render();
    }
  }
});

// The go-to palette: one dialog over the snapshot, grouping views,
// tickets and agents. A bare number lists every repo carrying it
// (the ambiguous case links each candidate, never a guess); a
// `repo#n` ref, an agent id or a view name narrows to its target.
// Data reaches the DOM as text nodes only, like every other view.
let paletteRefs = null;
let paletteOpener = null;

// The help overlay beside the palette: the KEYS table as a dialog,
// built from the same list the handler matches on.
let helpRefs = null;
let helpOpener = null;

// A pending "g" waits for its follower without a clock: any other
// key consumes it, and navigation clears it, so a stray "g" never
// fires pages later.
let pendingG = false;
// A "n" press off Home navigates first and focuses after the fresh
// view exists, beside the agent-pane handoff above.
let pendingNeedFocus = false;

// Dialog focus returns by id or href, never by node: the poll may
// have rebuilt the view behind the dialog, so a stored node is
// always detached. The key re-queries the opener the way the
// agent-pane handoff does; a missing opener is a silent no-op.
function openerKey(node) {
  if (!(node instanceof HTMLElement)) {
    return null;
  }
  if (node.id !== "") {
    return { id: node.id };
  }
  const href =
    typeof node.getAttribute === "function" ? node.getAttribute("href") : null;
  if (typeof href === "string" && href !== "") {
    return { href };
  }
  return null;
}

function focusOpener(key) {
  if (key === null) {
    return;
  }
  let node = null;
  if (key.id !== undefined) {
    node = document.getElementById(key.id);
  } else {
    node = document.querySelector('[href="' + CSS.escape(key.href) + '"]');
  }
  if (node instanceof HTMLElement) {
    node.focus();
  }
}

function closePalette() {
  if (paletteRefs === null) {
    return;
  }
  paletteRefs.scrim.remove();
  paletteRefs = null;
  focusOpener(paletteOpener);
  paletteOpener = null;
}

function closeKeysHelp() {
  if (helpRefs === null) {
    return;
  }
  helpRefs.scrim.remove();
  helpRefs = null;
  focusOpener(helpOpener);
  helpOpener = null;
}

// One status dot for a palette ticket: a needs-you item outranks the
// row, like the ticket cards do. Agent dots read the server word
// through the shared reader; views carry no status, so no dot is
// drawn for them.
function paletteStatus(row) {
  const needs = needsFor(state.doc, row.repo + "#" + row.number);
  if (needs.length > 0) {
    return { word: "needs you", status: "you" };
  }
  return null;
}

function paletteItem(label, sub, hash, status, meta) {
  return { label, sub: sub || "", hash, status: status || null, meta: meta || "" };
}

// A capped list says how many matches it hid: without the note a
// ninth repo carrying the same number vanishes without a trace. The
// note is text, never a selectable row.
function moreNote(hidden, hint) {
  if (hidden <= 0) {
    return "";
  }
  const matches = hidden === 1 ? "1 more match" : hidden + " more matches";
  return matches + " - " + hint;
}

// A scope narrows the palette to one group: "/" passes the current
// view's scope so it filters that list, while ":" passes none and
// goes anywhere. Views only join the unscoped palette.
function paletteCandidates(query, scope) {
  const text = query.trim();
  const lowered = text.toLowerCase();
  const wantTickets = scope === null || scope === undefined || scope === "tickets";
  const wantAgents = scope === null || scope === undefined || scope === "agents";
  const groups = [];
  if (wantTickets && wantAgents) {
    const viewItems = VIEWS.filter(
      (view) =>
        lowered === "" ||
        view.title.toLowerCase().indexOf(lowered) !== -1 ||
        view.id.indexOf(lowered) !== -1,
    ).map((view) => paletteItem(view.title, "View", view.hash, null, ""));
    if (viewItems.length > 0) {
      groups.push({ title: "Views", items: viewItems });
    }
  }
  const rows = ticketsOf(state.doc);
  const numbered = text.match(/^(?:([^#\s]+)#)?(\d+)$/);
  if (numbered !== null && wantTickets) {
    const repo = numbered[1] === undefined ? null : numbered[1].toLowerCase();
    const number = numbered[2];
    const matched = rows.filter(
      (row) =>
        String(row.number) === number &&
        (repo === null || String(row.repo).toLowerCase() === repo),
    );
    const candidates = matched
      .slice(0, 8)
      .map((row) =>
        paletteItem(
          row.repo + "#" + row.number,
          row.title || "",
          ticketHash(row.repo, row.number),
          paletteStatus(row),
          row.stage || "",
        ),
      );
    if (candidates.length > 0) {
      groups.push({
        title: candidates.length > 1 ? "Tickets matching " + number : "Tickets",
        items: candidates,
        candidates: true,
        more: moreNote(matched.length - candidates.length, "refine with repo#n"),
      });
    }
  } else if (wantTickets && (lowered !== "" || scope === "tickets")) {
    const ticketMatched = rows.filter(
      (row) =>
        lowered === "" ||
        (row.repo + "#" + row.number).toLowerCase().indexOf(lowered) !== -1 ||
        (typeof row.title === "string" && row.title.toLowerCase().indexOf(lowered) !== -1),
    );
    const ticketItems = ticketMatched
      .slice(0, 8)
      .map((row) =>
        paletteItem(
          row.repo + "#" + row.number,
          row.title || "",
          ticketHash(row.repo, row.number),
          paletteStatus(row),
          row.stage || "",
        ),
      );
    if (ticketItems.length > 0) {
      groups.push({
        title: "Tickets",
        items: ticketItems,
        more: moreNote(ticketMatched.length - ticketItems.length, "refine with repo#n"),
      });
    }
  }
  if (wantAgents && (lowered !== "" || scope === "agents")) {
    const agentMatched = agentsOf(state.doc).filter(
      (row) =>
        typeof row.id === "string" &&
        row.id !== "" &&
        (lowered === "" || row.id.toLowerCase().indexOf(lowered) !== -1),
    );
    const agentItems = agentMatched
      .slice(0, 8)
      .map((row) =>
        paletteItem(
          row.id,
          ticketRefOf(row.repo, row.number) || "",
          "#/a/" + encodeURIComponent(row.id),
          { word: rowStatus(row), status: rowStatus(row) },
          typeof row.activity === "string" ? row.activity : "",
        ),
      );
    if (agentItems.length > 0) {
      groups.push({
        title: "Agents",
        items: agentItems,
        more: moreNote(agentMatched.length - agentItems.length, "keep typing to narrow it down"),
      });
    }
  }
  return groups;
}

function renderPaletteResults() {
  if (paletteRefs === null) {
    return;
  }
  // A poll re-match keeps the arrowed-to choice: rows carry their
  // hash, so the same target stays selected when it is still listed.
  const current = paletteRefs.list.querySelector('[role="option"][aria-selected="true"]');
  const keep = current ? current.getAttribute("data-hash") : null;
  const groups = paletteCandidates(paletteRefs.input.value, paletteRefs.scope);
  paletteRefs.list.replaceChildren();
  // The combobox input controls every listed group: their ids keep
  // aria-controls in step across re-matches, so the wiring never
  // names a list the poll just rebuilt away.
  const controlled = [];
  let empty = true;
  groups.forEach((group, gi) => {
    const head = textEl("p", group.title);
    head.className = "palette__group eyebrow";
    paletteRefs.list.appendChild(head);
    const list = document.createElement("ul");
    list.className = "palette__list";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-label", group.title);
    list.id = "palette-list-" + gi;
    controlled.push(list.id);
    group.items.forEach((item, ii) => {
      const row = document.createElement("li");
      row.className = "palette__item";
      row.setAttribute("role", "option");
      row.id = "palette-opt-" + gi + "-" + ii;
      row.setAttribute("data-hash", item.hash);
      // Without a kept choice the first row takes the selection; a kept
      // hash that fell out of the list selects nothing new.
      const isSelected = keep === null ? empty : item.hash === keep;
      empty = false;
      row.setAttribute("aria-selected", isSelected ? "true" : "false");
      if (item.status === null) {
        row.appendChild(document.createElement("span"));
      } else {
        row.appendChild(statusEl(item.status.word, item.status.status));
      }
      const middle = document.createElement("span");
      const ref = textEl("span", item.label);
      ref.className = "ref";
      middle.appendChild(ref);
      if (item.sub !== "") {
        middle.appendChild(textEl("span", " " + item.sub));
        middle.lastChild.className = "t2";
      }
      row.appendChild(middle);
      const meta = textEl("span", item.meta);
      meta.className = "t3";
      row.appendChild(meta);
      row.addEventListener("click", () => {
        const hash = item.hash;
        closePalette();
        window.location.hash = hash;
      });
      row.addEventListener("mousemove", () => {
        markPaletteSelection(row);
      });
      list.appendChild(row);
    });
    paletteRefs.list.appendChild(list);
    // A capped group names its overflow after the list: a plain
    // paragraph, never an option, so arrow keys and Enter skip it.
    if (typeof group.more === "string" && group.more !== "") {
      const overflow = textEl("p", group.more);
      overflow.className = "palette__group t3";
      paletteRefs.list.appendChild(overflow);
    }
  });
  if (controlled.length === 0) {
    paletteRefs.input.removeAttribute("aria-controls");
  } else {
    paletteRefs.input.setAttribute("aria-controls", controlled.join(" "));
  }
  // The rebuild names the kept or first selection on the input, so
  // the combobox and the list agree after every keystroke and poll.
  markPaletteSelection(paletteRefs.list.querySelector('[role="option"][aria-selected="true"]'));
  if (empty) {
    const note = textEl("p", "No matches. Try a ticket number, repo#n, agent id or view name.");
    note.className = "palette__group t3";
    paletteRefs.list.appendChild(note);
  }
}

// Every palette selection change goes through here, never a bare
// attribute write: the row takes aria-selected and the combobox input
// names it through aria-activedescendant, so a screen reader follows
// the arrow keys. A null row clears both.
function markPaletteSelection(row) {
  if (paletteRefs === null) {
    return;
  }
  let active = null;
  for (const other of paletteRefs.list.querySelectorAll('[role="option"]')) {
    const on = other === row;
    other.setAttribute("aria-selected", on ? "true" : "false");
    if (on) {
      active = other;
    }
  }
  if (active === null || active.id === "") {
    paletteRefs.input.removeAttribute("aria-activedescendant");
  } else {
    paletteRefs.input.setAttribute("aria-activedescendant", active.id);
  }
}

function selectedPaletteOption(step) {
  if (paletteRefs === null) {
    return null;
  }
  const options = [...paletteRefs.list.querySelectorAll('[role="option"]')];
  if (options.length === 0) {
    return null;
  }
  let at = options.findIndex((row) => row.getAttribute("aria-selected") === "true");
  if (step !== 0) {
    at = at === -1 ? 0 : (at + step + options.length) % options.length;
    markPaletteSelection(options[at]);
    const current = options[at];
    if (current instanceof HTMLElement && typeof current.scrollIntoView === "function") {
      current.scrollIntoView({ block: "nearest" });
    }
    return null;
  }
  if (at === -1) {
    return null;
  }
  return options[at];
}

// The view's palette scope: "/" filters the list in front of the
// user (agents on Home, tickets on Tickets), while ":" goes
// anywhere. Limits and Log keep the full palette.
function scopeForView(view) {
  if (view === "home" || view === "agent") {
    return "agents";
  }
  if (view === "tickets" || view === "ticket") {
    return "tickets";
  }
  return null;
}

function openPalette(scope) {
  if (paletteRefs !== null) {
    paletteRefs.input.focus();
    return;
  }
  closeKeysHelp();
  paletteOpener = openerKey(document.activeElement);
  const scrim = document.createElement("div");
  scrim.className = "scrim";
  const dialog = document.createElement("div");
  dialog.className = "palette";
  dialog.setAttribute("role", "dialog");
  dialog.setAttribute("aria-label", "Go to");
  const field = document.createElement("div");
  field.className = "palette__field";
  const icon = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  icon.setAttribute("class", "icon");
  icon.setAttribute("aria-hidden", "true");
  const use = document.createElementNS("http://www.w3.org/2000/svg", "use");
  use.setAttribute("href", "#i-search");
  icon.appendChild(use);
  field.appendChild(icon);
  const input = document.createElement("input");
  input.className = "palette__input";
  input.setAttribute("type", "text");
  // The input is the combobox for the listbox rows below: expanded
  // while the palette is open, with the controlled lists and the
  // active option named as the selection moves.
  input.setAttribute("role", "combobox");
  input.setAttribute("aria-expanded", "true");
  input.setAttribute("aria-autocomplete", "list");
  input.setAttribute("aria-label", "Go to");
  input.setAttribute("placeholder", "Ticket number, repo#n, agent id or view");
  input.setAttribute("autocomplete", "off");
  input.setAttribute("autocapitalize", "off");
  input.setAttribute("spellcheck", "false");
  field.appendChild(input);
  const hint = document.createElement("kbd");
  hint.textContent = "Esc";
  field.appendChild(hint);
  dialog.appendChild(field);
  const list = document.createElement("div");
  dialog.appendChild(list);
  const foot = document.createElement("div");
  foot.className = "palette__foot";
  foot.appendChild(textEl("span", "Up and Down move"));
  foot.appendChild(textEl("span", "Enter opens"));
  foot.appendChild(textEl("span", "Esc closes"));
  dialog.appendChild(foot);
  scrim.appendChild(dialog);
  scrim.addEventListener("click", (event) => {
    if (event.target === scrim) {
      closePalette();
    }
  });
  document.body.appendChild(scrim);
  paletteRefs = { scrim, input, list, scope: scope === undefined ? null : scope };
  input.addEventListener("input", renderPaletteResults);
  renderPaletteResults();
  input.focus();
}

function buildKeysHelp() {
  const dialog = document.createElement("div");
  dialog.className = "palette";
  dialog.setAttribute("role", "dialog");
  dialog.setAttribute("aria-label", "Keyboard shortcuts");
  const field = document.createElement("div");
  field.className = "palette__field";
  field.appendChild(textEl("span", "Keyboard shortcuts"));
  const hint = document.createElement("kbd");
  hint.textContent = "Esc";
  field.appendChild(hint);
  dialog.appendChild(field);
  const list = document.createElement("div");
  list.className = "palette__list";
  const table = document.createElement("dl");
  table.className = "keys";
  for (const entry of KEYS) {
    const keys = document.createElement("dt");
    for (const token of entry.combo.split(" ")) {
      const key = document.createElement("kbd");
      key.textContent = token;
      keys.appendChild(key);
    }
    table.appendChild(keys);
    const help = document.createElement("dd");
    help.textContent = entry.help;
    table.appendChild(help);
  }
  list.appendChild(table);
  dialog.appendChild(list);
  const foot = document.createElement("div");
  foot.className = "palette__foot";
  foot.appendChild(textEl("span", "Esc closes"));
  dialog.appendChild(foot);
  return dialog;
}

function openKeysHelp() {
  if (helpRefs !== null) {
    return;
  }
  closePalette();
  helpOpener = openerKey(document.activeElement);
  const scrim = document.createElement("div");
  scrim.className = "scrim";
  scrim.appendChild(buildKeysHelp());
  scrim.addEventListener("click", (event) => {
    if (event.target === scrim) {
      closeKeysHelp();
    }
  });
  document.body.appendChild(scrim);
  helpRefs = { scrim };
}

// The rows the selection keys walk: ticket cards, agent rows, the
// Needs-you actions and the verdict chips, in page order. Focus is
// the selection, so the visible focus ring always shows where `j`,
// `k` and `Enter` act.
function selectableLinks() {
  const holder = document.getElementById("view");
  return [...holder.querySelectorAll("a.tcard, a.agent[href], .need__side a, .verdict__chips a")].filter(
    (node) => node.getAttribute("href") !== null,
  );
}

function moveSelection(step) {
  const links = selectableLinks();
  if (links.length === 0) {
    return;
  }
  const at = links.indexOf(document.activeElement);
  const next = at === -1 ? (step > 0 ? 0 : links.length - 1) : (at + step + links.length) % links.length;
  links[next].focus();
}

function activateSelection(event) {
  const holder = document.getElementById("view");
  const active = document.activeElement;
  if (active instanceof HTMLAnchorElement && holder.contains(active)) {
    event.preventDefault();
    active.click();
  }
}

// The peek toggle: on an agent route `p` closes the pane like `Esc`;
// elsewhere it opens the pane of the focused agent row, or of the
// first agent row when nothing is focused.
function togglePeek(event) {
  const route = parseRoute(window.location.hash);
  if (route.view === "agent") {
    event.preventDefault();
    pendingAgentFocus = agentOpenerId;
    agentOpenerId = null;
    window.location.hash = "#/";
    return;
  }
  const active = document.activeElement;
  const focused =
    active instanceof HTMLElement ? active.closest("a.agent[href]") : null;
  const first = document.querySelector("#view a.agent[href]");
  const target = focused || first;
  if (target instanceof HTMLAnchorElement) {
    event.preventDefault();
    target.click();
  }
}

// `n` focuses the first Needs-you action on Home, navigating there
// first when another view is open; the flag below focuses after the
// fresh view exists. With no needs-you items anywhere there is
// nothing to jump to, so the key is a silent no-op.
function focusFirstNeed(event) {
  const section =
    state.doc !== null && typeof state.doc === "object" ? state.doc.needs_you : null;
  const items =
    section !== null && typeof section === "object" && Array.isArray(section.items)
      ? section.items
      : [];
  if (items.length === 0) {
    return;
  }
  const route = parseRoute(window.location.hash);
  const first = document.querySelector("#view .need a");
  if (route.view === "home" && first instanceof HTMLElement) {
    event.preventDefault();
    first.focus();
    return;
  }
  event.preventDefault();
  pendingNeedFocus = true;
  if (route.view !== "home") {
    window.location.hash = "#/";
  } else {
    render();
  }
}

function focusPendingNeed() {
  if (!pendingNeedFocus) {
    return;
  }
  pendingNeedFocus = false;
  const first = document.querySelector("#view .need a");
  if (first instanceof HTMLElement) {
    first.focus();
  }
}

// Escape closes the agent pane and returns focus to the row that
// opened it. The press only records the pane's id and navigates
// home; the home render moves focus, after the fresh view exists.
// Polling never moves focus; only this hand press does.
function closeAgentPane(event) {
  if (parseRoute(window.location.hash).view !== "agent") {
    return;
  }
  event.preventDefault();
  pendingAgentFocus = agentOpenerId;
  agentOpenerId = null;
  window.location.hash = "#/";
}

// One keydown listener for every shortcut in KEYS. The palette and
// the help overlay own their keys while open; every other key is
// ignored while an input has focus.
window.addEventListener("keydown", (event) => {
  if (paletteRefs !== null) {
    if (event.key === "ArrowDown") {
      event.preventDefault();
      selectedPaletteOption(1);
    } else if (event.key === "ArrowUp") {
      event.preventDefault();
      selectedPaletteOption(-1);
    } else if (event.key === "Enter") {
      const current = selectedPaletteOption(0);
      if (current instanceof HTMLElement) {
        event.preventDefault();
        current.click();
      }
    } else if (event.key === "Escape") {
      event.preventDefault();
      closePalette();
    }
    return;
  }
  if (helpRefs !== null) {
    if (event.key === "Escape" || event.key === "?") {
      event.preventDefault();
      closeKeysHelp();
    }
    return;
  }
  if (
    event.target instanceof HTMLElement &&
    (event.target.tagName === "INPUT" ||
      event.target.tagName === "TEXTAREA" ||
      event.target.tagName === "SELECT" ||
      event.target.isContentEditable)
  ) {
    return;
  }
  if (event.ctrlKey || event.metaKey || event.altKey) {
    pendingG = false;
    return;
  }
  const combo = shortcutFor(event, pendingG);
  pendingG = false;
  if (event.key === "g" && !event.shiftKey) {
    pendingG = true;
    return;
  }
  const entry = keyEntry(combo);
  if (entry === null) {
    return;
  }
  if (entry.go !== undefined && entry.go !== null) {
    window.location.hash = entry.go;
    return;
  }
  if (combo === "j") {
    moveSelection(1);
  } else if (combo === "k") {
    moveSelection(-1);
  } else if (combo === "Enter") {
    activateSelection(event);
  } else if (combo === "p") {
    togglePeek(event);
  } else if (combo === "n") {
    focusFirstNeed(event);
  } else if (combo === "/") {
    event.preventDefault();
    openPalette(scopeForView(parseRoute(window.location.hash).view));
  } else if (combo === ":") {
    event.preventDefault();
    openPalette(null);
  } else if (combo === "?") {
    event.preventDefault();
    openKeysHelp();
  } else if (combo === "Esc") {
    closeAgentPane(event);
  }
});

window.addEventListener("hashchange", () => {
  closePalette();
  closeKeysHelp();
  render();
});

const goToButton = document.getElementById("go-to");
if (goToButton instanceof HTMLButtonElement) {
  goToButton.addEventListener("click", () => openPalette(null));
}
const keysButton = document.getElementById("keys-help");
if (keysButton instanceof HTMLButtonElement) {
  keysButton.addEventListener("click", openKeysHelp);
}
if (typeof window.matchMedia === "function") {
  window.matchMedia("(max-width: 760px)").addEventListener("change", () => {
    if (state.doc !== null && !state.focusInside) {
      render();
    }
  });
}
bindToken();
render();
void pollTick();
window.setInterval(tick, TICK_MS);
