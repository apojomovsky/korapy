// korapy /next Home view: verdict, needs you, running now, pipeline, limits.
//
// The server decides, the browser draws: stages, the needs-you list and
// the verdict sentence arrive built; this module only formats and places
// text. Every age derives from the snapshot's own now, never the browser
// clock. Data reaches the DOM as text nodes only.

import { STAGES } from "./words.js";
import { formatSpan, rowStatus, stampAgo } from "./agent.js";
import { isErrorSection } from "../api.js";
import {
  bandFor,
  cleanText,
  formatBytes,
  formatResetLine,
  parseEpoch,
} from "../fmt.js";

// Every snapshot section the Home view reads. An {"error"} body in any
// of them renders a data problem line under the verdict, never a
// needs-you item.
export const HOME_SECTIONS = [
  "agents",
  "tickets",
  "needs_you",
  "quota",
  "github",
  "capacity",
  "resources",
  "disk",
  "drive",
  "plan",
  "holds",
  "attention",
];

const SVG_NS = "http://www.w3.org/2000/svg";

function textEl(tag, text, cls) {
  const node = document.createElement(tag);
  if (cls) {
    node.setAttribute("class", cls);
  }
  node.textContent = text;
  return node;
}

function linkEl(href, text, cls) {
  const node = document.createElement("a");
  node.setAttribute("href", href);
  if (cls) {
    node.setAttribute("class", cls);
  }
  node.textContent = text;
  return node;
}

// The hash routes this view links to. Anything else stays on Home,
// so a surprising server string can never aim the page elsewhere.
function safeHash(href, fallback) {
  if (typeof href === "string" && href.startsWith("#/")) {
    return href;
  }
  return fallback;
}

// Presentation order for Running now: running work first, then quiet,
// then the ones needing the maintainer, failed last. Ended rows never reach
// the list; they fold into one line. The status word itself comes from
// the server, read through the shared reader in the agent pane module.
const STATUS_RANK = { running: 0, quiet: 1, lost: 2, failed: 3 };

// A needs-you kind in title words, derived from its key: no new word.
function kindTitle(kind) {
  return String(kind)
    .split("-")
    .map((part, index) => {
      if (part === "ci") {
        return "CI";
      }
      if (index === 0) {
        return part.charAt(0).toUpperCase() + part.slice(1);
      }
      return part;
    })
    .join(" ");
}

function kindTone(kind) {
  if (kind === "decision") {
    return "you";
  }
  if (kind === "agent-lost" || kind === "agent-failed" || kind === "ci-failed") {
    return "err";
  }
  return "warn";
}

function snapshotNowMs(doc, nowS) {
  if (typeof nowS === "number" && Number.isFinite(nowS)) {
    return nowS * 1000;
  }
  const header = doc && typeof doc === "object" ? doc.fleet_header : null;
  const now = header && typeof header === "object" ? header.now : null;
  return parseEpoch(now);
}

function sectionOk(doc, name) {
  if (!doc || typeof doc !== "object") {
    return null;
  }
  const body = doc[name];
  if (isErrorSection(body)) {
    return null;
  }
  return body;
}

// The verdict: the server's sentence, always present, plus the counts
// behind it as pills linking to their sections.
function verdictSection(doc, limitsTight, loopChip) {
  const section = document.createElement("section");
  section.setAttribute("class", "verdict");
  section.setAttribute("role", "status");
  section.setAttribute("aria-label", "Verdict");
  const needs = sectionOk(doc, "needs_you");
  const verdict = needs && typeof needs === "object" ? needs.verdict : null;
  const sentence =
    verdict && typeof verdict.sentence === "string" && verdict.sentence
      ? verdict.sentence
      : "The verdict is unavailable.";
  const para = textEl("p", "", "verdict__sentence");
  const cut = sentence.indexOf("(");
  if (cut > 0) {
    const lead = document.createElement("em");
    lead.textContent = sentence.slice(0, cut).trimEnd();
    para.appendChild(lead);
    para.appendChild(document.createTextNode(" "));
    const rest = textEl("span", sentence.slice(cut).trim(), "quiet");
    para.appendChild(rest);
  } else {
    const lead = document.createElement("em");
    lead.textContent = sentence;
    para.appendChild(lead);
  }
  section.appendChild(para);
  const chips = document.createElement("ul");
  chips.setAttribute("class", "verdict__chips");
  const needCount = verdict && typeof verdict.needs_you === "number" ? verdict.needs_you : 0;
  const runCount = verdict && typeof verdict.running === "number" ? verdict.running : 0;
  const needItem = document.createElement("li");
  const needPill = textEl(
    "span",
    needCount === 1 ? "1 needs you" : needCount + " need you",
    "pill status",
  );
  needPill.setAttribute("data-status", "you");
  const needLink = linkEl("#needs", "", null);
  needLink.appendChild(needPill);
  needItem.appendChild(needLink);
  chips.appendChild(needItem);
  const runItem = document.createElement("li");
  const runPill = textEl(
    "span",
    runCount === 1 ? "1 agent running" : runCount + " agents running",
    "pill status",
  );
  runPill.setAttribute("data-status", "running");
  const runLink = linkEl("#running", "", null);
  runLink.appendChild(runPill);
  runItem.appendChild(runLink);
  chips.appendChild(runItem);
  const limitsItem = document.createElement("li");
  const limitsPill = textEl("span", limitsTight ? "Limits tight" : "Limits fine", "pill status");
  limitsPill.setAttribute("data-status", limitsTight ? "warn" : "ok");
  const limitsLink = linkEl("#/limits", "", null);
  limitsLink.appendChild(limitsPill);
  limitsItem.appendChild(limitsLink);
  chips.appendChild(limitsItem);
  if (loopChip) {
    const loopItem = document.createElement("li");
    const loopPill = textEl("span", loopChip.text, "pill status");
    loopPill.setAttribute("data-status", loopChip.status);
    const loopLink = linkEl("#/limits", "", null);
    loopLink.appendChild(loopPill);
    loopItem.appendChild(loopLink);
    chips.appendChild(loopItem);
  }
  section.appendChild(chips);
  return section;
}

