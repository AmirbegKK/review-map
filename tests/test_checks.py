import asyncio
import json
import os
from urllib.error import HTTPError
from urllib.parse import urlencode

import pytest
from test_mcp import open_http, run_review

from review_map.checks import CheckReport
from review_map.snapshot import ReviewError


def test_independent_worker_checks_frozen_sources_while_the_reader_writes(repo, spec):
    playwright = pytest.importorskip("playwright.sync_api")

    def interact(opened):
        job = opened["independent_review"]
        report_url = job["report_url"]
        headers = {"Content-Type": "application/json", "X-Review-Key": job["worker_key"]}
        material = open_http(job["map_url"])
        assert job["worker_key"] not in json.dumps(open_http(opened["url"] + "api/map"))
        assert "discussion" not in material
        assert material["snapshot"]["snapshot_id"] == opened["snapshot_id"]
        assert any(not item["has_points"] for item in material["snapshot"]["changes"])
        assert "-LEGACY = True" in open_http(job["diff_url"] + "?path=obsolete.py")["diff"]
        source = (
            job["source_url"]
            + "?"
            + urlencode({"path": "logic.py", "side": "new", "start_line": 2, "end_line": 2})
        )
        (repo / "logic.py").write_text("different after opening\n")
        assert "403" in open_http(source, headers=headers)["lines"][0]
        with pytest.raises(HTTPError) as denied:
            open_http(source)
        assert denied.value.code == 403
        running = b'{"status":"running"}'
        with pytest.raises(HTTPError) as denied:
            open_http(report_url, data=running, headers={"Content-Type": "application/json"})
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
            open_http(report_url, data=running, headers=headers)
            playwright.expect(status).to_contain_text("В работе")
            finding = {
                "area": "map",
                "point_id": "test",
                "text": "Этот тест содержит проверку только для 403.",
                "anchor": {"path": "test_retry.py", "start_line": 132, "end_line": 132},
            }
            report = json.dumps({"status": "complete", "findings": [finding]}).encode()
            result = open_http(report_url, data=report, headers=headers)
            assert result["findings"][0]["excerpt"] == ["    assert not should_retry(403)"]
            assert result == open_http(report_url, data=report, headers=headers)
            playwright.expect(status).to_contain_text("Завершена · 1")
            playwright.expect(editor).to_be_focused()
            playwright.expect(editor).to_have_value("Мой вопрос остаётся открытым")
            assert page.url.endswith("#retry")
            status.click()
            playwright.expect(panel).to_contain_text("Достоверность карты")
            panel.locator(".check-evidence summary").click()
            playwright.expect(panel.locator("pre")).to_contain_text("132      assert not")
            page.locator("#source").get_by_role("button", name="Отменить", exact=True).click()
            page.get_by_role("button", name="Завершить ревью").click()
            playwright.expect(page.locator("#notice")).to_contain_text("Ревью завершено")
            browser.close()

    assert asyncio.run(run_review(repo, spec, interact))["status"] == "done"


def test_invalid_or_incomplete_reports_do_not_replace_results(live_review):
    review, _ = live_review

    def publish(**data):
        return review.check.publish(CheckReport(**data), review.snapshot, review.points)

    publish(status="running")
    finding = {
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
