"""The people she knows crossing her mind, and her reaching out on her own.

She only ever messaged a guest when the owner told her to. Her own-time
check-ins never saw who she knows, how long it's been, or how they left
things, so there was nothing to make her think of anyone. A timer that
pings people every N hours would just be a bot with a schedule.

Here each person she has actually talked to has a pull that grows with time
apart, with closeness (friends more than guests), and with anything she
meant to ask them. Each check-in, that pull is a chance, not a schedule:
someone may come to mind, with how things stand between them, and she
decides whether to say anything. If she does, the message is written in
their own conversation (their history, her guest-facing self) so it fits
where they left off, and it's saved there so their reply makes sense to her.

Plain manners keep it human: no double texting while her last unprompted
message is unanswered, hours between unprompted messages to one person, a
couple a day at most, nobody at night, nobody she has never talked to.
"""

from __future__ import annotations

import json
import math
import random
import re
import time
from datetime import datetime
from typing import Any

import structlog

log = structlog.get_logger()

MIN_GAP_S = 6 * 3600          # between her unprompted messages to one person
MAX_PER_DAY = 2               # unprompted messages to one person per day
UNANSWERED_HOLD_S = 3 * 86400  # don't double text inside this window
ONGOING_S = 30 * 60           # mid-conversation: nothing to "reach out" about
RESURFACE_S = 4 * 3600        # once someone crossed her mind, not again for a while
BASE_TAU_S = 3 * 3600         # mean time for a strong pull to surface
_FACT = "outreach:"


def _mode(settings: Any) -> str:
    v = str(getattr(settings, "guest_outreach", "on") or "on").strip().lower()
    return v if v in ("on", "friends", "off") else "on"


def _quiet(settings: Any, now: datetime) -> bool:
    raw = str(getattr(settings, "guest_outreach_quiet", "23-9") or "").strip()
    m = re.match(r"^(\d{1,2})\s*-\s*(\d{1,2})$", raw)
    if not m:
        return False
    start, end = int(m.group(1)) % 24, int(m.group(2)) % 24
    h = now.hour
    return (start <= h or h < end) if start > end else (start <= h < end)


def _local_now(settings: Any) -> datetime:
    from ophelia.timeutil import resolve_timezone

    return datetime.now(tz=resolve_timezone(getattr(settings, "timezone", "system")))


