import asyncio
import json
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from urllib.error import HTTPError

import pytest
from test_mcp import collect, open_http, run_review, server, tool, worker

from review_map.checks import CheckReport
from review_map.review import Review, Submission
from review_map.snapshot import Git, ReviewError, Snapshot
from review_map.storage import History


def test_independent_worker_checks_frozen_sources_while_the_reader_writes(repo, spec):
    playwright = pytest.importorskip("playwright.sync_api")

    def interact(opened):
        job = opened["independent_review"]
        report_url = job["report_url"]
        assert opened["url"] not in json.dumps(job)
        assert job["worker_key"] not in json.dumps(open_http(opened["url"] + "api/map"))
        (repo / "logic.py").write_text("different after opening\n")
        for endpoint in ("map_url", "diff_url", "source_url"):
            with pytest.raises(HTTPError) as denied:
                open_http(job[endpoint])
            assert denied.value.code == 403
        with pytest.raises(HTTPError) as denied:
            open_http(report_url, data=b'{"status":"running"}')
        assert denied.value.code == 403

        with playwright.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
            page = browser.new_page()
            page.goto(opened["url"])
            panel = page.locator("#review-check")
            status = panel.locator(":scope > summary")
            playwright.expect(status).to_contain_text("Не запускалась")
            page.locator("#source").get_by_role("button", name="Обсудить строку 2, Стало").click()
            editor = page.get_by_role("textbox")
            editor.fill("Мой вопрос остаётся открытым")
            worker(job, "report", {"status": "running"})
            material = worker(job, "map")
            assert "discussion" not in material and "check" not in material
            assert material["snapshot"]["snapshot_id"] == opened["snapshot_id"]
            assert any(not item["has_points"] for item in material["snapshot"]["changes"])
            assert "-LEGACY = True" in worker(job, "diff", path="obsolete.py")["diff"]
            source = worker(job, "source", path="logic.py", side="new", start_line=2, end_line=2)
            assert "403" in source["lines"][0]
            playwright.expect(status).to_contain_text("В работе")
            finding = {
                "priority": "P3",
                "area": "map",
                "point_id": "test",
                "text": "Этот тест содержит проверку только для 403.",
                "anchor": {"path": "test_retry.py", "start_line": 132, "end_line": 132},
            }
            deletion = {
                "priority": "P1",
                "area": "correctness",
                "text": "Удалено правило, которое ещё используют клиенты.",
                "anchor": {"path": "obsolete.py", "side": "old", "start_line": 1, "end_line": 1},
            }
            report = {"status": "complete", "findings": [finding, deletion], **collect(job)}
            result = worker(job, "report", report)
            assert result == worker(job, "report", report) == {"status": "complete", "attempt": 1}
            playwright.expect(status).to_contain_text("Завершена · 2")
            playwright.expect(status).to_contain_text("P1")
            playwright.expect(editor).to_be_focused()
            playwright.expect(editor).to_have_value("Мой вопрос остаётся открытым")
            assert page.url.endswith("#retry")
            status.click()
            playwright.expect(panel).to_contain_text("3 из 3")
            playwright.expect(panel).to_contain_text("Достоверность карты")
            playwright.expect(panel.locator("h3").first).to_contain_text("P1")
            panel.locator(".check-evidence summary").last.click()
            playwright.expect(panel.locator("pre").last).to_contain_text("132      assert not")
            page.locator("#source").get_by_role("button", name="Отменить", exact=True).click()
            page.get_by_role("button", name="Завершить ревью").click()
            playwright.expect(page.locator("#notice")).to_contain_text("Ревью завершено")
            browser.close()

    result = asyncio.run(run_review(repo, spec, interact))
    assert result["status"] == "done" and result["comments"] == []
    report = result["check"]
    assert report["status"] == "complete" and report["coverage"]["files"] == 3
    assert [f["priority"] for f in report["findings"]] == ["P1", "P3"]
    assert report["findings"][0]["anchor"]["side"] == "old"
    assert "excerpt" not in json.dumps(report) and "receipt" not in json.dumps(report)
    restored = History().resume(result["review_id"])
    assert restored.result.result() == result
    assert restored.check.read()["findings"][0]["excerpt"] == ["LEGACY = True"]
    restored.release()


