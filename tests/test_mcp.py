import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


def open_http(url, **kwargs):
    with urlopen(Request(url, **kwargs), timeout=5) as response:
        return json.load(response)


def worker(job, name, data=None, **query):
    url = job[name + "_url"]
    if query:
        url += "?" + urlencode(query)
    return open_http(
        url,
        data=json.dumps(data).encode() if data is not None else None,
        headers={"Content-Type": "application/json", "X-Review-Key": job["worker_key"]},
    )


def collect(job):
    material = worker(job, "map")
    receipts = [material["receipt"]]
    for item in material["snapshot"]["changes"]:
        receipts.append(worker(job, "diff", path=item["path"])["receipt"])
    return {"receipts": receipts, "checked_points": list(material["points"])}


async def tool(session, name, args):
    result = await session.call_tool(name, args)
    assert not result.isError, result.content
    return result.structuredContent


@asynccontextmanager
async def server(repo):
    env = {key: os.environ[key] for key in ("PATH", "HOME", "REVIEW_MAP_HOME") if key in os.environ}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "review_map", "serve", "--repo", str(repo), "--no-browser"],
        env=env,
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        yield session


async def run_review(repo, spec, interactions, author=None):
    async with server(repo) as session:
        prepared = await tool(session, "prepare_review", {})
        opened = await tool(
            session,
            "create_review_map",
            {
                "snapshot_id": prepared["snapshot_id"],
                "draft": spec.model_dump(mode="json", exclude={"version", "binding"}),
                "expected_sha256": prepared["sha256"],
            },
        )
        waiting = asyncio.create_task(
            tool(
                session,
                "wait_review_feedback",
                {
                    "review_id": opened["review_id"],
                    "timeout_seconds": 20,
                },
            )
        )
        tasks = [waiting, asyncio.create_task(asyncio.to_thread(interactions, opened))]
        if author:
            tasks.append(asyncio.create_task(author(session, opened["review_id"])))
        try:
            await asyncio.gather(*tasks)
            returned = waiting.result()
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
        assert returned["snapshot_id"] == prepared["snapshot_id"]
        return returned


def test_stdio_http_loop_and_origin_check(repo, spec):
    def interact(opened):
        url = opened["url"]
        view = open_http(url + "api/map")
        assert view["points"]["test"]["status"] == "added"
        data = json.dumps(
            {
                "outcome": "feedback",
                "comments": [{"point_id": "retry", "kind": "question", "text": "Что с 401?"}],
            }
        ).encode()
        with pytest.raises(HTTPError) as invalid:
            open_http(
                url + "api/submit",
                data=data,
                headers={
                    "Content-Type": "application/json",
                    "Origin": "https://other.example",
                },
            )
        assert invalid.value.code == 403
        payload = open_http(
            url + "api/submit",
            data=data,
            headers={
                "Content-Type": "application/json",
                "Origin": url.split("/r/")[0],
            },
        )
        assert payload["status"] == "feedback"

    result = asyncio.run(run_review(repo, spec, interact))
    assert result["comments"] == [
        {
            "point_id": "retry",
            "kind": "question",
            "text": "Что с 401?",
            "symbol": "should_retry",
            "title": "Не повторять отказ в доступе",
            "anchor": {"path": "logic.py", "side": "new", "start_line": 2, "end_line": 3},
        }
    ]


