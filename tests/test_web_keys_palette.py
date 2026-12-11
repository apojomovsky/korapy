"""T13 (#855): keys, the go-to palette and phone polish.

The shell documents every shortcut once in `KEYS` inside
`src/korapy/web/next/app.js`: the help overlay text and the keydown
handler both read that table, so a key cannot be handled without
being documented. The palette resolves ticket numbers, `repo#n`,
agent ids and view names over the snapshot; a bare number that
matches several repos lists every candidate. Phones keep the bottom
tab bar, the agent pane as a sheet, stacked rows, 44 px targets and
no page-level horizontal scroll.

Offline: source reads over the packaged `korapy/web/next/` files
plus the design copies. No `gh`, no network beyond loopback, no
real state dirs.
"""

import re
import unittest
from importlib import resources


def next_text(name):
    return resources.files("korapy").joinpath(f"web/next/{name}").read_text(encoding="utf-8")


def design_text(name):
    import pathlib

    root = pathlib.Path(__file__).resolve().parent.parent
    return (root / "docs" / "assets" / "ui-redesign" / name).read_text(encoding="utf-8")


def js_body(source, start):
    at = source.find(start)
    assert at != -1, start
    depth = 0
    for pos in range(at, len(source)):
        if source[pos] == "{":
            depth += 1
        elif source[pos] == "}":
            depth -= 1
            if depth == 0:
                return source[at : pos + 1]
    raise AssertionError("unbalanced braces after " + start)


# The ticket documents these keys (spec section 3, Interaction).
DOCUMENTED = ["g h", "g t", "g l", "g o", "j", "k", "Enter", "p", "n", "/", ":", "Esc", "?"]

VIEW_IDS = ["home", "tickets", "limits", "log"]


def keys_block(app):
    match = re.search(r"export const KEYS\s*=\s*\[(.*?)\];", app, re.S)
    assert match is not None, "app.js holds one KEYS table"
    return match.group(1)


class KeysTableCase(unittest.TestCase):
    def test_every_documented_key_appears_in_the_one_keys_table(self):
        block = keys_block(next_text("app.js"))
        for key in DOCUMENTED:
            self.assertIn('"' + key + '"', block, key)

    def test_g_sequences_cover_the_four_views(self):
        block = keys_block(next_text("app.js"))
        for combo, view in (
            ("g h", "#/"),
            ("g t", "#/tickets"),
            ("g l", "#/limits"),
            ("g o", "#/log"),
        ):
            self.assertIn('"' + combo + '"', block, combo)
            self.assertIn('"' + view + '"', block, view)

    def test_each_table_row_carries_its_help_wording(self):
        block = keys_block(next_text("app.js"))
        self.assertGreaterEqual(len(re.findall(r"help\s*:", block)), len(DOCUMENTED))


class HelpOverlayCase(unittest.TestCase):
    def test_help_overlay_is_built_from_the_same_table(self):
        app = next_text("app.js")
        body = js_body(app, "function buildKeysHelp(")
        self.assertIn("KEYS", body)

    def test_help_uses_the_keys_component_and_dialog_semantics(self):
        app = next_text("app.js")
        body = js_body(app, "function buildKeysHelp(")
        self.assertIn("keys", body)
        self.assertIn('role", "dialog"', body)
        self.assertIn("kbd", body)

    def test_opening_help_comes_from_the_table_not_a_second_list(self):
        app = next_text("app.js")
        body = js_body(app, "function openKeysHelp(")
        self.assertIn("buildKeysHelp", body)


class KeyHandlerCase(unittest.TestCase):
    def test_keydown_reads_the_same_table(self):
        app = next_text("app.js")
        at = app.find('window.addEventListener("keydown"')
        self.assertGreater(at, -1)
        handler = app[at:]
        self.assertIn("keyEntry", handler)
        self.assertIn("shortcutFor", handler)
        # The lookup the handler dispatches through reads the one table.
        self.assertIn("KEYS", js_body(app, "function keyEntry("))

    def test_keys_are_ignored_while_an_input_has_focus(self):
        app = next_text("app.js")
        at = app.find('window.addEventListener("keydown"')
        handler = app[at : at + 4000]
        self.assertIn("INPUT", handler)
        self.assertIn("TEXTAREA", handler)

    def test_escape_still_closes_the_agent_pane(self):
        app = next_text("app.js")
        self.assertIn("pendingAgentFocus = agentOpenerId", app)


