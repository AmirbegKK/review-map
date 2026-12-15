"""Commit reader state and discussion updates before notifying HTTP and MCP waiters."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import Future
from threading import Lock
from time import monotonic
from uuid import uuid4

from .snapshot import ReviewError

MAX_COMMENTS = 40


def acknowledged(draft: dict, message: dict) -> bool:
    return (
        draft["id"] == message["id"]
        and message["role"] == "user"
        and draft["text"].strip() == message["text"]
        and draft["kind"] == message["kind"]
        and draft["anchor"] == message["anchor"]
    )


class Discussion:
    def __init__(self, save: Callable[..., None]) -> None:
        self.save = save
        self.lock = Lock()
        self.terminal = Future()
        self.changed = Future()
        self.messages: list[dict] = []
        self.reader = {"revision": 0, "drafts": [], "position": None}

    def restore(self, messages: list[dict], reader: dict, result: dict | None) -> None:
        self.messages = messages
        if reader:
            self.reader = reader
        if result is not None:
            self.terminal.set_result(result)

    def checkpoint(self, state: dict) -> dict:
        with self.lock:
            if self.terminal.done():
                raise ReviewError("Ревью уже завершено.")
            # A delayed browser save must not recreate a successfully sent draft.
            state["drafts"] = [
                d for d in state["drafts"] if not any(acknowledged(d, m) for m in self.messages)
            ]
            if state != self.reader:
                if state["revision"] != self.reader["revision"] + 1:
                    raise ReviewError(
                        "Ревью изменилось в другой вкладке. Скопируйте текст и обновите страницу."
                    )
                self.save(reader=state)
                self.reader = state
            return {"revision": state["revision"]}

    def _append(self, message: dict) -> None:
        messages = [*self.messages, message]
        drafts = [d for d in self.reader["drafts"] if not acknowledged(d, message)]
        reader = {**self.reader, "drafts": drafts}
        self.save(messages=messages, reader=reader)
        self.messages, self.reader = messages, reader
        self._wake()

    def _wake(self) -> None:
        previous, self.changed = self.changed, Future()
        previous.set_result(None)

    def post(self, body: dict, context: dict) -> dict:
        with self.lock:
            for existing in self.messages:
                if existing["id"] == body["id"]:
                    if existing["role"] == "user" and all(
                        existing[k] == v for k, v in body.items()
                    ):
                        return existing
                    raise ReviewError("Это сообщение уже отправлено с другим содержимым.")
            if self.terminal.done():
                raise ReviewError("Ревью уже завершено.")
            if sum(m["role"] == "user" for m in self.messages) >= MAX_COMMENTS:
                raise ReviewError(f"В одном ревью можно отправить до {MAX_COMMENTS} комментариев.")
            thread = next(
                (m["thread_id"] for m in self.messages if m["anchor"] == body["anchor"]), body["id"]
            )
            message = {
                **body,
                **context,
                "thread_id": thread,
                "role": "user",
                "seq": len(self.messages) + 1,
            }
            self._append(message)
            return message

    def reply(self, message_id: str, text: str) -> dict:
        with self.lock:
            question = next(
                (m for m in self.messages if m["id"] == message_id and m["role"] == "user"), None
            )
            if question is None:
                raise ReviewError("Unknown reviewer message in this review.")
            for existing in self.messages:
                if existing.get("reply_to") == message_id:
                    if existing["text"] == text:
                        return existing
                    raise ReviewError("This message already has an answer.")
            if self.terminal.done():
                raise ReviewError("The reviewer has finished this review.")
            message = {
                "id": uuid4().hex,
                "thread_id": question["thread_id"],
                "role": "agent",
                "point_id": question["point_id"],
                "anchor": question["anchor"],
                "reply_to": message_id,
                "text": text,
                "seq": len(self.messages) + 1,
            }
            self._append(message)
            return message

    def finish(self, result: dict, revision: int | None = None) -> dict:
        with self.lock:
            if result["status"] not in {"cancelled", "paused"} and self.messages:
                result = {
                    **result,
                    "status": "feedback",
                    "comments": result["comments"]
                    + [m for m in self.messages if m["role"] == "user"],
                    "discussion": self.messages.copy(),
                }
            if self.terminal.done():
                if self.terminal.result() != result:
                    raise ReviewError("This review was already submitted.")
                return self.terminal.result()
            if revision is not None and revision != self.reader["revision"]:
                raise ReviewError("Ревью изменилось в другой вкладке. Обновите страницу.")
            if result["status"] != "paused":
                if self.reader["drafts"] and (result["status"] != "cancelled" or revision is None):
                    raise ReviewError("Сначала отправьте или удалите черновики.")
                reader = {**self.reader, "drafts": []}
                self.save(result=result, reader=reader)
                self.reader = reader
            self.terminal.set_result(result)
            self._wake()
            return result

    def _check_cursor(self, after: int) -> None:
        if not 0 <= after <= len(self.messages):
            raise ReviewError("Unknown cursor in this review.")

    def read(self, after: int = 0, hold: bool = False, *, with_reader: bool = False) -> dict:
        with self.lock:
            self._check_cursor(after)
            future = (
                self.changed
                if hold and after == len(self.messages) and not self.terminal.done()
                else None
            )
        if future is not None:
            try:
                future.result(timeout=15)
            except TimeoutError:
                pass
        with self.lock:
            return {
                "messages": self.messages[after:],
                "cursor": len(self.messages),
                "finished": self.terminal.done(),
                **({"reader": self.reader} if with_reader else {}),
            }

    async def wait(self, rid: str, sid: str, timeout: float, after: int | None) -> dict:
        deadline = monotonic() + timeout
        while True:
            with self.lock:
                if self.terminal.done():
                    return self.terminal.result()
                future = self.terminal
                if after is not None:
                    self._check_cursor(after)
                    answered = {m.get("reply_to") for m in self.messages}
                    new = [
                        m
                        for m in self.messages[after:]
                        if m["role"] == "user" and m["id"] not in answered
                    ]
                    if new:
                        return {
                            "status": "messages",
                            "review_id": rid,
                            "snapshot_id": sid,
                            "messages": new,
                            "cursor": len(self.messages),
                        }
                    future = self.changed
            try:
                await asyncio.wait_for(
                    asyncio.shield(asyncio.wrap_future(future)), deadline - monotonic()
                )
            except TimeoutError:
                pending = {"status": "pending", "review_id": rid}
                if after is not None:
                    pending["cursor"] = after
                return pending
