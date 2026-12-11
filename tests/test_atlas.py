import os
from uuid import uuid4

import pytest
from conftest import git_at

from review_map.review import Anchor, LineMessage, Link, Point, Store
from review_map.snapshot import Git, Snapshot
from review_map.web import LocalWeb


def test_long_lines_keep_reading_position_across_layouts_and_navigation(repo, spec):
    pw = pytest.importorskip("playwright.sync_api")
    long_token = "x" * 240
    (repo / "logic.py").write_text(
        f'def should_retry(status):\n    if status == "{long_token}":\n'
        "        return False\n    return True\n"
    )
    store = Store()
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    store.add_snapshot(snapshot)
    review = store.open(snapshot.id, spec)
    web = LocalWeb(store)
    web.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
            page = browser.new_page(viewport={"width": 1280, "height": 800})
            page.goto(web.url(review.id))
            old, new = page.locator("#source .old"), page.locator("#source .new")
            pw.expect(new).to_be_visible()
            assert new.bounding_box()["y"] >= old.bounding_box()["y"] + old.bounding_box()["height"]
            width = new.bounding_box()["width"]
            new.get_by_role("button", name="Обсудить строку 2, Стало").click()
            new.get_by_role("textbox").fill("Почему здесь такой код статуса?")
            guide = page.get_by_role("button", name="Путеводитель", exact=True)
            guide.click()
            pw.expect(page.get_by_role("complementary")).to_be_hidden()
            assert new.bounding_box()["width"] > width
            assert page.evaluate("document.documentElement.scrollWidth === innerWidth")
            assert new.evaluate("pane => { pane.scrollLeft = 150; return pane.scrollLeft; }") == 150

            page.get_by_role("button", name="Откуда приходит статус").click()
            page.go_back()
            pw.expect(new.get_by_role("textbox")).to_have_value("Почему здесь такой код статуса?")
            assert new.evaluate("pane => pane.scrollLeft") == 150
            guide.click()
            page.set_viewport_size({"width": 1920, "height": 1080})
            assert new.bounding_box()["x"] >= old.bounding_box()["x"] + old.bounding_box()["width"]
            pw.expect(new.get_by_role("textbox")).to_be_visible()
            browser.close()
    finally:
        web.close()


def test_phone_margin_returns_to_a_draft_and_an_unmapped_patch(repo, spec):
    pw = pytest.importorskip("playwright.sync_api")
    spec.points.append(
        Point(
            id="otherwise",
            kind="decision",
            title="Повторять остальные статусы",
            what="Для остальных статусов возвращаем True.",
            symbol="should_retry",
            focus=Anchor(path="logic.py", start_line=4, end_line=4),
        )
    )
    spec.route.append("otherwise")
    store = Store()
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    store.add_snapshot(snapshot)
    review = store.open(snapshot.id, spec)
    review.post_message(
        LineMessage(
            id=uuid4().hex,
            kind="question",
            text="Кто использовал LEGACY?",
            anchor={"path": "obsolete.py", "side": "old", "start_line": 1, "end_line": 1},
        )
    )
    web = LocalWeb(store)
    web.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
            page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            page.goto(web.url(review.id) + "#test")
            expect = pw.expect
            route = page.locator("#route-menu > summary")
            index = page.get_by_role("region", name="На полях", exact=False)
            expect(page.get_by_text("Локальные заметки", exact=True)).to_be_visible()
            expect(page.get_by_text(spec.summary.outcome)).to_be_in_viewport()
            expect(page.get_by_text(spec.summary.problem)).to_be_hidden()
            route.click()
            expect(page.locator("#route [aria-current=step]")).to_contain_text(spec.points[0].title)
            expect(page.locator("#route [aria-current=location]")).to_contain_text(
                "Не повторяем 403"
            )
            route.click()

            page.get_by_role("button", name="Файл", exact=True).click()
            page.get_by_role("button", name="Обсудить строку 110, Стало", exact=True).click()
            page.get_by_role("textbox").fill("Для чего эта настройка?")
            page.get_by_role("button", name="Диапазон", exact=True).click()
            page.get_by_role("button", name="Обсудить строку 112, Стало", exact=True).click()
            expect(page.get_by_role("button", name="Объяснить код")).to_have_count(0)
            route.click()
            page.get_by_role("navigation").get_by_role("button", name="Повторять остальные").click()
            expect(route).to_contain_text("02 / 02")
            route.click()
            index.get_by_role("button", name="Черновик", exact=False).click()
            composer = page.get_by_role("textbox", name="Комментарий: Стало · стр. 110–112")
            expect(composer).to_be_focused()
            expect(composer).to_have_value("Для чего эта настройка?")
            expect(composer).to_be_in_viewport()
            page.get_by_role("button", name="Отправить черновики").click()
            expect(page.get_by_role("button", name="Завершить ревью")).to_be_enabled()

            route.click()
            index.get_by_role("button", name="Кто использовал LEGACY?", exact=False).click()
            dialog = page.get_by_role("dialog")
            thread = dialog.get_by_role("region", name="Обсуждение: Было · стр. 1")
            expect(thread).to_be_focused()
            expect(thread).to_contain_text("Кто использовал LEGACY?")
            expect(dialog.locator("#dialog-code")).to_contain_text("LEGACY = True")
            dialog.get_by_role("button", name="Закрыть").click()
            page.get_by_role("button", name="Завершить ревью").click()
            expect(page.get_by_role("status")).to_have_text("Ревью завершено.")
            browser.close()
    finally:
        web.close()
    assert len(review.result.result(timeout=1)["comments"]) == 2