def test_invalid_or_incomplete_reports_do_not_replace_results(live_review):
    review, _ = live_review
    key = review.check.dispatch()

    def publish(**data):
        return review.check.publish(CheckReport(**data), key)

    publish(status="running")
    finding = {
        "priority": "P2",
        "area": "architecture",
        "text": "Дублирование",
        "anchor": {"path": "obsolete.py", "side": "old", "start_line": 1, "end_line": 2},
    }
    with pytest.raises(ReviewError, match="existing lines"):
        publish(status="complete", findings=[finding])
    finding["anchor"]["end_line"] = 1
    with pytest.raises(ReviewError, match="point"):
        publish(status="complete", findings=[{**finding, "point_id": "other"}])
    with pytest.raises(ReviewError, match="Explain"):
        publish(status="partial", findings=[finding])
    assert review.check.read()["status"] == "running"
    partial = publish(status="partial", findings=[finding], note="Только изменения политики")
    assert partial["findings"][0]["excerpt"] == ["LEGACY = True"]
    with pytest.raises(ReviewError, match="final report"):
        publish(status="running")
    assert review.check.read() == partial


def test_coverage_requires_this_workers_map_patches_and_checked_points(live_review):
    review, url = live_review
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="running"), key)
    for path in review.snapshot.changes:
        assert "receipt" not in open_http(url + "api/diff?path=" + path)
    assert review.check.read()["requested_files"] == 0

    def complete(receipts, points):
        return review.check.publish(
            CheckReport(status="complete", receipts=receipts, checked_points=points), key
        )

    with pytest.raises(ReviewError, match="Missing coverage"):
        complete([], [])
    receipt = review.check.receipt(key)
    points = list(review.points)
    paths = [review.check.receipt(key, path) for path in review.snapshot.changes]
    with pytest.raises(ReviewError, match="map receipt"):
        complete(paths, points)
    with pytest.raises(ReviewError, match="patches=1"):
        complete([receipt, *paths[1:]], points)
    with pytest.raises(ReviewError, match="points=1"):
        complete([receipt, *paths], points[1:])
    with pytest.raises(ReviewError, match="unique point"):
        complete([receipt, *paths], [*points, points[0]])
    with pytest.raises(ReviewError, match="unique receipts"):
        complete([receipt, *paths, paths[-1]], points)
    assert complete([receipt, *paths], points)["coverage"]["points"] == len(points)


def test_partial_report_names_gaps_and_deduplicates_declarations(repo, trial_spec):
    (repo / "binary").write_bytes(b"a\0b")
    trial_spec.points[1].symbol_notes = trial_spec.points[0].symbol_notes
    snapshot = replace(Snapshot.capture(Git(repo), "HEAD"), omitted_paths=1)
    review = Review(snapshot, trial_spec)
    material = review.check_input()
    assert "comparison" not in material["points"]["retry"]
    (span,) = [s for s in material["evidence"] if s["path"] == "access.py"]
    assert span["start"] == 3 and "TRIAL" in span["lines"][1]
    assert json.dumps(material).count("class AccessTemplateCode") == 1
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="running"), key)
    receipts = [review.check.receipt(key)]
    with pytest.raises(ReviewError, match="partial"):
        review.check.publish(
            CheckReport(
                status="complete",
                receipts=receipts + [review.check.receipt(key, p) for p in snapshot.changes],
                checked_points=list(review.points),
            ),
            key,
        )
    partial = review.check.publish(
        CheckReport(
            status="partial",
            note="Успел проверить только правило повтора.",
            receipts=[*receipts, review.check.receipt(key, "logic.py")],
            checked_points=["retry"],
        ),
        key,
    )
    assert partial["coverage"] == {
        "map_received": True,
        "files": 1,
        "total_files": 4,
        "missing_files": ["binary", "obsolete.py", "test_retry.py"],
        "unreadable_files": ["binary"],
        "missing_modes": [],
        "omitted_paths": 1,
        "points": 1,
        "total_points": 3,
        "unchecked_points": ["helper", "test"],
    }


