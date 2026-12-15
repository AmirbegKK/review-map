"""Local history. Large, immutable source data is written just once per review."""

from __future__ import annotations

import fcntl
import json
import os
import re
import sqlite3
import zlib
from contextlib import closing, contextmanager
from dataclasses import asdict
from pathlib import Path
from threading import Lock

from . import ReviewError
from .review import MapSpec, Review
from .snapshot import Change, Git, Snapshot, Source


def _pack(snapshot: Snapshot) -> bytes:
    data = {
        "id": snapshot.id,
        "base": snapshot.base,
        "target": snapshot.target,
        "omitted_paths": snapshot.omitted_paths,
        "changes": {path: asdict(change) for path, change in snapshot.changes.items()},
        "context": {path: asdict(source) for path, source in snapshot.context.items()},
    }
    return zlib.compress(json.dumps(data, ensure_ascii=False).encode(), level=1)


def _unpack(blob: bytes, git: Git | None) -> Snapshot:
    data = json.loads(zlib.decompress(blob))
    changes = {
        path: Change(**{side: Source(**s) if s else None for side, s in pair.items()})
        for path, pair in data.pop("changes").items()
    }
    context = {path: Source(**s) for path, s in data.pop("context").items()}
    return Snapshot(git=git, resumed=True, changes=changes, context=context, **data)


class Journal:
    """Only one process may edit or delete a review. The OS releases locks on exit."""

    def __init__(self, history: History, rid: str):
        if not re.fullmatch(r"[a-f0-9]{32}", rid):
            raise ReviewError("Invalid review ID.")
        self.history = history
        self.id = rid
        self._lock = Lock()
        self._file = (history.root / f"{rid}.lock").open("a")
        try:
            fcntl.flock(self._file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            self._file.close()
            raise ReviewError(
                "Ревью уже открыто. Выберите «Продолжить позже» или остановите прежний процесс."
            ) from exc

    def close(self) -> None:
        with self._lock:
            self._file.close()

    def write(self, **fields: object) -> None:
        if not fields.keys() <= {"messages", "reader", "report", "result"}:
            raise ValueError("Unknown history field.")
        changes = ", ".join(f"{key}=?" for key in fields)
        values = [json.dumps(value, ensure_ascii=False) for value in fields.values()]
        with self._lock:
            if self._file.closed:
                raise ReviewError("Эта сессия закрыта.")
            with self.history.connect() as db:
                db.execute(
                    f"UPDATE reviews SET {changes}, updated_at=strftime('%Y-%m-%dT%H:%M:%fZ') "
                    "WHERE id=?",
                    (*values, self.id),
                )


class History:
    def __init__(self, root: Path | None = None, *, checkout: Path | None = None):
        state = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
        self.root = root or Path(os.environ.get("REVIEW_MAP_HOME") or state / "review-map")
        if checkout and self.root.resolve().is_relative_to(checkout):
            raise ReviewError("Set REVIEW_MAP_HOME to a private directory outside the checkout.")
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = self.root / "reviews.sqlite3"
        self.path.touch(mode=0o600, exist_ok=True)
        with self.connect() as db:
            if db.execute("PRAGMA user_version").fetchone()[0] not in (0, 1):
                raise ReviewError("Unsupported Review Map history version.")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS reviews (
                    id TEXT PRIMARY KEY, repo TEXT NOT NULL, title TEXT NOT NULL,
                    base TEXT NOT NULL, target TEXT NOT NULL,
                    updated_at TEXT DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ')),
                    messages TEXT DEFAULT '[]', reader TEXT DEFAULT '{}',
                    report TEXT, result TEXT
                );
                CREATE TABLE IF NOT EXISTS material (
                    id TEXT PRIMARY KEY REFERENCES reviews(id) ON DELETE CASCADE,
                    spec TEXT NOT NULL, snapshot BLOB NOT NULL
                );
                PRAGMA user_version=1;
            """)

    @contextmanager
    def connect(self):
        try:
            with closing(sqlite3.connect(self.path)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA foreign_keys=ON")
                yield db
        except sqlite3.Error as exc:
            raise ReviewError(f"Ошибка локального хранилища ревью: {exc}") from exc

    def list(self, repo: Path | None = None) -> list[dict]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT id, repo, title, base, target, updated_at,
                          coalesce(json_extract(result, '$.status'), 'open') AS status,
                          json_array_length(messages) AS messages,
                          coalesce(json_array_length(reader, '$.drafts'), 0) AS drafts
                   FROM reviews WHERE (? IS NULL OR repo=?) ORDER BY updated_at DESC, rowid DESC""",
                (str(repo) if repo else None, str(repo)),
            )
            return [dict(row) for row in rows]

    def create(self, review: Review) -> Journal:
        snapshot = review.snapshot
        assert snapshot.git is not None
        blob = _pack(snapshot)
        journal = Journal(self, review.id)
        try:
            with self.connect() as db:
                db.execute(
                    "INSERT INTO reviews(id,repo,title,base,target) VALUES (?,?,?,?,?)",
                    (
                        review.id,
                        str(snapshot.git.root),
                        review.spec.title,
                        snapshot.base,
                        snapshot.target or "worktree",
                    ),
                )
                db.execute(
                    "INSERT INTO material VALUES (?,?,?)",
                    (review.id, review.spec.model_dump_json(), blob),
                )
            return journal
        except BaseException:
            journal.close()
            raise

    def resume(self, rid: str, *, live: bool = False, git: Git | None = None) -> Review:
        journal = Journal(self, rid)
        try:
            repo = str(git.root) if git else None
            with self.connect() as db:
                row = db.execute(
                    "SELECT * FROM reviews JOIN material USING(id) "
                    "WHERE id=? AND (? IS NULL OR repo=?)",
                    (rid, repo, repo),
                ).fetchone()
            if not row:
                raise ReviewError("Ревью не найдено.")
            review = Review(
                _unpack(row["snapshot"], git),
                MapSpec.model_validate_json(row["spec"]),
                id=rid,
                live=live,
            )
            if row["report"]:
                review.check.restore(json.loads(row["report"]))
            result = json.loads(row["result"]) if row["result"] else None
            # Older archives stored the report separately from the terminal receipt.
            if result is not None and "check" not in result:
                result["check"] = review.check.read(author=True)
            review.discussion.restore(
                json.loads(row["messages"]), json.loads(row["reader"]), result
            )
            review.journal = journal
            return review
        except (KeyError, TypeError, zlib.error, ValueError) as exc:
            journal.close()
            if isinstance(exc, ReviewError):
                raise
            raise ReviewError("Повреждены данные сохранённого ревью.") from exc
        except BaseException:
            journal.close()
            raise

    def delete(self, rid: str) -> None:
        with closing(Journal(self, rid)), self.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            if not db.execute("DELETE FROM reviews WHERE id=?", (rid,)).rowcount:
                raise ReviewError("Ревью не найдено.")
        (self.root / f"{rid}.lock").unlink(missing_ok=True)