def test_file_tree_opens_the_correct_patch_for_duplicate_basenames(repo, spec):
    pw = pytest.importorskip("playwright.sync_api")
    for site in ("news", "video"):
        file = repo / "src" / "parsers" / site / "page.py"
        file.parent.mkdir(parents=True)
        file.write_text(f"def number(response):\n    return '{site}'\n")
    helper = next(point for point in spec.points if point.id == "helper")
    helper.focus.path = "src/parsers/news/page.py"
    store = Store()
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    store.add_snapshot(snapshot)
    review = store.open(snapshot.id, spec)
    web = LocalWeb(store)
    web.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
            page = browser.new_page(viewport={"width": 1280, "height": 720})
            page.goto(web.url(review.id) + "#helper")
            page.locator("#inventory > summary").click()
            tree = page.get_by_role("list", name="Изменённые файлы")
            pw.expect(tree.get_by_text("src/parsers/", exact=True)).to_be_visible()
            news = tree.get_by_role("button", name=helper.focus.path)
            video = tree.get_by_role("button", name="src/parsers/video/page.py")
            pw.expect(news).to_be_in_viewport()
            pw.expect(news).to_have_attribute("aria-current", "location")
            pw.expect(video).to_be_hidden()
            tree.get_by_label("Папка src/parsers/video/ · файлов: 1").press("Enter")
            for site, link in (("video", video), ("news", news)):
                pw.expect(link).not_to_contain_text("src/parsers/")
                link.click()
                dialog = page.get_by_role("dialog")
                pw.expect(dialog).to_have_accessible_name(f"src/parsers/{site}/page.py")
                pw.expect(dialog.locator("#dialog-code")).to_contain_text(f"return '{site}'")
                page.keyboard.press("Escape")
                pw.expect(link).to_be_focused()
            pw.expect(
                tree.get_by_role("button", name="obsolete.py · Удалён · вне карты")
            ).to_be_visible()
            browser.close()
    finally:
        web.close()


def test_slow_margin_link_does_not_change_the_next_file(live_review, browser_page):
    expect = pytest.importorskip("playwright.sync_api").expect
    review, url = live_review
    review.post_message(
        LineMessage(
            id=uuid4().hex,
            kind="question",
            text="Почему удалён файл?",
            anchor={"path": "obsolete.py", "side": "old", "start_line": 1, "end_line": 1},
        )
    )
    page = browser_page
    page.goto(url)
    page.locator("#inventory > summary").click()
    # Await the click handler including its fallback, not just the first HTTP response.
    page.evaluate("""() => { const open = openThread;
        openThread = (item) => (window.threadNavigation = open(item)); }""")
    pending = []
    path = "**/api/diff?path=obsolete.py"
    page.route(path, lambda route: pending.append(route))
    with page.expect_request(path):
        page.get_by_role("button", name="Почему удалён файл?", exact=False).click()
    page.locator("#files").get_by_role("button", name="test_retry.py", exact=False).click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_have_accessible_name("test_retry.py")
    pending.pop().continue_()
    page.evaluate("window.threadNavigation")
    expect(dialog).to_have_accessible_name("test_retry.py")
    expect(dialog.get_by_role("button", name="Весь файл")).to_have_attribute(
        "aria-pressed", "false"
    )
    expect(page.locator("#notice")).not_to_contain_text("нет видимого фрагмента")


