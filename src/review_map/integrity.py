"""Reproducible identities for captured sources, independent of in-memory session IDs."""

import hashlib
import json
from typing import TYPE_CHECKING, Annotated, Literal

from pydantic import ConfigDict, Field, StringConstraints

from . import ReviewError
from .anchors import Input

if TYPE_CHECKING:
    from .review import ResolvedPoint
    from .snapshot import Snapshot, Source

Digest = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{64}$")]
Commit = Annotated[str, StringConstraints(pattern=r"^(?:[a-f0-9]{40}|[a-f0-9]{64})$")]


def digest(value: object) -> str:
    data = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def source_identity(source: "Source | None") -> object:
    if source is None:
        return None
    if source.text is None:
        return {"unavailable": source.unavailable, "size": source.size}
    return hashlib.sha256(source.text.encode("utf-8")).hexdigest()


class SnapshotRef(Input):
    model_config = ConfigDict(frozen=True)

    base: Commit
    target: Commit | Literal["worktree"]
    sha256: Digest

    @classmethod
    def capture(cls, snapshot: "Snapshot") -> "SnapshotRef":
        target = snapshot.target or "worktree"
        files = {
            path: [source_identity(change.before), source_identity(change.after)]
            for path, change in snapshot.changes.items()
        }
        # Commit IDs already bind modes. Extend the v2 worktree digest only for a
        # mode change or executable addition, preserving existing text-only maps.
        if snapshot.target is None:
            for path, change in snapshot.changes.items():
                base_mode = change.before.mode if change.before else "100644"
                if change.after and change.after.mode and change.after.mode != base_mode:
                    files[path].append(change.after.mode)
        return cls(
            base=snapshot.base,
            target=target,
            sha256=digest([snapshot.base, target, snapshot.omitted_paths, files]),
        )

    def stale(self, detail: str) -> ReviewError:
        if self.target == "worktree":
            action = "Подготовьте новый снимок и сверьте карту с рабочими файлами."
        else:
            action = f"Для исходного снимка используйте --base {self.base} --target {self.target}."
        return ReviewError(f"Карта устарела: {detail}. {action}")


def point_digest(resolved: "ResolvedPoint") -> str:
    point = resolved.point
    focus = point.focus
    first, last = point.context_lines or (focus.start_line, focus.end_line)
    return digest(
        {
            "focus": focus.model_dump(),
            "context": point.context_lines,
            "lines": resolved.file_lines[first - 1 : last],
            "declarations": [
                [note["symbol"], note["declaration"], note["excerpt"]]
                for note in resolved.symbol_notes
                if "declaration" in note
            ],
        }
    )


class MapBinding(Input):
    snapshot: SnapshotRef
    points: dict[str, Digest] = Field(min_length=1, max_length=40)

    def verify(self, current: "MapBinding") -> None:
        changed = sorted(
            pid
            for pid in self.points.keys() | current.points.keys()
            if self.points.get(pid) != current.points.get(pid)
        )
        if changed:
            raise self.snapshot.stale("изменились привязки: " + ", ".join(changed))
        if self.snapshot != current.snapshot:
            raise self.snapshot.stale("изменился диапазон Git или состав снимка")
