"""Project a line diff onto a review anchor, keeping both coordinate systems."""

from __future__ import annotations

import json
import re
from difflib import SequenceMatcher
from functools import cached_property

type Opcode = tuple[str, int, int, int, int]
TOKENS = re.compile(r"\w+|\s+|[^\w\s]")


def patch_lines(text: str) -> list[str]:
    """Use LF coordinates just like anchors, but retain the final newline for comparisons."""
    parts = text.split("\n")
    last = parts.pop()
    return [line + "\n" for line in parts] + ([last] if last else [])


def row(lines: list[str], pos: int, changed: bool) -> dict:
    raw = lines[pos]
    result = {"n": pos + 1, "text": raw.removesuffix("\n"), "changed": changed}
    if not raw.endswith("\n"):
        result["no_eol"] = True
    return result


def emphasize(left: dict, right: dict) -> None:
    """Mark the changed expression only when two lines share meaningful text."""
    a, b = left["text"], right["text"]
    if a == b or max(len(a), len(b)) > 1024:
        return
    old, new = list(TOKENS.finditer(a)), list(TOKENS.finditer(b))
    if max(len(old), len(new)) > 256:
        return
    ops = SequenceMatcher(
        None, [m[0] for m in old], [m[0] for m in new], autojunk=False
    ).get_opcodes()
    if not any(
        tag == "equal" and any(m[0].isidentifier() or m[0].isdecimal() for m in old[i:j])
        for tag, i, j, _, _ in ops
    ):
        return
    for tag, i, j, k, end in ops:
        if tag != "equal":
            if i < j:
                left.setdefault("marks", []).append([old[i].start(), old[j - 1].end()])
            if k < end:
                right.setdefault("marks", []).append([new[k].start(), new[end - 1].end()])


class LineComparison:
    def __init__(self, before: str, after: str):
        self.old = patch_lines(before)
        self.new = patch_lines(after)

    @cached_property
    def opcodes(self) -> list[Opcode]:
        # Fix identical boundaries before matching: autojunk can otherwise mark even a long,
        # identical tail as entirely replaced in a file full of repeated lines.
        prefix = 0
        a, b = len(self.old), len(self.new)
        while prefix < min(a, b) and self.old[prefix] == self.new[prefix]:
            prefix += 1
        while min(a, b) > prefix and self.old[a - 1] == self.new[b - 1]:
            a -= 1
            b -= 1
        result = [("equal", 0, prefix, 0, prefix)] if prefix else []
        if a > prefix and b > prefix:
            matcher = SequenceMatcher(
                None,
                self.old[prefix:a],
                self.new[prefix:b],
                autojunk=(a - prefix) * (b - prefix) > 1_000_000,
            )
            result.extend(
                (tag, prefix + i, prefix + j, prefix + k, prefix + end)
                for tag, i, j, k, end in matcher.get_opcodes()
            )
        elif a > prefix or b > prefix:
            result.append(("delete" if b == prefix else "insert", prefix, a, prefix, b))
        if a < len(self.old):
            result.append(("equal", a, len(self.old), b, len(self.new)))
        return result

    def _hunks(self, context: int = 3):
        edits = [idx for idx, op in enumerate(self.opcodes) if op[0] != "equal"]
        pos = 0
        while pos < len(edits):
            first = last = edits[pos]
            pos += 1
            while (
                pos < len(edits)
                and self.opcodes[edits[pos]][1] - self.opcodes[last][2] <= 2 * context
            ):
                last = edits[pos]
                pos += 1
            ops = self.opcodes[first : last + 1]
            _, i, _, k, _ = ops[0]
            _, _, j, _, end = ops[-1]
            lead = min(context, i, k)
            tail = min(context, len(self.old) - j, len(self.new) - end)
            if lead:
                ops.insert(0, ("equal", i - lead, i, k - lead, k))
            if tail:
                ops.append(("equal", j, j + tail, end, end + tail))
            yield ops

    def unified(self, old_name: str, new_name: str, *, full: bool = False) -> str:
        """Build the file-level patch from the same matching blocks as the decision view."""

        def span(start: int, stop: int) -> str:
            if start == stop:
                return f"{start},0"
            return str(start + 1) if stop == start + 1 else f"{start + 1},{stop - start}"

        def name(value: str) -> str:
            return (
                json.dumps(value, ensure_ascii=False)
                if any(c in value for c in '\r\n\t"\\')
                else value
            )

        out = []

        def emit(sign, lines):
            for line in lines:
                out.append(sign + line)
                if not line.endswith("\n"):
                    out.append("\n\\ No newline at end of file\n")

        # A single hunk retains the prefix, gaps between edits and the trailing context.
        hunks = [self.opcodes] if full and self.opcodes else self._hunks()
        for ops in hunks:
            if not out:
                out.extend([f"--- {name(old_name)}\n", f"+++ {name(new_name)}\n"])
            out.append(f"@@ -{span(ops[0][1], ops[-1][2])} +{span(ops[0][3], ops[-1][4])} @@\n")
            for tag, i, j, k, end in ops:
                if tag == "equal":
                    emit(" ", self.old[i:j])
                else:
                    emit("-", self.old[i:j])
                    emit("+", self.new[k:end])
        return "".join(out)

    def focus(self, side: str, start: int, end: int) -> dict:
        """Only include opposite-side edits tied to the inclusive, 1-based anchor.

        A replacement block doesn't assert a line-to-line correspondence. If the anchor
        clips such a block, never show unrelated opposite-side code as its former version.
        A pure insertion/deletion on the opposite side belongs here only *between* two
        selected lines, not just outside a function's boundary.
        """
        lo, hi = start - 1, end
        left, right = [], []
        added = removed = False
        budget = 32  # Cap extra opposite-side lines even for a very large replacement.
        old_side = side == "old"
        for tag, i, j, k, new_end in self.opcodes:
            x, y, other_x, other_y = (i, j, k, new_end) if old_side else (k, new_end, i, j)
            if x >= hi:
                break
            a, b = max(x, lo), min(y, hi)
            if a >= b and not (x == y and lo < x < hi):
                continue
            if tag == "equal":
                for pos in range(a, b):
                    offset = pos - x
                    left.append(row(self.old, i + offset, False))
                    right.append(row(self.new, k + offset, False))
                continue

            src, dest = (self.old, self.new) if old_side else (self.new, self.old)
            selected = [row(src, pos, True) for pos in range(a, b)]
            size = other_y - other_x
            opposite = []
            if size:
                if a != x or b != y or size > budget:
                    opposite.append({"omitted": size, "start": other_x + 1, "end": other_y})
                else:
                    budget -= size
                    opposite = [row(dest, pos, True) for pos in range(other_x, other_y)]
                    if tag == "replace" and len(selected) == len(opposite):
                        for s, t in zip(selected, opposite, strict=True):
                            emphasize(s, t)
            old_rows, new_rows = (selected, opposite) if old_side else (opposite, selected)
            left.extend(old_rows)
            right.extend(new_rows)
            added |= bool(new_rows)
            removed |= bool(old_rows)

        if added and removed:
            return {"mode": "edit", "old": left, "new": right}
        if added:
            return {"mode": "addition", "new": right}
        if removed:
            return {"mode": "deletion", "old": left}
        return {"mode": "context", side: left if side == "old" else right}
