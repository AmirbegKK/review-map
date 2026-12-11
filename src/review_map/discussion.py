"""An in-memory review conversation shared by HTTP request threads and the MCP event loop."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from threading import Lock
from time import monotonic
from uuid import uuid4

from .snapshot import ReviewError


class Discussion:
    def __init__(self) -> None:
        self.lock = Lock()
        self.terminal = Future()
        self.changed = Future()
        self.messages: list[dict] = []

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
            if sum(m["role"] == "user" for m in self.messages) >= 40:
                raise ReviewError("В одном ревью можно отправить до 40 комментариев.")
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
            self.messages.append(message)
            self._wake()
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
            self.messages.append(message)
            self._wake()
            return message

    def finish(self, result: dict) -> dict:
        with self.lock:
            if result["status"] != "cancelled" and self.messages:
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
            self.terminal.set_result(result)
            self._wake()
            return result

    def _check_cursor(self, after: int) -> None:
        if not 0 <= after <= len(self.messages):
            raise ReviewError("Unknown cursor in this review.")

    def read(self, after: int = 0, hold: bool = False) -> dict:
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
                    new = [m for m in self.messages[after:] if m["role"] == "user"]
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