def test_mcp_retry_is_isolated_and_preserves_a_report_on_failure(repo, spec):
    async def exercise():
        async with server(repo) as session:
            snapshot = await tool(session, "prepare_review", {})
            opened = await tool(
                session,
                "open_review_map",
                {"snapshot_id": snapshot["snapshot_id"], "map": spec.model_dump(mode="json")},
            )
            rid = {"review_id": opened["review_id"]}
            old = opened["independent_review"]
            assert "independent_review" not in await tool(session, "resume_review", rid)
            worker(old, "report", {"status": "running"})
            assert (await session.call_tool("retry_review_check", rid)).isError
            blocker = {
                "area": "correctness",
                "priority": "P1",
                "text": "Нельзя удалять правило без миграции.",
                "anchor": {"path": "obsolete.py", "side": "old", "start_line": 1, "end_line": 1},
            }
            complete = {"status": "complete", "findings": [blocker], **collect(old)}
            worker(old, "report", complete)
            final = await tool(session, "get_review_check", rid)
            assert final["check"]["status"] == "complete"
            retried = await tool(session, "retry_review_check", rid)
            assert retried["snapshot_id"] == snapshot["snapshot_id"]
            new = retried["independent_review"]
            assert new["worker_key"] != old["worker_key"]
            worker(new, "report", {"status": "running"})
            for job, status in [(old, 403), (new, 400)]:
                with pytest.raises(HTTPError) as denied:
                    worker(job, "report", complete)
                assert denied.value.code == status
            worker(new, "report", {"status": "partial", "note": "Удаление не проверено"})
            third = (await tool(session, "retry_review_check", rid))["independent_review"]
            worker(third, "report", {"status": "failed", "note": "Прервано"})
            failed = (await tool(session, "get_review_check", rid))["check"]
            assert failed["attempt"] == 3 and failed["previous"] == final["check"]
            assert failed["previous"]["findings"] == [blocker]
            assert third["worker_key"] not in json.dumps(failed)
            url = opened["url"]
            open_http(
                url + "api/submit",
                headers={"Content-Type": "application/json", "Origin": url.split("/r/")[0]},
                data=b'{"outcome":"done"}',
            )
            assert (await session.call_tool("retry_review_check", rid)).isError
            assert (await tool(session, "wait_review_feedback", rid))["check"] == failed
        restored = History().resume(rid["review_id"])
        assert restored.check.read(author=True) == failed
        restored.release()

    asyncio.run(exercise())


def test_explicit_retry_replaces_an_undelivered_job_before_running(repo, spec):
    async def exercise():
        async with server(repo) as session:
            snapshot = await tool(session, "prepare_review", {})
            opened = await tool(
                session,
                "open_review_map",
                {"snapshot_id": snapshot["snapshot_id"], "map": spec.model_dump(mode="json")},
            )
            rid = {"review_id": opened["review_id"]}
            retried = await tool(session, "retry_review_check", rid)
            assert retried["snapshot_id"] == opened["snapshot_id"]
            with pytest.raises(HTTPError) as denied:
                worker(opened["independent_review"], "report", {"status": "running"})
            assert denied.value.code == 403
            started = worker(retried["independent_review"], "report", {"status": "running"})
            assert started == {"status": "running", "attempt": 2}

    asyncio.run(exercise())