// One thin grey line per section the server could not build, naming
// the section. They sit under the verdict, never inside Needs you.
function problemNotices(doc) {
  const out = [];
  for (const name of HOME_SECTIONS) {
    if (doc && typeof doc === "object" && isErrorSection(doc[name])) {
      const note = document.createElement("div");
      note.setAttribute("class", "notice");
      note.appendChild(textEl("strong", "Data problem"));
      note.appendChild(
        document.createTextNode(" the " + name + " section failed to build; its numbers are missing below."),
      );
      out.push(note);
    }
  }
  return out;
}

function openLabel(item) {
  const link = typeof item.link === "string" ? item.link : "";
  if (link.startsWith("#/t/")) {
    return "Open " + item.ref;
  }
  if (link.startsWith("#/a/")) {
    // Name the agent so two agent rows never share a link name.
    const raw = link.slice("#/a/".length);
    let id = raw;
    try {
      id = decodeURIComponent(raw);
    } catch {
      id = raw;
    }
    return id ? "Open agent " + id : "Open agent";
  }
  return "Open limits";
}

// Needs you: the only coloured block. Each item shows what, why, what
// to do, its age from the snapshot now, and a link. Empty collapses to
// one green line.
function needsSection(doc, nowMs) {
  const section = document.createElement("section");
  section.setAttribute("class", "needs");
  section.setAttribute("id", "needs");
  section.setAttribute("aria-labelledby", "needs-h");
  const head = document.createElement("div");
  head.setAttribute("class", "needs__head");
  const title = textEl("h2", "Needs you", "card__title");
  title.setAttribute("id", "needs-h");
  head.appendChild(title);
  const body = sectionOk(doc, "needs_you");
  const items =
    body && typeof body === "object" && Array.isArray(body.items) ? body.items : null;
  // A kind the word table never saw still renders under its raw kind
  // text, so a new server kind never vanishes silently while the
  // verdict sentence still counts it.
  const shown =
    items === null
      ? []
      : items.filter(
          (item) =>
            item &&
            typeof item === "object" &&
            typeof item.kind === "string" &&
            item.kind !== "",
        );
  if (items !== null) {
    const count = textEl("span", String(shown.length), "count");
    count.setAttribute("data-tone", "you");
    head.appendChild(count);
  }
  section.appendChild(head);
  if (items === null) {
    section.appendChild(textEl("p", "The list failed to build.", "t3"));
    return section;
  }
  if (shown.length === 0) {
    const calm = document.createElement("div");
    calm.setAttribute("class", "all-clear");
    const line = document.createElement("p");
    line.appendChild(textEl("strong", "Nothing needs you."));
    const verdict = body && typeof body === "object" ? body.verdict : null;
    const sentence = verdict && typeof verdict.sentence === "string" ? verdict.sentence : "";
    const rest = sentence.replace(/^Nothing needs you\.?\s*/, "");
    if (rest) {
      line.appendChild(document.createTextNode(" " + rest));
    }
    calm.appendChild(line);
    section.appendChild(calm);
    return section;
  }
  const list = document.createElement("ol");
  list.setAttribute("class", "needs__list");
  for (const item of shown) {
    const row = document.createElement("li");
    row.setAttribute("class", "need");
    const icon = document.createElement("span");
    icon.setAttribute("class", "need__icon");
    icon.setAttribute("data-tone", kindTone(item.kind));
    row.appendChild(icon);
    const heading = textEl("p", "", "need__title");
    heading.appendChild(textEl("span", kindTitle(item.kind), "need__kind"));
    heading.appendChild(document.createTextNode(" "));
    heading.appendChild(textEl("span", cleanText(item.ref), "ref"));
    if (cleanText(item.title) !== cleanText(item.ref)) {
      heading.appendChild(document.createTextNode(" " + cleanText(item.title)));
    }
    row.appendChild(heading);
    row.appendChild(textEl("p", cleanText(item.why), "need__why"));
    row.appendChild(textEl("p", cleanText(item.do), "need__do"));
    const side = document.createElement("div");
    side.setAttribute("class", "need__side");
    const age =
      typeof item.since === "number"
        ? stampAgo(parseEpoch(item.since), nowMs)
        : "not reported";
    side.appendChild(textEl("span", age, "need__age"));
    side.appendChild(linkEl(safeHash(item.link, "#/"), openLabel(item), "btn"));
    row.appendChild(side);
    list.appendChild(row);
  }
  section.appendChild(list);
  return section;
}

