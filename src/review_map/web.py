"""Ephemeral loopback HTTP server; stdio remains reserved for MCP."""

from __future__ import annotations

import json
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from pydantic import ValidationError

from .anchors import Anchor
from .checks import CheckReport, excerpt
from .review import Checkpoint, LineMessage, Store, Submission
from .snapshot import ReviewError

ASSETS = {
    "": ("index.html", "text/html"),
    "app.js": ("app.js", "text/javascript"),
    "annotations.js": ("annotations.js", "text/javascript"),
    "reader.js": ("reader.js", "text/javascript"),
    "checks.js": ("checks.js", "text/javascript"),
    "style.css": ("style.css", "text/css"),
}


class LocalWeb(ThreadingHTTPServer):
    def __init__(self, store: Store):
        super().__init__(("127.0.0.1", 0), Handler)
        self.store = store
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"

    def start(self) -> None:
        self.thread = Thread(target=self.serve_forever, daemon=True, name="review-map-web")
        self.thread.start()

    def close(self) -> None:
        self.shutdown()
        self.server_close()
        self.thread.join()

    def url(self, rid: str) -> str:
        review = self.store.find(rid)
        if review is None:
            raise ReviewError("Unknown review.")
        return f"{self.origin}/r/{review.access}/"


class Handler(BaseHTTPRequestHandler):
    server: LocalWeb

    def setup(self) -> None:
        self.request.settimeout(10)
        super().setup()

    def log_message(self, *_args) -> None:
        # Do not put paths, the session capability or request bodies in logs.
        return

    def write(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
            "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        self.wfile.write(body)

    def json(self, status: int, payload: dict) -> None:
        self.write(status, json.dumps(payload, ensure_ascii=True).encode(), "application/json")

    def do_GET(self) -> None:
        self.route()

    def do_POST(self) -> None:
        self.route()

    def route(self) -> None:
        if self.headers.get("Host") != self.server.host:
            self.json(403, {"error": "Invalid host."})
            return
        try:
            url = urlsplit(self.path)
            prefix, namespace, token, endpoint = url.path.split("/", 3)
        except ValueError:
            self.json(404, {"error": "Review not found; open it again from OpenCode."})
            return
        review = None
        if prefix == "" and namespace == "r":
            # A paused session can only acknowledge a retry of the same submission.
            receipt = self.command == "POST" and endpoint == "api/submit"
            review = self.server.store.by_access(token, receipt=receipt)
        if review is None:
            self.json(404, {"error": "Review not found; open it again from OpenCode."})
            return
        worker_request = (self.command, endpoint) in {("GET", "api/source"), ("POST", "api/check")}
        origin = self.headers.get("Origin")
        if worker_request:
            key = self.headers.get("X-Review-Key", "").encode()
            if origin not in {None, self.server.origin} or not compare_digest(
                key, review.check.worker_key.encode()
            ):
                self.json(403, {"error": "Independent reviewer access required."})
                return
        elif self.command == "POST" and origin != self.server.origin:
            self.json(403, {"error": "Invalid origin."})
            return
        try:
            query = parse_qs(url.query, max_num_fields=8)
            if self.command == "GET":
                if endpoint in ASSETS:
                    filename, mime = ASSETS[endpoint]
                    self.write(
                        200, files("review_map").joinpath("static", filename).read_bytes(), mime
                    )
                elif endpoint == "api/map":
                    self.json(200, review.as_dict())
                elif endpoint == "api/check-input":
                    self.json(200, review.reading_material())
                elif endpoint == "api/source":
                    anchor = Anchor.model_validate({k: v[0] for k, v in query.items()})
                    lines = excerpt(review.snapshot, anchor, limit=200)
                    self.json(200, {"start": anchor.start_line, "lines": lines})
                elif endpoint == "api/check":
                    self.json(200, review.check.read())
                elif endpoint == "api/detail":
                    self.json(200, review.detail(query["point"][0], query["view"][0]))
                elif endpoint == "api/diff":
                    self.json(200, review.diff(query["path"][0], full=query.get("full") == ["1"]))
                elif endpoint == "api/discussion":
                    self.json(
                        200,
                        review.discussion.read(
                            int(query.get("after", ["0"])[0]), query.get("wait") == ["1"]
                        ),
                    )
                else:
                    self.json(404, {"error": "Unknown endpoint."})
            elif endpoint in {"api/submit", "api/messages", "api/check", "api/reader", "api/close"}:
                if self.headers.get_content_type() != "application/json":
                    self.json(415, {"error": "Expected JSON."})
                    return
                length = int(self.headers.get("Content-Length", "0"))
                limit = 2 * 1024 * 1024 if endpoint == "api/reader" else 512 * 1024
                if not 1 <= length <= limit:
                    self.json(413, {"error": "Invalid submission size."})
                    return
                body = self.rfile.read(length)
                if endpoint == "api/check":
                    report = CheckReport.model_validate_json(body)
                    self.json(200, review.check.publish(report, review.snapshot, review.points))
                elif endpoint == "api/messages":
                    self.json(
                        200, {"message": review.post_message(LineMessage.model_validate_json(body))}
                    )
                elif endpoint == "api/reader":
                    self.json(200, review.checkpoint(Checkpoint.model_validate_json(body)))
                elif endpoint == "api/close":
                    if not review.result.done():
                        raise ReviewError("Ревью ещё открыто.")
                    self.json(200, {"closed": True})
                    review.viewer_closed.set()
                else:
                    self.json(200, review.submit(Submission.model_validate_json(body)))
            else:
                self.json(404, {"error": "Unknown endpoint."})
        except (BrokenPipeError, ConnectionResetError):
            return  # A browser left while waiting for a discussion update.
        except (ValidationError, KeyError, ValueError) as exc:
            message = str(exc) if isinstance(exc, ReviewError) else "Invalid review request."
            self.json(400, {"error": message})
