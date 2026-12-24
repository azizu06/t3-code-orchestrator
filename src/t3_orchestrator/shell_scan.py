"""Lightweight shell command scanner for pre-tool hook inspection."""
from __future__ import annotations

from pathlib import Path
import re

PREFIX = {"command", "builtin", "exec", "env", "nohup", "time", "then", "do", "!"}
SHELLS = {"bash", "sh", "zsh", "dash"}


class Segment:
    def __init__(self):
        self.words = []
        self.heredocs = []


def capture(text, i, closer="`"):
    """Return (inner, next_index) for $( ... ) with i after '$(' , or backticks."""
    start = i
    if closer == "`":
        while i < len(text) and text[i] != "`":
            i += 2 if text[i] == "\\" else 1
        return text[start:i], i + 1
    depth = 1
    while i < len(text):
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            end = text.find("'", i + 1)
            i = len(text) if end < 0 else end + 1
            continue
        if c == '"':
            i += 1
            while i < len(text) and text[i] != '"':
                i += 2 if text[i] == "\\" else 1
            i += 1
            continue
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[start:i], i + 1
        i += 1
    return text[start:], len(text)


def scan(text):
    """Split a shell script into command segments. Returns (segments, nested_scripts)."""
    segments, nested = [], []
    seg, word, in_word = Segment(), [], False
    pending = []
    i, n = 0, len(text)

    def end_word():
        nonlocal word, in_word
        if in_word:
            seg.words.append("".join(word))
        word, in_word = [], False

    def end_segment():
        nonlocal seg
        end_word()
        if seg.words or seg.heredocs:
            segments.append(seg)
        seg = Segment()

    while i < n:
        c = text[i]
        if c == "\\":
            if i + 1 < n and text[i + 1] != "\n":
                word.append(text[i + 1])
                in_word = True
            i += 2
        elif c == "'":
            end = text.find("'", i + 1)
            end = n if end < 0 else end
            word.append(text[i + 1 : end])
            in_word = True
            i = end + 1
        elif c == '"':
            in_word = True
            i += 1
            while i < n and text[i] != '"':
                if text[i] == "\\" and i + 1 < n:
                    word.append(text[i + 1])
                    i += 2
                elif text.startswith("$(", i):
                    inner, i = capture(text, i + 2, ")")
                    nested.append(inner)
                elif text[i] == "`":
                    inner, i = capture(text, i + 1)
                    nested.append(inner)
                else:
                    word.append(text[i])
                    i += 1
            i += 1
        elif text.startswith("$(", i):
            inner, i = capture(text, i + 2, ")")
            nested.append(inner)
            word.append("$()")
            in_word = True
        elif c == "`":
            inner, i = capture(text, i + 1)
            nested.append(inner)
            word.append("$()")
            in_word = True
        elif c == "#" and not in_word:
            end = text.find("\n", i)
            i = n if end < 0 else end
        elif text.startswith("<<<", i):
            end_word()
            i += 3
        elif text.startswith("<<", i):
            end_word()
            i += 2
            strip = i < n and text[i] == "-"
            i += 1 if strip else 0
            while i < n and text[i] in " \t":
                i += 1
            delim = []
            while i < n and text[i] not in " \t\n;&|()<>":
                if text[i] not in "'\"\\":
                    delim.append(text[i])
                i += 1
            if delim:
                pending.append((seg, "".join(delim), strip))
        elif c == "\n":
            current = seg
            end_segment()
            i += 1
            for owner, delim, strip in pending:
                lines = []
                while i < n:
                    end = text.find("\n", i)
                    end = n if end < 0 else end
                    line = text[i:end]
                    i = end + 1
                    if (line.lstrip("\t") if strip else line) == delim:
                        break
                    lines.append(line)
                owner.heredocs.append("\n".join(lines))
                if owner is current and owner not in segments:
                    segments.append(owner)
            pending = []
        elif c in " \t":
            end_word()
            i += 1
        elif c == "&" and i > 0 and text[i - 1] in "<>":
            word.append(c)
            in_word = True
            i += 1
        elif c in ";&|()":
            end_segment()
            i += 1
        else:
            word.append(c)
            in_word = True
            i += 1
    end_segment()
    for owner, _, _ in pending:
        if owner not in segments:
            segments.append(owner)
    return segments, nested


def shell_commands(command, depth=0):
    """Yield (executable, args, heredocs) for each command a shell script runs."""
    if depth > 6:
        return
    segments, nested = scan(command)
    for segment in segments:
        words = iter(segment.words)
        executable = next(
            (word for word in words if word not in PREFIX and not re.match(r"^[A-Za-z_]\w*=", word)),
            "",
        )
        executable = Path(executable).name
        args = list(words)
        if executable in SHELLS:
            for index, arg in enumerate(args[:-1]):
                if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", arg):
                    yield from shell_commands(args[index + 1], depth + 1)
                    break
            for script in segment.heredocs:
                yield from shell_commands(script, depth + 1)
        else:
            yield executable, args, segment.heredocs
    for script in nested:
        yield from shell_commands(script, depth + 1)
