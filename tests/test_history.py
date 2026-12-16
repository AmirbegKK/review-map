import asyncio
import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from uuid import uuid4

import pytest
from conftest import git_at
from test_draft_interactions import hold_requests
from test_mcp import collect, open_http, server, tool, worker

from review_map import ReviewError
from review_map.checks import CheckReport
from review_map.review import Checkpoint, LineMessage, Review, Store, Submission
from review_map.snapshot import Git, Snapshot
from review_map.storage import History
from review_map.web import LocalWeb


def saved_review(repo, spec, *, live=False):
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    review = Review(snapshot, spec, live=live, expected_sha256=snapshot.ref.sha256)
    store = Store(History())
    store.register(review)
    return store, review


def test_snapshot_survives_checkout_removal_and_other_reviews(repo, trial_spec, tmp_path_factory):
    (repo / "empty").touch()
    (repo / "binary").write_bytes(b"a\0b")
    store, original = saved_review(repo, trial_spec)
    root = Git(repo).root
    before = original.reading_material()
    key = original.check.dispatch()
    original.check.publish(CheckReport(status="running"), key)
    report = original.check.publish(
        CheckReport(
            status="partial",
            note="Бинарный файл",
            findings=[
                {
                    "priority": "P3",
                    "area": "map",
                    "text": "Значение тарифа",
                    "anchor": {"path": "access.py", "start_line": 4, "end_line": 4},
                }
            ],
        ),
        key,
    )
    store.close()
    history = History()
    for _ in range(6):
        other, _review = saved_review(repo, trial_spec)
        other.close()
    assert len(history.list(root)) == 7
    assert history.list(root.parent) == []
    other_repo = tmp_path_factory.mktemp("other-checkout")
    git_at(other_repo, "init", "-q")
    with pytest.raises(ReviewError, match="не найдено"):
        history.resume(original.id, git=Git(other_repo))
    repo.rename(tmp_path_factory.mktemp("removed") / "checkout")
    resumed = history.resume(original.id)
    assert resumed.reading_material() == before
    assert resumed.check.read() == report
    with pytest.raises(PermissionError):
        resumed.check.authorize(key)
    assert resumed.access != original.access
    assert resumed.detail("helper", "file")["lines"][0] == "def number(response):"
    assert "trial" in resumed.points["retry"].symbol_notes[0]["excerpt"][-1]
    assert "LEGACY" in resumed.diff("obsolete.py", full=True)["diff"]
    assert resumed.snapshot.source("empty", "new").text == ""
    assert "binary" in resumed.diff("binary")["diff"]
    with pytest.raises(ReviewError, match="No old source"):
        resumed.snapshot.source("test_retry.py", "old")
    with pytest.raises(ReviewError, match="уже открыто"):
        history.delete(resumed.id)
    resumed.release()
    history.delete(original.id)
    assert len(history.list()) == 6
    with history.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM material").fetchone()[0] == 6
    with pytest.raises(ReviewError, match="не найдено"):
        history.resume(original.id)


def test_acknowledgement_and_edited_draft_survive_restart(repo, spec):
    store, review = saved_review(repo, spec)
    sent = LineMessage(
        id=uuid4().hex,
        point_id="retry",
        anchor={"path": "logic.py", "start_line": 2, "end_line": 2, "columns": [23, 26]},
        kind="question",
        text="Почему?",
    )
    draft = sent.model_dump(mode="json")
    review.checkpoint(Checkpoint(revision=1, drafts=[draft]))
    with pytest.raises(ReviewError, match="черновики"):
        review.submit(Submission(outcome="done"))
    posted = review.post_message(sent)
    review.checkpoint(Checkpoint(revision=2, drafts=[draft]))
    assert History().list()[0]["drafts"] == 0
    edited = {
        **draft,
        "text": "А если таймаут?",
        "attempt": {"kind": "question", "text": sent.text},
    }
    review.checkpoint(Checkpoint(revision=3, drafts=[edited]))
    with pytest.raises(ReviewError, match="другой вкладке"):
        review.checkpoint(Checkpoint(revision=3, drafts=[]))
    with pytest.raises(ReviewError, match="другой вкладке"):
        review.submit(Submission(outcome="cancelled", revision=2))
    review.check.publish(CheckReport(status="running"), review.check.dispatch())
    store.close()

    resumed = History().resume(review.id)
    assert resumed.post_message(sent) == posted
    assert resumed.check.read()["status"] == "interrupted"
    assert resumed.discussion.read()["cursor"] == 1
    assert "таймаут" not in json.dumps(resumed.reading_material(), ensure_ascii=False)
    (restored,) = resumed.as_dict()["discussion"]["reader"]["drafts"]
    assert restored["attempt"]["text"] == sent.text and restored["text"] == edited["text"]
    assert restored["anchor"]["columns"] == [23, 26]
    answer = resumed.discussion.reply(sent.id, "Ответ")
    result = resumed.submit(Submission(outcome="cancelled", revision=3))
    resumed.release()
    archived = History().resume(review.id)
    assert archived.result.result() == result
    assert archived.discussion.read()["messages"] == [posted, answer]
    assert not archived.as_dict()["discussion"]["reader"]["drafts"]
    archived.release()


