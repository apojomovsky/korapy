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
import { renderHome } from "./home.js";
import { canonicalJson, stripVolatile } from "../fmt.js";
import {
  buildAgentPane,
  findAgent,
  formatSpan,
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
  isErrorSection,
  loadActivity,
} from "../api.js";
import {
  formatAge as formatStampAge,
  formatBytes,
  formatClock,
  formatCountdown,
  parseEpoch,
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

const state = {
  doc: null,
  snapshotNowS: null,
  ageS: 0,
  offline: false,
  needsToken: false,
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

// The pane id off the hash: copy-link encodes it, so the router
// decodes it back. A hand-typed hash no encoder ever wrote keeps
// its raw slice instead of missing the pane.
function decodeAgentId(raw) {
  try {
    return decodeURIComponent(raw);
  } catch {
    return raw;
  }
}

function parseRoute(raw) {
  const hash = (raw || "").split("?")[0];
  if (hash === "" || hash === "#" || hash === "#/") {
    return { view: "home" };
  }
  if (hash === "#needs" || hash === "#running" || hash === "#ended") {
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
    const raw = hash.slice("#/a/".length);
    if (raw !== "" && raw.indexOf("/") === -1) {
      return { view: "agent", id: decodeAgentId(raw) };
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

function freshnessText() {
  if (state.snapshotNowS === null) {
    return "data as of --";
  }
  return "data as of " + formatTime(state.snapshotNowS) + ", " + formatSpan(state.ageS) + " old";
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
      "Cannot reach the server; showing data from " + formatSpan(state.ageS) + " ago.";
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

function renderHomeView() {
  const holder = document.getElementById("view");
  const key = homeFocusKey(holder);
  renderHome(holder, state.doc, state.snapshotNowS);
  state.homePrint = fingerprint(state.doc);
  restoreHomeFocus(holder, key);
}

function refreshHomeView() {
  const holder = document.getElementById("view");
  const print = fingerprint(state.doc);
  if (print !== null && print === state.homePrint) {
    return;
  }
  const key = homeFocusKey(holder);
  renderHome(holder, state.doc, state.snapshotNowS);
  state.homePrint = print;
  restoreHomeFocus(holder, key);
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
  if (route.view === "home") {
    renderHomeView();
    return;
  }
  const holder = document.getElementById("view");
  holder.replaceChildren();
  if (route.view === "limits") {
    renderLimits(holder);
    return;
  }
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
  return "Resets " + formatClock(resetsAt) + " local, " + line + ".";
}

// Two duration wordings coexist by decision. Pane durations (running
// for, last output age) and the shell freshness line use the shared
// agent.js formatSpan in seconds words; stamped readings here (quota
// reads, pass times, ticket ages) use fmt.js formatAge. Each side is
// pinned by its own tests; unifying them would rewrite limits copy.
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
    return "Read " + formatStampAge(readAt, nowMs) + then + ". The reading is too old to trust. Run korapy quota refresh.";
  }
  const readAt = parseEpoch(info.read_at);
  if (typeof readAt !== "number") {
    return "No reading recorded.";
  }
  return "Read " + formatStampAge(readAt, nowMs) + ".";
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

function renderGithubCard(github, limitsGithub, nowMs) {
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
          ? "resets " + formatClock(resetsAt)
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

function reservedShare(charged, total) {
  const part = numberOrNull(charged);
  const whole = numberOrNull(total);
  if (part === null || whole === null || whole <= 0 || part < 0) {
    return null;
  }
  return (part / whole) * 100;
}

function renderSlotsCard(capacity, drive, resources, limitsSlots, nowMs) {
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
    const charged =
      res.charged !== null && typeof res.charged === "object" ? res.charged : {};
    const load = numberOrNull(pressure.load_per_cpu);
    const ncpu = numberOrNull(pressure.ncpu);
    const cpuRow = document.createElement("li");
    cpuRow.className = "row";
    cpuRow.appendChild(rowLabel("CPU", null));
    let cpuTone = null;
    if (pressure.saturated === true) {
      cpuTone = "err";
    }
    cpuRow.appendChild(
      meter(load === null ? null : load * 100, cpuTone, reservedShare(charged.cpu_m, ncpu !== null ? ncpu * 1000 : null)),
    );
    cpuRow.appendChild(
      rowValueText(load === null ? "not reported" : Math.round(load * 100) + "% busy"),
    );
    rows.appendChild(cpuRow);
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
      meter(
        saneMem ? ((totalMb - availMb) / totalMb) * 100 : null,
        memTone,
        reservedShare(charged.memory_mb, totalMb),
      ),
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
      text = "last pass " + formatStampAge(lastPass, nowMs) + ", " + outcome;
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
    if (ticket === null || typeof ticket !== "object" || typeof ticket.ref !== "string") {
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
      parts.push(formatStampAge(ticket.since * 1000, nowMs));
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

function renderWaitingCard(drive, plan, nowMs) {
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
  if (waits.length === 0) {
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
    if (typeof nextIn === "number" && Number.isFinite(nextIn) && nextIn >= 0) {
      small = "Next pass " + formatCountdown(nextIn * 1000, nowMs) + ". " + small;
    }
    const note = textEl("p", small);
    note.className = "small";
    empty.appendChild(note);
    card.appendChild(empty);
    return card;
  }
  const rows = limitRows(card);
  for (const entry of waits) {
    if (entry === null || typeof entry !== "object" || typeof entry.ticket !== "string") {
      continue;
    }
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
  grid.appendChild(renderGithubCard(doc.github, limits.github, nowMs));
  grid.appendChild(renderSlotsCard(doc.capacity, doc.drive, doc.resources, limits.slots, nowMs));
  grid.appendChild(renderDiskCard(doc.disk, limits.disk, nowMs));
  grid.appendChild(renderHeldCard(doc.holds, doc.drive, nowMs));
  grid.appendChild(renderWaitingCard(doc.drive, doc.plan, nowMs));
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
  const route = parseRoute(window.location.hash);
  if (route.view === "home") {
    refreshHomeView();
  }
  if (route.view === "agent") {
    renderAgentRoute(route);
  }
  if (route.view === "log" && (logState.loaded || logState.failed)) {
    refreshLog();
  }
  // A fresh snapshot redraws the limits view, unless the person is
  // interacting with it: polling never steals focus.
  if (route.view === "limits") {
    const holder = document.getElementById("view");
    if (holder !== null && !holder.contains(document.activeElement)) {
      renderView(route);
    }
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
  const row = document.querySelector('[data-agent-id="' + id + '"]');
  if (row instanceof HTMLElement) {
    row.focus();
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
    focusAgentRow();
  }
  renderFreshness();
  renderOffline();
}

// Escape closes the agent pane and returns focus to the row that
// opened it. The press only records the pane's id and navigates
// home; the home render moves focus, after the fresh view exists.
// Polling never moves focus; only this hand press does.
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
  pendingAgentFocus = agentOpenerId;
  agentOpenerId = null;
  window.location.hash = "#/";
});

window.addEventListener("hashchange", render);
render();
poll();
window.setInterval(poll, POLL_MS);
window.setInterval(tick, TICK_MS);
