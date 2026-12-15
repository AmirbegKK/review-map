import asyncio

import pytest
from conftest import git_at

from review_map.review import Anchor, Review, Submission, SymbolNote
from review_map.snapshot import Git, ReviewError, Snapshot


def test_worktree_and_added_files_are_frozen(repo):
    captured = Snapshot.capture(Git(repo), "HEAD")
    assert set(captured.changes) == {"logic.py", "test_retry.py", "obsolete.py"}
    assert captured.changes["test_retry.py"].status == "added"
    assert captured.changes["obsolete.py"].status == "deleted"
    assert "400, 403" in captured.source("logic.py", "new").lines[1]
    assert "status == 400" in captured.source("logic.py", "old").lines[1]
    assert "+    if status in (400, 403):" in captured.changes["logic.py"].diff("logic.py")
    (repo / "logic.py").write_text("# different after capture\n")
    (repo / "test_retry.py").unlink()
    assert "400, 403" in captured.source("logic.py", "new").lines[1]
    assert "def test_permission_denied" in captured.source("test_retry.py", "new").lines[130]
    with pytest.raises(ReviewError, match="No new source"):
        captured.source("obsolete.py", "new")


@pytest.mark.parametrize("attribute,ending", [("text eol=crlf", "\n"), ("-text", "\r\n")])
def test_capture_respects_git_line_endings(repo, attribute, ending):
    (repo / ".gitattributes").write_text(f"config.txt {attribute}\n")
    path = repo / "config.txt"
    path.write_bytes(b"first\r\nretry=1\r\nlast")
    git_at(repo, "add", ".gitattributes", path.name)
    git_at(repo, "commit", "-qm", "Record line endings", "--", ".gitattributes", path.name)
    path.write_bytes(b"first\r\nretry=2\r\nlast")
    captured = Snapshot.capture(Git(repo), "HEAD")
    comparison = captured.changes[path.name].comparison
    assert comparison.new == ["first" + ending, "retry=2" + ending, "last"]
    assert [row["changed"] for row in comparison.focus("new", 1, 3)["new"]] == [False, True, False]

    git_at(repo, "commit", "-qm", "Change one setting", "--", path.name)
    committed = Snapshot.capture(Git(repo), "HEAD^", "HEAD")
    assert committed.changes[path.name].diff(path.name) == captured.changes[path.name].diff(
        path.name
    )
    if attribute == "-text":
        path.write_bytes(b"first\nretry=2\nlast")
        # A real line-ending change in a file marked -text must still be visible.
        literal = Snapshot.capture(Git(repo), "HEAD").changes[path.name].comparison
        assert literal.focus("new", 1, 1)["mode"] == "edit"


def test_historical_capture_and_literal_paths(repo):
    (repo / "literal[1].py").write_text("PAYLOAD = '<script>'\n")
    git_at(repo, "add", "-A")
    git_at(repo, "commit", "-qm", "review target")
    (repo / "literal[1].py").write_text("# ignored by commit comparison\n")
    captured = Snapshot.capture(Git(repo), "HEAD^", "HEAD")
    assert captured.source("literal[1].py", "new").lines == ["PAYLOAD = '<script>'"]
    assert captured.source("helper.py", "new").lines[0] == "def number(response):"
    assert "ignored.txt" not in captured.changes
    with pytest.raises(ReviewError, match="repository-relative"):
        captured.source("../external", "new")


def test_nontext_and_links_are_listed_but_not_read(repo, tmp_path):
    (tmp_path / "binary").write_bytes(b"a\0c")
    (tmp_path / "symlink").symlink_to(tmp_path / "ignored.txt")
    captured = Snapshot.capture(Git(repo), "HEAD")
    assert "binary" in captured.changes["binary"].diff("binary")
    assert "symlink" in captured.changes["symlink"].diff("symlink")


