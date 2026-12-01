"""Check the korapy UI colour tokens against WCAG AA, in both themes.

Reads tokens.css next to this file (or the path given as the first
argument), resolves the light block (:root, [data-theme="light"]) and the
dark block ([data-theme="dark"]), and prints the contrast ratio of every
pair the components actually draw. Text needs 4.5:1; glyphs, meter fills
and focus rings need 3:1 (WCAG 1.4.11). Exits 1 when any pair fails.

Run from the repository root: uv run python docs/assets/ui-redesign/contrast.py
Standard library only.
"""

import pathlib
import re
import sys

TEXT = 4.5
GRAPHIC = 3.0

# (foreground, background, minimum, what it is)
PAIRS = [
    ("text", "bg", TEXT, "body text on the canvas"),
    ("text", "surface", TEXT, "body text on a card"),
    ("text-2", "surface", TEXT, "secondary text on a card"),
    ("text-2", "surface-2", TEXT, "secondary text in a well"),
    ("text-3", "bg", TEXT, "muted text on the canvas"),
    ("text-3", "surface", TEXT, "muted text on a card"),
    ("text-3", "surface-2", TEXT, "muted text in a well (log times)"),
    ("text-2", "surface-3", TEXT, "secondary text on a hovered row"),
    ("accent", "surface", TEXT, "link on a card"),
    ("accent", "bg", TEXT, "link on the canvas"),
    ("accent", "accent-soft", TEXT, "active view, selected row"),
    ("text", "accent-soft", TEXT, "text in a selected row"),
    ("ok", "surface", TEXT, "ok word on a card"),
    ("ok", "ok-soft", TEXT, "ok word on its tint (all clear)"),
    ("run", "surface", TEXT, "running word on a card"),
    ("you", "surface", TEXT, "needs-you word on a card"),
    ("you", "you-soft", TEXT, "needs-you word on its tint"),
    ("text", "you-soft", TEXT, "body text in the needs-you block"),
    ("text-2", "you-soft", TEXT, "secondary text in the needs-you block"),
    ("text-on-strong", "you-strong", TEXT, "count on the filled needs-you pill"),
    ("warn", "surface", TEXT, "warning word on a card"),
    ("warn", "warn-soft", TEXT, "warning word on its tint"),
    ("err", "surface", TEXT, "error word on a card"),
    ("err", "err-soft", TEXT, "error word on its tint"),
    ("idle", "surface", TEXT, "idle word on a card"),
    ("idle", "surface-2", TEXT, "zero count in a well"),
    ("surface", "accent", TEXT, "primary button label (light)"),
    ("bg", "accent", TEXT, "primary button label (dark)"),
    ("surface", "ok", GRAPHIC, "check mark on a filled ok circle"),
    ("focus", "surface", GRAPHIC, "focus ring on a card"),
    ("focus", "bg", GRAPHIC, "focus ring on the canvas"),
    ("meter-fill", "meter-track", GRAPHIC, "normal meter fill on its track"),
    ("ok", "meter-track", GRAPHIC, "ok meter fill on its track"),
    ("warn", "meter-track", GRAPHIC, "warning meter fill on its track"),
    ("err", "meter-track", GRAPHIC, "error meter fill on its track"),
    ("meter-tick", "meter-track", GRAPHIC, "stop-line tick on a track"),
    ("run", "run-soft", GRAPHIC, "running dot on a selected row"),
]


def blocks(css: str) -> dict[str, dict[str, str]]:
    """Return {"light": {...}, "dark": {...}} of the hex custom properties."""
    out: dict[str, dict[str, str]] = {"light": {}, "dark": {}}
    for selector, body in re.findall(r"([^{}]+)\{([^{}]*)\}", css):
        sel = re.sub(r"/\*.*?\*/", "", selector, flags=re.S).strip()
        if sel.startswith("@"):
            continue
        if '[data-theme="dark"]' in sel:
            theme = "dark"
        elif '[data-theme="light"]' in sel:
            theme = "light"
        else:
            continue
        for name, value in re.findall(r"--([\w-]+):\s*(#[0-9a-fA-F]{6})\s*;", body):
            out[theme][name] = value
    return out


def luminance(hex_colour: str) -> float:
    channels = [int(hex_colour[i : i + 2], 16) / 255 for i in (1, 3, 5)]
    lin = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def ratio(a: str, b: str) -> float:
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def main(argv: list[str]) -> int:
    here = pathlib.Path(__file__).resolve().parent
    path = pathlib.Path(argv[1]) if len(argv) > 1 else here / "tokens.css"
    themes = blocks(path.read_text(encoding="utf-8"))
    failed = 0
    print(f"{'pair':44} {'light':>7} {'dark':>7}  need")
    for fg, bg, need, what in PAIRS:
        cells = []
        for theme in ("light", "dark"):
            t = themes[theme]
            if fg not in t or bg not in t:
                cells.append("  n/a")
                failed += 1
                continue
            r = ratio(t[fg], t[bg])
            mark = " " if r >= need else "!"
            failed += r < need
            cells.append(f"{r:5.2f}{mark}")
        print(f"{fg + ' on ' + bg:44} {cells[0]:>7} {cells[1]:>7}  {need}  {what}")
    print("all pairs pass" if not failed else f"{failed} pair(s) fail")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
