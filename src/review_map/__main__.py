"""Standalone preview and a local MCP stdio entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import webbrowser
from pathlib import Path
from typing import Annotated, Any

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from .checks import REVIEW_TASK
from .review import AuthoredMap, MapSpec, SnapshotID, Store
from .snapshot import Git, ReviewError, Snapshot
from .web import LocalWeb


def make_mcp(git: Git, store: Store, web: LocalWeb, browser: bool) -> FastMCP:
    mcp = FastMCP(
        "review-map",
        instructions=(
            "Open decision-first review for code you just wrote when the user asks for review. "
            "Start by explaining why the change was needed and the concrete outcome in plain language. "
            "Prepare a snapshot, then author a map with one point per behavior decision, not per file. "
            "Use point.symbol_notes to explain domain types, enum values and the constants or "
            "lookup tables that determine behavior, with declarations from the snapshot. "
            "Link supporting functions and tests by exact ranges; keep them out of the main route. "
            "Say why you chose a behavior, not just what the code does; leave unknown intent unset. "
            "Present the URL immediately. On open_review_map, delegate the returned "
            "independent_review job to a separate read-only background agent using the host's "
            "native subagent facility. Pass it the whole job privately. Do not review your own "
            "map in its place or wait for the audit before presenting the map. If background "
            "delegation is unavailable, say so and leave the check unstarted. "
            "Wait for inline messages using wait_review_feedback(after=0). "
            "Answer each message with reply_to_comment in the SAME browser thread, and wait again "
            "with the returned cursor until the reviewer finishes. A pending wait is not completion."
        ),
    )

    @mcp.tool()
    async def prepare_review(
        base: Annotated[str, Field(min_length=1, max_length=256)] = "HEAD",
        target: Annotated[str, Field(min_length=1, max_length=256)] | None = None,
    ) -> dict[str, Any]:
        """Capture a read-only Git comparison in this server's worktree.

        Omit target for staged/unstaged changes and non-ignored new files as seen in the worktree.
        Provide a target commit for historical review. For changes including branch commits,
        pass the already resolved merge-base commit as base. Default base HEAD is uncommitted work.
        """
        snapshot = await asyncio.to_thread(Snapshot.capture, git, base, target)
        store.add_snapshot(snapshot)
        return snapshot.summary()

    @mcp.tool()
    async def open_review_map(snapshot_id: SnapshotID, map: AuthoredMap) -> dict[str, Any]:
        """Open a loopback review UI, returning immediately with a review ID and browser URL.

        Describe the overall problem and outcome in 1–2 sentences each, in the reviewer's language.
        For a refactor, name the maintenance problem rather than claiming a user-facing fix.
        Use the exact sources captured by prepare_review. Supply 1–25 focus lines per point,
        decision-only route order, concise what/why, and labeled links to context and test points.
        A decision's test links appear inline: use the link label for the input or condition
        and the test point's `what` for the expected behavior. Include the actual assertion in
        its focus range. Describe expectations without implying that the tests were executed.
        For each focus, including tests, check which constants or lookup tables supply the
        values used here. If a table determines behavior, explain the table as well as the key:
        what entry is selected and which value this code reads. Add these and other unfamiliar
        domain symbols to symbol_notes with the spelling used in code and their meaning here.
        Cite the defining lines and relevant values (up to 50 lines), even in unchanged files.
        The server reads only those excerpts from the snapshot; it does not discover symbols.
        For an external definition omit the anchor rather than guessing.
        Do not send a point per changed file or invent rationale.
        """
        review = await asyncio.to_thread(store.open, snapshot_id, map, live=True)
        url = web.url(review.id)
        if browser:
            await asyncio.to_thread(launch_browser, url)
        return {
            "review_id": review.id,
            "url": url,
            "snapshot_id": snapshot_id,
            "independent_review": {
                "dispatch": "Start a separate background reviewer now; give it this job.",
                "task": REVIEW_TASK,
                "map_url": url + "api/check-input",
                "diff_url": url + "api/diff",
                "source_url": url + "api/source",
                "report_url": url + "api/check",
                "worker_key": review.check.worker_key,
            },
        }

    @mcp.tool()
    async def wait_review_feedback(
        review_id: SnapshotID,
        timeout_seconds: Annotated[int, Field(ge=1, le=1800)] = 900,
        after: Annotated[int, Field(ge=0)] | None = None,
    ) -> dict[str, Any]:
        """Wait for browser feedback and return its exact point and source anchors.

        Pass after=0 for live discussion, then the last returned cursor. On status=messages,
        answer each new reviewer message using reply_to_comment. Continue until done, feedback
        or cancelled. A pending wait can be repeated. Omitting after waits for the final batch.
        """
        review = store.find(review_id)
        if review is None:
            raise ReviewError("Unknown review. Open a map first in this worktree.")
        return await review.wait(timeout_seconds, after)

    @mcp.tool()
    def reply_to_comment(
        review_id: SnapshotID,
        message_id: SnapshotID,
        text: Annotated[str, Field(min_length=1, max_length=4000)],
    ) -> dict[str, Any]:
        """Send the author's response directly underneath this reviewer's source lines."""
        review = store.find(review_id)
        if not review or not text.strip():
            raise ReviewError("A known review and nonempty answer are required.")
        reply = review.discussion.reply(message_id, text.strip())
        return {"status": "replied", "thread_id": reply["thread_id"], "message_id": reply["id"]}

    return mcp


def launch_browser(url: str) -> None:
    try:
        webbrowser.open(url, new=2)
    except (OSError, webbrowser.Error):
        # The returned or printed link is the fallback.
        pass


def main() -> None:
    parser = argparse.ArgumentParser(prog="review-map", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="run the MCP stdio server")
    show = commands.add_parser("show", help="preview a JSON map without an MCP client")
    for cmd in (serve, show):
        cmd.add_argument("--repo", type=Path, default=Path.cwd(), help="Git checkout or worktree")
        cmd.add_argument("--no-browser", action="store_true", help="only return or print the URL")
    show.add_argument("--base", default="HEAD")
    show.add_argument("--target")
    show.add_argument("--map", type=Path, required=True)
    args = parser.parse_args()
    try:
        git = Git(args.repo)
        store = Store()
        if args.command == "show":
            spec = MapSpec.model_validate_json(args.map.read_bytes())
            snapshot = Snapshot.capture(git, args.base, args.target)
            store.add_snapshot(snapshot)
            review = store.open(snapshot.id, spec)
        web = LocalWeb(store)
        web.start()
        try:
            if args.command == "serve":
                make_mcp(git, store, web, not args.no_browser).run(transport="stdio")
            else:
                url = web.url(review.id)
                print(url, flush=True)
                if not args.no_browser:
                    launch_browser(url)
                print(json.dumps(review.result.result(), ensure_ascii=False, indent=2), flush=True)
        finally:
            web.close()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (ReviewError, ValueError, OSError) as exc:
        print(f"review-map: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
