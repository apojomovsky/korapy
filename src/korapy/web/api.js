// Data access for the new shell: fetch, auth, backend identity. No DOM here.

export const TOKEN_KEY = "korapy.token";

// The browser's copy of the API token. False when this browser
// refuses the write (private mode): the caller keeps the token for
// the current page and says so on screen.
export function saveToken(value) {
  try {
    window.localStorage.setItem(TOKEN_KEY, value);
    return true;
  } catch {
    return false;
  }
}

export function forgetToken() {
  try {
    window.localStorage.removeItem(TOKEN_KEY);
    return true;
  } catch {
    return false;
  }
}

// The snapshot poll cadence and failure backoff, in milliseconds.
// One pure table: the delay after N consecutive failures is
// BACKOFF_MS[N-1], capped at the last entry. Kept here (not in the
// shell) so the suite can pin the numbers without a JS runner.
export const POLL_MS = 5000;
export const BACKOFF_MS = [POLL_MS, 15000, 30000, 60000];

export function nextDelay(failures) {
  if (failures <= 0) {
    return POLL_MS;
  }
  return BACKOFF_MS[Math.min(failures - 1, BACKOFF_MS.length - 1)];
}

async function readJson(resp) {
  const text = await resp.text();
  if (!text) {
    return null;
  }
  try {
    return JSON.parse(text);
  } catch {
    return null;
  }
}

export async function fetchJson(path, token, { timeoutMs = 10000 } = {}) {
  const ctrl = new AbortController();
  const timer = window.setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const headers = {};
    if (token) {
      headers["Authorization"] = "Bearer " + token;
    }
    const resp = await window.fetch(path, {
      cache: "no-store",
      headers,
      signal: ctrl.signal,
    });
    return { status: resp.status, data: await readJson(resp) };
  } catch {
    // Unreachable server, refused connection, timeout: a status the
    // HTTP layer can never send, so every caller takes the failure
    // branch (stale banner, reschedule) without its own throw.
    return { status: 0, data: null };
  } finally {
    window.clearTimeout(timer);
  }
}

// The agent-pane peek cadence, in milliseconds.
export const PEEK_POLL_MS = 3000;

// One ticket's peek document for the agent pane: bounded lines
// with local stamps, or a not-available state the pane states.
export function loadPeek(token, repo, number, role) {
  let path =
    "/v1/peek?repo=" + encodeURIComponent(repo) + "&number=" + encodeURIComponent(String(number));
  if (role !== null && role !== undefined && role !== "") {
    path += "&role=" + encodeURIComponent(String(role));
  }
  return fetchJson(path, token);
}

// Proof a token works. It answers the version route: a wrong token
// reads 401 there without leaking anything.
export function loadVersion(token) {
  return fetchJson("/v1/version", token);
}

// Whether a snapshot section is the server's bare failure body,
// mirrored from the server's own rule so degraded state renders as
// an error card instead of a blank.
export function isErrorSection(value) {
  if (value === null || typeof value !== "object" || Array.isArray(value)) {
    return false;
  }
  const keys = Object.keys(value);
  return keys.length === 1 && keys[0] === "error";
}

// Merged activity feed (the log view) access. The route answers
// newest first with the board route's bounds (default 100, maximum
// 1000: a larger value clamps, it never errors); the view pages back
// by growing `limit` and holds at most ACTIVITY_CAP nodes in the DOM.
// Named here (not in the view) so the suite can pin the numbers
// against the route's own bounds without a JS runner.
export const ACTIVITY_PAGE = 100;
export const ACTIVITY_CAP = 300;
export const ACTIVITY_LIMIT_MAX = 1000;

// One page of the merged feed, newest first: journal and resolved
// events of every registered project, each tagged with its project,
// plus the shipped list. `limit` grows as the view pages older;
// `since` keeps entries at or after that epoch for polls.
export function loadActivity(token, { limit = ACTIVITY_PAGE, since = null } = {}) {
  const params = new URLSearchParams();
  params.set("limit", String(limit));
  if (since !== null && since !== undefined) {
    params.set("since", String(since));
  }
  return fetchJson("/v1/activity?" + params.toString(), token);
}

// Keep the newest window past the DOM cap, dropping the oldest rows
// the operator already paged past.
export function capActivity(entries) {
  return entries.slice(0, ACTIVITY_CAP);
}