def test_full_diff_respects_absent_sides_and_nontext_files(repo, spec):
    (repo / "binary").write_bytes(b"no\0text")
    (repo / "empty").touch()
    view = Review(Snapshot.capture(Git(repo), "HEAD"), spec)
    added = view.diff("test_retry.py", full=True)["diff"]
    assert added.startswith("--- /dev/null\n+++ b/test_retry.py\n@@ -0,0 +1,132 @@\n")
    deleted = view.diff("obsolete.py", full=True)["diff"]
    assert deleted.startswith("--- a/obsolete.py\n+++ /dev/null\n")
    assert deleted.endswith("-LEGACY = True\n")
    assert "binary" in view.diff("binary", full=True)["diff"]
    assert "empty file" in view.diff("empty", full=True)["diff"]


def test_map_validates_range_and_keeps_helpers_off_route(repo, spec):
    captured = Snapshot.capture(Git(repo), "HEAD")
    view = Review(captured, spec)
    payload = view.as_dict()
    assert payload["route"] == ["retry"]
    assert payload["points"]["test"]["excerpt"][0] == "def test_permission_denied():"
    assert payload["points"]["helper"]["status"] == "unchanged"
    assert view.detail("retry", "context")["start"] == 1
    assert len(view.detail("test", "file")["lines"]) == 132
    assert "obsolete.py" in {
        item["path"] for item in payload["snapshot"]["changes"] if not item["has_points"]
    }
    spec.points[1].focus.start_line = 99
    with pytest.raises(ReviewError, match="focus must"):
        Review(captured, spec)
    spec.route.append("helper")
    with pytest.raises(ReviewError, match="every decision"):
        Review(captured, spec)


def test_symbol_notes_use_the_frozen_declaration_and_allow_an_external_term(repo, trial_spec):
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    (repo / "access.py").write_text("# changed after capture\n")
    point = trial_spec.points[0]
    point.symbol_notes.append(
        SymbolNote(symbol="ExternalPlan", meaning="Тип из клиентской библиотеки.")
    )
    notes = Review(snapshot, trial_spec).as_dict()["points"][point.id]["symbol_notes"]
    assert notes[0]["excerpt"] == ["class AccessTemplateCode(StrEnum):", '    TRIAL = "trial"']
    assert "access.py" not in snapshot.changes
    assert notes[1] == {"symbol": "ExternalPlan", "meaning": "Тип из клиентской библиотеки."}
    declaration = point.symbol_notes[0].declaration
    declaration.path, declaration.side = "obsolete.py", "old"
    declaration.start_line = declaration.end_line = 1
    assert Review(snapshot, trial_spec).points[point.id].symbol_notes[0]["excerpt"] == [
        "LEGACY = True"
    ]
    declaration.end_line = 2
    with pytest.raises(ReviewError, match="declaration of AccessTemplateCode.TRIAL"):
        Review(snapshot, trial_spec)
    declaration.side = "new"
    with pytest.raises(ReviewError, match="No new source"):
        Review(snapshot, trial_spec)


def test_table_declaration_can_exceed_the_focus_limit(repo, spec):
    rows = ["TEMPLATES = {", *(f"    {i}: {i * 10}," for i in range(48)), "}"]
    table = repo / "templates.py"
    table.write_text("\n".join(rows) + "\n")
    (repo / "logic.py").write_text("from templates import TEMPLATES\nlimit = TEMPLATES[3]\n")
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    point = spec.points[0]
    point.focus = Anchor(path="logic.py", start_line=2, end_line=2)
    point.context_lines = None
    declaration = Anchor(path=table.name, start_line=1, end_line=len(rows))
    point.symbol_notes = [
        SymbolNote(symbol="TEMPLATES", meaning="Лимиты тарифов.", declaration=declaration)
    ]
    assert Review(snapshot, spec).points[point.id].symbol_notes[0]["excerpt"] == rows
    point.focus = declaration
    with pytest.raises(ReviewError, match="focus must be 1–25"):
        Review(snapshot, spec)