def test_browser_focus_navigation_and_back(repo, spec):
    playwright = pytest.importorskip("playwright.sync_api")

    async def answer(session, rid):
        cursor = 0
        for expected, anchor, reply in [
            ("Зачем этот тест?", ("new", 131, 132), "Он проверяет отказ в доступе."),
            ("Что с 401?", ("old", 2, 2), "В этой версии 401 повторяется."),
            (
                "Что делает выделенный код и почему здесь выбрано это решение?",
                ("new", 2, 2),
                "403 означает отказ в доступе.",
            ),
        ]:
            update = await tool(
                session,
                "wait_review_feedback",
                {"review_id": rid, "after": cursor, "timeout_seconds": 18},
            )
            assert update["status"] == "messages"
            (msg,) = update["messages"]
            assert msg["text"] == expected
            assert tuple(msg["anchor"][k] for k in ("side", "start_line", "end_line")) == anchor
            if expected == "Зачем этот тест?":
                assert msg["point_id"] == "test"
                assert msg["anchor"]["path"] == "test_retry.py"
                assert msg["selection"].splitlines() == [
                    "def test_permission_denied():",
                    "    assert not should_retry(403)",
                ]
            if expected.startswith("Что делает"):
                assert msg["selection"] == "403"
                assert "if status in (400, 403)" in msg["excerpt"]
            await tool(
                session,
                "reply_to_comment",
                {"review_id": rid, "message_id": msg["id"], "text": reply},
            )
            cursor = update["cursor"]

    def interact(opened):
        url = opened["url"]
        with playwright.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
            page = browser.new_page()
            page.goto(url, wait_until="load")
            problem = page.get_by_text(spec.summary.problem, exact=True)
            outcome = page.get_by_text(spec.summary.outcome, exact=True)
            playwright.expect(problem).to_be_in_viewport()
            playwright.expect(outcome).to_be_in_viewport()
            playwright.expect(page.locator("#unverified-map")).to_be_hidden()
            playwright.expect(page.locator("#snapshot-caption")).to_contain_text(
                "Привязки сверены со снимком"
            )
            playwright.expect(page.locator("#source")).to_be_in_viewport()
            old = page.locator("#source .version.old")
            new = page.locator("#source .version.new")
            playwright.expect(old).to_be_visible()
            playwright.expect(new).to_be_visible()
            playwright.expect(old.locator("mark")).to_have_text("==")
            playwright.expect(new.locator("mark").filter(has_text="403")).to_have_count(1)
            playwright.expect(new.locator(".line")).to_have_count(2)
            playwright.expect(page.get_by_role("navigation").get_by_role("button")).to_have_count(1)
            page.set_viewport_size({"width": 390, "height": 844})
            playwright.expect(old).to_be_hidden()
            page.get_by_role("button", name="Было", exact=True).click()
            playwright.expect(old).to_be_visible()
            playwright.expect(new).to_be_hidden()
            old.get_by_role("button", name="Обсудить строку 2, Было", exact=True).click()
            old.get_by_role("textbox").fill("Что с 401?")
            playwright.expect(page.get_by_role("button", name="Завершить ревью")).to_be_disabled()
            page.get_by_role("button", name="Метод", exact=True).click()
            playwright.expect(page.locator("#source .line")).to_have_count(4)
            preview = page.locator(".test-case").filter(has_text="Что проверяет отказ")
            preview.locator("summary").click()
            playwright.expect(page.locator("#source .line")).to_have_count(4)
            playwright.expect(preview.locator(".source .line")).to_have_count(2)
            playwright.expect(preview.locator(".source")).not_to_contain_text("unrelated setup")
            preview.locator(".line code").first.evaluate("""first => {
                const last = first.closest('.source').querySelector('.line:last-child code');
                const r = document.createRange(); r.setStart(first, 0); r.setEnd(last, last.childNodes.length);
                getSelection().removeAllRanges(); getSelection().addRange(r);
            }""")
            preview.get_by_role("button", name="Обсудить строки 131–132", exact=True).click()
            preview.get_by_role("textbox").fill("Зачем этот тест?")
            preview.locator("summary").click()
            page.locator("#route-menu > summary").click()
            index = page.get_by_role("region", name="На полях", exact=False)
            index.get_by_role("button", name="Зачем этот тест?", exact=False).click()
            playwright.expect(preview.get_by_role("textbox")).to_be_focused()
            playwright.expect(preview.get_by_role("textbox")).to_have_value("Зачем этот тест?")
            preview.get_by_role("textbox").press("Enter")
            playwright.expect(preview.locator(".message.agent")).to_contain_text(
                "Он проверяет отказ"
            )
            assert page.url.endswith("#retry")
            preview.get_by_role("button", name="Открыть тест отдельно", exact=True).click()
            playwright.expect(problem).to_be_hidden()
            page.get_by_role("button", name="Показать резюме").click()
            playwright.expect(outcome).to_be_visible()
            page.get_by_role("button", name="Свернуть резюме").click()
            playwright.expect(page.get_by_text("Проверка · Новый файл")).to_be_visible()
            playwright.expect(old).to_have_count(0)
            playwright.expect(page.locator("#source .line")).to_have_count(2)
            playwright.expect(page.locator("#source")).not_to_contain_text("unrelated setup")
            playwright.expect(new.locator(".message.agent")).to_contain_text("Он проверяет отказ")
            page.get_by_role("button", name="Изменения файла", exact=True).click()
            dialog = page.get_by_role("dialog")
            playwright.expect(dialog).to_be_visible()
            playwright.expect(dialog.locator("#page-caption")).to_have_text("Участок 3 из 3")
            playwright.expect(dialog.locator("#dialog-code")).to_contain_text(
                "def test_permission_denied"
            )
            playwright.expect(dialog.locator(".thread .message.agent")).to_contain_text(
                "Он проверяет отказ"
            )
            dialog.get_by_role("button", name="Обсудить строку 128, Стало", exact=True).click()
            dialog.get_by_role("button", name="Обсудить строку 130, Стало", exact=True).click(
                modifiers=["Shift"]
            )
            playwright.expect(dialog.get_by_role("textbox")).to_have_accessible_name(
                "Комментарий: Стало · стр. 128–130"
            )
            dialog.locator(".inline-form").get_by_role(
                "button", name="Отменить", exact=True
            ).click()
            page.get_by_role("button", name="Предыдущий участок", exact=False).click()
            playwright.expect(dialog.locator("#dialog-code")).not_to_contain_text(
                "def test_permission_denied"
            )
            page.get_by_role("button", name="Закрыть", exact=True).click()
            page.get_by_role("button", name="Назад: Не повторять отказ", exact=False).click()
            playwright.expect(problem).to_be_visible()
            playwright.expect(preview.locator(".message.agent")).to_be_visible()
            playwright.expect(page.locator("#source .line")).to_have_count(4)
            page.get_by_role("button", name="Фрагмент", exact=True).click()
            playwright.expect(old).to_be_visible()
            playwright.expect(old.get_by_role("textbox")).to_have_value("Что с 401?")
            page.get_by_role("button", name="Откуда приходит статус", exact=False).click()
            playwright.expect(page.get_by_text("Статус становится числом.")).to_be_visible()
            playwright.expect(page.locator("#source")).to_contain_text("эти строки не менялись")
            page.locator("#route-menu > summary").click()
            playwright.expect(
                index.get_by_role("button", name="Черновик", exact=False)
            ).to_contain_text("Что с 401?")
            index.get_by_role("button", name="Есть ответ", exact=False).click()
            playwright.expect(new.locator(".thread")).to_be_focused()
            playwright.expect(new.locator(".thread .message.agent")).to_contain_text(
                "Он проверяет отказ"
            )
            page.go_back()
            playwright.expect(page.get_by_text("Статус становится числом.")).to_be_visible()
            page.go_back()
            playwright.expect(old.get_by_role("textbox")).to_have_value("Что с 401?")
            old.get_by_role("textbox").press("Control+Enter")
            playwright.expect(old.locator(".message.agent")).to_contain_text(
                "В этой версии 401 повторяется."
            )
            page.get_by_role("button", name="Стало", exact=True).click()
            new.locator("mark").filter(has_text="403").evaluate("""mark => {
                const i = mark.firstChild.data.indexOf('403'), r = document.createRange();
                r.setStart(mark.firstChild, i); r.setEnd(mark.firstChild, i+3);
                getSelection().removeAllRanges(); getSelection().addRange(r);
            }""")
            page.get_by_role("button", name="Обсудить строку 2", exact=True).click()
            playwright.expect(new.locator(".thread-quote")).to_have_text("403")
            assert page.evaluate(
                "[...CSS.highlights.get('review-note')].some(r => r.toString() === '403')"
            )
            new.get_by_role("button", name="Объяснить код").click()
            playwright.expect(new.locator(".message.agent")).to_contain_text(
                "403 означает отказ в доступе."
            )
            page.reload()
            page.get_by_role("button", name="Было", exact=True).click()
            playwright.expect(old.locator(".thread")).to_contain_text(
                "В этой версии 401 повторяется."
            )
            page.get_by_role("button", name="Завершить ревью", exact=True).click()
            playwright.expect(page.get_by_role("status")).to_have_text("Ревью завершено.")
            browser.close()

    result = asyncio.run(run_review(repo, spec, interact, answer))
    assert [m["text"] for m in result["comments"][:2]] == ["Зачем этот тест?", "Что с 401?"]
    assert result["comments"][2]["selection"] == "403"
    assert len(result["discussion"]) == 6