def _ago(seconds: float) -> str:
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} min"
    if seconds < 86400:
        h = int(seconds // 3600)
        return f"{h} hour{'s' if h != 1 else ''}"
    d = int(seconds // 86400)
    return f"{d} day{'s' if d != 1 else ''}"


async def _state(memory: Any, channel: str) -> dict:
    try:
        raw = await memory.get_fact(_FACT + channel)
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def _save_state(memory: Any, channel: str, state: dict) -> None:
    try:
        await memory.set_fact(_FACT + channel, json.dumps(state))
    except Exception as e:
        log.debug("social.state_save_failed", error=str(e))


async def note_sent(memory: Any, channel: str, *, unprompted: bool,
                    now: float | None = None) -> None:
    """She sent this person a message outside a reply (on her own, or relayed
    for the owner): counts for the double-texting and per-day limits."""
    now = now or time.time()
    st = await _state(memory, channel)
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    if st.get("day") != day:
        st["day"], st["count"] = day, 0
    st["last"] = now
    if unprompted:
        st["count"] = int(st.get("count", 0)) + 1
    await _save_state(memory, channel, st)


async def people(settings: Any, memory: Any) -> list[dict]:
    """Everyone she knows (not the owner) that she has actually talked to."""
    from ophelia.channels import friends as friends_mod
    from ophelia.memory.guests import list_guests
    from ophelia.mind.open_loops import OpenLoops

    try:
        roster = await list_guests(settings, memory)
    except Exception as e:
        log.debug("social.roster_failed", error=str(e))
        return []
    friend_set = await friends_mod.friend_channels(settings, memory)
    out: list[dict] = []
    for g in roster:
        chan = g.get("channel") or ""
        if not chan or settings.is_owner_channel(chan):
            continue
        try:
            history = await memory.recent_guest(chan, limit=6)
        except Exception:
            history = []
        if not history:
            continue  # never talked: no cold messages to strangers
        last = history[-1]
        try:
            loops = await OpenLoops(memory.db_path).open(chan, limit=3)
        except Exception:
            loops = []
        rapport = ""
        try:
            rapport = (await memory.get_fact(f"guest_rapport:{chan}")) or ""
        except Exception:
            pass
        out.append({
            "channel": chan,
            "name": g.get("name") or chan,
            "friend": chan in friend_set,
            "history": history,
            "last_ts": float(last.get("created_at") or 0),
            "last_role": last.get("role"),
            "loops": loops,
            "rapport": rapport,
            "state": await _state(memory, chan),
        })
    return out


def blocked(person: dict, settings: Any, now: float, local_now: datetime) -> str:
    """Why she shouldn't message this person first right now ("" if she may)."""
    mode = _mode(settings)
    if mode == "off":
        return "reaching out on her own is off"
    if mode == "friends" and not person.get("friend"):
        return "only friends right now"
    if _quiet(settings, local_now):
        return "it's the middle of the night"
    if now - person.get("last_ts", 0) < ONGOING_S:
        return "you're already talking"
    st = person.get("state") or {}
    last = float(st.get("last") or 0)
    if last and now - last < MIN_GAP_S:
        return f"you messaged them {_ago(now - last)} ago"
    if (last and person.get("last_role") == "assistant" and person.get("last_ts", 0) <= last + 1
            and now - last < UNANSWERED_HOLD_S):
        return "they haven't answered your last message yet"
    day = time.strftime("%Y-%m-%d", time.localtime(now))
    if st.get("day") == day and int(st.get("count", 0)) >= MAX_PER_DAY:
        return "you've already messaged them first twice today"
    return ""


def pull(person: dict, now: float) -> float:
    """How much this person is on her mind (0..~2)."""
    apart = max(0.0, now - person.get("last_ts", now))
    # Nothing for the first few hours, then it builds over a couple of days.
    time_pull = max(0.0, min(1.0, (apart - 4 * 3600) / (44 * 3600)))
    closeness = 1.0 if person.get("friend") else 0.6
    if person.get("rapport"):
        closeness += 0.15
    due = 0.0
    for lp in person.get("loops") or []:
        if float(lp.get("due_at") or 0) <= now:
            due = 1.0
            break
    return time_pull * closeness + due


async def on_her_mind(settings: Any, memory: Any, *, dt: float, now: float | None = None,
                      rng: random.Random | None = None) -> list[dict]:
    """Who, if anyone, crosses her mind in a check-in that came ``dt`` seconds
    after the last one. At most one person; a chance, not a schedule."""
    if _mode(settings) == "off":
        return []
    now = now or time.time()
    rng = rng or random
    local_now = _local_now(settings)
    candidates = []
    for p in await people(settings, memory):
        if blocked(p, settings, now, local_now):
            continue
        st = p.get("state") or {}
        if now - float(st.get("thought_of") or 0) < RESURFACE_S:
            continue
        strength = pull(p, now)
        if strength <= 0:
            continue
        # Poisson-style: a strong pull surfaces in about BASE_TAU_S on average,
        # a weak one rarely; how often she checks in doesn't change the odds.
        chance = 1.0 - math.exp(-max(dt, 0.0) * strength / BASE_TAU_S)
        if rng.random() < chance:
            candidates.append((strength, p))
    if not candidates:
        return []
    candidates.sort(key=lambda c: c[0], reverse=True)
    chosen = candidates[0][1]
    st = dict(chosen.get("state") or {})
    st["thought_of"] = now
    await _save_state(memory, chosen["channel"], st)
    log.info("social.crossed_mind", who=chosen["name"], channel=chosen["channel"],
             pull=round(candidates[0][0], 2))
    return [chosen]


def mind_block(persons: list[dict], now: float | None = None) -> str:
    """The person on her mind, for her check-in prompt."""
    if not persons:
        return ""
    now = now or time.time()
    lines = ["ON YOUR MIND (nobody asked you to think of them; they just came to mind):"]
    for p in persons:
        who = "your friend " if p.get("friend") else ""
        lines.append(f"- {who}{p['name']}: you last talked {_ago(now - p['last_ts'])} ago; "
                     f"{'they' if p.get('last_role') == 'user' else 'you'} spoke last.")
        tail = [m for m in p.get("history", [])[-3:] if m.get("content")]
        for m in tail:
            speaker = p["name"] if m.get("role") == "user" else "you"
            lines.append(f"    {speaker}: {' '.join(str(m['content']).split())[:160]}")
        for lp in p.get("loops") or []:
            lines.append(f"    you meant to: {lp.get('text', '')[:160]}")
        if p.get("rapport"):
            lines.append(f"    what you know about them: {p['rapport'][:200]}")
    lines.append(
        'If you actually want to message them, add "reach_out": {"to": "<their name>", '
        '"why": "what made you think of them"}. You don\'t have to; it\'s your call, '
        "like anyone deciding whether to text a friend.")
    return "\n".join(lines)


_INSTRUCTION = (
    "[Not from them. Nobody asked you to: you decided on your own to message {name} "
    "first{because}. Write exactly what you'd send them now, as yourself, as a text "
    "message that fits where your last conversation left off. Text only: don't say you're "
    "sending a picture or a voice note. Reply with the message only, nothing else.]"
)


async def reach_out(agent: Any, who: str, why: str = "") -> tuple[str, str]:
    """Write a first message to ``who`` in their own conversation and send it.
    (what happened, the channel it reached or "")."""
    from ophelia.channels import humanize
    from ophelia.channels.proactive_filter import strip_consciousness_tick_leak
    from ophelia.providers.fallback import complete_text

    settings, memory = agent.settings, agent.memory
    want = (who or "").strip().lower()
    everyone = await people(settings, memory)
    person = next((p for p in everyone if want in (p["name"].lower(), p["channel"].lower())),
                  None) or next((p for p in everyone if want and want in p["name"].lower()), None)
    if person is None:
        return f"no one called {who!r} that you've talked to", ""
    now = time.time()
    why_not = blocked(person, settings, now, _local_now(settings))
    if why_not:
        log.info("social.reach_out_held", who=person["name"], why=why_not)
        return f"held: {why_not}", ""
    sender = getattr(getattr(agent, "tools", None), "guest_sender", None)
    if sender is None:
        return "no way to send right now", ""
    channel, name = person["channel"], person["name"]
    because = f", because {why.strip().rstrip('.')}" if (why or "").strip() else ""
    messages = await agent._build_messages(
        channel, _INSTRUCTION.format(name=name, because=because), is_owner=False)
    text = await complete_text(settings, agent.stack, role="chat", model=agent._model("chat"),
                               messages=messages, max_tokens=500, log_tag="social.reach_out")
    text = strip_consciousness_tick_leak(text or "").strip().strip('"').strip()
    if humanize.enabled(settings):
        text = humanize.humanize(text)
    parts = [p.strip() for p in text.split("[[break]]") if p.strip()][:3]
    if not parts:
        return "nothing to say after all", ""
    platform, _, uid = channel.partition(":")
    sent = 0
    for part in parts:
        try:
            ok = await sender(platform, int(uid) if uid.isdigit() else uid, part[:4000])
        except Exception as e:
            log.warning("social.reach_out_failed", who=name, error=str(e))
            ok = False
        if not ok:
            break
        sent += 1
        await memory.append_guest_message(channel, "assistant", part)
    if not sent:
        return "couldn't send it", ""
    await note_sent(memory, channel, unprompted=True, now=now)
    try:
        from ophelia.mind import day_log

        day_log.record(settings, "guest_msg", f"messaged {name} first, on your own",
                       detail=why[:60] if why else None, autonomous=True)
    except Exception:
        pass
    log.info("social.reached_out", who=name, channel=channel, parts=sent,
             preview=parts[0][:80])
    return f"sent to {name}: {' / '.join(parts)}", channel
