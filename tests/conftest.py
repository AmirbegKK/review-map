import os
import subprocess
from pathlib import Path

import pytest

from review_map.review import Anchor, MapSpec, Store, SymbolNote
from review_map.snapshot import Git, Snapshot
from review_map.web import LocalWeb


@pytest.fixture(autouse=True)
def private_history(monkeypatch, tmp_path_factory):
    monkeypatch.setenv("REVIEW_MAP_HOME", str(tmp_path_factory.mktemp("history")))


def git_at(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


@pytest.fixture
def live_review(repo, spec):
    store = Store()
    snapshot = Snapshot.capture(Git(repo), "HEAD")
    store.add_snapshot(snapshot)
    review = store.open(snapshot.id, spec, live=True)
    web = LocalWeb(store)
    web.start()
    try:
        yield review, web.url(review.id)
    finally:
        web.close()


@pytest.fixture
def browser_page():
    playwright = pytest.importorskip("playwright.sync_api")
    with playwright.sync_playwright() as engine:
        browser = engine.chromium.launch(executable_path=os.environ.get("REVIEW_MAP_CHROMIUM"))
        try:
            yield browser.new_page()
        finally:
            browser.close()


@pytest.fixture
def repo(tmp_path):
    git_at(tmp_path, "init", "-q")
    git_at(tmp_path, "config", "user.email", "review@example.test")
    git_at(tmp_path, "config", "user.name", "Review Map Test")
    git_at(tmp_path, "config", "commit.gpgsign", "false")
    (tmp_path / ".gitignore").write_text("ignored.txt\n")
    (tmp_path / "logic.py").write_text(
        "def should_retry(status):\n    if status == 400:\n        return False\n    return True\n"
    )
    (tmp_path / "helper.py").write_text("def number(response):\n    return int(response.status)\n")
    (tmp_path / "obsolete.py").write_text("LEGACY = True\n")
    git_at(tmp_path, "add", ".")
    git_at(tmp_path, "commit", "-qm", "base")
    (tmp_path / "logic.py").write_text(
        "def should_retry(status):\n    if status == 403:\n        return False\n    return True\n"
    )
    git_at(tmp_path, "add", "logic.py")
    (tmp_path / "logic.py").write_text(
        "def should_retry(status):\n    if status in (400, 403):\n        return False\n    return True\n"
    )
    (tmp_path / "test_retry.py").write_text(
        "# unrelated setup\n" * 130
        + "def test_permission_denied():\n    assert not should_retry(403)\n"
    )
    (tmp_path / "ignored.txt").write_text("not a review file")
    (tmp_path / "obsolete.py").unlink()
    return tmp_path


@pytest.fixture
def spec():
    return MapSpec.model_validate(
        {
            "title": "Политика повтора",
            "summary": {
                "problem": "После отказа в доступе клиент снова отправлял тот же запрос.",
                "outcome": "Клиент прекращает попытки при ответах 400 и 403.",
            },
            "route": ["retry"],
            "points": [
                {
                    "id": "retry",
                    "kind": "decision",
                    "title": "Не повторять отказ в доступе",
                    "symbol": "should_retry",
                    "what": "Останавливаемся на 403.",
                    "why": "Повтор не изменит права.",
                    "focus": {"path": "logic.py", "start_line": 2, "end_line": 3},
                    "context_lines": [1, 4],
                    "links": [
                        {"target": "test", "label": "Что проверяет отказ"},
                        {"target": "helper", "label": "Откуда приходит статус"},
                    ],
                },
                {
                    "id": "helper",
                    "kind": "context",
                    "title": "Преобразовать статус",
                    "symbol": "number",
                    "what": "Статус становится числом.",
                    "focus": {"path": "helper.py", "start_line": 1, "end_line": 2},
                },
                {
                    "id": "test",
                    "kind": "test",
                    "title": "Не повторяем 403",
                    "symbol": "test_permission_denied",
                    "what": "Проверяем результат на 403.",
                    "focus": {"path": "test_retry.py", "start_line": 131, "end_line": 132},
                    "links": [{"target": "retry", "label": "Какое правило проверяется"}],
                },
            ],
        }
    )


@pytest.fixture
def trial_spec(repo, spec):
    domain = repo / "access.py"
    domain.write_text(
        'from enum import StrEnum\n\nclass AccessTemplateCode(StrEnum):\n    TRIAL = "trial"\n'
    )
    git_at(repo, "add", domain.name)
    git_at(repo, "commit", "-qm", "Define access template codes", "--", domain.name)
    (repo / "logic.py").write_text(
        "from access import AccessTemplateCode\n\ndef should_retry(template):\n"
        "    if template is AccessTemplateCode.TRIAL:\n"
        "        return False\n    return True\n"
    )
    spec.points[0].focus = Anchor(path="logic.py", start_line=4, end_line=5)
    spec.points[0].context_lines = (3, 6)
    spec.points[0].symbol_notes = [
        SymbolNote(
            symbol="AccessTemplateCode.TRIAL",
            meaning="`trial` — шаблон пробного доступа.",
            declaration=Anchor(path=domain.name, start_line=3, end_line=4),
        )
    ]
    return spec
