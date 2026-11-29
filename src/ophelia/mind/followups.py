"""Noticing what's worth checking back on, the way a person would.

Follow-ups only came from her own promises ("I'll tell you tomorrow") in the
owner's chat, so she never asked anyone how the exam went. After a
conversation goes quiet, one cheap pass over its last stretch picks out what
matters to that person and is worth asking about later (an exam, being sick,
a plan, something they were waiting on) and anything she said she'd do.
Each becomes a follow-up (mind/open_loops) due when it would be natural to
ask; her check-ins surface it then, and she decides what to do with it.
"""

from __future__ import annotations

import json
import re
from typing import Any

import structlog

log = structlog.get_logger()

QUIET_S = 15 * 60  # after this long without a message, the stretch is over
MAX_NEW = 2

_SYSTEM = (
    "You read the end of a chat between you (Ophelia) and {who}. List what's worth "
    "checking back on later, the way a friend would remember to ask: something coming "
    "up for them (exam, interview, appointment, trip, a date), something they're going "
    "through (sick, stressed, a fight), something they were waiting on, or something "
    "you said you'd do. Skip small talk, anything already settled in the chat, and "
    "anything in 'Already noted'. Reply with JSON only: a list of at most {max_new} "
    'items like {{"note": "ask how her exam went", "in_hours": 20}}, where in_hours is '
    "when it would be natural to ask (2 to 96). Reply [] if nothing is worth it."
)


def parse(raw: str) -> list[dict]:
    m = re.search(r"\[.*\]", raw or "", re.S)
    if not m:
        return []
    try:
        data = json.loads(m.group(0))
    except json.JSONDecodeError:
        return []
    out = []
    for item in data if isinstance(data, list) else []:
        if not isinstance(item, dict):
            continue
        note = " ".join(str(item.get("note") or "").split())[:160]
        try:
            hours = float(item.get("in_hours") or 24)
        except (TypeError, ValueError):
            hours = 24.0
        if len(note) >= 6:
            out.append({"note": note, "in_hours": max(2.0, min(96.0, hours))})
    return out[:MAX_NEW]


async def scan(agent: Any, channel: str, *, is_owner: bool) -> int:
    """Note follow-ups from the end of ``channel``'s conversation. How many."""
    from ophelia.mind.open_loops import OpenLoops
    from ophelia.providers.fallback import complete_text

    memory = agent.memory
    if memory is None:
        return 0
    try:
        history = (await memory.recent_messages(channel, limit=16) if is_owner
                   else await memory.recent_guest(channel, limit=16))
    except Exception:
        return 0
    lines = [m for m in history if m.get("role") in ("user", "assistant")
             and (m.get("metadata") or {}).get("type") not in ("autonomous_note", "inner")]
    if sum(1 for m in lines if m["role"] == "user") < 2:
        return 0
    who = "your owner" if is_owner else "someone you know"
    if not is_owner:
        try:
            from ophelia.memory.guests import get_guest_name

            platform, _, uid = channel.partition(":")
            name = await get_guest_name(memory, platform, int(uid),
                                        data_dir=agent.settings.data_dir) if uid.isdigit() else ""
            who = name or who
        except Exception:
            pass
    loops = OpenLoops(memory.db_path)
    existing = await loops.open(channel, limit=10)
    them = "THEM" if not is_owner else "HIM"
    transcript = "\n".join(
        f"{them if m['role'] == 'user' else 'YOU'}: {' '.join(str(m['content']).split())[:300]}"
        for m in lines[-16:])
    already = "\n".join(f"- {lp['text']}" for lp in existing) or "(nothing)"
    try:
        raw = await complete_text(
            agent.settings, agent.stack, role="curator", model=agent._model("curator"),
            messages=[{"role": "system", "content": _SYSTEM.format(who=who, max_new=MAX_NEW)},
                      {"role": "user", "content": f"Already noted:\n{already}\n\nChat:\n{transcript}"}],
            max_tokens=250, log_tag="followups.scan")
    except Exception as e:
        log.info("followups.scan_failed", channel=channel, error=str(e)[:160])
        return 0
    added = 0
    for item in parse(raw):
        await loops.add(channel, item["note"], due_in_hours=item["in_hours"], source="noticed")
        added += 1
    if added:
        log.info("followups.noticed", channel=channel, count=added)
    return added
