# Visual QA record (#861): per-view verdicts for the PR body

Pass over `korapy serve --snapshot-file docs/assets/dashboard-fixture.json`
at `?theme=light|dark`, 1440x900 and 390x844. Pairs live in this
directory as `qa-<view>-<desktop|phone>-<light|dark>.png`, each next to
its mockup screenshot (`home.html`, `tickets.html`, `limits.html`,
`agent.html`; `components.html` for Log).

## Verdicts

- Home, light/dark, desktop/phone: look matches. Counts, names and
  the verdict sentence differ (live "7 things need you (2 running,
  1 waiting, 1 held)" vs mockup "3 things need you. The rest is
  running fine"; chips "Limits tight" vs "Limits fine"). The sentence
  comes from the server verdict (`home.js` splits it at "("), the
  rest from the fixture. Fixture data, not look drift.
- Tickets with detail open, light/dark, desktop/phone: look matches
  (columns, cards, "why it waits" box, timeline). Mockup shows its
  hand focus chain and its own tickets; live shows the fixture
  projects with the fixture detail open. Fixture data, not drift.
  At phone width the live columns gain Fold/Unfold buttons: a
  JS-driven `hidden`-attribute affordance the static mockup cannot
  show. No new styling involved; recorded, not changed.
- Limits, light/dark, desktop/phone: look matches (cards, meters,
  "so what" footers). Chip and row text differ with the fixture
  ("2 tickets wait on a limit" vs "Nothing waits on a limit";
  "Resets 19:42 local, in 1 d" vs "Resets Thu 21:00, in 3 d 4 h";
  "of 5,000 left" vs "of 5,000 left this hour"). The shipped budget
  line never appends a window (`app.js`), so "this hour" is mockup
  hand copy. Fixture data, not drift. The stale-provider note also
  differs in copy (mockup "The gate treats it as unknown and skips
  this provider" vs shipped "The reading is too old to trust. Run
  korapy quota refresh."): the shipped branches in `app.js` are
  owned by the view tickets and no spec pins either sentence, so
  the pass records it and changes nothing.
- Log, light/dark, desktop/phone: look matches (filters, entries,
  "Showing 3 of 3", shipped card). The mockup side is the
  `components.html` catalog, per the ticket. Entries differ with the
  fixture. Fixture data, not drift.
- Agent pane and phone sheet, light/dark, desktop/phone: look
  matches (header, facts grid, buttons, peek well). The mockup shows
  the pane beside its agent list; the standalone `#/a/` route is one
  card by design (the two-column grid belongs to the embedding
  view; spec section 5: the detail "is a pane, not a view"). The
  fixture pane shows a `lost` agent where the mockup shows
  `running`. Fixture data, not drift.

## Deviations fixed in this PR

1. Freshness clock time not bold: the shell built the line as one
   text node, so `.freshness b` never applied. Fixed in
   `src/korapy/web/next/app.js` (`renderFreshness` builds text,
   `b`, text nodes; CSP unchanged, text nodes only). Locked by
   `tests/test_web_visual_qa.py`.
2. Freshness capitalization: every mockup wrote "Data as of" while
   the spec (section 3) and the shipped UI write "data as of".
   Mockup wrong, updated in `home.html`, `tickets.html`,
   `limits.html`, `agent.html` (one line each). Locked by a new
   test pinning the lowercase wording on both sides.

## Hand checks (no live browser on this host)

- Unset preference renders light even under a dark OS preference:
  read `theme.js` (`preview() || read() || "light"`; only an
  explicit `"system"` follows `prefers-color-scheme`). Covered by
  `test_theme_resolves_an_unset_preference_to_light` and the
  before-first-paint placement tests.
- Three-state toggle stores (`korapy.theme`), restores and applies
  before first paint (blocking head script, `data-theme` on
  `<html>`). Covered by the theme storage and ordering tests.
- `prefers-reduced-motion: reduce` collapses every duration
  (`--dur-pulse`/`--dur-shimmer` to `0ms` at the bottom of
  `tokens.css`); nothing pulses, shimmers or transitions.
