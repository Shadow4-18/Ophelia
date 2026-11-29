"""People crossing her mind, reaching out on her own, and noticing what's
worth checking back on."""

from __future__ import annotations

import random
import time
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from ophelia.memory.store import MemoryStore
from ophelia.mind import followups, social
from ophelia.mind.open_loops import OpenLoops

OWNER, ERI, NEW = "telegram:1", "telegram:2", "telegram:3"
NOON = datetime(2026, 11, 29, 12, 0)
NIGHT = datetime(2026, 11, 29, 2, 0)


def _settings(tmp_path, **kw):
    s = MagicMock()
    s.data_dir = tmp_path
    s.timezone = "UTC"
    s.friend_ids = kw.get("friend_ids", "")
    s.guest_outreach = kw.get("mode", "on")
    s.guest_outreach_quiet = "23-9"
    s.is_owner_channel.side_effect = lambda ch: ch == OWNER
    return s


@pytest.fixture
async def world(tmp_path, monkeypatch):
    memory = MemoryStore(tmp_path / "m.db")
    await memory.init()
    roster = [{"channel": OWNER, "name": "Okia"}, {"channel": ERI, "name": "Eri"},
              {"channel": NEW, "name": "Stranger"}]
    monkeypatch.setattr("ophelia.memory.guests.list_guests", AsyncMock(return_value=roster))
    monkeypatch.setattr(social, "_local_now", lambda settings: NOON)
    return memory


async def _talk(memory, channel, *lines, at):
    import aiosqlite

    for role, text in lines:
        await memory.append_guest_message(channel, role, text)
    async with aiosqlite.connect(memory.db_path) as db:
        await db.execute("UPDATE guest_messages SET created_at = ? WHERE channel = ?", (at, channel))
        await db.commit()


@pytest.mark.asyncio
async def test_only_people_she_has_talked_to(world, tmp_path):
    await _talk(world, ERI, ("user", "hi"), ("assistant", "hey"), at=time.time() - 3 * 86400)
    found = await social.people(_settings(tmp_path), world)
    assert [p["name"] for p in found] == ["Eri"]  # not the owner, not someone never talked to
    assert found[0]["last_role"] == "assistant"


def test_pull_grows_with_time_closeness_and_followups():
    now = time.time()
    p = {"last_ts": now - 2 * 3600, "friend": False}
    assert social.pull(p, now) == 0  # just talked
    p["last_ts"] = now - 2 * 86400
    guest = social.pull(p, now)
    assert social.pull({**p, "friend": True}, now) > guest > 0
    assert social.pull({**p, "loops": [{"due_at": now - 60}]}, now) >= guest + 1


def test_manners(tmp_path):
    s = _settings(tmp_path)
    now = time.time()
    base = {"last_ts": now - 2 * 86400, "last_role": "user", "state": {}, "friend": True}
    assert social.blocked(base, s, now, NOON) == ""
    assert "night" in social.blocked(base, s, now, NIGHT)
    assert "talking" in social.blocked({**base, "last_ts": now - 60}, s, now, NOON)
    assert "messaged them" in social.blocked({**base, "state": {"last": now - 3600}}, s, now, NOON)
    unanswered = {**base, "last_role": "assistant", "last_ts": now - 7 * 3600,
                  "state": {"last": now - 7 * 3600}}
    assert "haven't answered" in social.blocked(unanswered, s, now, NOON)
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    capped = {**base, "state": {"last": now - 7 * 3600, "day": today, "count": 2}}
    assert "twice today" in social.blocked(capped, s, now, NOON)
    assert "off" in social.blocked(base, _settings(tmp_path, mode="off"), now, NOON)
    assert "friends" in social.blocked({**base, "friend": False},
                                       _settings(tmp_path, mode="friends"), now, NOON)


@pytest.mark.asyncio
async def test_crossing_her_mind_is_a_chance_not_a_schedule(world, tmp_path):
    s = _settings(tmp_path)
    await _talk(world, ERI, ("user", "my exam is friday"), ("assistant", "you got this"),
                at=time.time() - 3 * 86400)
    assert await social.on_her_mind(s, world, dt=0, rng=random.Random(1)) == []
    never = SimpleNamespace(random=lambda: 0.999)
    assert await social.on_her_mind(s, world, dt=60, rng=never) == []
    always = SimpleNamespace(random=lambda: 0.0)
    got = await social.on_her_mind(s, world, dt=60, rng=always)
    assert [p["name"] for p in got] == ["Eri"]
    # Once she's thought of them, not again for a while.
    assert await social.on_her_mind(s, world, dt=60, rng=always) == []
    block = social.mind_block(got)
    assert "Eri" in block and "3 days ago" in block and "my exam is friday" in block
    assert '"reach_out"' in block


def _agent(tmp_path, memory, reply="hey you, how did the exam go?"):
    sent = []

    async def sender(platform, uid, text):
        sent.append((platform, uid, text))
        return True

    agent = SimpleNamespace(settings=_settings(tmp_path), memory=memory, stack=None,
                            tools=SimpleNamespace(guest_sender=sender),
                            _model=lambda role: "m")
    agent._build_messages = AsyncMock(return_value=[{"role": "system", "content": "guest"}])
    return agent, sent


