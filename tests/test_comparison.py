import subprocess

import pytest

from review_map.comparison import LineComparison


def test_focus_uses_opposite_coordinates_and_does_not_include_neighboring_edits():
    diff = LineComparison(
        "header\nfirst\nobsolete\ndef rule():\n    return age > 17\nend\nremoved after\n",
        "new header\ndef rule():\n    return age >= 17\nend\n",
    )
    for side, start, end in [("new", 2, 4), ("old", 4, 6)]:
        view = diff.focus(side, start, end)
        assert view["mode"] == "edit"
        assert [r["n"] for r in view["old"]] == [4, 5, 6]
        assert [r["n"] for r in view["new"]] == [2, 3, 4]
        addition = view["new"][1]
        ((a, b),) = addition["marks"]
        assert addition["text"][a:b] == "="
        assert not view["new"][0]["changed"]


def test_only_deletions_inside_anchor_count():
    diff = LineComparison("outside\nbegin\nremoved\nend\noutside again\n", "begin\nend\n")
    selected = diff.focus("new", 1, 2)
    assert selected["mode"] == "deletion"
    assert [r["text"] for r in selected["old"]] == ["begin", "removed", "end"]
    assert diff.focus("new", 1, 1)["mode"] == "context"
    assert diff.focus("old", 3, 3)["old"][0]["n"] == 3


@pytest.mark.parametrize(("side", "mode"), [("old", "deletion"), ("new", "addition")])
def test_whole_file_change_only_shows_selected_lines(side, mode):
    text = "unrelated\n" * 138 + "    return owner\n"
    diff = LineComparison(text, "") if side == "old" else LineComparison("", text)
    assert diff.focus(side, 139, 139) == {
        "mode": mode,
        side: [{"n": 139, "text": "    return owner", "changed": True}],
    }


def test_does_not_pair_unrelated_lines_from_a_larger_rewrite():
    diff = LineComparison("one\ntwo\nthree\n", "uno\ndos\ntres\n")
    assert diff.focus("new", 2, 2)["old"] == [{"omitted": 3, "start": 1, "end": 3}]
    entire = LineComparison("old\n" * 1000, "new\n").focus("new", 1, 1)
    assert entire["old"] == [{"omitted": 1000, "start": 1, "end": 1000}]


def test_removing_a_wrapper_does_not_highlight_the_preserved_expression():
    part = LineComparison("return str(channel.path)\n", "return channel.path\n").focus("new", 1, 1)
    old = part["old"][0]
    assert [old["text"][a:b] for a, b in old["marks"]] == ["str(", ")"]
    assert "marks" not in part["new"][0]


def test_same_coordinates_for_control_characters_and_final_line_ending():
    diff = LineComparison("one\u2028two\nlast", "one\u2028two\nlast\n")
    assert diff.focus("new", 1, 1)["mode"] == "context"
    eof = diff.focus("new", 2, 2)
    assert eof["mode"] == "edit"
    assert eof["old"][0]["no_eol"] and "no_eol" not in eof["new"][0]


def test_unchanged_repeated_tail_and_patch_round_trip(tmp_path):
    body = "    check()\n" * 1200
    head = LineComparison("old\n" + body, "new\n" + body)
    assert head.focus("new", 400, 400)["mode"] == "context"
    assert head.unified("a/file", "b/file").count("check()") == 3

    old = "before\n" + body + "final"
    new = "first\nsecond\n" + body + "конец\n"
    comparison = LineComparison(old, new)
    assert comparison.focus("new", 400, 400)["mode"] == "context"
    diff = comparison.unified("a/file", "b/file")
    assert diff.count("\n@@") == 2
    assert "+    check()" not in comparison.unified("a/file", "b/file", full=True)
    (tmp_path / "file").write_text(old)
    subprocess.run(["git", "apply", "-"], input=diff.encode(), cwd=tmp_path, check=True)
    assert (tmp_path / "file").read_bytes() == new.encode()


def test_full_patch_retains_all_context_and_applies_cleanly(tmp_path):
    old = "".join(f"line {n}\n" for n in range(1, 101)) + "last"
    new = old.replace("line 15\n", "").replace("line 80\n", "replacement\nadded\n")
    comparison = LineComparison(old, new)
    assert "line 50\n" not in comparison.unified("a/file", "b/file")
    full = comparison.unified("a/file", "b/file", full=True)
    assert full.count("\n@@") == 1
    assert "\n line 1\n" in full and "\n line 50\n" in full
    assert "-line 80\n+replacement\n+added\n" in full
    assert full.endswith(" last\n\\ No newline at end of file\n")
    (tmp_path / "file").write_text(old)
    subprocess.run(["git", "apply", "-"], input=full.encode(), cwd=tmp_path, check=True)
    assert (tmp_path / "file").read_text() == new
