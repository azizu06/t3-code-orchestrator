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

    def box(self, x, y, w, h, stroke="line", fill="card"):
        self.parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="14" '
                          f'fill="{self.c[fill]}" stroke="{self.c[stroke]}" stroke-width="2"/>')

    def text(self, x, y, value, size=24, color="text", weight=400, font=SANS, anchor="middle"):
        self.parts.append(f'<text x="{x}" y="{y}" font-family="{font}" font-size="{size}" '
                          f'font-weight="{weight}" fill="{self.c[color]}" text-anchor="{anchor}">{escape(value)}</text>')

    def card(self, x, y, w, h, title, detail="", stroke="line", title_color="text"):
        self.box(x, y, w, h, stroke)
        middle = x + w / 2
        if detail:
            self.text(middle, y + h / 2 - 5, title, 24, title_color, 650)
            self.text(middle, y + h / 2 + 24, detail, 19, "soft")
        else:
            self.text(middle, y + h / 2 + 8, title, 24, title_color, 650)

    def arrow(self, x1, y1, x2, y2, color="accent", dashed=False):
        dash = ' stroke-dasharray="7 7"' if dashed else ""
        self.parts.append(f'<path d="M{x1} {y1} L{x2} {y2}" stroke="{self.c[color]}" stroke-width="3" '
                          f'fill="none"{dash}/>')
        dx, dy = x2 - x1, y2 - y1
        length = (dx * dx + dy * dy) ** 0.5
        ux, uy = dx / length, dy / length
        self.parts.append(f'<path d="M{x2} {y2} L{x2 - 12 * ux - 7 * uy} {y2 - 12 * uy + 7 * ux} '
                          f'L{x2 - 12 * ux + 7 * uy} {y2 - 12 * uy - 7 * ux} Z" fill="{self.c[color]}"/>')

    def svg(self):
        return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {self.width} {self.height}" '
                f'width="{self.width}" height="{self.height}" role="img" aria-label="{escape(self.label)}">'
                f'<title>{escape(self.label)}</title>{"".join(self.parts)}</svg>\n')


def mark(a, x, y, s):
    for dx, dy in ((0, -s), (-s, s * 0.8), (s, s * 0.8)):
        a.parts.append(f'<path d="M{x} {y} L{x + dx} {y + dy}" stroke="{a.c["accent"]}" stroke-width="{s / 7}"/>')
        a.parts.append(f'<circle cx="{x + dx}" cy="{y + dy}" r="{s / 4}" fill="{a.c["accent"]}"/>')
    a.parts.append(f'<circle cx="{x}" cy="{y}" r="{s / 2.6}" fill="{a.c["text"]}"/>')


def banner(theme, width, height, label):
    a = Art(theme, width, height, label)
    top = (height - 420) / 2
    mark(a, width / 2, top + 98, 40)
    a.text(width / 2, top + 232, "t3-code-orchestrator", 76, weight=750, font=MONO)
    a.text(width / 2, top + 296, "Keep your T3 Code agent team working when a plan runs out.", 34, "soft")
    a.text(width / 2, top + 362, "Plan switching  ·  Hub and teams  ·  Tracked handoffs  ·  Recovery", 26, "accent", 600)
    return a


def hero(theme):
    return banner(theme, 1200, 420, "t3-code-orchestrator: keep your T3 Code agent team working when a plan runs out")


def switching(theme):
    a = Art(theme, 720, 300, "A thread on a plan with 6 percent left moves to a plan with 88 percent left")
    a.card(40, 70, 250, 130, "Claude", "6% left", "warn", "warn")
    a.card(430, 70, 250, 130, "Devin", "88% left", "good", "good")
    a.arrow(300, 135, 418, 135)
    a.text(360, 115, "switch", 21, "accent", 650)
    a.text(360, 258, "plan-failover --dry-run shows the move first", 21, "soft", font=MONO)
    return a


def team(theme):
    a = Art(theme, 720, 380, "One Hub thread sends work to three Second Mate threads, each with Crew Mates")
    a.card(260, 30, 200, 70, "Hub", stroke="accent", title_color="accent")
    for i, name in enumerate(("backend", "frontend", "ops")):
        x = 40 + i * 225
        a.arrow(360, 104, x + 95, 158)
        a.card(x, 164, 190, 70, name)
        a.arrow(x + 95, 238, x + 95, 286, "line")
        for j in range(3):
            a.box(x + 22 + j * 54, 292, 40, 40)
    a.text(360, 362, "Crew Mates", 20, "soft")
    return a


