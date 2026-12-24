"""Three things from the Dec 24 log: a solo picture that gained a man, a
"nothing to say" that was said, and "I need more" answered with talk only."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from ophelia.mind import invitations
from ophelia.mind.ambient_commentary import AmbientCommentaryLoop
from ophelia.providers.civitai.loras import concepts_in


def _q(prompt):
    return [q for q, _, _ in concepts_in(prompt)]


@pytest.mark.parametrize("prompt", [
    "1girl, solo, nude, sitting on the floor with her back against the wall",
    "gothic woman, nude, leaning against a wall",
    "1girl, solo, cowgirl hat, leaning against the wall",
])
def test_a_wall_alone_adds_no_partner_pose(prompt):
    assert _q(prompt) == []


def test_couple_poses_still_found():
    assert _q("1boy, 1girl, sex, against the wall") == ["standing sex"]
    assert _q("1girl, mating press") == ["mating press"]
    assert _q("missionary") == ["missionary"]


def _glance(tmp_path, reply):
    sent = []

    class Agent:
        def autonomous(self):
            import contextlib
            return contextlib.nullcontext()

        async def run_turn(self, *a, **k):
            return reply

        async def record_spoken(self, *a, **k):
            pass

    async def notify(text):
        sent.append(text)

    async def explore(_):
        return "a chat app with several messages on the screen"

    loop = AmbientCommentaryLoop.__new__(AmbientCommentaryLoop)
    from collections import deque
    loop.settings = SimpleNamespace(primary_user_channel=lambda: "telegram:1",
                                    data_dir=tmp_path)
    loop.vision = SimpleNamespace(explore_cycle=explore, android=None)
    loop.agent = Agent()
    loop.life = SimpleNamespace(to_context_block=lambda: "")
    loop.governor = SimpleNamespace(allow_outreach=lambda: (True, ""),
                                    record_outreach=lambda *a: None)
    loop.notify = notify
    loop._recent = deque(maxlen=8)
    loop._screen_state = ""
    loop._last_at = 0
    asyncio.run(loop._maybe_comment())
    return sent


@pytest.mark.parametrize("reply", ["Nothing there worth saying. Letting it go.",
                                   "Still that board. Letting it go."])
def test_nothing_to_say_is_not_said(tmp_path, reply):
    assert _glance(tmp_path, reply) == []


def test_a_real_remark_is_still_sent(tmp_path):
    assert _glance(tmp_path, "That podcast again? Marry it.") == ["That podcast again? Marry it."]


def test_more_brings_the_next_round_forward(tmp_path):
    s = SimpleNamespace(data_dir=tmp_path)
    invitations.note_owner_message(s, "keep them coming", now=1000)
    invitations.settle(s, acted=True, now=1100)
    invitations.note_owner_message(s, "I need more", now=1110)
    assert invitations.due(s, now=1130)
    assert invitations.load(s)["words"] == "keep them coming"


@pytest.mark.parametrize("text", ["I need more sleep", "that's more like it"])
def test_other_more_doesnt(tmp_path, text):
    s = SimpleNamespace(data_dir=tmp_path)
    invitations.note_owner_message(s, "keep them coming", now=1000)
    invitations.note_owner_message(s, text, now=1010)
    assert not invitations.due(s, now=1030)


def test_more_alone_starts_nothing(tmp_path):
    s = SimpleNamespace(data_dir=tmp_path)
    assert invitations.note_owner_message(s, "I need more", now=1000) is None
    assert invitations.load(s) is None
