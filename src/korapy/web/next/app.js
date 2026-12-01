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

import {
  AGENT_STATUSES,
  PROJECT_MODES,
  QUIET_AFTER_S,
  STAGES,
  STUCK_AFTER_S,
} from "./words.js";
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
  limits: "The limits view lands in a later ticket.",
  agent: "The agent pane lands in a later ticket.",
};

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
  activity: { key: null, status: "idle", entries: [] },
  folded: new Set(),
};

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

function parseRoute(raw) {
  const query = hashQuery(raw);
  const hash = (raw || "").split("?")[0];
  if (hash === "" || hash === "#" || hash === "#/") {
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
      return { view: "ticket", repo: parts[0], number: parts[1], project: queryParam(query, "project") };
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

function formatClock(value) {
  if (typeof value === "number" && Number.isFinite(value)) {
    return formatTime(value);
  }
  if (typeof value === "string") {
    const ms = Date.parse(value);
    if (Number.isFinite(ms)) {
      return formatTime(Math.floor(ms / 1000));
    }
  }
  return "--:--";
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

function ageText(nowS, stamp) {
  if (typeof stamp !== "number" || !Number.isFinite(stamp)) {
    return null;
  }
  const age = Math.max(0, Math.floor(nowS - stamp));
  return formatAge(age);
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

function ticketRef(route) {
  return route.repo === null ? "#" + route.number : route.repo + "#" + route.number;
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

function agentFor(doc, repo, number) {
  const rows = agentsOf(doc).filter((row) => row.repo === repo && row.number === number);
  return (
    rows.find((row) => row.role === "worker") ||
    rows.find((row) => row.role !== "reviewer") ||
    rows[0] ||
    null
  );
}

// The agent status word for a snapshot agent row. The agent pane reuses
// this one function, so cards and detail never disagree. A needs-you
// item (lost, failed) outranks the row: the caller checks it first,
// because the row alone cannot tell quiet from lost.
function agentStatus(row) {
  let status = "quiet";
  if (row && typeof row === "object") {
    if (row.derived === "failed") {
      status = "failed";
    } else if (row.state === "finished") {
      status = "ended";
    } else if (row.state === "live") {
      status =
        typeof row.idle_s === "number" && row.idle_s > QUIET_AFTER_S ? "quiet" : "running";
    } else if (row.state === "stale") {
      status = "quiet";
    }
  }
  if (!Object.hasOwn(AGENT_STATUSES, status)) {
    return "quiet";
  }
  return status;
}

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

// The "lost" comparison below is defensive: agentStatus never returns
// it today (a row alone cannot tell quiet from lost), so lost tone
// currently arrives through the needs-you path; the comparison keeps
// cards correct if agentStatus ever learns the lost word.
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
  if (agent && (agentStatus(agent) === "lost" || agentStatus(agent) === "failed")) {
    return "err";
  }
  return null;
}

function ticketHash(repo, number) {
  return "#/t/" + repo + "/" + String(number);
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
    words = "lost" + (ageText(nowS, lost.since) ? " " + ageText(nowS, lost.since) : "");
  } else if (failed) {
    status = "failed";
    words = "failed" + (ageText(nowS, failed.since) ? " " + ageText(nowS, failed.since) : "");
  } else if (agent && row.stage === "working") {
    status = agentStatus(agent);
    const age = ageText(nowS, agent.started_at) || ageText(nowS, agent.last_seen);
    words = status + (age ? " " + age : "");
  }
  if (row.stage === "merged") {
    const age = ageText(nowS, row.since);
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
  const age = ageText(nowS, row.since);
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
    title.appendChild(linkEl(band.ticket, "#/t/" + band.ticket.replace("#", "/")));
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
  return formatAge(seconds);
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
      textEl("span", "Worker " + agent.id + " is on this ticket. "),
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
  const age = ageText(nowS, row.since);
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
        linkEl("worker " + agent.id, "#/a/" + agent.id),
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
    const time = textEl("time", formatClock(entry.at).slice(0, 5));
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
    state.activity = { key, status: "loading", entries: [] };
    loadTimeline(readToken()).then(
      (data) => {
        if (state.activity.key !== key) {
          return;
        }
        const entries = data && Array.isArray(data.entries) ? data.entries : [];
        state.activity = {
          key,
          status: "ready",
          entries: entries.filter((entry) =>
            timelineMatches(entry, key, String(row.number), row.project),
          ),
        };
        if (!state.focusInside) {
          render();
        }
      },
      () => {
        if (state.activity.key !== key) {
          return;
        }
        state.activity = { key, status: "failed", entries: [] };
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
    section.appendChild(textEl("h2", "No ticket " + ticketRef(route) + " yet"));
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
    row.stage + (ageText(nowS, row.since) ? " " + ageText(nowS, row.since) : ""),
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
    limits: "Limits",
    log: "Log",
    ticket: "Ticket",
    agent: "Agent",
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
  if (route.view === "agent") {
    const ref = textEl("p", "");
    ref.className = "ref";
    ref.id = "agent-ref";
    section.appendChild(ref);
  }
  section.appendChild(textEl("p", PLACEHOLDERS[route.view] || PLACEHOLDERS.home));
  holder.appendChild(section);
}

function renderView(route, nowS) {
  const holder = document.getElementById("view");
  const top = window.scrollY;
  holder.replaceChildren();
  if (route.view === "tickets" || route.view === "ticket") {
    renderTickets(holder, state.doc, route, nowS);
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
  // A failed timeline retries on the next good poll instead of
  // sticking on its error until the ticket changes, and a ready one
  // refetches while its ticket detail stays open so the entries never
  // freeze. Both wait for focus to leave: the render below is skipped
  // while focus sits inside the view.
  if (state.activity.status === "failed") {
    state.activity = { key: null, status: "idle", entries: [] };
  }
  if (
    parseRoute(window.location.hash).view === "ticket" &&
    state.activity.status === "ready"
  ) {
    state.activity = { key: null, status: "idle", entries: [] };
  }
  renderFreshness();
  renderOffline();
  if (!state.focusInside) {
    renderView(parseRoute(window.location.hash), nowS);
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
}

function render() {
  const route = parseRoute(window.location.hash);
  renderNav(route);
  renderNotice(route);
  renderView(route, state.snapshotNowS);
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

window.addEventListener("hashchange", render);
if (typeof window.matchMedia === "function") {
  window.matchMedia("(max-width: 760px)").addEventListener("change", () => {
    if (state.doc !== null && !state.focusInside) {
      render();
    }
  });
}
render();
poll();
window.setInterval(poll, POLL_MS);
window.setInterval(tick, TICK_MS);
