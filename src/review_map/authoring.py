"""Private CLI authoring material and validation, without starting a browser server."""

from pathlib import Path

from . import ReviewError
from .anchors import Input
from .integrity import SnapshotRef
from .review import MapSpec, Review
from .snapshot import Git, Snapshot


class SourceIndex(Input):
    snapshot: SnapshotRef
    changes: list[dict[str, str]]
    omitted_paths: int


def _material(snapshot: Snapshot) -> tuple[SourceIndex, dict[str, bytes]]:
    changes = snapshot.summary()["changes"]
    files = {}
    for number, item in enumerate(changes):
        change = snapshot.changes[item["path"]]
        for side, source in (("old", change.before), ("new", change.after)):
            if source is None:
                continue
            if source.text is None:
                item[f"{side}_unavailable"] = source.unavailable
                continue
            # Never use repository-controlled paths as output filenames.
            name = f"{number:03}.{side}"
            files[name] = source.text.encode("utf-8")
            item[side] = name
    index = SourceIndex(
        snapshot=snapshot.ref, changes=changes, omitted_paths=snapshot.omitted_paths
    )
    return index, files


def prepare(snapshot: Snapshot, directory: Path) -> dict:
    if snapshot.resumed or snapshot.git is None:
        raise ReviewError("Prepare a new comparison from Git.")
    if directory.resolve().is_relative_to(snapshot.git.root):
        raise ReviewError("Prepare sources outside the reviewed checkout.")
    directory.mkdir(mode=0o700)
    index, files = _material(snapshot)
    for name, content in files.items():
        (directory / name).write_bytes(content)
    (directory / "index.json").write_text(index.model_dump_json(indent=2), encoding="utf-8")
    return index.model_dump()


def _verify_export(snapshot: Snapshot, directory: Path, index: SourceIndex) -> None:
    # Derive filenames from the snapshot, never from an edited index.
    current, files = _material(snapshot)
    if index.changes != current.changes or index.omitted_paths != current.omitted_paths:
        raise ReviewError("Изменился индекс копий для чтения. Подготовьте снимок заново.")
    for name, content in files.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.read_bytes() != content:
            raise ReviewError(f"Изменилась копия для чтения {name}. Подготовьте снимок заново.")


def load_review(
    git: Git,
    path: Path,
    base: str | None,
    target: str | None,
    prepared: Path | None = None,
) -> Review:
    spec = MapSpec.model_validate_json(path.read_bytes())
    ref = spec.binding.snapshot if spec.binding else None
    index = None
    if prepared is not None:
        if base is not None or target is not None:
            raise ReviewError("The prepared snapshot already selects the Git range.")
        index = SourceIndex.model_validate_json((prepared / "index.json").read_bytes())
        ref = index.snapshot
    if ref and base is None and target is None:
        base = ref.base
        target = None if ref.target == "worktree" else ref.target
    snapshot = Snapshot.capture(git, base if base is not None else "HEAD", target)
    if prepared is not None and index is not None:
        review = Review(snapshot, spec, expected_sha256=index.snapshot.sha256)
        _verify_export(snapshot, prepared, index)
        return review
    return Review(snapshot, spec)


def validate(review: Review, output: Path | None) -> dict:
    spec = review.spec
    if output is not None:
        if not spec.binding:
            raise ReviewError("To bind a draft, supply the original --prepared directory.")
        snapshot = review.snapshot
        if (
            snapshot.target is None
            and snapshot.git
            and output.resolve().is_relative_to(snapshot.git.root)
        ):
            raise ReviewError("Save the map outside the worktree it describes.")
        with output.open("x", encoding="utf-8") as file:
            file.write(spec.model_dump_json(indent=2, exclude_none=True) + "\n")
    return {
        "status": review.binding_status,
        "version": spec.version,
        "points": len(spec.points),
        "snapshot": review.snapshot.ref.model_dump(),
    }