@pytest.mark.asyncio
async def test_reaching_out_writes_in_their_chat_and_keeps_manners(world, tmp_path, monkeypatch):
    await _talk(world, ERI, ("user", "my exam is friday"), ("assistant", "you got this"),
                at=time.time() - 3 * 86400)
    monkeypatch.setattr("ophelia.providers.fallback.complete_text",
                        AsyncMock(return_value="hey you, how did the exam go?"))
    agent, sent = _agent(tmp_path, world)
    result, channel = await social.reach_out(agent, "eri", "her exam was friday")
    assert channel == ERI and result.startswith("sent to Eri")
    assert sent == [("telegram", 2, "hey you, how did the exam go?")]
    # Written in her conversation, as a guest turn.
    assert agent._build_messages.await_args.kwargs == {"is_owner": False}
    assert "Eri" in agent._build_messages.await_args.args[1]
    history = await world.recent_guest(ERI)
    assert history[-1]["content"] == "hey you, how did the exam go?"
    # No double texting.
    again, ch = await social.reach_out(agent, "Eri")
    assert again.startswith("held") and ch == ""
    assert len(sent) == 1
    who, _ = await social.reach_out(agent, "Nobody")
    assert "no one" in who


@pytest.mark.asyncio
async def test_check_in_wiring(world, tmp_path, monkeypatch):
    from ophelia.mind.consciousness import ConsciousnessLoop, _TickState

    c = ConsciousnessLoop.__new__(ConsciousnessLoop)
    c.settings, c.memory = _settings(tmp_path), world
    t = _TickState(idle_seconds=0, wake_reason=None, pressure=0.0, knobs=None, clock=None,
                   effective_threshold=1, must_consider_acting=False, due_goal=None,
                   goals_block="", goal_hint="", due_loops=[], on_mind=[{"channel": ERI}])
    assert not c._quiet(t, director_skipped=False)  # someone on her mind is a reason to think

    monkeypatch.setattr(social, "reach_out", AsyncMock(return_value=("sent to Eri: hi", ERI)))
    c.agent = object()
    assert await c._maybe_reach_out({"reach_out": {"to": "Eri", "why": "miss her"}}) == {ERI}
    assert await c._maybe_reach_out({"action": "silent"}) == set()

    loops = OpenLoops(world.db_path)
    his = await loops.add(OWNER, "ask about the dentist", due_in_hours=0)
    hers = await loops.add(ERI, "ask how the exam went", due_in_hours=0)
    due = await loops.due(limit=5)
    c._reached = set()
    await c._settle_loops(due, "act")  # acted on something else
    still = {lp["id"] for lp in await loops.open(None, limit=10)}
    assert his not in still and hers in still  # Eri's stays until she actually messages Eri
    c._reached = {ERI}
    await c._settle_loops([lp for lp in due if lp["id"] == hers], "silent")
    assert hers not in {lp["id"] for lp in await loops.open(None, limit=10)}


def test_followup_parse():
    raw = 'Sure: [{"note": "ask how her exam went", "in_hours": 30}, {"note": "x"}, ' \
          '{"note": "check if he slept", "in_hours": 500}, {"note": "third thing", "in_hours": 5}]'
    got = followups.parse(raw)
    assert got == [{"note": "ask how her exam went", "in_hours": 30.0},
                   {"note": "check if he slept", "in_hours": 96.0}]
    assert followups.parse("nothing") == []


@pytest.mark.asyncio
async def test_followup_scan_notes_things_for_later(world, tmp_path, monkeypatch):
    await _talk(world, ERI, ("user", "ugh I have an exam friday"), ("assistant", "which one?"),
                ("user", "chem, I'm so behind"), ("assistant", "you'll be fine"), at=time.time())
    llm = AsyncMock(return_value='[{"note": "ask how her chem exam went", "in_hours": 50}]')
    monkeypatch.setattr("ophelia.providers.fallback.complete_text", llm)
    monkeypatch.setattr("ophelia.memory.guests.get_guest_name", AsyncMock(return_value="Eri"))
    agent, _ = _agent(tmp_path, world)
    assert await followups.scan(agent, ERI, is_owner=False) == 1
    prompt = llm.await_args.kwargs["messages"]
    assert "Eri" in prompt[0]["content"] and "chem, I'm so behind" in prompt[1]["content"]
    open_ = await OpenLoops(world.db_path).open(ERI)
    assert [lp["text"] for lp in open_] == ["ask how her chem exam went"]
    # Already noted is passed back so it isn't repeated.
    await followups.scan(agent, ERI, is_owner=False)
    assert "ask how her chem exam went" in llm.await_args.kwargs["messages"][1]["content"]


@pytest.mark.asyncio
async def test_too_little_said_means_no_scan(world, tmp_path, monkeypatch):
    await _talk(world, ERI, ("user", "hi"), ("assistant", "hey"), at=time.time())
    llm = AsyncMock(return_value="[]")
    monkeypatch.setattr("ophelia.providers.fallback.complete_text", llm)
    agent, _ = _agent(tmp_path, world)
    assert await followups.scan(agent, ERI, is_owner=False) == 0
    llm.assert_not_awaited()


@pytest.mark.asyncio
async def test_messages_she_sends_a_guest_land_in_their_history(world, tmp_path):
    from ophelia.tools.registry import ToolRegistry

    reg = ToolRegistry.__new__(ToolRegistry)
    reg.settings = _settings(tmp_path)
    reg.memory = world
    reg.guest_sender = AsyncMock(return_value=True)
    reg.set_owner(True)
    out = await reg._send_message_to_guest("telegram", 2, "Okia says goodnight")
    assert "Failed" not in out
    history = await world.recent_guest(ERI)
    assert history[-1] == {**history[-1], "role": "assistant", "content": "Okia says goodnight"}
    st = await social._state(world, ERI)
    assert st["last"] > 0 and st.get("count", 0) == 0  # relayed for him: not her own outreach