def test_stalled_worker_and_late_report_cannot_change_the_archive(live_review, monkeypatch):
    review, _ = live_review
    clock = 0
    monkeypatch.setattr("review_map.checks.monotonic", lambda: clock)
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="running"), key)
    clock = 1801
    assert review.check.read()["status"] == "stalled"
    fresh = review.check.dispatch(retry=True)
    with pytest.raises(PermissionError):
        review.check.publish(CheckReport(status="failed", note="Старый агент"), key)
    review.check.publish(CheckReport(status="running"), fresh)
    with pytest.raises(ReviewError, match="другой вкладке"):
        review.submit(Submission(outcome="done", revision=42))
    assert review.check.read()["status"] == "running"
    result = review.submit(Submission(outcome="done"))
    assert result["check"]["status"] == "interrupted"
    with pytest.raises(PermissionError):
        review.check.publish(CheckReport(status="failed", note="Опоздал"), fresh)
    assert result == review.submit(Submission(outcome="done"))


def test_retry_with_same_status_refreshes_gaps_and_keeps_old_evidence(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    # A report written before worker receipts and structured priorities.
    review.check.restore(
        {
            "status": "partial",
            "note": "Старая проверка",
            "findings": [
                {
                    "area": "architecture",
                    "text": "Удалено правило",
                    "anchor": {
                        "path": "obsolete.py",
                        "side": "old",
                        "start_line": 1,
                        "end_line": 1,
                    },
                    "excerpt": ["LEGACY = True"],
                }
            ],
        }
    )
    page = browser_page
    page.goto(url)
    panel = page.locator("#review-check")
    panel.locator(":scope > summary").click()
    expect(panel).to_contain_text("охват не фиксировался")
    key = review.check.dispatch(retry=True)
    review.check.publish(CheckReport(status="running"), key)
    review.check.publish(
        CheckReport(
            status="partial",
            note="Новая проверка",
            receipts=[review.check.receipt(key), review.check.receipt(key, "logic.py")],
            checked_points=["retry"],
        ),
        key,
    )
    expect(panel).to_contain_text("Попытка 2")
    expect(panel).to_contain_text("Новая проверка")
    panel.get_by_text("Что осталось за рамками").click()
    expect(panel.locator(".check-gaps")).to_contain_text("test_retry.py")
    expect(panel.locator(".check-gaps")).not_to_contain_text("logic.py")
    panel.get_by_text("Предыдущий отчёт", exact=False).click()
    panel.locator(".check-evidence summary").click()
    expect(panel.locator("pre")).to_contain_text("LEGACY")
    panel.get_by_role("button", name="К патчу").click()
    expect(page.locator("#dialog-title")).to_have_text("obsolete.py")


@pytest.mark.parametrize("retry", [True, False])
def test_slow_source_lookup_cannot_outlive_the_worker(live_review, monkeypatch, retry):
    review, url = live_review
    clock = 0
    monkeypatch.setattr("review_map.checks.monotonic", lambda: clock)
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="running"), key)
    job = {"source_url": url.split("/r/")[0] + f"/w/{review.id}/source", "worker_key": key}
    started, release = Event(), Event()
    git = review.snapshot.git
    original = git.tree_source

    def delayed(commit, path):
        started.set()
        assert release.wait(4)
        return original(commit, path)

    monkeypatch.setattr(git, "tree_source", delayed)
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(
            worker, job, "source", path=".gitignore", side="new", start_line=1, end_line=1
        )
        try:
            assert started.wait(3)
            if retry:
                clock = 1801
                review.check.dispatch(retry=True)
            else:
                review.submit(Submission(outcome="done"))
        finally:
            release.set()
        with pytest.raises(HTTPError) as denied:
            pending.result()
        assert denied.value.code == 403