def test_maps_from_one_capture_keep_their_own_context(repo, trial_spec, tmp_path_factory):
    history = History()
    store = Store(history)
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    store.add_snapshot(snapshot)
    first = trial_spec.model_copy(deep=True)
    first.points[0].symbol_notes = []
    second = trial_spec.model_copy(deep=True)
    second.points[0].links.pop()
    second.points.pop(1)
    a = store.open(snapshot.id, first)
    b = store.open(snapshot.id, second)
    repo.rename(tmp_path_factory.mktemp("removed") / "checkout")
    assert store.snapshot(snapshot.id).source("helper.py", "new").text
    assert store.snapshot(snapshot.id).source("access.py", "new").text
    # Opening a third map must not persist the union in that map's own archive.
    third = second.model_copy(deep=True)
    third.points[0].symbol_notes = []
    c = store.open(snapshot.id, third)
    assert not c.snapshot.context
    store.close()
    resumed = Store(history)
    resumed.resume(a.id)
    resumed.resume(b.id)
    assert resumed.snapshot(snapshot.id).source("helper.py", "new").text
    assert resumed.snapshot(snapshot.id).source("access.py", "new").text
    resumed.close()
    history.delete(a.id)
    remaining = history.resume(b.id)
    assert remaining.reading_material() == b.reading_material()
    remaining.release()


def test_failed_write_does_not_acknowledge_or_finish(repo, spec):
    store, review = saved_review(repo, spec)
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="failed", note="Нет соединения"), key)
    with store.history.connect() as db:
        db.execute("""CREATE TRIGGER broken BEFORE UPDATE ON reviews
                      BEGIN SELECT RAISE(FAIL, 'disk error'); END""")
    with pytest.raises(ReviewError, match="disk error"):
        review.post_message(
            LineMessage(
                id=uuid4().hex,
                kind="change",
                text="Ошибка",
                anchor={"path": "logic.py", "start_line": 2, "end_line": 2},
            )
        )
    with pytest.raises(ReviewError, match="disk error"):
        review.submit(Submission(outcome="done"))
    with pytest.raises(ReviewError, match="disk error"):
        review.check.dispatch(retry=True)
    assert review.check.read()["status"] == "failed"
    assert not review.result.done() and review.discussion.read()["cursor"] == 0
    store.close()


