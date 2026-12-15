from uuid import uuid4

import pytest

from review_map.review import Checkpoint, LineMessage


def hold_requests(page, path):
    # Playwright's request event can precede the route handler, especially after an autosave.
    expect = pytest.importorskip("playwright.sync_api").expect
    held = []

    def intercept(route):
        held.append(route)
        page.evaluate("count => document.body.dataset.held = count", len(held))

    page.route(path, intercept)

    def wait_for_route(index):
        expect(page.locator("body")).to_have_attribute("data-held", str(index + 1))
        return held[index]

    return wait_for_route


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


def test_reopening_a_collapsed_draft_does_not_resume_a_range(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    _, url = live_review
    page = browser_page
    page.goto(url)
    source = page.locator("#source")
    first = source.get_by_role("button", name="Обсудить строку 2, Стало")
    editor = source.get_by_role("textbox")
    first.click()
    editor.fill("Только строка 2")
    source.get_by_role("button", name="Диапазон", exact=True).click()
    source.get_by_role("button", name="Свернуть", exact=True).click()
    first.click()
    expect(source.get_by_role("button", name="Диапазон", exact=True)).to_have_attribute(
        "aria-pressed", "false"
    )
    source.get_by_role("button", name="Обсудить строку 3, Стало").click()
    expect(editor).to_have_accessible_name("Комментарий: Стало · стр. 3")
    expect(editor).to_have_value("")
    first.click()
    expect(editor).to_have_value("Только строка 2")


@pytest.mark.parametrize("leave_point", [False, True])
def test_bulk_send_locks_editor_and_restores_draft_on_failure(
    live_review, browser_page, leave_point
):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    page = browser_page
    page.goto(url)
    code = page.locator("#source")
    code.get_by_role("button", name="Обсудить строку 2, Стало").click()
    editor = code.get_by_role("textbox")
    editor.fill("Проверить условие")
    code.get_by_role("button", name="Диапазон").click()
    if leave_point:
        page.get_by_role("button", name="Откуда приходит статус", exact=False).click()
    held = hold_requests(page, "**/api/messages")
    bulk = page.get_by_role("button", name="Отправить черновики")
    bulk.click()
    first = held(0)
    if not leave_point:
        expect(editor).to_be_disabled()
    first.fulfill(status=503, json={"error": "Попробуйте ещё раз"})
    expect(page.locator("#notice")).to_contain_text("Попробуйте ещё раз")
    if leave_point:
        page.go_back()
    expect(editor).to_be_enabled()
    expect(editor).to_have_value("Проверить условие")
    expect(code.get_by_role("alert")).to_have_text("Попробуйте ещё раз")
    code.get_by_role("button", name="Обсудить строку 3, Стало").click()
    expect(editor).to_have_accessible_name("Комментарий: Стало · стр. 3")
    expect(editor).to_have_value("")
    code.get_by_role("button", name="Обсудить строку 2, Стало").click()
    editor.fill("Уточнённая версия")
    bulk.click()
    retry = held(1)
    expect(editor).to_be_disabled()
    retry.continue_()
    expect(editor).to_have_count(0)
    assert [m["text"] for m in review.discussion.read()["messages"]] == ["Уточнённая версия"]


def test_batch_preserves_edits_and_skips_discarded_drafts(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    page = browser_page
    page.goto(url)
    page.get_by_role("button", name="Метод", exact=True).click()
    source = page.locator("#source")
    editor = source.get_by_role("textbox")
    for n, text in enumerate(["Первый вопрос", "Хочу удалить", "Хочу уточнить"], start=1):
        source.get_by_role("button", name=f"Обсудить строку {n}, Стало", exact=True).click()
        editor.fill(text)
    held = []
    path = "**/api/messages"
    page.route(path, lambda route: held.append(route), times=1)
    bulk = page.get_by_role("button", name="Отправить черновики")
    with page.expect_request(path):
        bulk.click()
    editor.fill("Ещё не готово")
    source.get_by_role("button", name="Обсудить строку 2, Стало", exact=True).click()
    source.get_by_role("button", name="Отменить", exact=True).click()
    held.pop().continue_()
    expect(page.locator("#notice")).to_contain_text("Ревью остаётся открытым")
    assert [m["text"] for m in review.discussion.read()["messages"]] == ["Первый вопрос"]
    expect(bulk).to_be_enabled()
    source.get_by_role("button", name="Обсудить строку 3, Стало", exact=True).click()
    expect(editor).to_have_value("Ещё не готово")


def test_batch_status_does_not_claim_a_concurrent_send_failed(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    page = browser_page
    page.goto(url)
    source = page.locator("#source")
    for n in (2, 3):
        source.get_by_role("button", name=f"Обсудить строку {n}, Стало").click()
        source.get_by_role("textbox").fill(f"Строка {n}")
    held = hold_requests(page, "**/api/messages")
    page.get_by_role("button", name="Отправить черновики").click()
    first = held(0)
    source.get_by_role("textbox").press("Enter")
    second = held(1)
    first.continue_()
    notice = page.locator("#notice")
    expect(notice).to_have_text("Групповая отправка завершена. Ревью остаётся открытым.")
    second.continue_()
    expect(page.get_by_role("button", name="Завершить ревью")).to_be_enabled()
    assert [m["text"] for m in review.discussion.read()["messages"]] == ["Строка 2", "Строка 3"]


def test_finishing_locks_even_empty_editors_until_the_server_replies(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    _, url = live_review
    page = browser_page
    page.goto(url)
    code = page.locator("#source")
    code.get_by_role("button", name="Обсудить строку 2, Стало").click()
    held = hold_requests(page, "**/api/submit")
    page.locator("#submit").click()
    pending = held(0)
    expect(code.get_by_role("textbox")).to_be_disabled()
    code.get_by_role("button", name="Обсудить строку 3, Стало").click()
    expect(code.get_by_role("textbox")).to_have_accessible_name("Комментарий: Стало · стр. 2")
    pending.fulfill(status=400, json={"error": "Повторите попытку"})
    expect(code.get_by_role("textbox")).to_be_enabled()


def test_reload_recovers_keystrokes_during_a_pending_save(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    page = browser_page
    page.goto(url)
    code = page.locator("#source")
    code.get_by_role("button", name="Обсудить строку 2, Стало").click()
    editor = code.get_by_role("textbox")
    page.evaluate("() => journal.writing")
    page.route("**/api/reader", lambda route: route.abort(), times=1)
    editor.fill("Не доставлено")
    expect(page.locator("#save-state")).to_contain_text("Не сохранено")
    page.reload()
    expect(editor).to_have_value("Не доставлено")
    page.evaluate("() => journal.writing")
    assert review.as_dict()["discussion"]["reader"]["drafts"][0]["text"] == "Не доставлено"


def test_full_queue_allows_edits_and_delivery_but_no_extra_draft(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    drafts = [
        {
            "id": uuid4().hex,
            "kind": "question",
            "text": f"Вопрос {n}",
            "point_id": "test",
            "anchor": {"path": "test_retry.py", "start_line": n, "end_line": n},
        }
        for n in range(1, 41)
    ]
    review.checkpoint(Checkpoint(revision=1, drafts=drafts))
    page = browser_page
    page.goto(url + "#test")
    page.get_by_role("button", name="Файл", exact=True).click()
    code = page.locator("#source")
    code.get_by_role("button", name="Обсудить строку 41, Стало").click()
    expect(page.locator("#notice")).to_contain_text("Лимит ревью — 40")
    expect(code.get_by_role("textbox")).to_have_count(0)
    code.get_by_role("button", name="Обсудить строку 40, Стало").click()
    editor = code.get_by_role("textbox")
    editor.fill("Исправленный вопрос")
    editor.press("Enter")
    expect(code.locator(".message.user")).to_contain_text("Исправленный вопрос")
    code.get_by_role("button", name="Обсудить строку 41, Стало").click()
    expect(editor).to_have_count(0)
    assert len(review.as_dict()["discussion"]["reader"]["drafts"]) == 39
    code.get_by_role("button", name="Свернуть", exact=True).click()
    expect(code.locator(".message.user")).to_have_count(0)
    code.get_by_role("button", name="Обсудить строку 40, Стало").click()
    expect(code.locator(".message.user")).to_contain_text("Исправленный вопрос")
    expect(editor).to_have_count(0)


def test_slow_patch_restore_cannot_swallow_an_edit(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    page = browser_page
    page.goto(url)
    code = page.locator("#source")
    code.get_by_role("button", name="Обсудить строку 2, Стало").click()
    editor = code.locator("textarea")
    editor.fill("До перезагрузки")
    page.get_by_role("button", name="Изменения файла").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    page.evaluate("() => journal.writing")
    held = hold_requests(page, "**/api/diff?path=logic.py")
    page.reload()
    patch = held(0)
    editor.focus()
    page.keyboard.type("early")
    expect(editor).to_have_value("До перезагрузки")
    expect(page.locator("#save-state")).not_to_have_text("Сохранено")
    patch.continue_()
    page.locator("#close-diff").click()
    editor.fill("После восстановления")
    page.evaluate("() => journal.writing")
    (draft,) = review.as_dict()["discussion"]["reader"]["drafts"]
    assert draft["text"] == "После восстановления"


@pytest.mark.parametrize("retry_text", ["Первая версия", "Дополненная версия"])
def test_late_receipt_only_acknowledges_the_version_being_sent(
    live_review, browser_page, retry_text
):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    page = browser_page
    updates = []
    page.route("**/api/discussion?*", lambda route: updates.append(route))
    with page.expect_request("**/api/discussion?*"):
        page.goto(url)
    source = page.locator("#source")
    source.get_by_role("button", name="Обсудить строку 2, Стало").click()
    editor = source.get_by_role("textbox")
    editor.fill("Первая версия")

    def lose_response(route):
        review.post_message(LineMessage.model_validate(route.request.post_data_json))
        route.fulfill(status=503, json={"error": "Ответ не доставлен"})

    page.route("**/api/messages", lose_response, times=1)
    editor.press("Enter")
    expect(source.get_by_role("alert")).not_to_be_empty()
    editor.fill("Дополненная версия")
    updates.pop().fulfill(json=review.discussion.read())
    expect(source.locator(".message.user")).to_contain_text("Первая версия")
    expect(editor).to_have_value("Дополненная версия")
    editor.fill(retry_text)
    editor.press("Enter")
    expect(editor).to_have_count(0)
    expected = ["Первая версия"]
    if retry_text != expected[0]:
        expected.append(retry_text)
    assert [m["text"] for m in review.discussion.read()["messages"]] == expected
