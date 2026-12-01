// korapy /next UI shell: hash router, snapshot poll, freshness line.
//
// The shell draws chrome only: the top bar, the phone tab bar, the
// freshness line and an empty placeholder per view. Data reaches the
// DOM as text nodes only, never as markup strings. Every age on the
// page derives from the snapshot's own now: a tick counter advances
// the displayed age between polls, so old data reads as old instead
// of passing for current.

import { STAGES } from "./words.js";
import { renderHome } from "./home.js";
import { canonicalJson, stripVolatile } from "../fmt.js";
import { POLL_MS, TOKEN_KEY } from "../api.js";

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
  log: "The log view lands in a later ticket.",
  ticket: "The ticket detail lands in a later ticket.",
  agent: "The agent pane lands in a later ticket.",
};

const state = {
  doc: null,
  snapshotNowS: null,
  ageS: 0,
  offline: false,
  needsToken: false,
  homePrint: null,
};

function textEl(tag, text) {
  const node = document.createElement(tag);
  node.textContent = text;
  return node;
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
    return { view: "log" };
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

function ticketRef(route) {
  return route.repo === null ? "#" + route.number : route.repo + "#" + route.number;
}

function fingerprint(doc) {
  try {
    return canonicalJson(stripVolatile(doc));
  } catch {
    return null;
  }
}

function renderHomeView() {
  const holder = document.getElementById("view");
  renderHome(holder, state.doc, state.snapshotNowS);
  state.homePrint = fingerprint(state.doc);
}

function refreshHomeView() {
  const holder = document.getElementById("view");
  const print = fingerprint(state.doc);
  if (print !== null && print === state.homePrint) {
    return;
  }
  const active = document.activeElement;
  const key =
    active && holder.contains(active) && active.getAttribute
      ? active.getAttribute("href")
      : null;
  renderHome(holder, state.doc, state.snapshotNowS);
  state.homePrint = print;
  if (key) {
    const next = holder.querySelector('[href="' + CSS.escape(key) + '"]');
    if (next) {
      next.focus({ preventScroll: true });
    }
  }
}

function renderView(route) {
  const titles = {
    home: "Home",
    tickets: "Tickets",
    limits: "Limits",
    log: "Log",
    ticket: "Ticket",
    agent: "Agent",
  };
  const title = titles[route.view] || "Home";
  document.title = title + " - korapy";
  if (route.view === "home") {
    renderHomeView();
    return;
  }
  const holder = document.getElementById("view");
  holder.replaceChildren();
  const section = document.createElement("section");
  section.className = "card";
  section.setAttribute("aria-label", title);
  const heading = textEl("h1", title);
  heading.className = route.view === "home" ? "visually-hidden" : "card__title";
  section.appendChild(heading);
  if (route.view === "ticket") {
    const ref = textEl("p", ticketRef(route));
    ref.className = "ref";
    section.appendChild(ref);
  }
  if (route.view === "agent") {
    const ref = textEl("p", route.id);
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
  if (parseRoute(window.location.hash).view === "home") {
    refreshHomeView();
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
  renderView(route);
  renderFreshness();
  renderOffline();
}

window.addEventListener("hashchange", render);
render();
poll();
window.setInterval(poll, POLL_MS);
window.setInterval(tick, TICK_MS);