function ticketRef(row) {
  if (
    row &&
    typeof row.repo === "string" &&
    row.repo &&
    typeof row.number === "number" &&
    Number.isFinite(row.number)
  ) {
    return row.repo + "#" + row.number;
  }
  return "no ticket";
}

// The server-sent agent counts, when they read well formed; counting
// rows is the fallback for older servers only. The snapshot computes
// the tallies once (`agents_summary`), so this card never counts what
// the server already counted. Both maps must read well formed: a
// malformed `by_role` fails the summary like a malformed `by_status`.
// The role pairs ride along for the meta line, biggest group first,
// so a fleet of workers and reviewers reads as such on the card.
function summaryCounts(doc) {
  const summary = doc !== null && typeof doc === "object" ? doc.agents_summary : null;
  if (summary === null || typeof summary !== "object" || Array.isArray(summary)) {
    return null;
  }
  const byStatus = summary.by_status;
  if (byStatus === null || typeof byStatus !== "object" || Array.isArray(byStatus)) {
    return null;
  }
  const byRole = summary.by_role;
  if (byRole === null || typeof byRole !== "object" || Array.isArray(byRole)) {
    return null;
  }
  for (const value of Object.values(byRole)) {
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return null;
    }
  }
  const counts = {};
  for (const key of ["running", "quiet", "lost", "failed", "ended"]) {
    const value = byStatus[key];
    if (value === undefined) {
      counts[key] = 0;
      continue;
    }
    if (typeof value !== "number" || !Number.isFinite(value)) {
      return null;
    }
    counts[key] = value;
  }
  counts.roles = Object.keys(byRole)
    .sort((a, b) => byRole[b] - byRole[a] || (a < b ? -1 : a > b ? 1 : 0))
    .map((role) => [role, byRole[role]]);
  return counts;
}

function statusText(status, row, nowMs) {
  if (status === "quiet") {
    // Only a finite idle reaches the span: a non-finite idle stays
    // bare "quiet", agreeing with the sub-line that explains it.
    const idle =
      typeof row.idle_s === "number" && Number.isFinite(row.idle_s)
        ? row.idle_s
        : null;
    if (idle !== null) {
      return "quiet " + formatSpan(idle);
    }
    return "quiet";
  }
  return status;
}

function doingSub(status, row, nowMs) {
  const seenMs = parseEpoch(row.last_seen);
  if (status === "quiet") {
    if (typeof row.idle_s === "number" && Number.isFinite(row.idle_s)) {
      return "no output for " + formatSpan(row.idle_s);
    }
    return seenMs === null ? "silence unreported" : "quiet since " + stampAgo(seenMs, nowMs);
  }
  if (status === "lost") {
    return seenMs === null
      ? "gone, no exit recorded"
      : "gone " + stampAgo(seenMs, nowMs) + ", no exit recorded";
  }
  if (status === "failed") {
    return seenMs === null
      ? "ended with an error"
      : "ended " + stampAgo(seenMs, nowMs) + " with an error";
  }
  return seenMs === null
    ? "output time not reported"
    : "last output " + stampAgo(seenMs, nowMs);
}

// A running-for duration in pane words, or the miss wording when
// either stamp is missing: the words come from agent.js formatSpan,
// so the column agrees with the agent pane by construction.
function runningFor(startMs, nowMs) {
  if (typeof startMs !== "number" || !Number.isFinite(startMs)) {
    return "not reported";
  }
  if (typeof nowMs !== "number" || !Number.isFinite(nowMs)) {
    return "not reported";
  }
  return formatSpan((nowMs - startMs) / 1000);
}