def test_full_patch_from_tree_shows_context_and_reopens_a_note_outside_the_hunks(repo, spec):
    pw = pytest.importorskip("playwright.sync_api")
    path = repo / "other.txt"
    original = "".join(f"line {n}\n" for n in range(1, 106))
    path.write_text(original)
    git_at(repo, "add", path.name)
    git_at(repo, "commit", "-qm", "Record lines", "--", path.name)
    path.write_text(original.replace("line 8\n", "edited 8\n").replace("line 93\n", "edited 93\n"))
    store = Store()
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    store.add_snapshot(snapshot)
    review = store.open(snapshot.id, spec)
    path.write_text("changed after capture\n")
    web = LocalWeb(store)
    web.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
            page = browser.new_page()
            page.goto(web.url(review.id))
            page.locator("#inventory > summary").click()
            opener = page.get_by_role("button", name="other.txt · Изменён · вне карты")
            opener.click()
            dialog = page.get_by_role("dialog")
            code = dialog.locator("#dialog-code")
            pw.expect(code).not_to_contain_text("line 55")
            dialog.get_by_role("button", name="Весь файл").click()
            pw.expect(code).to_contain_text("line 55")
            pw.expect(code).to_contain_text("line 105")
            pw.expect(dialog.locator("#file-paging")).to_be_hidden()
            pw.expect(code.locator(".old-edit code")).to_have_text(["line 8", "line 93"])
            pw.expect(code.locator(".new-edit code")).to_have_text(["edited 8", "edited 93"])
            dialog.get_by_role("button", name="Обсудить строку 55, Было", exact=True).click()
            composer = dialog.get_by_role("textbox")
            composer.press("Enter")
            pw.expect(composer).to_have_value("")
            dialog.get_by_role("combobox").select_option("change")
            composer.fill("Зачем здесь эта строка?")
            composer.dispatch_event("keydown", {"key": "Enter", "isComposing": True})
            composer.press("Shift+Enter")
            page.keyboard.insert_text("Предлагаю её убрать.")
            text = "Зачем здесь эта строка?\nПредлагаю её убрать."
            pw.expect(composer).to_have_value(text)
            dialog.get_by_role("button", name="Участки изменений").click()
            pw.expect(code).not_to_contain_text("line 55")
            # Neither the dialog padding nor a drag from inside to outside dismisses it.
            dialog.click(position={"x": 4, "y": 20})
            pw.expect(dialog).to_be_visible()
            page.mouse.down()
            page.mouse.move(1, 1)
            page.mouse.up()
            pw.expect(dialog).to_be_visible()
            page.mouse.click(1, 1)
            pw.expect(dialog).to_be_hidden()
            pw.expect(opener).to_be_focused()
            page.get_by_role("button", name="Зачем здесь эта строка?", exact=False).click()
            pw.expect(composer).to_have_value(text)
            pw.expect(dialog.get_by_role("button", name="Весь файл")).to_have_attribute(
                "aria-pressed", "true"
            )
            composer.press("Enter")
            pw.expect(dialog.locator(".thread-status")).to_have_text("Сохранено в локальном ревью")
            (message,) = review.discussion.read()["messages"]
            assert message["kind"] == "change"
            assert message["text"] == text
            assert message["excerpt"] == "line 55"
            browser.close()
    finally:
        web.close()


