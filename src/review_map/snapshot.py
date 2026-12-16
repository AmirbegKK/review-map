"""Capture the comparison once, then serve anchors from that immutable view."""

from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path, PurePosixPath
from uuid import uuid4

from . import ReviewError
from .comparison import LineComparison
from .integrity import SnapshotRef

MAX_FILE_BYTES = 512 * 1024
MAX_CAPTURE_BYTES = 8 * 1024 * 1024
MAX_CHANGED_FILES = 300


@dataclass(frozen=True)
class Source:
    text: str | None
    size: int
    unavailable: str | None = None
    mode: str | None = None  # Older archives contain only the text.

    @classmethod
    def from_bytes(cls, content: bytes) -> Source:
        if b"\0" not in content:
            try:
                return cls(content.decode("utf-8"), len(content))
            except UnicodeDecodeError:
                pass
        return cls(None, len(content), "binary or non-UTF-8")

    @property
    def lines(self) -> list[str]:
        if self.text is None:
            raise ReviewError(f"Source is unavailable: {self.unavailable}")
        lines = self.text.split("\n")
        return lines[:-1] if lines[-1] == "" else lines


@dataclass(frozen=True)
class Change:
    before: Source | None
    after: Source | None

    @property
    def status(self) -> str:
        if self.before is None:
            return "added"
        if self.after is None:
            return "deleted"
        return "modified"

    @property
    def missing_mode(self) -> bool:
        return any(s and s.text is not None and not s.mode for s in (self.before, self.after))

    def summary(self, path: str) -> dict[str, str]:
        item = {"path": path, "status": self.status}
        for side, source in (("old", self.before), ("new", self.after)):
            if source and source.mode:
                item[f"{side}_mode"] = source.mode
        return item

    @cached_property
    def comparison(self) -> LineComparison | None:
        old = self.before.text if self.before else ""
        new = self.after.text if self.after else ""
        if old is None or new is None:
            return None
        return LineComparison(old, new)

    def diff(self, path: str, *, full: bool = False) -> str:
        header = ""
        old = self.before.mode if self.before else None
        new = self.after.mode if self.after else None
        if self.missing_mode:
            header = "File modes unavailable in this archive.\n"
        elif old and new and old != new:
            header = f"old mode {old}\nnew mode {new}\n"
        elif not self.before and new and new != "100644":
            header = f"new file mode {new}\n"
        elif not self.after and old and old != "100644":
            header = f"deleted file mode {old}\n"
        if self.comparison is None:
            reasons = {s.unavailable for s in (self.before, self.after) if s and s.unavailable}
            return header + f"Text diff unavailable: {', '.join(sorted(reasons))}."
        patch = self.comparison.unified(
            f"a/{path}" if self.before else "/dev/null",
            f"b/{path}" if self.after else "/dev/null",
            full=full,
        )
        return header + patch or "No text difference (empty file or metadata change)."


def valid_path(path: str) -> bool:
    parsed = PurePosixPath(path)
    return (
        bool(parsed.parts)
        and parsed.as_posix() == path
        and not parsed.is_absolute()
        and all(part not in {"..", ".git"} and "\0" not in part for part in parsed.parts)
        and not any(0xD800 <= ord(char) <= 0xDFFF for char in path)
    )


