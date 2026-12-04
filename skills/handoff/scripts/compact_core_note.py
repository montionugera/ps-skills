#!/usr/bin/env python3
"""Print a session core note compacted to a byte budget for a handoff prompt.

Read-only: the note on disk is never changed. A note within the budget is printed verbatim.
A larger note keeps the top of ## Goal, the newest active lines of ## Key and ## Checklist
(ticked `- [x]` and struck `~~...~~` lines dropped), and ends with a pointer to the full file.
"""
import argparse
import os
import re
import sys

DEFAULT_MAX_BYTES = 2500
SECTION_RE = re.compile(r"^##\s+(goal|key|checklist)\b", re.IGNORECASE)
HEADING_RE = re.compile(r"^#{1,2}\s")
DONE_RE = re.compile(r"^\s*[-*]\s+\[[xX]\]")
STRUCK_RE = re.compile(r"^\s*(?:[-*]\s+)?(?:\[[ xX]\]\s+)?~~(?:(?!~~).)*~~\s*(?:\(superseded[^)]*\))?\s*$")
BUDGETS = {"goal": 900, "key": 900, "checklist": 500}
LINE_CAP = 240  # one long bullet must not eat a whole section budget
HEADING_CAP = 160
HEAD_LINES = 5


def nbytes(s):
    return len(s.encode("utf-8"))


def clip(s, limit):
    """Longest prefix of s within limit bytes (with an ellipsis when cut), never splitting a char."""
    if nbytes(s) <= limit:
        return s
    cut = s.encode("utf-8")[: max(limit - 3, 0)].decode("utf-8", "ignore")
    return cut + "…" if cut else ""


def footer(n, path):
    return clip(f"... (+{n} omitted/completed lines in {path}; read only if needed)", 300)


def take(lines, budget, newest_first, cap=None):
    """Indices of lines that fit in budget, scanning from the top or from the bottom."""
    order = range(len(lines) - 1, -1, -1) if newest_first else range(len(lines))
    kept, used = {}, 0
    for i in order:
        line = clip(lines[i], cap) if cap else lines[i]
        cost = nbytes(line) + 1
        if used + cost > budget:
            if not kept and budget - used > 40:
                line = clip(line, budget - used - 1)
                kept[i], used = line, used + nbytes(line) + 1
            break
        kept[i], used = line, used + cost
    return kept, used


def parse(lines):
    pre, sections, current = [], {}, None
    for line in lines:
        m = SECTION_RE.match(line)
        if m:
            current = m.group(1).lower()
            sections.setdefault(current, {"heading": line, "lines": []})
        elif HEADING_RE.match(line) and line.startswith("## "):
            current = "_other"
        elif current is None:
            pre.append(line)
        elif current != "_other":
            sections[current]["lines"].append(line)
    return pre, sections


def compact_structured(lines, sections, pre, max_bytes, path):
    title = [clip(l, HEADING_CAP) for l in pre if l.startswith("# ")][:1]
    for sec in sections.values():
        sec["heading"] = clip(sec["heading"], HEADING_CAP)
    active = {}
    for name, sec in sections.items():
        body = sec["lines"]
        if name != "goal":
            body = [l for l in body if l.strip() and not DONE_RE.match(l) and not STRUCK_RE.match(l)]
        active[name] = body

    reserve = nbytes(footer(len(lines), path)) + 1
    fixed = sum(nbytes(l) + 1 for l in title) + sum(nbytes(s["heading"]) + 1 for s in sections.values())
    room = max_bytes - reserve - fixed
    kept = {}
    for name in ("goal", "key", "checklist"):
        if name in active:
            budget = min(BUDGETS[name], max(room, 0))
            kept[name], used = take(active[name], budget, name != "goal", None if name == "goal" else LINE_CAP)
            room -= used
    for name in ("key", "checklist", "goal"):
        if name in active and room > 0:
            prior = sum(nbytes(l) + 1 for l in kept[name].values())
            kept[name], used = take(active[name], prior + room, name != "goal", None if name == "goal" else LINE_CAP)
            room -= used - prior

    out = list(title)
    for name in ("goal", "key", "checklist"):
        if name in sections:
            out.append(sections[name]["heading"])
            out.extend(kept[name][i] for i in sorted(kept[name]))
    clipped = sum(kept[n][i] != active[n][i] for n in kept for i in kept[n])
    omitted = len(lines) - len(out) + clipped
    if omitted > 0:
        out.append(footer(omitted, path))
    return out


def compact_unstructured(lines, max_bytes, path):
    reserve = nbytes(footer(len(lines), path)) + 1
    budget = max_bytes - reserve
    if len(lines) == 1 or nbytes(lines[0]) + 1 > budget:
        return [clip(lines[0], budget - 1), footer(len(lines) - 1, path) if len(lines) > 1 else f"... (truncated; full note in {path}; read only if needed)"]
    head, used = take(lines[:HEAD_LINES], budget, False)
    tail, _ = take(lines[HEAD_LINES:], budget - used, True)
    out = [head[i] for i in sorted(head)] + [tail[i] for i in sorted(tail)]
    if len(out) < len(lines):
        out.append(footer(len(lines) - len(out), path))
    return out


def compact(raw, max_bytes, path):
    try:
        text = raw.decode("utf-8")
        if len(raw) <= max_bytes:
            return text
    except UnicodeDecodeError:
        text = raw.decode("utf-8", "replace")
        if nbytes(text) <= max_bytes:
            return text
    lines = text.rstrip("\n").split("\n")
    pre, sections = parse(lines)
    if sections:
        out = compact_structured(lines, sections, pre, max_bytes, path)
    else:
        out = compact_unstructured(lines, max_bytes, path)
    result = "\n".join(out) + "\n"
    return result if nbytes(result) <= max_bytes else clip(result, max_bytes - 1) + "\n"


def main(argv=None):
    env_cap = os.environ.get("HERDR_HANDOFF_CORE_NOTE_MAX_BYTES", "")
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("path")
    p.add_argument("--max-bytes", type=int, default=int(env_cap) if env_cap.isdigit() else DEFAULT_MAX_BYTES)
    a = p.parse_args(argv)
    if a.max_bytes < 400:
        p.error("--max-bytes must be at least 400")
    with open(a.path, "rb") as f:
        raw = f.read()
    sys.stdout.write(compact(raw, a.max_bytes, a.path))
    return 0


if __name__ == "__main__":
    sys.exit(main())