// Running now: every running, quiet, lost and failed agent as a row
// linking to its agent pane. Ended agents fold into one line.
function runningSection(doc, nowMs) {
  const section = document.createElement("section");
  section.setAttribute("class", "card");
  section.setAttribute("id", "running");
  section.setAttribute("aria-labelledby", "run-h");
  const head = document.createElement("div");
  head.setAttribute("class", "card__head");
  const title = textEl("h2", "Running now", "card__title");
  title.setAttribute("id", "run-h");
  head.appendChild(title);
  const rows = sectionOk(doc, "agents");
  const listed = Array.isArray(rows)
    ? rows
        .filter((row) => row && typeof row === "object" && rowStatus(row) !== "ended")
        .sort((a, b) => (STATUS_RANK[rowStatus(a)] ?? 4) - (STATUS_RANK[rowStatus(b)] ?? 4))
    : null;
  const ended = Array.isArray(rows)
    ? rows.filter((row) => row && typeof row === "object" && rowStatus(row) === "ended")
    : [];
  const counted = listed === null ? null : summaryCounts(doc);
  // Row counting stays only for older servers: on a new-schema
  // document the card reads the server tally, and a missing or
  // malformed summary reads as unavailable instead of a guessed
  // count that can disagree with the server (a finished-but-`failed`
  // row is no row the server counts, yet it is a row the card lists).
  const newSchema =
    doc !== null &&
    typeof doc === "object" &&
    typeof doc.schema_version === "number" &&
    doc.schema_version >= 13;
  const useRows = counted === null && !newSchema && listed !== null;
  const active =
    counted !== null
      ? counted.running + counted.quiet
      : useRows
        ? listed.filter((row) => rowStatus(row) === "running" || rowStatus(row) === "quiet")
            .length
        : 0;
  const lost =
    counted !== null
      ? counted.lost
      : useRows
        ? listed.filter((row) => rowStatus(row) === "lost").length
        : 0;
  const failed =
    counted !== null
      ? counted.failed
      : useRows
        ? listed.filter((row) => rowStatus(row) === "failed").length
        : 0;
  let meta = active + " running";
  if (lost > 0) {
    meta += ", " + lost + " lost";
  }
  if (failed > 0) {
    meta += ", " + failed + " failed";
  }
  // The role breakdown the server sent (`worker 6, reviewer 2`),
  // never counted here: on old servers the meta stays status-only.
  const roleText =
    counted !== null
      ? counted.roles.map(([role, count]) => role + " " + count).join(", ")
      : "";
  if (roleText !== "") {
    meta += " (" + roleText + ")";
  }
  if (listed === null) {
    meta = "agent list unavailable";
  } else if (counted === null && newSchema) {
    meta = "agent counts unavailable";
  }
  head.appendChild(textEl("span", meta, "card__meta"));
  if (ended.length > 0) {
    // Text, never a link: no ended section exists, so a self-anchor
    // would promise navigation that lands back on this line.
    const action = textEl(
      "span",
      ended.length === 1 ? "1 ended today" : ended.length + " ended today",
      "card__action",
    );
    action.setAttribute("id", "ended");
    head.appendChild(action);
  }
  section.appendChild(head);
  if (listed === null) {
    const body = document.createElement("div");
    body.setAttribute("class", "card__body");
    body.appendChild(textEl("p", "The agent list failed to build.", "t3"));
    section.appendChild(body);
    return section;
  }
  const list = document.createElement("div");
  list.setAttribute("class", "agents");
  list.setAttribute("role", "list");
  list.setAttribute("aria-label", "Agents");
  const headRow = document.createElement("div");
  headRow.setAttribute("class", "agents__head eyebrow");
  headRow.setAttribute("aria-hidden", "true");
  for (const label of ["Status", "Ticket", "Doing", "For", "Model"]) {
    headRow.appendChild(textEl("span", label));
  }
  list.appendChild(headRow);
  for (const row of listed) {
    const status = rowStatus(row);
    const id = typeof row.id === "string" && row.id ? row.id : null;
    const node = document.createElement(id ? "a" : "div");
    node.setAttribute("class", "agent");
    node.setAttribute("role", "listitem");
    if (id) {
      node.setAttribute("href", "#/a/" + encodeURIComponent(id));
    }
    const statusCell = document.createElement("span");
    statusCell.setAttribute("class", "agent__status");
    statusCell.appendChild(
      (() => {
        const pill = textEl("span", statusText(status, row, nowMs), "status");
        pill.setAttribute("data-status", status);
        return pill;
      })(),
    );
    node.appendChild(statusCell);
    const ticket = document.createElement("span");
    ticket.setAttribute("class", "agent__ticket");
    const line = document.createElement("span");
    line.setAttribute("class", "agent__ticket-line");
    line.appendChild(textEl("span", cleanText(ticketRef(row)), "ref"));
    line.appendChild(
      textEl(
        "span",
        typeof row.role === "string" && row.role ? row.role : "role not recorded",
        "chip",
      ),
    );
    ticket.appendChild(line);
    ticket.appendChild(
      textEl(
        "span",
        typeof row.title === "string" && row.title ? cleanText(row.title) : "title not recorded",
        "agent__title",
      ),
    );
    node.appendChild(ticket);
    // The screen-safe phrase, never the raw command line: `doing`
    // may carry home paths or credentials, and no screen prints it.
    const activity = document.createElement("span");
    activity.setAttribute("class", "agent__doing");
    if (status === "lost") {
      activity.setAttribute("data-tone", "idle");
    }
    activity.appendChild(
      document.createTextNode(
        typeof row.activity === "string" && row.activity
          ? cleanText(row.activity)
          : "not reported",
      ),
    );
    activity.appendChild(textEl("span", doingSub(status, row, nowMs), "agent__doing-sub"));
    node.appendChild(activity);
    node.appendChild(
      textEl(
        "span",
        runningFor(parseEpoch(row.started_at), nowMs),
        "agent__for num",
      ),
    );
    const model = document.createElement("span");
    model.setAttribute("class", "agent__model");
    model.appendChild(
      textEl(
        "span",
        typeof row.model === "string" && row.model ? row.model : "not recorded",
        "chip chip--mono",
      ),
    );
    node.appendChild(model);
    list.appendChild(node);
  }
  section.appendChild(list);
  return section;
}