class Git:
    def __init__(self, location: Path):
        self.root = location.resolve()
        self.root = Path(os.fsdecode(self.run("rev-parse", "--show-toplevel").rstrip(b"\n")))

    def run(self, *args: str, data: bytes | None = None) -> bytes:
        try:
            result = subprocess.run(
                ["git", "--no-replace-objects", "-C", str(self.root), *args],
                input=data,
                capture_output=True,
                check=True,
                timeout=10,
            )
        except subprocess.CalledProcessError as exc:
            detail = exc.stderr.decode(errors="replace").strip()[:400]
            raise ReviewError(f"Git could not read this comparison: {detail}") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise ReviewError(f"Could not run git: {exc}") from exc
        return result.stdout

    def commit(self, ref: str) -> str:
        return (
            self.run("rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
            .decode()
            .strip()
        )

    def tree_source(self, commit: str, path: str) -> Source | None:
        raw = self.run("ls-tree", "-z", commit, "--", f":(literal){path}")
        if not raw:
            return None
        mode, kind, oid = raw.split(b"\t", 1)[0].decode().split()
        if kind == "commit":
            return Source(None, 0, "submodule", mode)
        if kind != "blob":
            return None
        size = int(self.run("cat-file", "-s", oid))
        if size > MAX_FILE_BYTES:
            return Source(None, size, "file exceeds 512 KiB", mode)
        if mode == "120000":
            return Source(None, size, "symlink", mode)
        return replace(Source.from_bytes(self.run("cat-file", "blob", oid)), mode=mode)

    def worktree_text(self, path: str, data: bytes) -> Source:
        source = Source.from_bytes(data)
        if source.text is None or b"\r\n" not in data:
            return source
        # Ask Git whether EOL conversion applies here. CRLF can also be literal
        # repository content. Never invoke a repository's custom clean filter.
        attr = self.run("check-attr", "-z", "filter", "--", path).split(b"\0")[2]
        if attr not in {b"unspecified", b"unset"}:
            return source
        normalized = data.replace(b"\r\n", b"\n")
        git_blob = self.run("hash-object", f"--path={path}", "--stdin", data=data)
        if git_blob == self.run("hash-object", "--no-filters", "--stdin", data=normalized):
            return Source(normalized.decode(), source.size)
        return source

    def worktree_source(self, path: str, git_mode: str | None) -> Source | None:
        file = self.root / path
        if git_mode == "000000":
            git_mode = None
        try:
            parent = file.parent.resolve()
            if not parent.is_relative_to(self.root):
                return Source(None, 0, "path leaves the worktree", git_mode)
            mode = file.lstat().st_mode
            # With core.symlinks=false Git checks out a link as a regular file.
            if stat.S_ISLNK(mode) or git_mode == "120000":
                return Source(None, 0, "symlink", "120000")
            if not stat.S_ISREG(mode):
                return Source(None, 0, "not a regular file", git_mode)
            # Don't follow a symlink if the file is replaced between lstat and open.
            fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode):
                    return Source(None, 0, "not a regular file", git_mode)
                # Git supplies the effective mode even with core.fileMode=false.
                # Untracked additions have no index entry yet.
                if git_mode is None:
                    git_mode = "100755" if info.st_mode & stat.S_IXUSR else "100644"
                if info.st_size > MAX_FILE_BYTES:
                    return Source(None, info.st_size, "file exceeds 512 KiB", git_mode)
                data = stream.read(MAX_FILE_BYTES + 1)
            if len(data) > MAX_FILE_BYTES:
                return Source(None, len(data), "file exceeds 512 KiB", git_mode)
            return replace(self.worktree_text(path, data), mode=git_mode)
        except (FileNotFoundError, NotADirectoryError):
            return None
        except (OSError, RuntimeError):
            return Source(None, 0, "file could not be read", git_mode)


@dataclass(frozen=True)
class Snapshot:
    id: str
    git: Git | None
    base: str
    target: str | None
    changes: dict[str, Change]
    omitted_paths: int
    # On resume, unchanged files cited by the map must also work without a checkout.
    context: dict[str, Source] = field(default_factory=dict)
    # A resumed MCP session can still read extra blobs at the original commit IDs.
    resumed: bool = False

    @classmethod
    def capture(cls, git: Git, base_ref: str, target_ref: str | None = None) -> Snapshot:
        base = git.commit(base_ref)
        target = git.commit(target_ref) if target_ref is not None else None
        refs = [base, target] if target else [base]
        raw = git.run(
            "diff",
            "--raw",
            "--no-color",
            "-z",
            "--no-renames",
            "--no-ext-diff",
            "--ignore-submodules=none",
            *refs,
            "--",
        )
        # With renames disabled each raw record has one NUL-delimited path.
        fields = raw.split(b"\0")[:-1]
        modes = {
            os.fsdecode(path): header.split()[1].decode("ascii")
            for header, path in zip(fields[::2], fields[1::2], strict=True)
        }
        candidates = set(modes)
        if target is None:
            names = git.run("ls-files", "--others", "--exclude-standard", "-z")
            candidates.update(os.fsdecode(path) for path in names.split(b"\0") if path)
        paths = sorted(filter(valid_path, candidates))
        if len(paths) > MAX_CHANGED_FILES:
            raise ReviewError(
                f"Comparison has over {MAX_CHANGED_FILES} paths; pick a smaller range."
            )

        changes = {}
        captured_bytes = 0
        for path in paths:
            before = git.tree_source(base, path)
            after = (
                git.tree_source(target, path)
                if target
                else git.worktree_source(path, modes.get(path))
            )
            if before is not None or after is not None:
                changes[path] = Change(before, after)
            captured_bytes += sum(s.size for s in (before, after) if s and s.text is not None)
            if captured_bytes > MAX_CAPTURE_BYTES:
                raise ReviewError("Comparison exceeds the 8 MiB text budget; pick a smaller range.")
        return cls(uuid4().hex, git, base, target, changes, len(candidates) - len(paths))

    def source(self, path: str, side: str) -> Source:
        if not valid_path(path):
            raise ReviewError(f"Use a repository-relative file path: {path!r}")
        change = self.changes.get(path)
        if change is None:
            source = self.context.get(path)
            if source is None and self.git is not None:
                # Unchanged paths can only come from immutable Git blobs.
                source = self.git.tree_source(
                    self.target or self.base if side == "new" else self.base, path
                )
        else:
            source = change.after if side == "new" else change.before
        if source is None:
            raise ReviewError(f"No {side} source for {path}")
        return source

    @cached_property
    def ref(self) -> SnapshotRef:
        return SnapshotRef.capture(self)

    def summary(self) -> dict:
        return {
            "snapshot_id": self.id,
            **self.ref.model_dump(),
            "changes": [change.summary(path) for path, change in self.changes.items()],
            "omitted_paths": self.omitted_paths,
        }
