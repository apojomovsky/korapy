// korapy /next agent pane: one agent's facts and its live peek.
//
// The pane renders at #/a/<id>: a right-hand pane on wide screens, a
// full-screen sheet on phones (both from components.css). Data reaches
// the DOM as text nodes only, never as markup strings. Every age on
// the pane derives from the snapshot's own now, passed in as nowS, so
// old data reads as old instead of passing for current.
//
// The peek polls GET /v1/peek every PEEK_POLL_MS while the pane is
// open and the page visible, never otherwise. Pausing, hiding the page
// or closing the pane stops the interval; nothing is left running.

import { AGENT_STATUSES } from "./words.js";
import { PEEK_POLL_MS, loadPeek } from "../api.js";

// Seconds of silence before a live agent reads quiet. The fallback
// when a snapshot predates the header stamp below, kept equal to the
// registry default by the suite. Every view reads the bound through
// quietBound, so tuning registry.stale_s moves all views together.
export const QUIET_AFTER_S = 600;

// The quiet bound in force: the snapshot header's, else the fallback.
export function quietBound(doc) {
  const header = doc && typeof doc === "object" ? doc.fleet_header : null;
  const bound = header && typeof header === "object" ? header.stale_s : null;
  if (typeof bound === "number" && Number.isFinite(bound) && bound > 0) {
    return bound;
  }
  return QUIET_AFTER_S;
}

// The miss wordings, stated in words per the spec: an unknown id names
// the miss, and a not-available peek states the miss, never a blank.
export const UNKNOWN_AGENT_TEXT = "this agent is no longer listed";
export const NO_SESSION_TEXT = "no session to peek";
export const NO_TICKET_TEXT = "no ticket, no peek";

// The row the pane names, or null when nothing matches. Never a
// guessed neighbour: an unknown id renders the miss wording.
export function findAgent(doc, id) {
  const rows = doc && Array.isArray(doc.agents) ? doc.agents : [];
  for (const row of rows) {
    if (row !== null && typeof row === "object" && String(row.id) === String(id)) {
      return row;
    }
  }
  return null;
}

// One agent's status word from the registry state, the outcome guess,
// the silence since its last output and the command it runs. The
// single classifier for every view: the Home running list, the
// shell's tickets cards and this pane all import it, so stale reads
// lost everywhere (the section-2 table) and a new state can never
// split the views. A live row carrying the snapshot's command reads
// running past the quiet bound: the agent is silent because the
// command holds it, not because it went quiet. The shown words read
// through AGENT_STATUSES, the one table of words.
export function agentStatus(row, quietAfterS = QUIET_AFTER_S) {
  let word = "unknown";
  if (row !== null && typeof row === "object") {
    if (row.state === "finished") {
      if (row.derived === "failed" || row.derived === "timed-out") {
        word = "failed";
      } else {
        word = "ended";
      }
    } else if (row.state === "stale") {
      word = "lost";
    } else if (
      row.state === "live" &&
      typeof row.command === "string" &&
      row.command !== ""
    ) {
      word = "running";
    } else if (
      typeof row.idle_s === "number" &&
      Number.isFinite(row.idle_s) &&
      row.idle_s >= quietAfterS
    ) {
      word = "quiet";
    } else {
      word = "running";
    }
  }
  return Object.hasOwn(AGENT_STATUSES, word) ? word : "unknown";
}

// The ticket stage for an agent row, from the snapshot's tickets
// section, or null when the section is absent or names nothing for the
// row. The caller omits the Stage row on null.
export function stageFor(doc, row) {
  const tickets = doc && Array.isArray(doc.tickets) ? doc.tickets : null;
  if (tickets === null || row === null || typeof row !== "object") {
    return null;
  }
  if (row.repo === null || row.repo === undefined || row.number === null || row.number === undefined) {
    return null;
  }
  for (const ticket of tickets) {
    if (ticket !== null && typeof ticket === "object" && ticket.repo === row.repo && ticket.number === row.number) {
      if (typeof ticket.stage === "string" && ticket.stage !== "") {
        return {
          stage: ticket.stage,
          round: typeof ticket.round === "number" ? ticket.round : null,
        };
      }
      return null;
    }
  }
  return null;
}

// The repo#number ref format, owned here: the shell's ticket branch
// and this pane both render through it, so the shape cannot drift.
export function ticketRefOf(repo, number) {
  if (repo === null || repo === undefined || number === null || number === undefined) {
    return null;
  }
  return String(repo) + "#" + String(number);
}