def test_mcp_resumes_only_this_checkout_and_skips_answered_questions(repo, spec):
    store, review = saved_review(repo, spec)
    questions = [
        review.post_message(
            LineMessage(
                id=uuid4().hex,
                kind="question",
                text=text,
                anchor={"path": "logic.py", "start_line": 2, "end_line": 2},
            )
        )
        for text in ("Первый", "Второй")
    ]
    review.discussion.reply(questions[0]["id"], "Уже ответили")
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="running"), key)
    store.close()
    (repo / "logic.py").unlink()

    async def exercise():
        rid = {"review_id": review.id}
        async with server(repo) as session:
            listed = await tool(session, "list_reviews", {})
            assert [r["id"] for r in listed["reviews"]] == [review.id]
            opened = await tool(session, "resume_review", rid)
            assert not opened["finished"]
            job = opened["independent_review"]
            assert job["worker_key"] != key
            worker(job, "report", {"status": "running"})
            worker(job, "report", {"status": "complete", **collect(job)})
            assert review.id not in opened["url"]
            material = open_http(opened["url"] + "api/map")
            assert "403" in material["points"]["retry"]["excerpt"][0]
            assert material["discussion"]["live"] and material["check"]["status"] == "complete"
            events = await tool(session, "wait_review_feedback", {**rid, "after": 0})
            assert events["messages"] == [questions[1]]
            await tool(
                session,
                "reply_to_comment",
                {**rid, "message_id": questions[1]["id"], "text": "Принято"},
            )
            open_http(
                opened["url"] + "api/submit",
                data=b'{"outcome":"paused"}',
                headers={
                    "Content-Type": "application/json",
                    "Origin": opened["url"].split("/r/")[0],
                },
            )
            paused = await tool(session, "wait_review_feedback", rid)
            assert paused["status"] == "paused" and paused["check"]["status"] == "complete"
            with pytest.raises(HTTPError) as expired:
                open_http(opened["url"] + "api/map")
            assert expired.value.code == 404
            resumed = await tool(session, "resume_review", rid)
            assert resumed["url"] != opened["url"] and not resumed["finished"]
            assert "independent_review" not in resumed
            assert (await tool(session, "resume_review", rid))["url"] == resumed["url"]
        async with server(repo) as session:
            again = await tool(session, "resume_review", rid)
            assert again["url"] != opened["url"]
            assert again["check"] == paused["check"]
            assert again["discussion"]["messages"][-1]["text"] == "Принято"

    asyncio.run(exercise())


