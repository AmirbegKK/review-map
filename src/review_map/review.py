"""Validate the author's map and tie feedback to source from a single snapshot."""

from __future__ import annotations

import re
from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import InitVar, dataclass, field, replace
from pathlib import Path
from threading import Event, Lock
from typing import TYPE_CHECKING, Annotated, Literal, Self
from uuid import uuid4

from pydantic import Field, StringConstraints, model_validator

from .anchors import Anchor, Input
from .checks import ReviewCheck
from .coverage import evidence
from .discussion import MAX_COMMENTS, Discussion
from .integrity import MapBinding, point_digest
from .snapshot import MAX_CAPTURE_BYTES, ReviewError, Snapshot

if TYPE_CHECKING:
    from .storage import History, Journal

PointID = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,48}$")]
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
BriefText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=320)]
SnapshotID = Annotated[str, StringConstraints(pattern=r"^[a-f0-9]{32}$")]
DeclarationID = Annotated[str, StringConstraints(pattern=r"^symbol-note-[\w-]+-\d+$")]


class Link(Input):
    target: PointID
    label: Label


class SymbolNote(Input):
    symbol: Label = Field(description="The type, field, enum member, constant or table used here.")
    meaning: Note = Field(description="Its value, when relevant, and what it means in this code.")
    declaration: Anchor | None = Field(
        default=None, description="1–50 lines of the declaration in the snapshot, if available."
    )


class Point(Input):
    id: PointID
    kind: Literal["decision", "context", "test"]
    title: Label
    symbol: Label
    what: Note
    why: Note | None = None
    focus: Anchor
    # Optional larger range in the same file, e.g. the complete containing method.
    context_lines: tuple[int, int] | None = None
    links: list[Link] = Field(default_factory=list, max_length=12)
    symbol_notes: list[SymbolNote] = Field(default_factory=list, max_length=8)


class ReviewSummary(Input):
    problem: BriefText = Field(description="What was broken, missing, or hard to maintain before?")
    outcome: BriefText = Field(description="What concrete change addresses that problem now?")


class MapContent(Input):
    title: Label
    points: list[Point] = Field(min_length=1, max_length=40)
    route: list[PointID] = Field(min_length=1, max_length=15)


class AuthoredMap(MapContent):
    summary: ReviewSummary = Field(description="The whole change in two short, factual notes.")


class MapSpec(MapContent):
    version: int = Field(default=1, strict=True, ge=1, le=2)
    binding: MapBinding | None = None
    summary: ReviewSummary | None = None  # Saved maps from the first prototype can still be opened.

    @model_validator(mode="after")
    def check_version(self) -> Self:
        if (self.version == 2) != (self.binding is not None):
            raise ValueError("Only version 2 maps have a binding, and it is required.")
        return self


class CommentBody(Input):
    kind: Literal["question", "change"]
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class Comment(CommentBody):
    point_id: PointID


class SelectedAnchor(Anchor):
    # Optional Unicode code-point offsets on the first/last line, zero-based and end-exclusive.
    columns: tuple[Annotated[int, Field(ge=0)], Annotated[int, Field(ge=0)]] | None = None


class LineMessage(CommentBody):
    id: SnapshotID
    anchor: SelectedAnchor
    point_id: PointID | None = None


class Draft(LineMessage):
    # Keep indentation and trailing newlines while the reviewer is still writing.
    text: str = Field(min_length=1, max_length=2000, pattern=r"\S")
    quote: str | None = Field(default=None, max_length=2400)
    attempt: CommentBody | None = None


class ScrollPosition(Input):
    scroll: float
    left: float


class PatchPosition(ScrollPosition):
    path: str = Field(max_length=1024)
    full: bool
    page: int = Field(ge=0)


class CasePosition(ScrollPosition):
    id: PointID


class ReadingPosition(Input):
    pid: PointID
    decision: PointID | None = None
    view: Literal["compare", "context", "file"]
    side: Literal["old", "new"] | None = None
    scroll: float
    codeScroll: float
    codeLeft: float
    paneScroll: list[float] = Field(max_length=2)
    summaryOpen: bool
    cases: list[CasePosition] = Field(max_length=12)
    declarations: list[DeclarationID] = Field(max_length=104)
    editors: dict[str, SnapshotID] = Field(max_length=16)
    patch: PatchPosition | None = None