// The ticket ref for a row, or null for a ticketless row.
export function ticketRef(row) {
  if (row === null || typeof row !== "object") {
    return null;
  }
  return ticketRefOf(row.repo, row.number);
}

// The tickets-view hash for a ticketed row.
export function openTicketHash(row) {
  return "#/t/" + encodeURIComponent(String(row.repo)) + "/" + encodeURIComponent(String(row.number));
}

export function capFirst(word) {
  if (typeof word !== "string" || word === "") {
    return "unknown";
  }
  return word.charAt(0).toUpperCase() + word.slice(1);
}

// A duration in pane words: running for reads a duration, never an
// age. Missing data reads not reported, never a busy zero. The
// shell's freshness line renders through this too, so the two agree
// by construction instead of each keeping a copy.
export function formatSpan(totalS) {
  if (typeof totalS !== "number" || !Number.isFinite(totalS)) {
    return "not reported";
  }
  const secs = Math.max(0, Math.floor(totalS));
  if (secs < 60) {
    return secs + " s";
  }
  const mins = Math.floor(secs / 60);
  if (mins < 60) {
    return mins + " min";
  }
  const hours = Math.floor(mins / 60);
  if (hours < 48) {
    const rest = mins - hours * 60;
    return rest === 0 ? hours + " h" : hours + " h " + rest + " m";
  }
  return Math.floor(hours / 24) + " d";
}

// An age in pane words: last output reads an age, never a duration.
export function formatAgo(totalS) {
  const span = formatSpan(totalS);
  return span === "not reported" ? span : span + " ago";
}

// One peek stamp as wall-clock hours, minutes and seconds. The server
// stamps the machine offset; the pane only slices its fields, never
// converting through Date, so the reading stays in machine time.
export function wallTime(stamp) {
  if (typeof stamp !== "string") {
    return "unknown";
  }
  const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?/.exec(stamp);
  if (match === null) {
    return stamp;
  }
  return match[4] + ":" + match[5] + ":" + (match[6] === undefined ? "00" : match[6]);
}

function textEl(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
}

function stageText(stage) {
  if (stage === null) {
    return "";
  }
  const base = capFirst(stage.stage);
  if (stage.round !== null && stage.round >= 1) {
    return base + ", round " + stage.round;
  }
  return base;
}

function modelName(row) {
  if (row !== null && typeof row === "object" && typeof row.model === "string" && row.model !== "") {
    return row.model;
  }
  return "not recorded";
}

function modelRest(row) {
  const parts = [];
  if (row !== null && typeof row === "object") {
    if (typeof row.runtime === "string" && row.runtime !== "") {
      parts.push("on " + row.runtime);
    }
    if (typeof row.profile === "string" && row.profile !== "") {
      parts.push("profile " + row.profile);
    }
  }
  return parts.join(", ");
}

function projectName(row) {
  if (row !== null && typeof row === "object" && typeof row.project === "string" && row.project !== "") {
    return row.project;
  }
  return "not recorded";
}

function roleName(row) {
  if (row !== null && typeof row === "object" && typeof row.role === "string" && row.role !== "") {
    return row.role;
  }
  return "role not recorded";
}

function titleOf(row) {
  if (row !== null && typeof row === "object" && typeof row.title === "string" && row.title !== "") {
    return row.title;
  }
  return "untitled";
}

function runSeconds(agent, nowS) {
  if (typeof nowS !== "number" || agent === null || typeof agent !== "object") {
    return null;
  }
  if (typeof agent.started_at !== "number" || !Number.isFinite(agent.started_at)) {
    return null;
  }
  return nowS - agent.started_at;
}

function outSeconds(agent, nowS) {
  if (typeof nowS !== "number" || agent === null || typeof agent !== "object") {
    return null;
  }
  if (typeof agent.last_seen !== "number" || !Number.isFinite(agent.last_seen)) {
    return null;
  }
  return nowS - agent.last_seen;
}