class PaletteCase(unittest.TestCase):
    def test_palette_matches_views_tickets_and_agents(self):
        app = next_text("app.js")
        body = js_body(app, "function paletteCandidates(")
        self.assertIn("ticketsOf", body)
        self.assertIn("agentsOf", body)
        self.assertIn("VIEWS", body)
        for view in VIEW_IDS:
            self.assertIn('"' + view + '"', app)

    def test_bare_numbers_list_every_repo_candidate(self):
        app = next_text("app.js")
        body = js_body(app, "function paletteCandidates(")
        self.assertIn("matching", body)
        self.assertIn("candidates", body)

    def test_palette_keyboard_moves_selects_and_closes(self):
        app = next_text("app.js")
        at = app.find('window.addEventListener("keydown"')
        self.assertGreater(at, -1)
        handler = app[at:]
        for key in ("ArrowDown", "ArrowUp", "Enter", "Escape"):
            self.assertIn('"' + key + '"', handler)

    def test_palette_reaches_the_dom_as_text_nodes(self):
        app = next_text("app.js")
        for name in (
            "function paletteCandidates(",
            "function openPalette(",
            "function renderPaletteResults(",
        ):
            self.assertNotIn("innerHTML", js_body(app, name), name)


class PaletteOverflowCase(unittest.TestCase):
    def test_capped_lists_name_their_overflow(self):
        app = next_text("app.js")
        body = js_body(app, "function paletteCandidates(")
        self.assertIn("moreNote", body)
        self.assertIn("more:", body)
        more = js_body(app, "function moreNote(")
        self.assertIn("more match", more)

    def test_overflow_note_is_text_never_an_option(self):
        app = next_text("app.js")
        body = js_body(app, "function renderPaletteResults(")
        self.assertIn("group.more", body)
        self.assertIn('textEl("p", group.more)', body)
        # The note is a plain paragraph: it never becomes an option,
        # so arrow keys and Enter skip it.
        at = body.find('textEl("p", group.more)')
        window = body[max(0, at - 400) : at]
        self.assertNotIn('role", "option"', window)


class PaletteComboboxCase(unittest.TestCase):
    def test_input_is_the_combobox_for_the_result_lists(self):
        app = next_text("app.js")
        body = js_body(app, "function openPalette(")
        self.assertIn('role", "combobox"', body)
        self.assertIn('aria-expanded", "true"', body)
        self.assertIn('aria-autocomplete", "list"', body)

    def test_lists_and_options_carry_ids_for_the_wiring(self):
        app = next_text("app.js")
        body = js_body(app, "function renderPaletteResults(")
        self.assertIn('"palette-list-"', body)
        self.assertIn('"palette-opt-"', body)
        self.assertIn("aria-controls", body)

    def test_every_selection_change_names_the_active_option(self):
        app = next_text("app.js")
        marker = js_body(app, "function markPaletteSelection(")
        self.assertIn("aria-activedescendant", marker)
        for name in (
            "function renderPaletteResults(",
            "function selectedPaletteOption(",
        ):
            self.assertIn("markPaletteSelection", js_body(app, name), name)

    def test_no_selection_clears_the_active_option(self):
        app = next_text("app.js")
        marker = js_body(app, "function markPaletteSelection(")
        self.assertIn('removeAttribute("aria-activedescendant")', marker)


class SlashFilterCase(unittest.TestCase):
    def test_slash_scopes_the_palette_to_the_current_view(self):
        app = next_text("app.js")
        self.assertIn("scopeForView", app)
        body = js_body(app, "function scopeForView(")
        self.assertIn('"agents"', body)
        self.assertIn('"tickets"', body)
        self.assertIn("null", body)
        at = app.find('window.addEventListener("keydown"')
        handler = app[at:]
        self.assertIn("openPalette(scopeForView(", handler)
        self.assertIn("openPalette(null)", handler)

    def test_scoped_palette_lists_only_its_group(self):
        app = next_text("app.js")
        body = js_body(app, "function paletteCandidates(query, scope)")
        self.assertIn("wantTickets", body)
        self.assertIn("wantAgents", body)

    def test_needs_you_dot_names_the_need_not_the_stage(self):
        app = next_text("app.js")
        body = js_body(app, "function paletteStatus(")
        self.assertIn('"needs you"', body)

    def test_poll_rematch_keeps_the_arrowed_choice(self):
        app = next_text("app.js")
        body = js_body(app, "function renderPaletteResults(")
        self.assertIn("data-hash", body)
        self.assertIn("keep", body)

    def test_n_is_a_noop_without_needs_you_items(self):
        app = next_text("app.js")
        body = js_body(app, "function focusFirstNeed(")
        self.assertIn("items.length === 0", body)