def test_timeout_does_not_consume_feedback_and_retry_is_idempotent(repo, spec):
    view = Review(Snapshot.capture(Git(repo), "HEAD"), spec)
    pending = asyncio.run(view.wait(0.01))
    assert pending["status"] == "pending"
    comments = Submission.model_validate(
        {
            "outcome": "feedback",
            "comments": [{"point_id": "test", "kind": "question", "text": "Почему этот статус?"}],
        }
    )
    first = view.submit(comments)
    assert view.submit(comments) == first == asyncio.run(view.wait(1))
    assert first["comments"][0]["anchor"]["start_line"] == 131
    with pytest.raises(ReviewError, match="already submitted"):
        view.submit(Submission(outcome="cancelled"))


def test_executable_bit_is_bound_even_when_changed_paths_and_text_stay_the_same(repo, spec):
    git_at(repo, "config", "core.fileMode", "true")
    git = Git(repo)
    original = Snapshot.capture(git, "HEAD")
    saved = Review(original, spec, expected_sha256=original.ref.sha256).spec
    for path in ("logic.py", "test_retry.py"):
        (repo / path).chmod(0o755)
        changed = Snapshot.capture(git, "HEAD")
        assert changed.changes.keys() == original.changes.keys()
        assert changed.source(path, "new").text == original.source(path, "new").text
        assert "mode 100755" in changed.changes[path].diff(path)
        with pytest.raises(ReviewError, match="Карта устарела"):
            Review(changed, saved)
        (repo / path).chmod(0o644)

    git_at(repo, "config", "core.fileMode", "false")
    git_at(repo, "update-index", "--chmod=+x", "logic.py")
    staged = Snapshot.capture(git, "HEAD")
    assert "new mode 100755" in staged.changes["logic.py"].diff("logic.py")
    assert "400, 403" in staged.source("logic.py", "new").text


@pytest.mark.parametrize("large", [False, True])
def test_missing_text_does_not_hide_a_mode_change(repo, large):
    git_at(repo, "config", "core.fileMode", "true")
    file = repo / "tool"
    file.write_bytes(b"x" * (512 * 1024 + 1) if large else b"\0binary")
    file.chmod(0o755)
    git_at(repo, "add", file.name)
    git_at(repo, "commit", "-qm", "Executable", "--", file.name)
    file.chmod(0o644)
    worktree = Snapshot.capture(Git(repo), "HEAD")
    git_at(repo, "commit", "-qm", "Remove execute bit", "--", file.name)
    for snapshot in (worktree, Snapshot.capture(Git(repo), "HEAD^", "HEAD")):
        item = next(i for i in snapshot.summary()["changes"] if i["path"] == file.name)
        assert (item["old_mode"], item["new_mode"]) == ("100755", "100644")
        for full in (False, True):
            patch = snapshot.changes[file.name].diff(file.name, full=full)
            assert patch.startswith("old mode 100755\nnew mode 100644\nText diff unavailable:")
            assert ("512 KiB" if large else "binary") in patch


def test_link_checked_out_as_text_retains_its_git_type(repo):
    git_at(repo, "config", "core.symlinks", "true")
    link = repo / "shortcut"
    link.symlink_to("logic.py")
    git_at(repo, "add", link.name)
    git_at(repo, "commit", "-qm", "Add link", "--", link.name)
    git_at(repo, "config", "core.symlinks", "false")
    link.unlink()
    git_at(repo, "checkout", "HEAD", "--", link.name)
    assert link.is_file() and not link.is_symlink()
    link.write_text("test_retry.py")
    change = Snapshot.capture(Git(repo), "HEAD").changes[link.name]
    assert change.before.mode == change.after.mode == "120000"
    assert change.after.text is None and change.after.unavailable == "symlink"
    assert "new mode" not in change.diff(link.name)

    git_at(repo, "config", "core.symlinks", "true")
    replaced = Snapshot.capture(Git(repo), "HEAD").changes[link.name]
    assert "old mode 120000\nnew mode 100644" in replaced.diff(link.name)
    assert replaced.after.text == "test_retry.py"
