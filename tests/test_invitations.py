"""Standing invitations: 'keep surprising me as long as you want' keeps
her going on her own between his messages, until stop / done / timeout."""

from __future__ import annotations

import random
from types import SimpleNamespace

import pytest

from ophelia.mind import invitations as inv


@pytest.fixture
def s(tmp_path):
    return SimpleNamespace(data_dir=str(tmp_path))


@pytest.mark.parametrize("text", [
    "Anyways continuing surprising me for as long as you want, im loving every second of it",
    "Dint stop at only two, have fun",
    "Keep surprising with with whatever you desire",
    "keep going",
    "I want many. No limits, wanting is allowed",
])
def test_go_aheads_start_one(s, text):
    assert inv.note_owner_message(s, text, now=0) == "started"
    assert inv.active(s, now=1)


@pytest.mark.parametrize("text", ["Fuck~ that one is a real turn on", "what's the weather",
                                  "Skip grok for all nsfw images"])
def test_ordinary_messages_dont(s, text):
    assert inv.note_owner_message(s, text, now=0) is None
    assert inv.active(s, now=1) is None


def test_waits_for_quiet_then_paces(s):
    inv.note_owner_message(s, "keep going as long as you want", now=0)
    assert inv.due(s, now=30) is None  # he just wrote
    assert inv.due(s, now=61)
    inv.settle(s, acted=True, now=61, rng=random.Random(0))
    assert inv.due(s, now=100) is None  # not every tick
    assert inv.due(s, now=61 + inv.PACE_S[1] + 1)["rounds"] == 1


def test_his_messages_push_it_back_without_ending_it(s):
    inv.note_owner_message(s, "keep going", now=0)
    inv.note_owner_message(s, "Fuck~ that one is a real turn on", now=100)
    assert inv.due(s, now=130) is None and inv.due(s, now=161)


@pytest.mark.parametrize("text", ["stop", "ok stop", "that's enough", "goodnight"])
def test_stop_ends_it(s, text):
    inv.note_owner_message(s, "keep going", now=0)
    assert inv.note_owner_message(s, text, now=10) == "stopped"
    assert inv.active(s, now=11) is None


def test_ends_after_declines_rounds_or_time(s):
    inv.note_owner_message(s, "keep going", now=0)
    for i in range(inv.MAX_DECLINES):
        inv.settle(s, acted=False, now=100 + i)
    assert inv.active(s, now=200) is None

    inv.note_owner_message(s, "keep going", now=0)
    assert inv.active(s, now=inv.LIFETIME_S + 1) is None


def test_she_can_call_it(s):
    inv.note_owner_message(s, "keep going", now=0)
    inv.settle(s, acted=True, said="That's all from me tonight, I'm done.", now=100)
    assert inv.active(s, now=101) is None


def test_block_names_his_words(s):
    inv.note_owner_message(s, "keep surprising me", now=0)
    text = inv.block(inv.active(s, now=1))
    assert "keep surprising me" in text and "action=act" in text


@pytest.mark.asyncio
async def test_due_invitation_gets_past_quiet_and_director(s, monkeypatch):
    from unittest.mock import AsyncMock, MagicMock

    from ophelia.mind.consciousness import ConsciousnessLoop, _TickState

    c = ConsciousnessLoop.__new__(ConsciousnessLoop)
    c.settings = s
    director = MagicMock()
    director.available.return_value = True
    director.decide = AsyncMock()  # would defer; must not even be asked
    c.director = director
    inv.note_owner_message(s, "keep going as long as you want", now=0)
    monkeypatch.setattr(inv.time, "time", lambda: 1000.0)
    due = c._due_invitation()
    assert due
    t = _TickState(idle_seconds=400, wake_reason=None, pressure=0.0, knobs=None, clock=None,
                   effective_threshold=1, must_consider_acting=False, due_goal=None,
                   goals_block="", goal_hint="", due_loops=[], invitation=due)
    assert not c._quiet(t, director_skipped=False)
    assert await c._consult_director(t) is True
    director.decide.assert_not_called()

    c._settle_invitation(t, "act", "")
    assert inv.load(s)["rounds"] == 1 and c._due_invitation() is None