class Checkpoint(Input):
    revision: int = Field(ge=1)
    change_id: SnapshotID | None = None
    drafts: list[Draft] = Field(max_length=MAX_COMMENTS)
    position: ReadingPosition | None = None


class Submission(Input):
    outcome: Literal["feedback", "done", "cancelled", "paused"]
    comments: list[Comment] = Field(default_factory=list, max_length=MAX_COMMENTS)
    revision: int | None = None


@dataclass(frozen=True)
class ResolvedPoint:
    point: Point
    file_lines: list[str]
    status: str
    comparison: dict
    symbol_notes: list[dict]

    def as_dict(self) -> dict:
        start, end = self.point.focus.start_line, self.point.focus.end_line
        return {
            **self.point.model_dump(mode="json", exclude={"symbol_notes"}),
            "excerpt": self.file_lines[start - 1 : end],
            "status": self.status,
            "comparison": self.comparison,
            "symbol_notes": self.symbol_notes,
        }


@dataclass
class Review:
    snapshot: Snapshot
    spec: MapSpec
    id: str = field(default_factory=lambda: uuid4().hex)
    points: dict[str, ResolvedPoint] = field(init=False)
    live: bool = field(default=False, kw_only=True)
    expected_sha256: InitVar[str | None] = field(default=None, kw_only=True)
    discussion: Discussion = field(init=False)
    check: ReviewCheck = field(init=False)
    journal: Journal | None = field(default=None, init=False)
    access: str = field(default_factory=lambda: uuid4().hex, init=False)
    viewer_closed: Event = field(default_factory=Event, init=False)

    def _save(self, **fields: object) -> None:
        if self.journal:
            self.journal.write(**fields)

    def release(self) -> None:
        if self.journal:
            self.journal.close()

    @property
    def result(self) -> Future:
        return self.discussion.terminal

    @property
    def paused(self) -> bool:
        return self.result.done() and self.result.result()["status"] == "paused"

    @property
    def binding_status(self) -> str:
        return "verified" if self.spec.binding else "unverified"

    def __post_init__(self, expected_sha256: str | None) -> None:
        self.discussion = Discussion(self._save)
        if expected_sha256 is not None and expected_sha256 != self.snapshot.ref.sha256:
            raise ReviewError("Снимок изменился после подготовки. Составьте карту заново.")
        saved = self.spec.binding
        try:
            self._resolve_points()
        except ReviewError as exc:
            if saved and saved.snapshot != self.snapshot.ref:
                raise saved.snapshot.stale(str(exc)) from exc
            raise
        self.check = ReviewCheck(self.snapshot, self.points.keys(), self._save, self.result.done)
        if saved is not None or expected_sha256 is not None:
            current = MapBinding(
                snapshot=self.snapshot.ref,
                points={pid: point_digest(point) for pid, point in self.points.items()},
            )
            if saved is not None:
                saved.verify(current)
            else:
                self.spec = self.spec.model_copy(update={"version": 2, "binding": current})

    def _resolve_points(self) -> None:
        declared = {point.id: point for point in self.spec.points}
        if len(declared) != len(self.spec.points):
            raise ReviewError("Point ids must be unique.")
        decisions = {point.id for point in self.spec.points if point.kind == "decision"}
        if set(self.spec.route) != decisions or len(self.spec.route) != len(decisions):
            raise ReviewError(
                "Route must contain every decision exactly once and no helpers or tests."
            )

        seen: set[str] = set()
        todo = list(self.spec.route)
        while todo:
            pid = todo.pop()
            if pid in seen:
                continue
            if pid not in declared:
                raise ReviewError(f"Link points to an unknown id: {pid}")
            seen.add(pid)
            targets = [link.target for link in declared[pid].links]
            if pid in targets or len(targets) != len(set(targets)):
                raise ReviewError(f"Point {pid} has a self link or duplicate links.")
            todo.extend(targets)
        if seen != set(declared):
            raise ReviewError("Every context or test point must be reachable from the route.")

        self.points = {}
        files: dict[tuple[str, str], list[str]] = {}
        context = {}
        context_bytes = 0

        def lines_for(anchor: Anchor, label: str, max_lines: int) -> list[str]:
            nonlocal context_bytes
            key = (anchor.path, anchor.side)
            if key not in files:
                source = context.get(anchor.path) or self.snapshot.source(*key)
                if anchor.path not in self.snapshot.changes and anchor.path not in context:
                    context_bytes += source.size
                    if self.snapshot.git is not None and context_bytes > MAX_CAPTURE_BYTES:
                        raise ReviewError(
                            "Unchanged map context exceeds 8 MiB; cite fewer unchanged files."
                        )
                    context[anchor.path] = source
                files[key] = source.lines
            lines = files[key]
            start, end = anchor.start_line, anchor.end_line
            if not (1 <= start <= end <= len(lines) and end - start < max_lines):
                raise ReviewError(f"{label} must be 1–{max_lines} existing lines of {anchor.path}")
            return lines

        for point in self.spec.points:
            focus = point.focus
            lines = lines_for(focus, f"{point.id}: focus", max_lines=25)
            start, end = focus.start_line, focus.end_line
            if point.context_lines:
                first, last = point.context_lines
                if not (1 <= first <= start <= end <= last <= len(lines) and last - first < 200):
                    raise ReviewError(
                        f"{point.id}: context must contain focus and be at most 200 lines"
                    )
            change = self.snapshot.changes.get(focus.path)
            if change is not None and change.comparison is not None:
                comparison = change.comparison.focus(focus.side, start, end)
            else:
                comparison = {
                    "mode": "unavailable" if change else "context",
                    focus.side: [
                        {"n": n, "text": lines[n - 1], "changed": False}
                        for n in range(start, end + 1)
                    ],
                }
            symbol_notes = []
            for note in point.symbol_notes:
                item = note.model_dump(mode="json", exclude_none=True)
                if declaration := note.declaration:
                    source = lines_for(
                        declaration, f"{point.id}: declaration of {note.symbol}", max_lines=50
                    )
                    item["excerpt"] = source[declaration.start_line - 1 : declaration.end_line]
                symbol_notes.append(item)
            self.points[point.id] = ResolvedPoint(
                point, lines, change.status if change else "unchanged", comparison, symbol_notes
            )
        if context:
            self.snapshot = replace(self.snapshot, context=context)

    def _overview(self) -> dict:
        # For changed files with some mapped lines we don't claim that the entire file was reviewed.
        anchored = {point.point.focus.path for point in self.points.values()}
        return {
            "id": self.id,
            "version": self.spec.version,
            "binding_status": self.binding_status,
            "title": self.spec.title,
            "summary": self.spec.summary.model_dump() if self.spec.summary else None,
            "route": self.spec.route,
            "snapshot": {
                **self.snapshot.summary(),
                "changes": [
                    {"path": path, "status": change.status, "has_points": path in anchored}
                    for path, change in self.snapshot.changes.items()
                ],
            },
        }

    def check_input(self) -> dict:
        anchors = []
        points = {}
        for point in self.spec.points:
            points[point.id] = point.model_dump(mode="json", exclude={"id"}, exclude_none=True)
            anchors.append(point.focus)
            anchors.extend(note.declaration for note in point.symbol_notes if note.declaration)
        return {**self._overview(), "points": points, "evidence": evidence(self.snapshot, anchors)}

    def reading_material(self) -> dict:
        return {
            **self._overview(),
            "points": {pid: point.as_dict() for pid, point in self.points.items()},
        }

    def as_dict(self) -> dict:
        return {
            **self.reading_material(),
            "discussion": {
                **self.discussion.read(with_reader=True),
                "live": self.live,
                "limit": MAX_COMMENTS,
            },
            "check": self.check.read(),
            "finished": self.result.done(),
            "saved": self.journal is not None,
            "resumed": self.snapshot.git is None,
        }

    def detail(self, pid: str, view: str) -> dict:
        point = self.points.get(pid)
        if point is None:
            raise ReviewError("Unknown review point.")
        match view:
            case "context":
                if point.point.context_lines is None:
                    raise ReviewError("No containing method was supplied.")
                start, end = point.point.context_lines
                return {"lines": point.file_lines[start - 1 : end], "start": start}
            case "file":
                return {"lines": point.file_lines, "start": 1}
            case "diff":
                return self.diff(point.point.focus.path)
            case _:
                raise ReviewError("Unknown view.")

    def diff(self, path: str, *, full: bool = False) -> dict:
        change = self.snapshot.changes.get(path)
        if change is None:
            return {"diff": "This file did not change in the snapshot."}
        return {"diff": change.diff(path, full=full)}

    def checkpoint(self, state: Checkpoint) -> dict:
        if state.position:
            pos = state.position
            point = self.points.get(pos.pid)
            if not point or (pos.view == "context" and not point.point.context_lines):
                raise ReviewError("Неизвестная точка или режим чтения.")
            if pos.decision is not None and pos.decision not in self.spec.route:
                raise ReviewError("Неизвестное решение.")
            tests = {
                link.target
                for link in point.point.links
                if self.points[link.target].point.kind == "test"
            }
            if any(case.id not in tests for case in pos.cases):
                raise ReviewError("Неизвестный сценарий.")
            if pos.patch and pos.patch.path not in self.snapshot.changes:
                raise ReviewError("Неизвестный файл патча.")
        if len({d.id for d in state.drafts}) != len(state.drafts) or len(
            {d.anchor.model_dump_json() for d in state.drafts}
        ) != len(state.drafts):
            raise ReviewError("Duplicate draft ID or anchor.")
        for draft in state.drafts:
            self._message_context(draft)
        return self.discussion.checkpoint(state.model_dump(mode="json", exclude_none=True))

    def _message_context(self, message: LineMessage) -> dict:
        anchor = message.anchor
        point = self.points.get(message.point_id) if message.point_id else None
        if message.point_id and (not point or point.point.focus.path != anchor.path):
            raise ReviewError("Строка не относится к файлу выбранной точки.")
        if not point and anchor.path not in self.snapshot.changes:
            raise ReviewError("Файла нет среди изменений ревью.")
        same_side = point is not None and point.point.focus.side == anchor.side
        lines = (
            point.file_lines if same_side else self.snapshot.source(anchor.path, anchor.side).lines
        )
        if not (
            1 <= anchor.start_line <= anchor.end_line <= len(lines)
            and anchor.end_line - anchor.start_line < 50
        ):
            raise ReviewError("Выбери от 1 до 50 существующих строк одной версии файла.")
        selected = lines[anchor.start_line - 1 : anchor.end_line]
        excerpt = "\n".join(selected)
        symbol = None
        if point is not None:
            focus = point.point.focus
            if same_side:
                first, last = point.point.context_lines or (focus.start_line, focus.end_line)
                within_method = first <= anchor.start_line <= anchor.end_line <= last
            else:
                mapped = {r["n"] for r in point.comparison.get(anchor.side, []) if "n" in r}
                within_method = all(
                    n in mapped for n in range(anchor.start_line, anchor.end_line + 1)
                )
            if within_method:
                symbol = point.point.symbol
        context = {
            "symbol": symbol,
            "title": point.point.title if point else None,
            "excerpt": excerpt if len(excerpt) <= 2400 else excerpt[:2399] + "…",
        }
        if anchor.columns is not None:
            left, right = anchor.columns
            if (
                left > len(selected[0])
                or right > len(selected[-1])
                or (len(selected) == 1 and left >= right)
            ):
                raise ReviewError("Выделение выходит за границы строки в снимке.")
            selected[-1] = selected[-1][:right]
            selected[0] = selected[0][left:]
            quote = "\n".join(selected)
            context["selection"] = quote if len(quote) <= 2400 else quote[:2399] + "…"
        return context

    def post_message(self, message: LineMessage) -> dict:
        context = self._message_context(message)
        body = message.model_dump(mode="json")
        body["anchor"] = message.anchor.model_dump(mode="json", exclude_none=True)
        return self.discussion.post(body, context)

    def submit(self, submission: Submission) -> dict:
        if (submission.outcome == "feedback") != bool(submission.comments):
            raise ReviewError(
                "Only a feedback submission may contain comments, and it needs at least one."
            )
        enriched = []
        for comment in submission.comments:
            point = self.points.get(comment.point_id)
            if point is None:
                raise ReviewError(f"Unknown comment point: {comment.point_id}")
            enriched.append(
                {
                    **comment.model_dump(),
                    "symbol": point.point.symbol,
                    "title": point.point.title,
                    "anchor": point.point.focus.model_dump(),
                }
            )
        result = {
            "status": submission.outcome,
            "review_id": self.id,
            "snapshot_id": self.snapshot.id,
            "comments": enriched,
        }
        with self.check.finishing() as report:
            result = self.discussion.finish({**result, "check": report}, submission.revision)
        if submission.outcome == "paused":
            self.release()
        return result

    async def wait(self, timeout_seconds: float, after: int | None = None) -> dict:
        return await self.discussion.wait(self.id, self.snapshot.id, timeout_seconds, after)


