"""Evidence served to one reviewer, separate from the reader's browser activity."""

from collections import defaultdict
from collections.abc import Collection, Iterable
from secrets import token_urlsafe

from . import ReviewError
from .anchors import Anchor
from .snapshot import Snapshot


def evidence(snapshot: Snapshot, anchors: Iterable[Anchor]) -> list[dict]:
    """Share overlapping focus and declaration lines without the browser's diff markup."""
    ranges = defaultdict(list)
    for anchor in anchors:
        ranges[anchor.path, anchor.side].append((anchor.start_line, anchor.end_line))

    spans = []
    for (path, side), intervals in ranges.items():
        lines = snapshot.source(path, side).lines
        merged: list[tuple[int, int]] = []
        for start, end in sorted(intervals):
            if merged and start <= merged[-1][1] + 1:
                first, last = merged.pop()
                start, end = first, max(last, end)
            merged.append((start, end))
        for start, end in merged:
            spans.append(
                {"path": path, "side": side, "start": start, "lines": lines[start - 1 : end]}
            )
    return spans


class Coverage:
    """Receipts attest to delivered inputs. Only the reviewer can attest to checking claims."""

    def __init__(self, snapshot: Snapshot, points: Collection[str]):
        self._points = set(points)
        self._files = set(snapshot.changes)
        self._omitted = snapshot.omitted_paths
        self._unreadable = {
            path
            for path, change in snapshot.changes.items()
            if any(s and s.text is None for s in (change.before, change.after))
        }
        self._missing_modes = [p for p, change in snapshot.changes.items() if change.missing_mode]
        # None is the authored map. Tokens stay in memory and expire with this attempt.
        self._issued: dict[str | None, str] = {}

    def issue(self, path: str | None) -> str:
        if path is not None and path not in self._files:
            raise ReviewError("Unknown changed path.")
        if path not in self._issued:
            self._issued[path] = token_urlsafe(16)
        return self._issued[path]

    def progress(self) -> dict:
        return {
            "requested_files": len(self._issued) - (None in self._issued),
            "total_files": len(self._files),
        }

    def confirm(self, receipts: list[str], checked: list[str], *, complete: bool) -> dict:
        tokens = set(receipts)
        received = {path for path, token in self._issued.items() if token in tokens}
        if len(received) != len(receipts):
            raise ReviewError("Use unique receipts from this attempt only.")
        points = set(checked)
        if not points <= self._points or len(points) != len(checked):
            raise ReviewError("Use unique point IDs from this map.")
        if points and None not in received:
            raise ReviewError("Include the map receipt before declaring checked points.")
        # A receipt for an unreadable file proves delivery of its metadata, not text.
        missing = self._files - received
        unchecked = self._points - points
        if complete and (self._omitted or self._unreadable or self._missing_modes):
            raise ReviewError("Missing files, text or file modes require a partial report.")
        if complete and (None not in received or missing or unchecked):
            raise ReviewError(
                f"Missing coverage: map={None not in received}, patches={len(missing)}, "
                f"points={len(unchecked)}. Include receipts and checked_points or report partial."
            )
        return {
            "map_received": None in received,
            "files": len(self._files - missing - self._unreadable),
            "total_files": len(self._files),
            "missing_files": sorted(missing),
            "unreadable_files": sorted(self._unreadable),
            "missing_modes": self._missing_modes,
            "omitted_paths": self._omitted,
            "points": len(points),
            "total_points": len(self._points),
            "unchecked_points": sorted(unchecked),
        }
