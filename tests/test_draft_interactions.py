from uuid import uuid4

import pytest

from review_map.review import LineMessage


def test_opening_a_thread_does_not_extend_a_draft(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    review.post_message(
        LineMessage(
            id=uuid4().hex,
            kind="question",
            text="Вопрос к диапазону",
            point_id="retry",
            anchor={"path": "logic.py", "start_line": 2, "end_line": 3},
        )
    )
    page = browser_page
    page.goto(url)
    code = page.locator("#source")
    first = code.get_by_role("button", name="Обсудить строку 2, Стало", exact=True)
    first.click()
    editor = code.get_by_role("textbox")
    editor.fill("Только строка 2")
    code.get_by_role("button", name="Обсудить строку 3, Стало", exact=True).click()
    expect(editor).to_have_accessible_name("Комментарий: Стало · стр. 2–3")
    expect(editor).to_have_value("")
    first.click()
    expect(editor).to_have_value("Только строка 2")
    editor.press("Enter")
    expect(code.get_by_text("Только строка 2", exact=True)).to_be_visible()
    sent = review.discussion.read()["messages"][-1]
    assert sent["anchor"]["start_line"] == sent["anchor"]["end_line"] == 2


def test_bulk_send_locks_editor_and_restores_draft_on_failure(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    page = browser_page
    page.goto(url)
    code = page.locator("#source")
    code.get_by_role("button", name="Обсудить строку 2, Стало").click()
    editor = code.get_by_role("textbox")
    editor.fill("Проверить условие")
    held = []
    page.route("**/api/messages", lambda route: held.append(route))
    bulk = page.get_by_role("button", name="Отправить черновики")
    with page.expect_request("**/api/messages"):
        bulk.click()
    expect(editor).to_be_disabled()
    held.pop().fulfill(status=503, json={"error": "Попробуйте ещё раз"})
    expect(editor).to_be_enabled()
    expect(editor).to_have_value("Проверить условие")
    expect(code.get_by_role("alert")).to_have_text("Попробуйте ещё раз")
    editor.fill("Уточнённая версия")
    with page.expect_request("**/api/messages"):
        bulk.click()
    expect(editor).to_be_disabled()
    held.pop().continue_()
    expect(editor).to_have_count(0)
    assert [m["text"] for m in review.discussion.read()["messages"]] == ["Уточнённая версия"]