// The pane shell: header, facts, buttons and the peek well. Every
// datum lands through textContent, so peek output can never become
// markup. Returns the live node refs the updater writes into.
export function buildAgentPane(holder, ctx) {
  const agent = ctx.agent;
  const ref = ticketRef(agent);
  const status = agentStatus(agent, quietBound(ctx.doc));

  const heading = textEl("h1", "Agent " + (ref === null ? String(agent.id) : ref));
  heading.className = "visually-hidden";

  // No layout wrapper: the two-column list-plus-pane grid belongs to
  // the Home and Tickets views (later tickets). The standalone pane
  // is one card; the phone sheet and the wide-pane facts grid come
  // from components.css unchanged.
  const pane = document.createElement("aside");
  pane.className = "card pane pane--sheet pane--wide";
  pane.setAttribute("aria-label", "Agent " + (ref === null ? String(agent.id) : ref));

  const back = textEl("a", "Back");
  back.className = "btn btn--ghost pane__back";
  back.setAttribute("href", "#/");

  const head = document.createElement("div");
  head.className = "pane__head";
  const top = document.createElement("div");
  top.className = "pane__top";
  const refEl = textEl("span", ref === null ? String(agent.id) : ref);
  refEl.className = "pane__ref";
  refEl.id = "pane-title";
  top.appendChild(refEl);
  const roleEl = textEl("span", roleName(agent));
  roleEl.className = "chip";
  top.appendChild(roleEl);
  const statusEl = textEl("span", status);
  statusEl.className = "pill status";
  statusEl.setAttribute("data-status", status);
  top.appendChild(statusEl);
  head.appendChild(top);
  const titleEl = textEl("h2", titleOf(agent));
  titleEl.className = "pane__title";
  head.appendChild(titleEl);

  const facts = document.createElement("dl");
  facts.className = "facts";
  const doingDd = textEl("dd", "");
  facts.appendChild(textEl("dt", "Doing"));
  facts.appendChild(doingDd);
  const stageDt = textEl("dt", "Stage");
  const stageDd = textEl("dd", "");
  facts.appendChild(stageDt);
  facts.appendChild(stageDd);
  const runDd = document.createElement("dd");
  const runNode = document.createTextNode("");
  runDd.appendChild(runNode);
  runDd.appendChild(document.createTextNode(" "));
  const outSpan = document.createElement("span");
  outSpan.className = "t3";
  runDd.appendChild(outSpan);
  facts.appendChild(textEl("dt", "Running for"));
  facts.appendChild(runDd);
  const modelDd = document.createElement("dd");
  const modelNameEl = document.createElement("span");
  modelNameEl.className = "mono";
  const modelRestEl = document.createElement("span");
  modelRestEl.className = "t3";
  modelDd.appendChild(modelNameEl);
  modelDd.appendChild(document.createTextNode(" "));
  modelDd.appendChild(modelRestEl);
  facts.appendChild(textEl("dt", "Model"));
  facts.appendChild(modelDd);
  const projectDd = textEl("dd", "");
  facts.appendChild(textEl("dt", "Project"));
  facts.appendChild(projectDd);
  const agentDd = document.createElement("dd");
  const agentIdEl = document.createElement("span");
  agentIdEl.className = "mono";
  agentDd.appendChild(agentIdEl);
  facts.appendChild(textEl("dt", "Agent"));
  facts.appendChild(agentDd);

  const buttons = document.createElement("div");
  buttons.className = "btn-row";
  // Full-size buttons: the phone sheet keeps the tap-height .btn,
  // never the short .btn--sm, so every pane target meets 44 px.
  const pauseButton = textEl("button", "Pause peek");
  pauseButton.className = "btn";
  pauseButton.setAttribute("type", "button");
  buttons.appendChild(pauseButton);
  let ticketLink = null;
  if (ref !== null) {
    ticketLink = textEl("a", "Open ticket");
    ticketLink.className = "btn";
    ticketLink.setAttribute("href", openTicketHash(agent));
    buttons.appendChild(ticketLink);
  }
  const copyButton = textEl("button", "Copy link");
  copyButton.className = "btn btn--ghost";
  copyButton.setAttribute("type", "button");
  buttons.appendChild(copyButton);

  const log = document.createElement("div");
  log.className = "log log--tall";
  const bar = document.createElement("div");
  bar.className = "log__bar";
  const barStatus = textEl("span", "Live");
  barStatus.className = "status";
  barStatus.setAttribute("data-status", "running");
  bar.appendChild(barStatus);
  bar.appendChild(textEl("span", "last 50 lines, read-only"));
  bar.appendChild(textEl("span", "every " + Math.round(PEEK_POLL_MS / 1000) + " s while open"));
  log.appendChild(bar);
  const announce = textEl("p", "");
  announce.className = "visually-hidden";
  announce.setAttribute("role", "status");
  log.appendChild(announce);
  const linesEl = document.createElement("ol");
  linesEl.className = "log__lines";
  linesEl.setAttribute("aria-label", "Recent output");
  log.appendChild(linesEl);
  const footEl = textEl("p", "Older lines are in the session file.");
  footEl.className = "log__foot";
  footEl.hidden = true;
  log.appendChild(footEl);

  pane.appendChild(back);
  pane.appendChild(head);
  pane.appendChild(facts);
  pane.appendChild(buttons);
  if (ref === null) {
    pauseButton.disabled = true;
    const noTicket = textEl("p", NO_TICKET_TEXT);
    pane.appendChild(noTicket);
  } else {
    pane.appendChild(log);
  }
  holder.appendChild(heading);
  holder.appendChild(pane);

  const refs = {
    statusEl,
    roleEl,
    refEl,
    titleEl,
    doingDd,
    stageDt,
    stageDd,
    runNode,
    outSpan,
    modelNameEl,
    modelRestEl,
    projectDd,
    agentIdEl,
    pauseButton,
    linesEl,
    announce,
    barStatus,
    footEl,
  };
  updateAgentPane(refs, ctx);

  pauseButton.addEventListener("click", () => {
    setPeekPaused(!isPeekPaused());
  });
  copyButton.addEventListener("click", async () => {
    const link = window.location.origin + window.location.pathname + "#/a/" + encodeURIComponent(String(agent.id));
    try {
      if (!window.navigator.clipboard) {
        throw new Error("no clipboard");
      }
      await window.navigator.clipboard.writeText(link);
      announce.textContent = "Link copied.";
    } catch {
      announce.textContent = "Copy failed.";
    }
  });
  if (ref !== null) {
    startPeek(
      { token: ctx.token || null, repo: agent.repo, number: agent.number, role: agent.role },
      refs,
    );
  }
  return refs;
}