class Store:
    max_entries = 5

    def __init__(self, history: History | None = None) -> None:
        self.history = history
        self.snapshots: dict[str, Snapshot] = {}
        self.reviews: dict[str, Review] = {}
        self.lock = Lock()
        self._opening = Lock()

    def add_snapshot(self, item: Snapshot) -> None:
        with self.lock:
            if len(self.snapshots) >= self.max_entries:
                del self.snapshots[next(iter(self.snapshots))]
            self.snapshots[item.id] = item

    def snapshot(self, sid: str) -> Snapshot:
        with self.lock:
            item = self.snapshots.get(sid)
            if item:
                return item
            matches = [r.snapshot for r in self.reviews.values() if r.snapshot.id == sid]
        if not matches:
            raise ReviewError("Unknown snapshot. Prepare a new snapshot before opening a map.")
        # Two maps of one capture can cite different unchanged files.
        if len(matches) == 1 or matches[0].git:
            return matches[0]
        context = {path: src for s in matches for path, src in s.context.items()}
        return replace(matches[0], context=context)

    def open(
        self, sid: str, spec: MapSpec, *, live: bool = False, expected_sha256: str | None = None
    ) -> Review:
        snapshot = self.snapshot(sid)
        if snapshot.git is None:
            raise ReviewError("Prepare a fresh snapshot to open a different map.")
        item = Review(snapshot, spec, live=live, expected_sha256=expected_sha256)
        self.register(item)
        return item

    def register(self, item: Review) -> None:
        def create() -> Review:
            if self.history:
                item.journal = self.history.create(item)
            return item

        self._admit(item.id, create)

    def resume(self, rid: str, *, live: bool = False, repo: Path | None = None) -> Review:
        history = self.history
        if not history:
            raise ReviewError("History is unavailable.")
        return self._admit(rid, lambda: history.resume(rid, live=live, repo=repo))

    def _admit(self, rid: str, load: Callable[[], Review]) -> Review:
        # Serialize openings, but keep HTTP lookups available during disk I/O.
        with self._opening:
            with self.lock:
                old = self.reviews.get(rid)
                if old and not old.paused:
                    return old
                if not old and len(self.reviews) >= self.max_entries:
                    old = next((r for r in self.reviews.values() if r.result.done()), None)
                    if not old:
                        raise ReviewError("Too many open reviews; finish or pause one first.")
            if old and old.paused:
                old.release()
            item = load()
            with self.lock:
                if old:
                    del self.reviews[old.id]
                self.reviews[rid] = item
            if old and not old.paused:
                old.release()
            return item

    def close(self) -> None:
        with self._opening:
            for item in self.reviews.values():
                item.release()

    def by_access(self, token: str, *, receipt: bool = False) -> Review | None:
        with self.lock:
            for item in self.reviews.values():
                if item.access == token:
                    return item if receipt or not item.paused else None
        return None

    def find(self, rid: str) -> Review | None:
        if not re.fullmatch(r"[a-f0-9]{32}", rid):
            return None
        with self.lock:
            return self.reviews.get(rid)
