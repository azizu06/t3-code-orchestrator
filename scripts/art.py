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
            self.text(middle, y + h / 2 + 24, detail, 22, "soft")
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
    a.text(width / 2, top + 296, "Keep your T3 Code agent team working when a plan runs out.", 40, "soft")
    a.text(width / 2, top + 362, "Plan switching  ·  Hub and teams  ·  Tracked handoffs  ·  Recovery", 31, "accent", 600)
    return a


def shape(a, x, y, w, h, fill, rx=10, stroke=None, opacity=1):
    edge = f' stroke="{a.c[stroke]}" stroke-width="2"' if stroke else ""
    a.parts.append(f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{a.c[fill]}" '
                   f'fill-opacity="{opacity}"{edge}/>')


def dot(a, x, y, color, r=8):
    a.parts.append(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{a.c[color]}"/>')


def plan(a, x, y, w, name, left, color):
    """A plan chip with its quota meter underneath."""
    shape(a, x, y, w, 62, "bg", stroke=color)
    a.text(x + 14, y + 30, name, 22, weight=650, anchor="start")
    a.text(x + w - 14, y + 30, f"{left}%", 22, color, 750, anchor="end")
    shape(a, x + 14, y + 42, w - 28, 8, "line", 4)
    shape(a, x + 14, y + 42, max(8, (w - 28) * left / 100), 8, color, 4)


def hero(theme):
    a = Art(theme, 720, 688, "t3-code-orchestrator keeps your T3 Code agent team working when a plan runs out. "
                             "The Hub and backend threads move off a plan with 6 percent left, "
                             "while frontend and ops keep theirs.")
    mark(a, 62, 58, 24)
    a.text(112, 74, "t3-code-orchestrator", 46, weight=750, font=MONO, anchor="start")
    a.text(360, 136, "Keep your T3 Code agent team working", 30, "soft")
    a.text(360, 174, "when a plan runs out.", 30, "soft")
    shape(a, 24, 208, 672, 456, "card", 18, "line")
    for i, color in enumerate(("warn", "soft", "good")):
        dot(a, 52 + i * 24, 236, color, 7)
    a.text(672, 244, "your team", 22, "soft", anchor="end")
    a.parts.append(f'<path d="M24 264 H696" stroke="{a.c["line"]}" stroke-width="2"/>')
    rows = (("Hub", ("Claude", 6), ("Devin", 88)), ("backend", ("Claude", 6), ("Antigravity", 64)),
            ("frontend", ("Codex", 71), None), ("ops", ("Devin", 88), None))
    for i, (name, now, then) in enumerate(rows):
        y = 282 + i * 94
        if then:
            shape(a, 36, y - 6, 648, 84, "accent", 12, opacity=0.12)
        a.text(54, y + 44, name, 28, weight=750, anchor="start")
        if then:
            plan(a, 196, y + 5, 178, now[0], now[1], "warn")
            a.arrow(386, y + 36, 434, y + 36)
            plan(a, 446, y + 5, 224, then[0], then[1], "good")
        else:
            plan(a, 196, y + 5, 178, now[0], now[1], "good")
            a.text(446, y + 44, "stays put", 24, "soft", anchor="start")
    return a


def switching(theme):
    a = Art(theme, 720, 420, "Quota left per plan: Claude 6 percent, Devin 88, Codex 71, Antigravity 64, Grok 92. "
                             "The Hub moves to Devin and backend moves to Antigravity.")
    a.text(36, 54, "Quota left", 28, weight=750, anchor="start")
    plans = (("Claude", 6, "warn", "running low"), ("Devin", 88, "good", "Hub moves in"),
             ("Codex", 71, "soft", ""), ("Antigravity", 64, "good", "backend moves in"), ("Grok", 92, "soft", ""))
    for i, (name, left, color, note) in enumerate(plans):
        y = 86 + i * 64
        a.text(36, y + 30, name, 24, weight=650, anchor="start")
        shape(a, 192, y + 10, 214, 24, "line", 12)
        shape(a, 192, y + 10, max(24, 214 * left / 100), 24, color, 12)
        a.text(478, y + 30, f"{left}%", 24, color, 750, anchor="end")
        if note:
            a.text(500, y + 30, note, 22, color, 650, anchor="start")
    return a


def team(theme):
    a = Art(theme, 720, 470, "You talk to one Hub thread. It hands work to the backend, frontend and ops "
                             "Second Mate threads, and each splits it across Crew Mate workers.")
    a.card(260, 24, 200, 60, "You")
    a.arrow(360, 88, 360, 118)
    a.card(240, 124, 240, 64, "Hub", stroke="accent", title_color="accent")
    groups = (("backend", ("fix bug", "run tests")), ("frontend", ("build page", "review")),
              ("ops", ("check logs", "deploy")))
    for i, (name, jobs) in enumerate(groups):
        x = 36 + i * 222
        a.arrow(360, 192, x + 102, 242)
        a.card(x, 248, 204, 64, name)
        a.arrow(x + 102, 316, x + 102, 340, "line")
        for j, job in enumerate(jobs):
            y = 346 + j * 54
            shape(a, x + 12, y, 180, 44, "bg", 22, "line")
            dot(a, x + 36, y + 22, "accent", 6)
            a.text(x + 54, y + 30, job, 22, "soft", anchor="start")
    return a


def handoffs(theme):
    a = Art(theme, 720, 520, "A task timeline: reserved in the local ledger, sent from the Hub to backend, "
                             "then reported done with an evidence line.")
    a.parts.append(f'<path d="M52 56 V420" stroke="{a.c["line"]}" stroke-width="4"/>')
    dot(a, 52, 56, "accent", 11)
    a.text(84, 52, "Reserved in the ledger", 26, weight=750, anchor="start")
    a.text(84, 86, "checkout-bug, owned by backend", 22, "soft", anchor="start")
    for y, color, head, body in (
        (124, "accent", "[hub] TASK: [id=checkout-bug]", ("Fix the double charge", "on payment retry.")),
        (322, "good", "[backend] DONE: [id=checkout-bug]", ("Retry is now idempotent.", "Evidence: 42 tests pass")),
    ):
        dot(a, 52, y + 42, color, 11)
        shape(a, 84, y, 600, 160, "card", 14, color)
        a.text(108, y + 44, head, 24, color, 700, MONO, "start")
        for j, line in enumerate(body):
            a.text(108, y + 92 + j * 38, line, 24, "text", 400, MONO, "start")
    a.text(84, 510, "No Evidence line, no DONE.", 22, "soft", anchor="start")
    return a


def recovery(theme):
    a = Art(theme, 720, 390, "A status panel of alerts by role: hub human turn waiting, backend pending input, "
                             "frontend check latest turn, ops check crew delivery.")
    shape(a, 20, 20, 680, 350, "card", 16, "line")
    a.text(48, 66, "mate-status", 26, weight=700, font=MONO, anchor="start")
    a.text(672, 66, "4 need you", 24, "warn", 750, anchor="end")
    a.parts.append(f'<path d="M20 90 H700" stroke="{a.c["line"]}" stroke-width="2"/>')
    for i, (role, alert) in enumerate((("hub", "human turn waiting"), ("backend", "pending input"),
                                       ("frontend", "check latest turn"), ("ops", "check crew delivery"))):
        y = 112 + i * 64
        dot(a, 56, y + 22, "warn")
        a.text(80, y + 31, role, 26, weight=700, anchor="start")
        shape(a, 260, y, 412, 44, "warn", 22, opacity=0.14)
        a.text(466, y + 30, alert, 23, "text", 600, MONO)
    return a


def architecture(theme):
    a = Art(theme, 720, 520, "What each script touches. agent-route reads quota-axi. plan-failover sets models "
                             "in the T3 Code app. mate-message records tasks in a local ledger. mate-status reads "
                             "the T3 database read-only.")
    a.text(36, 50, "Script", 22, "soft", 700, anchor="start")
    a.text(384, 50, "What it touches", 22, "soft", 700, anchor="start")
    rows = (("agent-route", "quota-axi", "reads live plan levels", True),
            ("plan-failover", "T3 Code app", "sets model, sends continue", False),
            ("mate-message", "SQLite ledger", "records each task", False),
            ("mate-status", "T3 database", "reads only", True))
    for i, (script, target, detail, inbound) in enumerate(rows):
        y = 72 + i * 108
        shape(a, 24, y, 260, 88, "card", 14, "accent")
        a.text(154, y + 52, script, 24, "accent", 700, MONO)
        ends = (368, 296) if inbound else (296, 368)
        a.arrow(ends[0], y + 44, ends[1], y + 44, "soft", dashed=inbound)
        shape(a, 376, y, 320, 88, "card", 14, "line")
        a.text(536, y + 36, target, 26, weight=750)
        a.text(536, y + 68, detail, 22, "soft")
    return a


def failover(theme):
    a = Art(theme, 720, 430, "By hand, the thread stops at the plan limit and waits until you switch it. "
                             "With plan-failover it switches plans and keeps working.")
    a.text(272, 42, "plan hits limit", 22, "soft", 650, anchor="start")
    a.text(32, 100, "By hand", 28, "warn", 750, anchor="start")
    shape(a, 32, 120, 220, 76, "good", 12, opacity=0.2)
    a.text(142, 167, "working", 24)
    shape(a, 260, 120, 280, 76, "warn", 12, "warn", 0.14)
    a.text(400, 167, "waiting for you", 24, "warn", 700)
    shape(a, 548, 120, 140, 76, "good", 12, opacity=0.2)
    a.text(618, 167, "you switch", 22)
    a.text(32, 266, "With plan-failover", 28, "good", 750, anchor="start")
    shape(a, 32, 286, 220, 76, "good", 12, opacity=0.2)
    a.text(142, 333, "working", 24)
    shape(a, 260, 286, 120, 76, "accent", 12, "accent", 0.18)
    a.text(320, 333, "switch", 24, "accent", 750)
    shape(a, 388, 286, 300, 76, "good", 12, opacity=0.2)
    a.text(538, 333, "working again", 24)
    a.parts.append(f'<path d="M256 24 V230 M256 278 V378" stroke="{a.c["soft"]}" stroke-width="2" stroke-dasharray="6 6"/>')
    a.text(360, 408, "It sets the model and sends one continue message.", 22, "soft")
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