// The in-place fact update: text nodes only, so a poll never moves
// focus and never rebuilds the buttons the hand may hold.
export function updateAgentPane(refs, ctx) {
  const agent = ctx.agent;
  const stage = stageFor(ctx.doc, agent);
  const status = agentStatus(agent, quietBound(ctx.doc));
  const ref = ticketRef(agent);
  refs.refEl.textContent = ref === null ? String(agent.id) : ref;
  refs.roleEl.textContent = roleName(agent);
  refs.statusEl.textContent = status;
  refs.statusEl.setAttribute("data-status", status);
  refs.titleEl.textContent = titleOf(agent);
  refs.doingDd.textContent =
    agent !== null && typeof agent === "object" && typeof agent.doing === "string" && agent.doing !== ""
      ? agent.doing
      : "unknown";
  if (stage === null) {
    refs.stageDt.hidden = true;
    refs.stageDd.hidden = true;
  } else {
    refs.stageDt.hidden = false;
    refs.stageDd.hidden = false;
    refs.stageDd.textContent = stageText(stage);
  }
  refs.runNode.textContent = formatSpan(runSeconds(agent, ctx.nowS));
  const outS = outSeconds(agent, ctx.nowS);
  refs.outSpan.textContent = outS === null ? "" : "last output " + formatAgo(outS);
  refs.modelNameEl.textContent = modelName(agent);
  refs.modelRestEl.textContent = modelRest(agent);
  refs.projectDd.textContent = projectName(agent);
  refs.agentIdEl.textContent = agent !== null && typeof agent === "object" ? String(agent.id) : "unknown";
}

// The unknown-id pane: states the miss, never a guessed neighbour.
export function renderUnknownPane(holder, id) {
  holder.replaceChildren();
  const section = document.createElement("section");
  section.className = "card";
  section.setAttribute("aria-label", "Agent");
  const heading = textEl("h1", "Agent");
  heading.className = "visually-hidden";
  section.appendChild(heading);
  section.appendChild(textEl("p", UNKNOWN_AGENT_TEXT + " (" + String(id) + ")"));
  holder.appendChild(section);
}

// The peek poll: one interval beside the snapshot poll, started when
// the pane opens and stopped when it closes. The page-hidden pause,
// the hand pause and the close all clear the same interval, so no
// interval is ever left running behind a closed pane.
let peekTimer = null;
let peekPaused = false;
let peekTarget = null;
let peekEls = null;

export function isPeekPaused() {
  return peekPaused;
}

export function isPeekActive() {
  return peekTimer !== null;
}

function updatePauseButton() {
  if (peekEls === null) {
    return;
  }
  peekEls.pauseButton.textContent = peekPaused ? "Resume peek" : "Pause peek";
}

function updateBarStatus() {
  if (peekEls === null) {
    return;
  }
  if (peekPaused) {
    peekEls.barStatus.textContent = "Paused";
    peekEls.barStatus.setAttribute("data-status", "held");
  } else {
    peekEls.barStatus.textContent = "Live";
    peekEls.barStatus.setAttribute("data-status", "running");
  }
}