def test_symbol_meaning_and_declaration_survive_return_to_the_fragment(repo, trial_spec):
    pw = pytest.importorskip("playwright.sync_api")
    case = next(p for p in trial_spec.points if p.kind == "test")
    (repo / case.focus.path).write_text(
        "from access import AccessTemplateCode\nfrom logic import should_retry\n\n"
        f"def {case.symbol}():\n    assert not should_retry(AccessTemplateCode.TRIAL)\n"
    )
    case.focus = Anchor(path=case.focus.path, start_line=4, end_line=5)
    case.symbol_notes = trial_spec.points[0].symbol_notes
    store = Store()
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    store.add_snapshot(snapshot)
    review = store.open(snapshot.id, trial_spec, live=True)
    web = LocalWeb(store)
    web.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
            page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            page.goto(web.url(review.id))
            symbols = page.locator("article > .symbol-notes")
            pw.expect(symbols).to_contain_text("trial — шаблон пробного доступа")
            page.locator("#source").get_by_role("button", name="Обсудить строку 4, Стало").click()
            page.get_by_role("textbox").fill("Почему проверяем шаблон?")
            page.get_by_role("button", name="Значение AccessTemplateCode.TRIAL").press("Enter")
            pw.expect(symbols.locator("summary")).to_be_focused()
            pw.expect(symbols.locator("pre")).to_contain_text('TRIAL = "trial"')
            pw.expect(symbols.locator(".declaration p")).to_have_text("access.py:3–4 · Стало")
            scenario = page.locator("#case-test")
            scenario.locator(":scope > summary").press("Enter")
            scenario.get_by_role("button", name="Значение AccessTemplateCode.TRIAL").click()
            test_symbols = scenario.get_by_role("region", name="Символы фрагмента")
            pw.expect(test_symbols.locator("summary")).to_be_focused()
            pw.expect(test_symbols.locator("pre")).to_contain_text('TRIAL = "trial"')
            scenario.get_by_role("button", name="Открыть тест отдельно").click()
            pw.expect(page.locator("#source")).to_have_attribute("data-point", case.id)
            page.go_back()
            pw.expect(symbols.locator("pre")).to_be_visible()
            pw.expect(test_symbols.locator("pre")).to_be_visible()
            pw.expect(page.get_by_role("textbox")).to_have_value("Почему проверяем шаблон?")
            browser.close()
    finally:
        web.close()


def test_linked_scenarios_keep_separate_drafts_on_identically_numbered_lines(repo, spec):
    pw = pytest.importorskip("playwright.sync_api")
    old_test = repo / "test_old_retry.py"
    old_test.write_text("\n" * 130 + "def test_old_policy():\n    assert should_retry(403)\n")
    git_at(repo, "add", old_test.name)
    git_at(repo, "commit", "-qm", "Record the old policy test", "--", old_test.name)
    old_test.unlink()
    spec.points.append(
        Point(
            id="legacy",
            kind="test",
            title="Прежняя политика",
            what="Ожидается повтор.",
            symbol="test_old_policy",
            focus=Anchor(path=old_test.name, side="old", start_line=131, end_line=132),
        )
    )
    spec.points[0].links.append(Link(target="legacy", label="Ответ 403 до изменения"))
    store = Store()
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    store.add_snapshot(snapshot)
    review = store.open(snapshot.id, spec)
    web = LocalWeb(store)
    web.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
            page = browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            page.goto(web.url(review.id) + "#test")
            pw.expect(page.locator("#source")).to_have_attribute("data-point", "test")
            page.goto(web.url(review.id) + "#retry/legacy")
            old, new = page.locator("#case-legacy"), page.locator("#case-test")
            pw.expect(old.get_by_text("До изменения")).to_be_visible()
            pw.expect(old.locator(".source")).to_contain_text("assert should_retry(403)")
            pw.expect(new.locator(".source")).to_have_count(0)
            new.locator("summary").press("Enter")
            for case, side, draft in ((old, "Было", "А раньше?"), (new, "Стало", "А сейчас?")):
                case.get_by_role("button", name=f"Обсудить строку 132, {side}", exact=True).click()
                case.get_by_role("textbox").fill(draft)
            old.get_by_role("button", name="Открыть тест отдельно").click()
            page.go_back()
            pw.expect(old.get_by_role("textbox")).to_have_value("А раньше?")
            pw.expect(new.get_by_role("textbox")).to_have_value("А сейчас?")
            for case in (old, new):
                case.get_by_role("button", name="Сохранить", exact=True).click()
                pw.expect(case.locator(".thread-status")).to_have_text(
                    "Сохранено в локальном ревью"
                )
            browser.close()
    finally:
        web.close()
    messages = review.discussion.read()["messages"]
    assert [(m["point_id"], m["anchor"], m["text"]) for m in messages] == [
        (
            "legacy",
            {"path": old_test.name, "side": "old", "start_line": 132, "end_line": 132},
            "А раньше?",
        ),
        (
            "test",
            {"path": "test_retry.py", "side": "new", "start_line": 132, "end_line": 132},
            "А сейчас?",
        ),
    ]