function stageName(stage) {
  if (stage === "merged") {
    return "Merged today";
  }
  return stage.charAt(0).toUpperCase() + stage.slice(1);
}

// One tile note from the most telling ticket in the cell.
function tileNote(stage, tickets, nowMs) {
  if (tickets.length === 0) {
    return "";
  }
  const waiting = tickets.find((row) => typeof row.wait === "string" && row.wait);
  if (waiting) {
    return "waiting";
  }
  const blocked = tickets.find(
    (row) => Array.isArray(row.blocked_by) && row.blocked_by.length > 0,
  );
  if (blocked) {
    const first = String(blocked.blocked_by[0]);
    const hash = first.indexOf("#");
    return "by #" + (hash === -1 ? first : first.slice(hash + 1));
  }
  const round = tickets.find(
    (row) => typeof row.round === "number" && row.round > 0 && (stage === "in review" || stage === "fixing"),
  );
  if (round) {
    return "round " + round.round;
  }
  if (stage === "merged") {
    const latest = tickets
      .map((row) => parseEpoch(row.since))
      .filter((stamp) => typeof stamp === "number");
    if (latest.length > 0) {
      return stampAgo(Math.max(...latest), nowMs);
    }
    return "";
  }
  const pull = tickets.find((row) => typeof row.pull === "number");
  if (pull) {
    return "pull #" + pull.pull;
  }
  return "";
}

