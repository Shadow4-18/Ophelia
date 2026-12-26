"""Dec 26: he asked for three game pitches four times. She wrote them each
time; two filters threw them away, and she told him he already had them."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from ophelia.channels.proactive_filter import is_empty_reply, is_outreach_junk
from ophelia.mind.follow_through import claimed_delivery, phantom_note

PITCHES = (
    "Séance Hall. You're in a dark room with something that can hear your heart. Holding "
    "still slows your pulse; running spikes it. Light a candle to lure it away.\n\n"
    "The Bell Cartographer. A bell rings, you mark where, and the map fills in. Look at it "
    "again when the last one fades.\n\n"
    "The Lit Window. A pattern of lit windows appears for a heartbeat, then goes dark. You "
    "tap the windows back in order. Here's the shot at the end: the whole street lit up, "
    "and one more photo for the wall. Another one unlocks each night, so there's always a "
    "reason to come back.")


def test_written_pitches_are_not_a_missing_picture():
    for asked in ("we want to make out the entire plan. Hit me with your ideas",
                  "I didnt get them"):
        assert claimed_delivery(PITCHES, asked) == ""
    # Asked for a picture, or a short claim: still caught.
    assert claimed_delivery("Here's the pic. " + "x " * 300, "send me a pic")
    assert claimed_delivery("Here you go", "I didnt get them")
    assert "NOT seen" in phantom_note("Here you go")


def test_wording_never_empties_an_answer():
    for text in (PITCHES, "I'm holding still for you.", "It went through.", "All done."):
        assert not is_empty_reply(text)
    for text in ("", "  ", "SKIP", "(no response)", "[consciousness] (no response)",
                 '{"internal_thought": "x", "action": "silent"}'):
        assert is_empty_reply(text)
    assert not is_outreach_junk(PITCHES)
    assert is_outreach_junk("Holding still. No owner engagement.")


@pytest.mark.parametrize("autonomous", [True, False])
async def test_thinking_out_loud_on_her_own_time_stays_private(autonomous):
    from types import SimpleNamespace

    from ophelia.core.agent_loop import _AUTONOMOUS, AgentLoop

    agent = AgentLoop.__new__(AgentLoop)
    sender = AsyncMock()
    agent.tools = SimpleNamespace(_message_sender=sender, proactive_sender=None)
    tok = _AUTONOMOUS.set(autonomous)
    try:
        await agent._deliver_mid_turn_preamble("One line to him is the honest move.")
    finally:
        _AUTONOMOUS.reset(tok)
    assert sender.await_count == (0 if autonomous else 1)


def test_more_parts_than_bubbles_loses_nothing():
    from ophelia.channels.message_split import split_messages

    out = split_messages("[[break]]".join(f"part {i}" for i in range(10)))
    assert len(out) == 6 and all(f"part {i}" in "\n".join(out) for i in range(10))