def handoffs(theme):
    a = Art(theme, 720, 300, "A TASK goes from Hub to Second Mate, a DONE report with evidence comes back, "
                             "and both are recorded in a local ledger")
    a.card(40, 50, 210, 90, "Hub")
    a.card(470, 50, 210, 90, "Second Mate")
    a.arrow(258, 74, 462, 74)
    a.text(360, 60, "TASK", 20, "accent", 700, MONO)
    a.arrow(462, 118, 258, 118, "good")
    a.text(360, 146, "DONE + Evidence", 20, "good", 700, MONO)
    a.arrow(360, 162, 360, 200, "line")
    a.card(210, 204, 300, 70, "SQLite ledger")
    return a


def recovery(theme):
    a = Art(theme, 720, 320, "Four alerts mate-status raises: pending input, check latest turn, "
                             "check crew delivery and human turn waiting")
    a.text(360, 52, "Alerts mate-status raises", 25, weight=700)
    for i, alert in enumerate(("pending input backend", "check latest turn frontend",
                               "check crew delivery ops", "human turn waiting hub")):
        y = 76 + i * 56
        a.box(90, y, 540, 44, "line")
        a.parts.append(f'<circle cx="120" cy="{y + 22}" r="8" fill="{a.c["warn"]}"/>')
        a.text(146, y + 30, alert, 22, font=MONO, anchor="start")
    return a


def architecture(theme):
    a = Art(theme, 720, 760, "You talk to the Hub. The Hub assigns Second Mates, which run Crew Mates inside T3 Code. "
                             "Local scripts beside T3 Code route, switch plans, deliver reports and audit.")
    a.card(260, 30, 200, 60, "You")
    a.arrow(360, 94, 360, 132)
    a.box(30, 138, 660, 330, "line", "bg")
    a.text(50, 172, "T3 Code", 20, "soft", 700, anchor="start")
    a.card(240, 158, 240, 72, "Hub", stroke="accent", title_color="accent")
    for i, name in enumerate(("backend", "frontend", "ops")):
        x = 54 + i * 214
        a.arrow(360, 234, x + 92, 282)
        a.card(x, 288, 184, 76, name, "Second Mate")
        a.arrow(x + 92, 368, x + 92, 398, "line")
        a.card(x, 402, 184, 48, "Crew Mates")
    a.arrow(360, 474, 360, 524, dashed=True)
    a.arrow(360, 524, 360, 474, dashed=True)
    a.text(388, 505, "read, queue, set model", 19, "soft", anchor="start")
    a.text(360, 562, "Local scripts, no model calls", 24, "text", 700)
    a.card(40, 586, 310, 70, "Route", "agent-route, delegate guard")
    a.card(370, 586, 310, 70, "Switch plans", "plan-failover")
    a.card(40, 670, 310, 70, "Hand off", "mate-message, hub deliver")
    a.card(370, 670, 310, 70, "Audit", "mate-status, mate-recovery")
    return a


def failover(theme):
    a = Art(theme, 720, 520, "Without failover a thread stops at its plan limit and waits for you. "
                             "With plan-failover it moves to another plan and gets one continuation message.")
    for x, title, color, steps in (
        (30, "By hand", "warn", ("Plan hits limit", "Turn stops", "Thread waits", "You switch it")),
        (375, "With plan-failover", "good", ("Plan hits limit", "Picks next plan", "Sets the model", "Sends continue")),
    ):
        a.text(x + 158, 52, title, 26, color, 750)
        for i, step in enumerate(steps):
            y = 78 + i * 108
            a.card(x, y, 315, 70, step, stroke=color if i == 3 else "line")
            if i < 3:
                a.arrow(x + 158, y + 74, x + 158, y + 104, color)
    return a


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    for name, draw in (("hero", hero), ("switching", switching), ("team", team), ("handoffs", handoffs),
                       ("recovery", recovery), ("architecture", architecture), ("failover", failover)):
        for theme in THEMES:
            (OUT / f"{name}-{theme}.svg").write_text(draw(theme).svg())
    if shutil.which("rsvg-convert"):
        card = banner("dark", 1280, 640, "t3-code-orchestrator").svg().replace('rx="24"', 'rx="0"', 1)
        subprocess.run(["rsvg-convert", "-o", str(OUT / "social-preview.png")], input=card, text=True, check=True)


if __name__ == "__main__":
    main()