// The pipeline summary: per project, counts per stage. Each cell links
// to the Tickets view filtered to that stage. The counts are the
// server's pipeline section, computed once over the tickets rows;
// the ticket rows below only feed the tile notes, never the counts.
// Without the section the pane reads no counts, like the terminal:
// the web never counts rows itself, so no count shows that the
// server did not send.
function pipelineSection(doc, nowMs, needsByRef) {
  const section = document.createElement("section");
  section.setAttribute("class", "card");
  section.setAttribute("aria-labelledby", "pipe-h");
  const head = document.createElement("div");
  head.setAttribute("class", "card__head");
  const title = textEl("h2", "Pipeline", "card__title");
  title.setAttribute("id", "pipe-h");
  head.appendChild(title);
  head.appendChild(textEl("span", "open tickets per stage", "card__meta"));
  head.appendChild(linkEl("#/tickets", "All tickets", "card__action"));
  section.appendChild(head);
  const rows = sectionOk(doc, "tickets");
  const tickets = Array.isArray(rows) ? rows.filter((row) => row && typeof row === "object") : null;
  const pipeline = sectionOk(doc, "pipeline");
  const counts =
    pipeline &&
    typeof pipeline === "object" &&
    pipeline.by_project &&
    typeof pipeline.by_project === "object"
      ? pipeline.by_project
      : null;
  if (counts === null) {
    section.appendChild(textEl("p", "Pipeline counts not reported.", "t3"));
    return section;
  }
  const capacity = sectionOk(doc, "capacity");
  const projects = new Set();
  for (const name of Object.keys(counts)) {
    if (typeof name === "string" && name) {
      projects.add(name);
    }
  }
  if (tickets !== null) {
    for (const row of tickets) {
      if (typeof row.project === "string" && row.project) {
        projects.add(row.project);
      }
    }
  }
  if (capacity && typeof capacity === "object" && capacity.by_project && typeof capacity.by_project === "object") {
    for (const name of Object.keys(capacity.by_project)) {
      if (name) {
        projects.add(name);
      }
    }
  }
  const wrap = document.createElement("div");
  wrap.setAttribute("class", "pipeline");
  const headRow = document.createElement("div");
  headRow.setAttribute("class", "pipeline__head eyebrow");
  headRow.setAttribute("aria-hidden", "true");
  headRow.appendChild(document.createElement("span"));
  for (const stage of STAGES) {
    headRow.appendChild(textEl("span", stageName(stage)));
  }
  wrap.appendChild(headRow);
  for (const project of [...projects].sort()) {
    const line = document.createElement("div");
    line.setAttribute("class", "pipeline__row");
    const name = document.createElement("div");
    name.setAttribute("class", "pipeline__project");
    name.appendChild(textEl("b", project));
    line.appendChild(name);
    for (const stage of STAGES) {
      const cell =
        tickets === null
          ? []
          : tickets.filter((row) => row.project === project && row.stage === stage);
      const sent =
        counts[project] &&
        typeof counts[project] === "object" &&
        typeof counts[project][stage] === "number"
          ? counts[project][stage]
          : null;
      const n = sent === null ? "not reported" : String(sent);
      const tile = document.createElement("a");
      tile.setAttribute("class", "tile");
      tile.setAttribute("data-stage", stageName(stage));
      tile.setAttribute(
        "href",
        "#/tickets?project=" + encodeURIComponent(project) + "&stage=" + encodeURIComponent(stage),
      );
      if (sent === 0) {
        tile.setAttribute("data-tone", "idle");
      } else if (stage === "merged") {
        tile.setAttribute("data-tone", "ok");
      } else {
        const flagged = cell.some((row) => needsByRef.get(row.repo + "#" + row.number) === "stuck");
        const touched = cell.some((row) => needsByRef.has(row.repo + "#" + row.number));
        if (flagged) {
          tile.setAttribute("data-tone", "warn");
        } else if (touched) {
          tile.setAttribute("data-tone", "you");
        }
      }
      tile.appendChild(textEl("span", String(n), "tile__n"));
      const note = tickets === null ? "" : tileNote(stage, cell, nowMs);
      if (note) {
        tile.appendChild(textEl("span", note, "tile__note"));
      }
      line.appendChild(tile);
    }
    wrap.appendChild(line);
  }
  section.appendChild(wrap);
  return section;
}

function meter(frac) {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("class", "meter");
  svg.setAttribute("viewBox", "0 0 100 6");
  svg.setAttribute("preserveAspectRatio", "none");
  svg.setAttribute("aria-hidden", "true");
  const track = document.createElementNS(SVG_NS, "rect");
  track.setAttribute("class", "meter__track");
  track.setAttribute("width", "100");
  track.setAttribute("height", "6");
  track.setAttribute("rx", "3");
  svg.appendChild(track);
  const fill = document.createElementNS(SVG_NS, "rect");
  fill.setAttribute("class", "meter__fill");
  const shown = typeof frac === "number" && Number.isFinite(frac) ? frac : null;
  fill.setAttribute("width", String(shown === null ? 0 : Math.min(100, Math.max(0, Math.round(shown * 100)))));
  const band = shown === null ? "unknown" : bandFor(shown);
  if (band === "low") {
    fill.setAttribute("data-tone", "warn");
  } else if (band === "high") {
    fill.setAttribute("data-tone", "err");
  } else if (band === "unknown") {
    fill.setAttribute("data-tone", "idle");
  }
  svg.appendChild(fill);
  return svg;
}

// The tightest provider window: the highest use among fresh readings,
// else the highest stale one, marked as old data.
function tightestAllowance(quota) {
  if (!quota || typeof quota !== "object" || typeof quota.providers !== "object") {
    return null;
  }
  let fresh = null;
  let old = null;
  for (const [provider, info] of Object.entries(quota.providers)) {
    if (!info || typeof info !== "object" || typeof info.windows !== "object") {
      continue;
    }
    for (const [window, entry] of Object.entries(info.windows)) {
      if (!entry || typeof entry !== "object" || typeof entry.used_pct !== "number") {
        continue;
      }
      const candidate = {
        label: provider + " " + window + " window",
        used: entry.used_pct,
        resetsAt: entry.resets_at,
        old: info.stale === true,
      };
      if (candidate.old) {
        if (!old || candidate.used > old.used) {
          old = candidate;
        }
      } else if (!fresh || candidate.used > fresh.used) {
        fresh = candidate;
      }
    }
  }
  return fresh || old;
}