function onVisibility() {
  if (peekTarget === null || peekEls === null) {
    return;
  }
  if (document.hidden) {
    if (peekTimer !== null) {
      window.clearInterval(peekTimer);
      peekTimer = null;
    }
    return;
  }
  if (!peekPaused && peekTimer === null) {
    void tickPeek();
    peekTimer = window.setInterval(() => {
      void tickPeek();
    }, PEEK_POLL_MS);
  }
}

// One peek poll: the ticket's bounded lines, or the miss in words. A
// failure keeps the old lines and says it retries on the next cadence.
async function tickPeek() {
  if (peekTarget === null || peekEls === null) {
    return;
  }
  if (document.hidden || peekPaused) {
    return;
  }
  const target = peekTarget;
  const els = peekEls;
  let reply = null;
  try {
    reply = await loadPeek(target.token, target.repo, target.number, target.role);
  } catch {
    reply = null;
  }
  if (target !== peekTarget || els !== peekEls) {
    return;
  }
  if (reply !== null && reply.status === 200 && reply.data && reply.data.peek) {
    const peek = reply.data.peek;
    if (peek.state === "ready") {
      renderPeekLines(els.linesEl, Array.isArray(peek.lines) ? peek.lines : []);
      els.footEl.hidden = !peek.truncated;
      els.announce.textContent = "";
    } else {
      renderPeekMissing(els);
    }
  } else {
    els.announce.textContent = "peek unavailable, retrying";
  }
}

// The peek lines as list items: one text node per line, newest last.
// An empty ready peek says so; a miss states it in the same shape.
export function renderPeekLines(linesEl, lines) {
  const pinned = linesEl.scrollHeight - linesEl.scrollTop - linesEl.clientHeight < 4;
  linesEl.replaceChildren();
  const rows = Array.isArray(lines) ? lines : [];
  if (rows.length === 0) {
    const alone = document.createElement("li");
    alone.className = "log__line";
    const span = document.createElement("span");
    span.className = "log__text";
    span.appendChild(document.createTextNode("no output yet"));
    alone.appendChild(span);
    linesEl.appendChild(alone);
    return;
  }
  for (const row of rows) {
    const line = document.createElement("li");
    line.className = "log__line";
    const time = document.createElement("time");
    time.textContent = wallTime(row !== null && typeof row === "object" ? row.at : null);
    line.appendChild(time);
    const span = document.createElement("span");
    span.className = "log__text";
    const text = row !== null && typeof row === "object" && row.text !== null && row.text !== undefined
      ? String(row.text)
      : "unknown";
    span.appendChild(document.createTextNode(text));
    line.appendChild(span);
    linesEl.appendChild(line);
  }
  if (pinned) {
    linesEl.scrollTop = linesEl.scrollHeight;
  }
}

export function renderPeekMissing(els) {
  els.linesEl.replaceChildren();
  const alone = document.createElement("li");
  alone.className = "log__line";
  const span = document.createElement("span");
  span.className = "log__text";
  span.textContent = NO_SESSION_TEXT;
  alone.appendChild(span);
  els.linesEl.appendChild(alone);
  els.footEl.hidden = true;
  els.announce.textContent = "";
}

export function startPeek(target, els) {
  stopPeek();
  peekPaused = false;
  peekTarget = target;
  peekEls = els;
  updatePauseButton();
  updateBarStatus();
  els.announce.textContent = "loading the peek";
  document.addEventListener("visibilitychange", onVisibility);
  if (document.hidden) {
    return;
  }
  void tickPeek();
  peekTimer = window.setInterval(() => {
    void tickPeek();
  }, PEEK_POLL_MS);
}

export function stopPeek() {
  if (peekTimer !== null) {
    window.clearInterval(peekTimer);
    peekTimer = null;
  }
  document.removeEventListener("visibilitychange", onVisibility);
  peekTarget = null;
  peekEls = null;
}

export function setPeekPaused(paused) {
  peekPaused = paused;
  updatePauseButton();
  updateBarStatus();
  if (paused) {
    if (peekTimer !== null) {
      window.clearInterval(peekTimer);
      peekTimer = null;
    }
    return;
  }
  if (peekTarget !== null && peekEls !== null && peekTimer === null && !document.hidden) {
    peekEls.announce.textContent = "loading the peek";
    void tickPeek();
    peekTimer = window.setInterval(() => {
      void tickPeek();
    }, PEEK_POLL_MS);
  }
}
