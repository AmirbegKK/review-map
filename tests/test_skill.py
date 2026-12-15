import json
import subprocess
import sys
from pathlib import Path

from conftest import git_at

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "review-map" / "scripts"


def scope(repo, *flags):
    return subprocess.run(
        [sys.executable, SCRIPTS / "scope.py", *flags],
        cwd=repo,
        capture_output=True,
        text=True,
        timeout=10,
    )


def test_scope_distinguishes_branch_worktree_and_exact_endpoints(repo):
    base = git_at(repo, "rev-parse", "HEAD")
    git_at(repo, "branch", "-M", "main")
    git_at(repo, "switch", "-qc", "feature")
    git_at(repo, "add", "-A")
    git_at(repo, "commit", "-qm", "Change retry policy")
    head = git_at(repo, "rev-parse", "HEAD")
    git_at(repo, "switch", "-q", "main")
    (repo / "upstream").write_text("only on main")
    git_at(repo, "add", "upstream")
    git_at(repo, "commit", "-qm", "Advance main independently")
    git_at(repo, "switch", "-q", "feature")

    branch = json.loads(scope(repo).stdout)
    assert branch == {
        "repo": str(repo.resolve()),
        "base": base,
        "target": head,
        "paths": ["logic.py", "obsolete.py", "test_retry.py"],
    }
    empty = scope(repo, "--worktree")
    assert empty.returncode and "No changes" in empty.stderr

    nested = repo / "some folder"
    nested.mkdir()
    (nested / "new file").write_text("not tracked yet")
    assert json.loads(scope(nested).stdout) == {
        "repo": str(repo.resolve()),
        "base": head,
        "paths": ["some folder/new file"],
    }
    assert json.loads(scope(repo, "--branch").stdout) == branch
    combined = json.loads(scope(repo, "--branch", "main", "--worktree").stdout)
    assert "target" not in combined and combined["base"] == base
    assert combined["paths"] == sorted([*branch["paths"], "some folder/new file"])

    exact = json.loads(scope(repo, "--base", "main", "--target", "HEAD").stdout)
    assert exact["base"] == git_at(repo, "rev-parse", "main")
    assert exact["target"] == head
    assert exact["paths"] == [*branch["paths"], "upstream"]


def test_scope_requires_a_base_when_ambiguous_and_prefers_origin_head(repo):
    git_at(repo, "branch", "-M", "topic")
    git_at(repo, "add", "-A")
    git_at(repo, "commit", "-qm", "Change retry policy")
    git_at(repo, "branch", "main")
    git_at(repo, "branch", "master")
    ambiguous = scope(repo)
    assert ambiguous.returncode and "--branch REF" in ambiguous.stderr

    # Choosing either local branch would give an empty comparison instead.
    git_at(repo, "update-ref", "refs/remotes/origin/trunk", "HEAD^")
    git_at(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")
    assert json.loads(scope(repo).stdout)["base"] == git_at(repo, "rev-parse", "HEAD^")


def test_offline_viewer_returns_saved_notes_on_finish(repo, spec, browser_page, tmp_path_factory):
    # Exercise the installed CLI's stdout contract without downloading a Git build in CI.
    directory = tmp_path_factory.mktemp("local review")
    authored = directory / "map.json"
    authored.write_text(spec.model_dump_json())
    output = directory / "review.out"
    local = json.loads(scope(repo).stdout)
    command = [
        sys.executable,
        "-m",
        "review_map",
        "show",
        "--no-browser",
        "--repo",
        local["repo"],
        "--base",
        local["base"],
        "--map",
        str(authored),
    ]
    with output.open("wb") as stream, subprocess.Popen(command, stdout=stream) as viewer:
        try:
            url = subprocess.check_output(
                ["sh", SCRIPTS / "show.sh", directory, "--url"], text=True, timeout=15
            ).strip()
            page = browser_page
            page.goto(url)
            page.get_by_text("Карта без привязки к версии", exact=False).wait_for()
            code = page.locator("#source")
            code.get_by_role("button", name="Обсудить строку 2, Стало", exact=True).click()
            code.get_by_role("textbox").fill("Почему именно 403?")
            code.get_by_role("button", name="Сохранить", exact=True).click()
            code.get_by_text("Сохранено в локальном ревью").wait_for()
            assert viewer.poll() is None
            page.get_by_role("button", name="Завершить ревью").click()
            assert viewer.wait(timeout=10) == 0
        finally:
            if viewer.poll() is None:
                viewer.kill()

    first, body = output.read_text().split("\n", 1)
    assert first == url
    result = json.loads(body)
    assert result["status"] == "feedback"
    (note,) = result["comments"]
    assert note["text"] == "Почему именно 403?"
    assert note["anchor"] == {"path": "logic.py", "side": "new", "start_line": 2, "end_line": 2}