@pytest.mark.parametrize("restore", [False, True])
def test_delayed_poll_preserves_final_or_restored_report(live_review, browser_page, restore):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    page = browser_page
    held = []
    key = review.check.dispatch()

    def delay(route):
        # The tab still knows not_started. Hold a real status change, not an unchanged ACK.
        review.check.publish(CheckReport(status="running"), key)
        held.append((route, route.fetch()))
        page.evaluate("document.body.dataset.held = 'yes'")

    page.route("**/api/check?*", delay, times=1)
    page.goto(url)
    status = page.locator("#check-status")
    expect(status).to_contain_text("Не запускалась")
    expect(page.locator("body")).to_have_attribute("data-held", "yes")
    if restore:
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pagehide', {persisted:true}))")
        review.check.publish(CheckReport(status="failed", note="Сбой"), key)
        fresh = review.check.dispatch(retry=True)
        review.check.publish(CheckReport(status="running"), fresh)
        review.check.publish(CheckReport(status="partial", note="Новый отчёт"), fresh)
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted:true}))")
        expected = "Проверено частично"
    else:
        review.submit(Submission(outcome="done"))
        expect(page.locator("#session-mode")).to_have_text("Закрыто")
        expected = "Прервана"
    expect(status).to_contain_text(expected)
    route, stale = held.pop()
    assert stale.json()["status"] == "running"
    # Check the status only after the async poll has consumed the stale JSON.
    page.evaluate("""() => {
        const read = Response.prototype.json;
        Response.prototype.json = async function() {
            const data = await read.call(this);
            if (this.url.includes('/api/check?'))
                requestAnimationFrame(() => document.body.dataset.consumed = data.status);
            return data;
        };
    }""")
    route.fulfill(response=stale)
    expect(page.locator("body")).to_have_attribute("data-consumed", "running")
    assert expected in status.inner_text()


def test_legacy_snapshot_without_file_modes_requires_partial_coverage(repo, spec):
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    change = snapshot.changes["logic.py"]
    snapshot.changes["logic.py"] = replace(change, after=replace(change.after, mode=None))
    review = Review(snapshot, spec)
    assert "modes unavailable" in review.diff("logic.py")["diff"]
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="running"), key)
    receipts = [review.check.receipt(key)]
    receipts.extend(review.check.receipt(key, path) for path in snapshot.changes)
    report = CheckReport(status="complete", receipts=receipts, checked_points=list(review.points))
    with pytest.raises(ReviewError, match="partial"):
        review.check.publish(report, key)
    partial = report.model_copy(update={"status": "partial", "note": "Старый снимок"})
    assert review.check.publish(partial, key)["coverage"]["missing_modes"] == ["logic.py"]


def test_retry_of_accepted_report_needs_no_git_and_rejects_changed_input(
    repo, spec, tmp_path_factory
):
    (repo / "binary").write_bytes(b"a\0b")
    review = Review(Snapshot.capture(Git(repo), "HEAD"), spec)
    key = review.check.dispatch()
    review.check.publish(CheckReport(status="running"), key)
    finding = {
        "priority": "P2",
        "area": "architecture",
        "text": "Важная строка вне карты",
        "anchor": {"path": ".gitignore", "start_line": 1, "end_line": 1},
    }
    report = CheckReport(
        status="partial",
        note="Нет времени",
        findings=[finding],
        receipts=[review.check.receipt(key), review.check.receipt(key, "binary")],
    )
    saved = review.check.publish(report, key)
    assert saved["coverage"]["files"] == 0
    assert "binary" not in saved["coverage"]["missing_files"]
    assert saved["coverage"]["unreadable_files"] == ["binary"]
    repo.rename(tmp_path_factory.mktemp("removed") / "checkout")
    assert review.check.publish(report, key) == saved
    assert saved["findings"][0]["excerpt"] == ["ignored.txt"]
    with pytest.raises(ReviewError, match="final report"):
        review.check.publish(report.model_copy(update={"receipts": report.receipts[:1]}), key)
    report.findings[0].text = "Другой текст"
    with pytest.raises(ReviewError, match="final report"):
        review.check.publish(report, key)