function tightestBucket(github) {
  if (!github || typeof github !== "object" || typeof github.buckets !== "object") {
    return null;
  }
  let best = null;
  for (const entry of Object.values(github.buckets)) {
    if (!entry || typeof entry !== "object") {
      continue;
    }
    if (typeof entry.remaining !== "number" || typeof entry.limit !== "number" || !entry.limit) {
      continue;
    }
    const left = entry.remaining / entry.limit;
    if (!best || left < best.left) {
      best = { remaining: entry.remaining, limit: entry.limit, resetsAt: entry.resets_at, left };
    }
  }
  return best;
}

function tightestDisk(disk) {
  if (!disk || typeof disk !== "object" || !Array.isArray(disk.paths)) {
    return null;
  }
  let best = null;
  for (const entry of disk.paths) {
    if (!entry || typeof entry !== "object") {
      continue;
    }
    if (typeof entry.free !== "number" || typeof entry.total !== "number" || !entry.total) {
      continue;
    }
    const left = entry.free / entry.total;
    if (!best || left < best.left) {
      best = { path: entry.path, free: entry.free, total: entry.total, left };
    }
  }
  return best;
}

// The limits summary: the tightest limit of each kind in one line each,
// each linking on to the Limits view through the section head.
function limitsSection(doc, nowMs) {
  const section = document.createElement("section");
  section.setAttribute("class", "card");
  section.setAttribute("aria-labelledby", "lim-h");
  const head = document.createElement("div");
  head.setAttribute("class", "card__head");
  const title = textEl("h2", "Limits", "card__title");
  title.setAttribute("id", "lim-h");
  head.appendChild(title);
  head.appendChild(textEl("span", "the tightest of each kind", "card__meta"));
  head.appendChild(linkEl("#/limits", "All limits", "card__action"));
  section.appendChild(head);
  const list = document.createElement("ul");
  list.setAttribute("class", "limits");
  const rows = [];
  const allowance = tightestAllowance(sectionOk(doc, "quota"));
  if (allowance) {
    const old = allowance.old ? ", old data" : "";
    rows.push({
      label: "Provider allowance",
      text:
        allowance.label +
        (allowance.resetsAt === undefined || allowance.resetsAt === null
          ? ", reset time not reported" + old
          : ", " + formatResetLine(allowance.resetsAt, nowMs) + old),
      frac: allowance.used / 100,
      value: Math.round(allowance.used) + "% used",
    });
  } else {
    rows.push({ label: "Provider allowance", text: "not reported", frac: null, value: "not reported" });
  }
  const bucket = tightestBucket(sectionOk(doc, "github"));
  if (bucket) {
    rows.push({
      label: "GitHub requests",
      text:
        bucket.remaining +
        " of " +
        bucket.limit +
        " left" +
        (bucket.resetsAt === undefined || bucket.resetsAt === null
          ? ", reset time not reported"
          : ", " + formatResetLine(bucket.resetsAt, nowMs)),
      frac: 1 - bucket.left,
      value: Math.round((1 - bucket.left) * 100) + "% used",
    });
  } else {
    rows.push({ label: "GitHub requests", text: "not reported", frac: null, value: "not reported" });
  }
  const capacity = sectionOk(doc, "capacity");
  const drive = sectionOk(doc, "drive");
  const live = capacity && typeof capacity.live === "number" ? capacity.live : null;
  const total = capacity && typeof capacity.total_cap === "number" ? capacity.total_cap : null;
  const starts = drive && typeof drive.starts_today === "number" ? drive.starts_today : null;
  const maxStarts = drive && typeof drive.max_starts_per_day === "number" ? drive.max_starts_per_day : null;
  if (live !== null && total !== null && starts !== null && maxStarts !== null) {
    rows.push({
      label: "Agent slots",
      text: live + " of " + total + " in use; " + starts + " of " + maxStarts + " daily starts",
      frac: total ? live / total : null,
      value: Math.max(0, total - live) + " free",
    });
  } else {
    rows.push({ label: "Agent slots", text: "not reported", frac: null, value: "not reported" });
  }
  const resources = sectionOk(doc, "resources");
  const pressure = resources && typeof resources === "object" ? resources.pressure : null;
  const load = pressure && typeof pressure.load_per_cpu === "number" ? pressure.load_per_cpu : null;
  const avail = pressure && typeof pressure.mem_available_pct === "number" ? pressure.mem_available_pct : null;
  if (load !== null && avail !== null) {
    const used = 100 - avail;
    rows.push({
      label: "Host",
      text: "CPU " + Math.round(load * 100) + "% busy, memory " + Math.round(used) + "% used",
      frac: used / 100,
      value: Math.round(used) + "%",
    });
  } else {
    rows.push({ label: "Host", text: "not reported", frac: null, value: "not reported" });
  }
  const path = tightestDisk(sectionOk(doc, "disk"));
  if (path) {
    const used = 1 - path.left;
    rows.push({
      label: "Disk",
      text:
        (typeof path.path === "string" ? path.path : "disk") +
        ", " +
        formatBytes(path.free) +
        " free of " +
        formatBytes(path.total),
      frac: used,
      value: Math.round(used * 100) + "% used",
    });
  } else {
    rows.push({ label: "Disk", text: "not reported", frac: null, value: "not reported" });
  }
  for (const row of rows) {
    const item = document.createElement("li");
    item.setAttribute("class", "limit");
    item.appendChild(textEl("span", row.label, "limit__label"));
    item.appendChild(textEl("span", row.text, "limit__text"));
    item.appendChild(meter(row.frac));
    const value = textEl("span", row.value, "limit__value");
    if (typeof row.frac === "number" && Number.isFinite(row.frac)) {
      const band = bandFor(row.frac);
      if (band === "low") {
        value.setAttribute("data-tone", "warn");
      } else if (band === "high") {
        value.setAttribute("data-tone", "err");
      }
    }
    item.appendChild(value);
    list.appendChild(item);
  }
  section.appendChild(list);
  return { section, rows };
}