@contextmanager
def viewer(*args):
    process = subprocess.Popen(
        [sys.executable, "-m", "review_map", *args, "--no-browser"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        url = process.stdout.readline().strip()
        assert url.startswith("http://127.0.0.1:"), process.stderr.read()
        yield process, url
    finally:
        if process.poll() is None:
            process.kill()
        if not process.stdout.closed:
            process.communicate(timeout=10)


def test_cli_resume_after_process_kill_restores_reader_and_drafts(repo, spec, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    folder = Path(os.environ["REVIEW_MAP_HOME"])
    path = folder / "map.json"
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    bound = Review(snapshot, spec, expected_sha256=snapshot.ref.sha256).spec
    path.write_text(bound.model_dump_json())
    page = browser_page
    page.set_default_timeout(6000)
    code = page.locator("#source")
    editor = code.get_by_role("textbox")

    def cli(*args):
        return json.loads(subprocess.check_output([sys.executable, "-m", "review_map", *args]))

    with viewer("show", "--repo", repo, "--map", path) as (process, url):
        sid = open_http(url + "api/map")["snapshot"]["snapshot_id"]
        page.goto(url)
        page.get_by_role("button", name="Откуда приходит статус", exact=False).click()
        page.get_by_role("button", name="Файл", exact=True).click()
        code.get_by_role("button", name="Обсудить строку 2, Стало").click()
        editor.fill("  Продолжить отсюда\n")
        code.get_by_role("combobox").select_option("change")
        expect(page.locator("#save-state")).to_have_text("Сохранено")
        page.reload()
        expect(editor).to_have_value("  Продолжить отсюда\n")
        expect(code.get_by_role("combobox")).to_have_value("change")
        editor.fill("Последняя редакция")
        expect(page.locator("#save-state")).to_have_text("Сохранено")
        process.kill()
    (item,) = cli("list", "--repo", repo)
    assert item["drafts"] == 1 and item["status"] == "open"
    path.unlink()
    (repo / "logic.py").unlink()
    (repo / "helper.py").write_text("different\n")
    (repo / "test_retry.py").unlink()
    with viewer("resume", item["id"]) as (process, new_url):
        assert new_url != url
        page.goto(new_url)
        expect(page.locator("#resumed")).to_be_visible()
        expect(editor).to_have_value("Последняя редакция")
        expect(code).to_contain_text("response.status")
        expect(page.get_by_role("button", name="Файл", exact=True)).to_have_attribute(
            "aria-pressed", "true"
        )
        page.get_by_label("Действия ревью").click()
        page.get_by_role("button", name="Продолжить позже").click()
        assert json.loads(process.communicate(timeout=10)[0])["status"] == "paused"
    with viewer("resume", item["id"]) as (process, again):
        page.goto(again)
        expect(editor).to_have_value("Последняя редакция")
        editor.press("Enter")
        expect(code.locator(".message.user")).to_contain_text("Последняя редакция")
        page.locator("#submit").click()
        result = json.loads(process.communicate(timeout=10)[0])
        assert result["comments"][0]["kind"] == "change"
        assert result["snapshot_id"] == sid
        assert result["review_id"] == item["id"]
    with viewer("resume", item["id"]) as (process, archived):
        page.goto(archived)
        expect(code.locator(".message.user")).to_contain_text("Последняя редакция")
        page.get_by_role("button", name="Закрыть просмотр").click()
        assert json.loads(process.communicate(timeout=10)[0]) == result
    assert cli("delete", item["id"]) == {"deleted": item["id"]}
    assert cli("list") == []


def test_lost_receipt_then_restart_in_full_patch(repo, spec, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    store, original = saved_review(repo, spec)
    store.close()
    page = browser_page
    page.set_default_timeout(6000)
    patch = page.locator("#dialog-code")
    editor = patch.get_by_role("textbox")

    def lose_receipt(route):
        assert route.fetch().ok  # SQLite committed, but the client never received the answer.
        route.abort()

    with viewer("resume", original.id) as (process, url):
        page.route(url + "api/discussion?*", lambda route: route.abort())
        page.route(url + "api/messages", lose_receipt, times=1)
        page.goto(url + "#retry/test")
        page.locator("#inventory > summary").click()
        page.locator("#files").get_by_role("button", name="test_retry.py").click()
        page.locator("#patch-full").click()
        patch.get_by_role("button", name="Обсудить строку 121, Стало").click()
        editor.fill("Первый вопрос")
        editor.press("Enter")
        expect(patch.get_by_role("alert")).not_to_be_empty()
        editor.fill("Дополнение")
        expect(page.locator("#save-state")).to_have_text("Сохранено")
        scroll = patch.evaluate("box => box.scrollTop")
        assert scroll > 0
        process.kill()
    with viewer("resume", original.id) as (process, url):
        page.goto(url)
        expect(page.locator("#patch-full")).to_have_attribute("aria-pressed", "true")
        expect(patch.locator(".message.user p")).to_have_text("Первый вопрос")
        expect(editor).to_have_value("Дополнение")
        assert patch.evaluate("box => box.scrollTop") == scroll
        editor.press("Enter")
        expect(patch.locator(".message.user")).to_have_count(2)
        page.locator("#close-diff").click()
        expect(page.locator("#test-code-test")).to_be_visible()
        page.locator("#submit").click()
        result = json.loads(process.communicate(timeout=10)[0])
        assert [c["text"] for c in result["comments"]] == ["Первый вопрос", "Дополнение"]


def test_missing_review_does_not_evict_an_open_archive(repo, spec):
    store, original = saved_review(repo, spec)
    store.max_entries = 1
    original.submit(Submission(outcome="done"))
    with pytest.raises(ReviewError, match="не найдено"):
        store.resume(uuid4().hex)
    assert store.by_access(original.access) is original
    store.close()


def test_budget_counts_each_unchanged_file_once_across_sides(repo, trial_spec, monkeypatch):
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    note = trial_spec.points[0].symbol_notes[0].model_copy(deep=True)
    note.declaration.side = "old"
    trial_spec.points[0].symbol_notes.append(note)
    total = sum((repo / name).stat().st_size for name in ("access.py", "helper.py"))
    monkeypatch.setattr("review_map.review.MAX_CAPTURE_BYTES", total)
    store, original = saved_review(repo, trial_spec)
    assert original.snapshot.context.keys() == {"access.py", "helper.py"}
    store.close()
    monkeypatch.setattr("review_map.review.MAX_CAPTURE_BYTES", total - 1)
    with pytest.raises(ReviewError, match="Unchanged map context"):
        Review(snapshot, trial_spec)
    restored = History().resume(original.id)
    assert restored.reading_material() == original.reading_material()
    restored.release()


def test_pause_receipt_can_be_retried_without_reopening_the_editor(repo, spec, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    store, original = saved_review(repo, spec)
    web = LocalWeb(store)
    web.start()
    try:
        page = browser_page
        url = web.url(original.id)
        attempts = []

        def drop_first_confirmation(route):
            attempts.append(route.request.post_data_json)
            if len(attempts) == 1:
                assert route.fetch().json()["status"] == "paused"
                route.abort()
            else:
                route.continue_()

        # Removing the last route after abort can stall Chromium's immediate retry.
        page.route(url + "api/submit", drop_first_confirmation)
        page.goto(url)
        code = page.locator("#source")
        code.get_by_role("button", name="Обсудить строку 2, Стало").click()
        code.get_by_role("textbox").fill("Оставить до завтра")
        page.get_by_label("Действия ревью").click()
        page.get_by_role("button", name="Продолжить позже").click()
        expect(page.locator("#notice")).to_contain_text("Ревью сохранено")
        expect(page.locator("#closed-tab")).to_be_hidden()
        first, retry = attempts
        assert retry == first
        code.get_by_role("button", name="Обсудить строку 3, Стало").click()
        expect(code.get_by_role("textbox")).to_have_count(0)
        with pytest.raises(HTTPError) as expired:
            open_http(url + "api/map")
        assert expired.value.code == 404
        resumed = store.resume(original.id)
        page.goto(web.url(resumed.id))
        expect(code.get_by_role("textbox")).to_have_value("Оставить до завтра")
    finally:
        web.close()
        store.close()


@pytest.mark.parametrize("outcome", ["done", "cancelled", "paused"])
def test_unreachable_viewer_after_submission_stays_read_only(repo, spec, browser_page, outcome):
    expect = pytest.importorskip("playwright.sync_api").expect
    store, review = saved_review(repo, spec)
    store.close()
    page = browser_page
    with viewer("resume", review.id) as (process, url):
        page.route(url + "api/discussion?*", lambda route: route.abort())
        page.route(url + "api/submit", lambda route: route.abort())

        def drop_confirmation(route):
            assert route.fetch().json()["status"] == outcome
            route.abort()

        page.route(url + "api/submit", drop_confirmation, times=1)
        page.goto(url)
        if outcome == "done":
            page.locator("#submit").click()
        else:
            page.get_by_label("Действия ревью").click()
            page.locator("#pause" if outcome == "paused" else "#cancel").click()
        expect(page.locator("#notice")).to_contain_text(f"проверьте ревью по ID {review.id}")
        assert json.loads(process.communicate(timeout=10)[0])["status"] == outcome
        code = page.locator("#source")
        code.get_by_role("button", name="Обсудить строку 2, Стало").click()
        expect(code.get_by_role("textbox")).to_have_count(0)
        expect(page.locator("#submit")).to_be_disabled()


def test_resumed_worker_uses_original_git_for_unmapped_callers_and_keeps_citations(
    repo, spec, tmp_path_factory
):
    caller = repo / "caller.py"
    original = "if should_retry(status): retry()"
    caller.write_text(original + "\n")
    git_at(repo, "add", caller.name)
    git_at(repo, "commit", "-qm", "Add caller", "--", caller.name)
    store, review = saved_review(repo, spec)
    assert caller.name not in review.snapshot.context and caller.name not in review.snapshot.changes
    store.close()
    caller.write_text("changed after capture\n")
    git_at(repo, "commit", "-qm", "Change caller", "--", caller.name)
    git_at(repo, "replace", review.snapshot.base, "HEAD")
    assert git_at(repo, "show", f"{review.snapshot.base}:{caller.name}") == "changed after capture"
    caller.write_text("unstaged edit\n")
    anchor = {"path": caller.name, "side": "new", "start_line": 1, "end_line": 1}

    async def exercise():
        async with server(repo) as session:
            rid = {"review_id": review.id}
            opened = await tool(session, "resume_review", rid)
            job = opened["independent_review"]
            worker(job, "report", {"status": "running"})
            assert open_http(opened["url"] + "api/map")["resumed"]
            assert worker(job, "source", **anchor)["lines"] == [original]
            source = {"snapshot_id": opened["snapshot_id"], **anchor}
            assert (await tool(session, "read_review_source", source))["lines"] == [original]
            args = {"snapshot_id": opened["snapshot_id"], "map": spec.model_dump(mode="json")}
            assert (await session.call_tool("open_review_map", args)).isError
            finding = {
                "area": "architecture",
                "priority": "P2",
                "text": "Стоит проверить вызывающий код.",
                "anchor": anchor,
            }
            worker(job, "report", {"status": "complete", **collect(job), "findings": [finding]})
            check = (await tool(session, "get_review_check", rid))["check"]
            assert check["findings"][0]["excerpt"] == [original]

    asyncio.run(exercise())
    repo.rename(tmp_path_factory.mktemp("removed") / "checkout")
    offline = History().resume(review.id)
    with pytest.raises(ReviewError, match="No new source"):
        offline.snapshot.source(caller.name, "new")
    result = offline.submit(Submission(outcome="done"))
    assert result["check"]["findings"][0]["excerpt"] == [original]
    offline.release()


def test_old_terminal_receipt_allows_only_the_original_submission(repo, spec):
    store, review = saved_review(repo, spec)
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="failed", note="Нет связи"), key)
    result = review.submit(Submission(outcome="done"))
    store.close()
    with store.history.connect() as db:
        db.execute(
            "UPDATE reviews SET result=json_remove(result, '$.check') WHERE id=?", (review.id,)
        )
    restored = store.history.resume(review.id)
    assert restored.submit(Submission(outcome="done")) == result
    with pytest.raises(ReviewError, match="already submitted"):
        restored.submit(Submission(outcome="cancelled"))
    restored.release()


def test_mode_only_change_reaches_worker_and_browser_after_resume(repo, spec, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    git_at(repo, "config", "core.fileMode", "true")
    script = repo / "run.sh"
    script.write_text("#!/bin/sh\nexit 0\n")
    script.chmod(0o755)
    git_at(repo, "add", script.name)
    git_at(repo, "commit", "-qm", "Add executable", "--", script.name)
    script.chmod(0o644)
    store, original = saved_review(repo, spec)
    store.close()
    git_at(repo, "commit", "-qm", "Remove execute permission", "--", script.name)
    committed = Snapshot.capture(Git(repo), "HEAD^", "HEAD")
    script.chmod(0o755)
    frozen = "old mode 100755\nnew mode 100644\n"
    assert committed.changes[script.name].diff(script.name) == frozen

    store = Store(History())
    review = store.resume(original.id, live=True)
    web = LocalWeb(store)
    web.start()
    try:
        job = web.check_job(review)
        worker(job, "report", {"status": "running"})
        assert worker(job, "diff", path=script.name)["diff"] == frozen
        worker(job, "report", {"status": "complete", **collect(job)})
        page = browser_page
        page.goto(web.url(review.id))
        page.locator("#inventory > summary").click()
        page.locator("#files").get_by_role("button", name=script.name, exact=False).click()
        expect(page.locator("#dialog-mode")).to_have_text("Снято право на запуск · 100755 → 100644")
        page.locator("#patch-full").click()
        expect(page.locator("#dialog-code")).to_contain_text("#!/bin/sh")
        expect(page.locator("#dialog-mode")).to_be_visible()
    finally:
        web.close()
        store.close()


@pytest.mark.parametrize("outcome", ["paused", "done"])
def test_lost_submit_receipts_distinguish_unknown_check_from_confirmed_interruption(
    repo, spec, browser_page, outcome
):
    expect = pytest.importorskip("playwright.sync_api").expect
    store, review = saved_review(repo, spec, live=True)
    web = LocalWeb(store)
    web.start()
    try:
        job = web.check_job(review)
        worker(job, "report", {"status": "running"})
        blocker = {
            "priority": "P1",
            "area": "correctness",
            "text": "Удалено нужное правило.",
            "anchor": {"path": "obsolete.py", "side": "old", "start_line": 1, "end_line": 1},
        }
        worker(job, "report", {"status": "complete", **collect(job), "findings": [blocker]})
        worker(web.check_job(review, retry=True), "report", {"status": "running"})
        page = browser_page
        url = web.url(review.id)
        status = page.locator("#check-status")
        attempts = []

        def drop_confirmation(route):
            attempts.append(route.request.post_data_json)
            assert route.fetch().json()["status"] == outcome
            if outcome == "done":  # The discussion delivers the final check first.
                expect(status).to_contain_text("Прервана")
            route.abort()

        page.route(url + "api/submit", drop_confirmation)
        if outcome == "paused":
            page.route(url + "api/discussion?*", lambda route: route.abort())
        page.goto(url)
        expect(status).to_contain_text("В работе")
        expect(status).to_contain_text("ранее P1")
        if outcome == "paused":
            page.get_by_label("Действия ревью").click()
            page.locator("#pause").click()
        else:
            page.locator("#submit").click()
        expect(page.locator("#notice")).to_contain_text("Результат не подтверждён")
        first, retry = attempts
        assert retry == first
        assert review.check.read()["status"] == "interrupted"
        expected = "Итог не подтверждён" if outcome == "paused" else "Прервана"
        expect(status).to_have_text(f"{expected} · ранее P1")
        page.locator("#review-check > summary").click()
        expect(page.locator("#check-body")).not_to_contain_text("проверка прервётся")
        if outcome == "paused":
            expect(page.locator("#check-body")).to_contain_text(f"Продолжи ревью {review.id}")
        page.locator(".check-previous > summary").click()
        expect(page.locator(".check-finding")).to_have_text(blocker["text"])
    finally:
        web.close()
        store.close()


@pytest.mark.parametrize("pausing", [False, True])
def test_tab_missing_pause_keeps_its_unsaved_text_for_copying(repo, spec, browser_page, pausing):
    expect = pytest.importorskip("playwright.sync_api").expect
    store, review = saved_review(repo, spec, live=True)
    web = LocalWeb(store)
    web.start()
    try:
        page = browser_page
        url = web.url(review.id)
        poll = hold_requests(page, url + "api/discussion?*")
        page.goto(url)
        expect(page.locator("#save-state")).to_have_text("Сохранено")
        pending_poll = poll(0)
        if pausing:
            page.evaluate("delete document.body.dataset.held")
            save = hold_requests(page, url + "api/reader")
        else:
            page.route(url + "api/reader", lambda route: route.abort())
        code = page.locator("#source")
        code.get_by_role("button", name="Обсудить строку 2, Стало").click()
        text = "Только в этой вкладке\n<сохранить как текст>"
        code.get_by_role("textbox").fill(text)
        if pausing:
            pending_save = save(0)
            page.get_by_label("Действия ревью").click()
            page.locator("#pause").click()
            expect(code.get_by_role("textbox")).to_be_disabled()
        else:
            expect(page.locator("#save-state")).to_contain_text("Не сохранено")

        # A different tab paused before the pending poll reached the server.
        review.submit(Submission(outcome="paused"))
        pending_poll.continue_()
        expect(page.locator("#session-mode")).to_have_text("Закрыто")
        expect(page.locator("#submit")).to_be_disabled()
        code.get_by_role("button", name="Обсудить строку 3, Стало").click()
        expect(code.get_by_role("textbox")).to_have_count(0)
        panel = page.locator("#closed-tab")
        expect(panel).to_contain_text(f"Продолжи ревью {review.id}")
        panel.locator("summary").click()
        if pausing:
            pending_save.continue_()
            expect(page.locator("#save-state")).to_contain_text("Не сохранено")
            expect(panel.locator("pre")).to_be_visible()
        expect(panel).to_contain_text("logic.py · Стало · стр. 2")
        assert panel.locator("pre").text_content() == text
        assert store.resume(review.id).discussion.reader["drafts"] == []
    finally:
        web.close()
        store.close()