class TopbarChromeCase(unittest.TestCase):
    def test_topbar_holds_go_to_and_keys_buttons(self):
        shell = next_text("index.html")
        self.assertIn("Go to", shell)
        self.assertIn("<kbd>:</kbd>", shell)
        self.assertIn('aria-label="Keyboard shortcuts"', shell)
        match = re.search(r'<button[^>]*id="keys-help"[^>]*>', shell)
        self.assertIsNotNone(match, "the shell holds a keys-help button")
        assert match is not None
        self.assertNotIn("hide-phone", match.group(0))

    def test_sprite_holds_the_search_and_help_icons(self):
        shell = next_text("index.html")
        self.assertIn('id="i-search"', shell)
        self.assertIn('id="i-help"', shell)

    def test_brand_word_has_its_own_element(self):
        self.assertIn('class="brand__word"', next_text("index.html"))

    def test_go_to_stays_reachable_on_phones(self):
        shell = next_text("index.html")
        match = re.search(r'<button[^>]*id="go-to"[^>]*>', shell)
        self.assertIsNotNone(match, "the shell holds a go-to button")
        assert match is not None
        # Phones have no keyboard for ":": the button must not hide.
        self.assertNotIn("hide-phone", match.group(0))
        self.assertIn("go-to__text", shell)


class PhonePolishCase(unittest.TestCase):
    def _phone_block(self, text):
        at = text.find("@media (max-width: 760px)")
        self.assertGreater(at, -1)
        return js_body(text, "@media (max-width: 760px)")

    def test_bottom_tab_bar_covers_the_four_views(self):
        shell = next_text("index.html")
        self.assertIn("bottom-nav", shell)
        for view in VIEW_IDS:
            self.assertIn("#/" + ("" if view == "home" else view), shell)

    def test_phone_block_keeps_sheet_stacked_rows_and_tab_bar(self):
        block = self._phone_block(next_text("components.css"))
        self.assertIn(".bottom-nav", block)
        self.assertIn(".pane--sheet", block)
        self.assertIn(".board", block)
        self.assertIn("grid-template-columns: minmax(0, 1fr)", block)

    def test_phone_targets_meet_44px_on_palette_and_buttons(self):
        block = self._phone_block(next_text("components.css"))

        def meets_tap(body):
            if "--tap" in body:
                return True
            for found in re.findall(r"min-height\s*:\s*([\d.]+)rem", body):
                if float(found) * 16 >= 44:
                    return True
            return False

        for selector in (r"\.seg button", r"\.palette__item", r"\.bottom-nav a"):
            match = re.search(selector + r"\s*\{([^}]*)\}", block)
            self.assertIsNotNone(match, "the phone block sizes " + selector)
            assert match is not None
            self.assertTrue(meets_tap(match.group(1)), selector)

    def test_phone_page_never_scrolls_sideways(self):
        text = next_text("components.css")
        block = self._phone_block(text)
        self.assertIn("overflow-x", block)
        self.assertIn("min(36rem", text)

    def test_shipped_phone_css_matches_the_design_copy(self):
        self.assertEqual(next_text("components.css"), design_text("components.css"))

    def test_brand_word_hides_on_phones_so_the_toggle_fits(self):
        block = self._phone_block(next_text("components.css"))
        match = re.search(r"\.brand__word\s*\{([^}]*)\}", block)
        self.assertIsNotNone(match, "the phone block hides .brand__word")
        assert match is not None
        self.assertIn("display: none", match.group(1))

    def test_phone_block_collapses_go_to_to_its_icon(self):
        block = self._phone_block(next_text("components.css"))
        self.assertIn("#go-to", block)
        self.assertIn(".go-to__text", block)
        # Icon-only keeps the full tap target, not a shrunken button.
        self.assertIn("width: var(--tap)", block)


if __name__ == "__main__":
    unittest.main()
