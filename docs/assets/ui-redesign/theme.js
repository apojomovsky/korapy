// korapy web UI: theme preference (Light, Dark, System).
//
// Production file, copied into src/korapy/web/next/ unchanged. Load it as a
// classic, blocking script in <head>, after the stylesheets and before
// <body>:  <script src="/ui/next/theme.js"></script>
// It runs before first paint, so a stored Dark never flashes Light.
//
// Rules:
// - The stored preference is "light", "dark" or "system", under the
//   localStorage key "korapy.theme". Anything else counts as unset.
// - Unset means LIGHT, whatever the operating system prefers. Only an
//   explicit "system" follows prefers-color-scheme, live.
// - The resolved theme goes on <html data-theme="light|dark">; the
//   preference on <html data-theme-pref="...">.
// - A ?theme=light|dark|system query parameter previews a theme for
//   this page view only, without storing it. The visual QA screenshots
//   use it; nothing in the UI links to it.
// - The toggle is any element with [data-theme-toggle] holding buttons
//   with data-theme-set="light|dark|system". The script keeps their
//   aria-pressed in step and stores a click. No other markup needed.
(() => {
  "use strict";
  const KEY = "korapy.theme";
  const PREFS = ["light", "dark", "system"];
  const root = document.documentElement;
  const media = window.matchMedia ? window.matchMedia("(prefers-color-scheme: dark)") : null;

  const read = () => {
    try {
      const value = window.localStorage.getItem(KEY);
      return PREFS.includes(value) ? value : null;
    } catch {
      return null; // storage disabled: behave as unset
    }
  };

  const preview = () => {
    const value = new URLSearchParams(window.location.search).get("theme");
    return PREFS.includes(value) ? value : null;
  };

  let pref = preview() || read() || "light";

  const resolve = (p) => (p === "system" ? (media && media.matches ? "dark" : "light") : p);

  const sync = () => {
    for (const button of document.querySelectorAll("[data-theme-toggle] [data-theme-set]")) {
      button.setAttribute("aria-pressed", String(button.dataset.themeSet === pref));
    }
  };

  const apply = () => {
    root.dataset.theme = resolve(pref);
    root.dataset.themePref = pref;
    sync();
  };

  apply();

  if (media) {
    media.addEventListener("change", () => {
      if (pref === "system") apply();
    });
  }

  document.addEventListener("click", (event) => {
    const button = event.target instanceof Element ? event.target.closest("[data-theme-set]") : null;
    if (!button || !button.closest("[data-theme-toggle]")) return;
    const next = button.dataset.themeSet;
    if (!PREFS.includes(next)) return;
    pref = next;
    try {
      window.localStorage.setItem(KEY, pref);
    } catch {
      // storage disabled: the choice lasts for this page view
    }
    apply();
  });

  // Another tab changed the preference: follow it.
  window.addEventListener("storage", (event) => {
    if (event.key !== KEY) return;
    pref = read() || "light";
    apply();
  });

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", sync, { once: true });
  }
})();
