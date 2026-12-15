"""Standalone preview and a local MCP stdio entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import webbrowser
from pathlib import Path
from typing import Annotated, Any, Literal

from mcp.server.fastmcp import FastMCP
from pydantic import Field

from .authoring import load_review, prepare, validate
from .integrity import Digest
from .review import AuthoredMap, MapSpec, Review, SnapshotID, Store
from .snapshot import Git, ReviewError, Snapshot
from .storage import History
from .web import LocalWeb


def make_mcp(git: Git, store: Store, web: LocalWeb, browser: bool) -> FastMCP:
    mcp = FastMCP(
        "review-map",
        instructions=(
            "Open decision-first review for code you just wrote when the user asks for review. "
            "Start by explaining why the change was needed and the concrete outcome in plain language. "
            "Prepare a snapshot. Read code via read_review_source, not the current workspace. "
            "Author one point per behavior decision, not per file. Use create_review_map with "
            "the prepared sha256 for new drafts. Use open_review_map only for saved JSON maps. "
            "To continue a previous review use list_reviews and resume_review instead. "
            "Use point.symbol_notes to explain domain types, enum values and the constants or "
            "lookup tables that determine behavior, with declarations from the snapshot. "
            "Link supporting functions and tests by exact ranges; keep them out of the main route. "
            "Say why you chose a behavior, not just what the code does; leave unknown intent unset. "
            "Present the URL immediately. After creating or opening a map, delegate the returned "
            "independent_review job to a separate read-only background agent using the host's "
            "native subagent facility. Pass it the whole job privately. Do not review your own "
            "map in its place or wait for the audit before presenting the map. If background "
            "delegation is unavailable, say so and leave the check unstarted. "
            "Wait for inline messages using wait_review_feedback(after=0). "
            "Answer each message with reply_to_comment in the SAME browser thread, and wait again "
            "with the returned cursor until the reviewer finishes or pauses. "
            "A pending wait is not completion. Report independent findings from check separately "
            "from the reader's requests, highest priority first. State gaps in coverage. "
            "Only retry a check when asked, on the same saved snapshot."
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
    async def read_review_source(
        snapshot_id: SnapshotID,
        path: Annotated[str, Field(min_length=1, max_length=1024)],
        side: Literal["old", "new"] = "new",
        start_line: Annotated[int, Field(ge=1)] = 1,
        end_line: Annotated[int, Field(ge=1)] | None = None,
    ) -> dict[str, Any]:
        """Read 1–200 inclusive lines from prepare_review, including unchanged Git files.

        Omit end_line for up to 200 lines. Use old for deletions. After a restart a resumed
        review includes the changes and unchanged files cited by the map. No working files are read.
        """
        snapshot = store.snapshot(snapshot_id)
        source = await asyncio.to_thread(snapshot.source, path, side)
        lines = source.lines
        end = end_line if end_line is not None else min(len(lines), start_line + 199)
        if not (start_line <= end <= len(lines) and end - start_line < 200):
            raise ReviewError(f"Expected 1–200 existing lines of {path} ({len(lines)} lines).")
        return {
            "snapshot_id": snapshot.id,
            "path": path,
            "side": side,
            "start_line": start_line,
            "end_line": end,
            "total_lines": len(lines),
            "lines": lines[start_line - 1 : end],
        }

    @mcp.tool()
    async def create_review_map(
        snapshot_id: SnapshotID, draft: AuthoredMap, expected_sha256: Digest
    ) -> dict[str, Any]:
        """Bind a new draft to the prepared snapshot and open its loopback review UI.

        Pass expected_sha256 from prepare_review after checking the frozen
        sources. Save the returned version and binding alongside the authored fields for reuse.
        Never rebind a saved map; use open_review_map instead.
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
        review = await asyncio.to_thread(
            store.open,
            snapshot_id,
            MapSpec(**draft.model_dump()),
            live=True,
            expected_sha256=expected_sha256,
        )
        return await present(review)

    @mcp.tool()
    async def open_review_map(snapshot_id: SnapshotID, map: MapSpec) -> dict[str, Any]:
        """Reopen an existing map unchanged, returning a review ID and browser URL.

        Prepare its saved Git range first. A mismatched binding is an error. Old maps without
        a binding open as unverified, with a visible warning. Use create_review_map for drafts.
        """
        return await present(await asyncio.to_thread(store.open, snapshot_id, map, live=True))

    @mcp.tool()
    def list_reviews() -> dict[str, Any]:
        """List saved reviews of this checkout. Only open reviews can accept new messages."""
        return {"reviews": store.history.list(git.root) if store.history else []}

    @mcp.tool()
    async def resume_review(review_id: SnapshotID) -> dict[str, Any]:
        """Continue a saved review on its original sources, even after local edits.

        Share the new URL. Delegate only if an independent_review job is returned.
        For active reviews wait with after=0 to pick up unanswered comments.
        Finished reviews are read-only.
        """
        review = await asyncio.to_thread(store.resume, review_id, live=True, repo=git.root)
        return {**await present(review), "discussion": review.discussion.read()}

    async def present(review: Review) -> dict[str, Any]:
        url = web.url(review.id)
        if browser:
            await asyncio.to_thread(launch_browser, url)
        response = {
            "review_id": review.id,
            "url": url,
            "snapshot_id": review.snapshot.id,
            "finished": review.result.done(),
            "status": review.binding_status,
            "version": review.spec.version,
            "binding": review.spec.binding.model_dump() if review.spec.binding else None,
            "check": review.check.read(author=True),
        }
        if job := web.check_job(review):
            response["independent_review"] = job
        return response

    def find_review(review_id: str) -> Review:
        review = store.find(review_id)
        if review is None:
            raise ReviewError("Unknown review. Open or resume it first in this worktree.")
        return review

    @mcp.tool()
    def get_review_check(review_id: SnapshotID) -> dict[str, Any]:
        """Read the independent report and coverage without consuming messages or finishing.

        Use read_review_source with the returned snapshot_id and finding anchors for code.
        """
        review = find_review(review_id)
        return {
            "review_id": review.id,
            "snapshot_id": review.snapshot.id,
            "check": review.check.read(author=True),
        }

    @mcp.tool()
    def retry_review_check(review_id: SnapshotID) -> dict[str, Any]:
        """On request, retry an independent check of the SAME snapshot of an open review.

        Delegate the returned independent_review privately to a new background reviewer.
        For revised code, prepare a new comparison instead.
        """
        review = find_review(review_id)
        return {
            "review_id": review.id,
            "snapshot_id": review.snapshot.id,
            "independent_review": web.check_job(review, retry=True),
        }

    @mcp.tool()
    async def wait_review_feedback(
        review_id: SnapshotID,
        timeout_seconds: Annotated[int, Field(ge=1, le=1800)] = 900,
        after: Annotated[int, Field(ge=0)] | None = None,
    ) -> dict[str, Any]:
        """Wait for browser feedback and return its exact point and source anchors.

        Pass after=0 for live discussion, then the last returned cursor. On status=messages,
        answer each new reviewer message using reply_to_comment. Continue until done, feedback,
        paused or cancelled. A pending wait can be repeated. Omitting after waits for the final batch.
        The final check is independent evidence, not user feedback or permission to edit.
        """
        return await find_review(review_id).wait(timeout_seconds, after)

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
    capture = commands.add_parser("prepare", help="export frozen sources for authoring")
    check = commands.add_parser("validate", help="check a map without starting the browser")
    listing = commands.add_parser("list", help="list saved reviews, most recently updated first")
    listing.add_argument("--repo", type=Path, help="filter by checkout root")
    resume = commands.add_parser("resume", help="continue on the original saved snapshot")
    delete = commands.add_parser("delete", help="delete a review and its local source copies")
    for cmd in (resume, delete):
        cmd.add_argument("id", help="review ID returned by list")
    for cmd in (serve, show, capture, check):
        cmd.add_argument("--repo", type=Path, default=Path.cwd(), help="Git checkout or worktree")
    for cmd in (serve, show, resume):
        cmd.add_argument("--no-browser", action="store_true", help="only return or print the URL")
    for cmd in (show, capture, check):
        cmd.add_argument("--base", help="base commit (default: saved range or HEAD)")
        cmd.add_argument("--target", help="target commit instead of the worktree")
    for cmd in (show, check):
        cmd.add_argument("--map", type=Path, required=True)
    capture.add_argument(
        "--output", type=Path, required=True, help="new directory outside the repo"
    )
    check.add_argument("--prepared", type=Path, help="bind a draft to these prepared sources")
    check.add_argument("--output", type=Path, help="save a verified map to a new file")
    args = parser.parse_args()
    try:
        if args.command == "list":
            items = History().list(args.repo.resolve() if args.repo else None)
            print(json.dumps(items, ensure_ascii=False, indent=2))
            return
        if args.command == "delete":
            History().delete(args.id)
            print(json.dumps({"deleted": args.id}))
            return
        if args.command != "resume":
            git = Git(args.repo)
        if args.command == "prepare":
            snapshot = Snapshot.capture(
                git, args.base if args.base is not None else "HEAD", args.target
            )
            print(json.dumps(prepare(snapshot, args.output), ensure_ascii=False))
            return
        if args.command in {"show", "validate"}:
            review = load_review(
                git, args.map, args.base, args.target, getattr(args, "prepared", None)
            )
            if args.command == "validate":
                print(json.dumps(validate(review, args.output), ensure_ascii=False))
                return
        store = Store(History(checkout=git.root if args.command != "resume" else None))
        if args.command == "show":
            store.register(review)
        elif args.command == "resume":
            review = store.resume(args.id)
        web = LocalWeb(store)
        web.start()
        try:
            if args.command == "serve":
                make_mcp(git, store, web, not args.no_browser).run(transport="stdio")
            else:
                archived = review.result.done()
                url = web.url(review.id)
                print(url, flush=True)
                if not args.no_browser:
                    launch_browser(url)
                if archived:
                    review.viewer_closed.wait()
                print(json.dumps(review.result.result(), ensure_ascii=False, indent=2), flush=True)
        finally:
            web.close()
            store.close()
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except (ReviewError, ValueError, OSError) as exc:
        print(f"review-map: {exc}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