// The loop chip for the verdict line: paused names the pause, running
// names the next pass wait in the pane's duration words, so the chip
// agrees with the agent pane by construction.
function loopChip(doc) {
  const holds = sectionOk(doc, "holds");
  const loop = holds && typeof holds === "object" ? holds.loop : null;
  if (loop && typeof loop === "object" && (loop.paused === true || loop.frozen === true)) {
    return { text: "Loop paused", status: "held" };
  }
  const drive = sectionOk(doc, "drive");
  if (drive && typeof drive === "object" && drive.paused === true) {
    return { text: "Loop paused", status: "held" };
  }
  const plan = sectionOk(doc, "plan");
  if (
    plan &&
    typeof plan === "object" &&
    typeof plan.next_pass_in_s === "number" &&
    Number.isFinite(plan.next_pass_in_s)
  ) {
    // A wait at or past zero is due, never "0 s": the word matches
    // the countdown sibling's past-target wording.
    if (plan.next_pass_in_s <= 0) {
      return { text: "Loop running, next pass due now", status: "ok" };
    }
    return {
      text: "Loop running, next pass in " + formatSpan(plan.next_pass_in_s),
      status: "ok",
    };
  }
  return null;
}

function loadingCard() {
  const section = document.createElement("section");
  section.setAttribute("class", "card");
  section.setAttribute("aria-busy", "true");
  section.setAttribute("aria-label", "Home");
  const stack = document.createElement("div");
  stack.setAttribute("class", "skeleton-stack");
  stack.appendChild(textEl("span", "", "skeleton skeleton--title"));
  stack.appendChild(textEl("span", "", "skeleton skeleton--line"));
  stack.appendChild(textEl("span", "", "skeleton skeleton--short"));
  section.appendChild(stack);
  return section;
}

// The Home view: verdict, data problem lines, needs you, running now,
// pipeline and limits. One h1 per view, the verdict as a live status.
export function renderHome(holder, doc, nowS) {
  holder.replaceChildren();
  holder.appendChild(textEl("h1", "Home", "visually-hidden"));
  const nowMs = snapshotNowMs(doc, nowS);
  if (!doc || typeof doc !== "object" || Array.isArray(doc)) {
    holder.appendChild(loadingCard());
    return;
  }
  const limits = limitsSection(doc, nowMs);
  const tight = limits.rows.some(
    (row) =>
      typeof row.frac === "number" &&
      Number.isFinite(row.frac) &&
      (bandFor(row.frac) === "low" || bandFor(row.frac) === "high"),
  );
  holder.appendChild(verdictSection(doc, tight, loopChip(doc)));
  for (const note of problemNotices(doc)) {
    holder.appendChild(note);
  }
  const needs = sectionOk(doc, "needs_you");
  const items =
    needs && typeof needs === "object" && Array.isArray(needs.items) ? needs.items : [];
  const byRef = new Map();
  for (const item of items) {
    if (item && typeof item === "object" && typeof item.ref === "string") {
      byRef.set(item.ref, item.kind);
    }
  }
  const stack = document.createElement("div");
  stack.setAttribute("class", "stack");
  stack.appendChild(needsSection(doc, nowMs));
  stack.appendChild(runningSection(doc, nowMs));
  stack.appendChild(pipelineSection(doc, nowMs, byRef));
  stack.appendChild(limits.section);
  holder.appendChild(stack);
}
