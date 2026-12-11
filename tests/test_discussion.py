import asyncio
from uuid import uuid4

import pytest

from review_map.review import LineMessage, Review, Submission
from review_map.snapshot import Git, ReviewError, Snapshot


def note(path="logic.py", side="old", start=2, end=2, point="retry", text="Почему это условие?"):
    return LineMessage(
        id=uuid4().hex,
        kind="question",
        text=text,
        point_id=point,
        anchor={"path": path, "side": side, "start_line": start, "end_line": end},
    )


def test_live_roundtrip_survives_timeout_retry_and_finish(repo, spec):
    review = Review(Snapshot.capture(Git(repo), "HEAD"), spec, live=True)
    first = note()

    async def talk():
        assert (await review.wait(0.01, after=0))["status"] == "pending"
        waiting = asyncio.create_task(review.wait(1, after=0))
        await asyncio.to_thread(review.post_message, first)
        message = (await waiting)["messages"][0]
        assert message["excerpt"].strip() == "if status == 400:"
        assert review.post_message(first) == message
        assert review.discussion.read()["cursor"] == 1
        answer = review.discussion.reply(first.id, "Раньше 403 повторялся.")
        assert review.discussion.reply(first.id, answer["text"]) == answer
        assert review.discussion.read(1)["messages"] == [answer]
        assert not review.result.done()
        second = note(text="А что с 429?")
        review.post_message(second)
        incoming = await review.wait(1, after=1)
        assert [m["id"] for m in incoming["messages"]] == [second.id]
        assert incoming["messages"][0]["thread_id"] == answer["thread_id"]
        final = review.submit(Submission(outcome="done"))
        assert (await review.wait(1)) == (await review.wait(1, after=3)) == final
        assert [m["anchor"] for m in final["comments"]] == [
            first.anchor.model_dump(exclude_none=True)
        ] * 2
        assert final["discussion"][1]["reply_to"] == first.id
        with pytest.raises(ReviewError, match="finished"):
            review.discussion.reply(second.id, "Late")

    asyncio.run(talk())


def test_validate_anchor_in_its_own_snapshot_side(repo, spec):
    review = Review(Snapshot.capture(Git(repo), "HEAD"), spec)
    for invalid in [
        note(start=3, end=2),
        note(end=28),
        note(path="helper.py"),
        note(path="test_retry.py", side="old", point="test"),
        note(path="../missing", point=None),
    ]:
        with pytest.raises(ReviewError):
            review.post_message(invalid)
    # Inventory files outside the author's map still have real line anchors.
    msg = review.post_message(note(path="obsolete.py", point=None, start=1, end=1))
    assert msg["point_id"] is None and msg["excerpt"] == "LEGACY = True"
    assert review.discussion.read()["cursor"] == 1


def test_column_offsets_identify_the_exact_immutable_expression(repo, spec):
    (repo / "logic.py").write_text('def rule():\n    return "👍" if enabled else ""\n')
    spec.points[0].focus.end_line = 2
    spec.points[0].context_lines = (1, 2)
    review = Review(Snapshot.capture(Git(repo), "HEAD"), spec)
    msg = note(side="new")
    msg.anchor.columns = (18, 25)
    assert review.post_message(msg)["selection"] == "enabled"
    msg.anchor.columns = (25, 400)
    with pytest.raises(ReviewError, match="Выделение"):
        review.post_message(msg)
