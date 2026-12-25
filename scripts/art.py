#!/usr/bin/env python3
"""Generate the README artwork in docs/assets as light and dark SVG pairs.

Run `python3 scripts/art.py`. With rsvg-convert installed it also renders the
1280x640 social preview PNG.
"""
from html import escape
from pathlib import Path
import shutil
import subprocess

OUT = Path(__file__).resolve().parents[1] / "docs/assets"
SANS = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"
MONO = "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace"
THEMES = {
    "light": dict(bg="#f6f7fb", card="#ffffff", line="#d5d9e6", text="#131726", soft="#535a72",
                  accent="#5b4bdb", good="#0f7b56", warn="#b4361f"),
    "dark": dict(bg="#0f1220", card="#191d30", line="#333a57", text="#eef0fa", soft="#a7aec8",
                 accent="#9d8fff", good="#4fd1a1", warn="#ff8a70"),
}


class Art:
    def __init__(self, theme, width, height, label):
        self.c = THEMES[theme]
        self.width, self.height, self.label = width, height, label
        self.parts = [f'<rect width="{width}" height="{height}" rx="24" fill="{self.c["bg"]}"/>']

    def text(self, x, y, value, size=24, color="text", weight=400, font=SANS, anchor="middle"):
        size = max(size, 24)  # smaller text is unreadable on a phone
        self.parts.append(f'<text x="{x}" y="{y}" font-family="{font}" font-size="{size}" '
                          f'font-weight="{weight}" fill="{self.c[color]}" text-anchor="{anchor}">{escape(value)}</text>')

    def rect(self, x, y, w, h, fill, stroke, rx):
        edge = f' stroke="{self.c[stroke]}" stroke-width="3"' if stroke else ""
        self.parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{self.c[fill]}"{edge}/>')

    def svg(self):
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.width} {self.height}" '
                f'width="{self.width}" height="{self.height}" role="img" aria-label="{escape(self.label)}">'
                f'<title>{escape(self.label)}</title>{"".join(self.parts)}</svg>\n')


def mark(a, x, y, s):
    for dx, dy in ((0, -s), (-s, s * 0.8), (s, s * 0.8)):
        a.parts.append(f'<path d="M{x} {y} L{x + dx} {y + dy}" stroke="{a.c["accent"]}" stroke-width="{s / 7}"/>')
        a.parts.append(f'<circle cx="{x + dx}" cy="{y + dy}" r="{s / 4}" fill="{a.c["accent"]}"/>')
    a.parts.append(f'<circle cx="{x}" cy="{y}" r="{s / 2.6}" fill="{a.c["text"]}"/>')


def hero(theme):
    a = Art(theme, 720, 220, "t3-code-orchestrator: keep your T3 Code agent team working when a plan runs out")
    mark(a, 62, 66, 24)
    a.text(112, 82, "t3-code-orchestrator", 46, weight=750, font=MONO, anchor="start")
    a.text(360, 146, "Keep your T3 Code agent team working", 30, "soft")
    a.text(360, 186, "when a plan runs out.", 30, "soft")
    return a


def social():
    """The 1280x640 social card, in the look of the animation."""
    a = Art("dark", 1280, 640, "t3-code-orchestrator")
    mark(a, 268, 132, 40)
    a.text(340, 158, "t3-code-orchestrator", 70, weight=750, font=MONO, anchor="start")
    a.text(640, 260, "Keep your T3 Code agent team working when a plan runs out.", 38, "soft")
    for x, name, left, color in ((150, "Claude", 6, "warn"), (730, "Devin", 88, "good")):
        a.rect(x, 360, 400, 160, "card", color, 20)
        a.text(x + 32, 424, name, 48, weight=700, anchor="start")
        a.text(x + 368, 424, f"{left}%", 48, color, 800, anchor="end")
        a.rect(x + 32, 464, 336, 20, "line", None, 10)
        a.rect(x + 32, 464, max(20, 336 * left / 100), 20, color, None, 10)
    a.parts.append(f'<path d="M580 440 H690 M662 414 L692 440 L662 466" stroke="{a.c["accent"]}" '
                   f'stroke-width="8" fill="none"/>')
    return a


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for theme in THEMES:
        (OUT / f"hero-{theme}.svg").write_text(hero(theme).svg())
    if shutil.which("rsvg-convert"):
        card = social().svg().replace('rx="24"', 'rx="0"', 1)
        subprocess.run(["rsvg-convert", "-o", str(OUT / "social-preview.png")], input=card, text=True, check=True)


if __name__ == "__main__":
    main()
