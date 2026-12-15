import asyncio
import json
import subprocess
import sys

import pytest
from conftest import git_at
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from pydantic import ValidationError
from test_mcp import open_http, tool

from review_map import ReviewError
from review_map.review import MapSpec, Review
from review_map.snapshot import Git, Snapshot


def bind(snapshot, spec):
    review = Review(snapshot, spec, expected_sha256=snapshot.ref.sha256)
    return MapSpec.model_validate_json(review.spec.model_dump_json())


def test_same_lines_in_another_commit_are_not_the_same_comparison(repo, spec):
    git_at(repo, "add", "-A")
    git_at(repo, "commit", "-qm", "Change policy")
    git = Git(repo)
    snapshot = Snapshot.capture(git, "HEAD^", "HEAD")
    saved = bind(snapshot, spec)
    git_at(repo, "commit", "--allow-empty", "-qm", "Another commit with the same tree")
    original = Snapshot.capture(git, "HEAD~2", "HEAD^")
    assert original.id != snapshot.id
    assert Review(original, saved).spec.version == 2
    with pytest.raises(ReviewError, match="Карта устарела"):
        Review(Snapshot.capture(git, "HEAD~2", "HEAD"), saved)


def test_same_line_numbers_cannot_hide_a_changed_test_or_unmapped_file(repo, spec):
    git = Git(repo)
    saved = bind(Snapshot.capture(git, "HEAD"), spec)
    test = repo / "test_retry.py"
    original = test.read_text()
    test.write_text(original.replace("403", "401"))
    with pytest.raises(ReviewError, match="привязки: test"):
        Review(Snapshot.capture(git, "HEAD"), saved)
    test.write_text(original)
    (repo / "unmapped.txt").write_text("extra change")
    with pytest.raises(ReviewError, match="состав снимка"):
        Review(Snapshot.capture(git, "HEAD"), saved)


def test_binding_covers_context_and_symbol_declarations_even_in_unchanged_files(repo, trial_spec):
    git = Git(repo)
    snapshot = Snapshot.capture(git, "HEAD")
    saved = bind(snapshot, trial_spec)
    assert "access.py" not in snapshot.changes
    access = repo / "access.py"
    access.write_text(access.read_text().replace('"trial"', '"paid"'))
    note = Review(snapshot, saved).points["retry"].symbol_notes[0]
    assert note["excerpt"][-1].endswith('"trial"')
    with pytest.raises(ReviewError, match="привязки: retry"):
        Review(Snapshot.capture(git, "HEAD"), saved)
    moved = saved.model_copy(deep=True)
    moved.points[0].context_lines = (4, 5)
    with pytest.raises(ReviewError, match="привязки: retry"):
        Review(snapshot, moved)
    saved.points[0].symbol_notes[0].declaration.side = "old"
    with pytest.raises(ReviewError, match="привязки: retry"):
        Review(snapshot, saved)


def test_invalid_or_incomplete_versions_never_fall_back_to_legacy(repo, spec):
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    data = bind(snapshot, spec).model_dump(mode="json")
    for fields in ({"version": 3}, {"version": 1}, {"binding": None}, {"version": True}):
        with pytest.raises(ValidationError):
            MapSpec.model_validate({**data, **fields})
    del data["binding"]["points"]["test"]
    with pytest.raises(ReviewError, match="привязки: test"):
        Review(snapshot, MapSpec.model_validate(data))


def test_cli_checks_before_binding_and_again_before_starting_the_viewer(
    repo, spec, tmp_path_factory
):
    outside = tmp_path_factory.mktemp("author")
    draft = outside / "draft.json"
    draft.write_text(spec.model_dump_json(exclude={"version", "binding", "summary"}))
    sources = outside / "sources"
    saved = outside / "map.json"

    def cli(*args, error=None):
        result = subprocess.run(
            [sys.executable, "-m", "review_map", *args, "--repo", repo],
            text=True,
            capture_output=True,
            timeout=15,
        )
        if error:
            assert result.returncode == 1 and error in result.stderr and not result.stdout
        else:
            assert result.returncode == 0, result.stderr
            return json.loads(result.stdout)

    assert cli("validate", "--map", draft)["status"] == "unverified"
    index = cli("prepare", "--output", sources)
    files = {item["path"]: item for item in index["changes"]}
    assert (sources / files["obsolete.py"]["old"]).read_text() == "LEGACY = True\n"
    assert "new" not in files["obsolete.py"]
    source = repo / "logic.py"
    original = source.read_text()
    source.write_text(original.replace("403", "401"))
    assert (sources / files["logic.py"]["new"]).read_text() == original
    seal = ("validate", "--map", draft, "--prepared", sources, "--output", saved)
    cli(*seal, error="Снимок изменился")
    assert not saved.exists()
    source.write_text(original)
    copy = sources / files["logic.py"]["new"]
    copy.write_text("unrelated code\n")
    cli(*seal, error="Изменилась копия")
    copy.write_text(original)
    assert cli(*seal)["version"] == 2
    assert cli("validate", "--map", saved)["status"] == "verified"
    source.write_text(original.replace("403", "401"))
    cli("show", "--map", saved, "--no-browser", error="Карта устарела")


def test_mcp_author_reads_and_binds_the_original_snapshot_after_local_edits(repo, spec):
    async def exercise():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "review_map", "serve", "--repo", str(repo), "--no-browser"],
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            prepared = await tool(session, "prepare_review", {})
            sid = prepared["snapshot_id"]
            (repo / "logic.py").write_text("unrelated replacement\n")
            args = {"snapshot_id": sid, "path": "logic.py", "start_line": 2, "end_line": 2}
            new = await tool(session, "read_review_source", args)
            old = await tool(session, "read_review_source", {**args, "side": "old"})
            assert new["lines"] == ["    if status in (400, 403):"]
            assert old["lines"] == ["    if status == 400:"]
            for invalid in ({"path": "../outside"}, {"end_line": 300}):
                assert (await session.call_tool("read_review_source", {**args, **invalid})).isError
            author = {"snapshot_id": sid, "map": spec.model_dump(mode="json")}
            wrong = await session.call_tool(
                "open_review_map", {**author, "expected_sha256": "0" * 64}
            )
            assert wrong.isError
            opened = await tool(
                session, "open_review_map", {**author, "expected_sha256": prepared["sha256"]}
            )
            data = open_http(opened["url"] + "api/map")
            assert data["version"] == opened["version"] == 2
            assert data["points"]["retry"]["excerpt"][0] == new["lines"][0]
            saved = {**author["map"], "version": opened["version"], "binding": opened["binding"]}
            another = await tool(session, "prepare_review", {})
            stale = await session.call_tool(
                "open_review_map", {"snapshot_id": another["snapshot_id"], "map": saved}
            )
            assert stale.isError and "Карта устарела" in stale.content[0].text

    asyncio.run(exercise())
