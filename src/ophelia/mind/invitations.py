"""Standing invitations: "keep surprising me", "as long as you want".

When the owner gives an open-ended go-ahead, one reply (or two images)
used to be the end of it: the chat turn finished, the director saw no goal
and low pressure, and she went quiet. A standing invitation is a reason to
stir: while it's open her check-ins come back to it every few minutes, at
her own pace, until he says stop, she decides she's done, or it times out.
"""

from __future__ import annotations

import json
import random
import re
import time
from pathlib import Path
from typing import Any

import structlog

from ophelia.fileio import atomic_write_json

log = structlog.get_logger()

LIFETIME_S = 3 * 3600  # from his last go-ahead
MAX_ROUNDS = 40
MAX_DECLINES = 3  # check-ins in a row where she chose not to: she's done
PACE_S = (150.0, 360.0)  # between rounds, randomized: not a metronome
QUIET_FIRST_S = 60.0  # after his last message before she goes on alone

_START = re.compile(
    r"\b(?:keep (?:going|(?:it|them|this|that|'?em) (?:up|coming|going)|surprising|"
    r"sending|making|at it|doing (?:it|that|this)|on)|"
    r"(?:for )?as (?:long|much|many) as you (?:want|like|wish)|"
    r"(?:don'?t|dont|dint|didn'?t|do not) stop|"
    r"carry on|go wild|no limits?|"
    r"(?:continue|continuing) (?:surprising|sending|making|doing)|"
    r"surprise me (?:all night|more|again))\b",
    re.IGNORECASE,
)
# Asking for the next one while she's already going: answer it soon, don't
# wait out the usual quiet. "I need more" got a line of talk and no picture.
_MORE = re.compile(
    r"\b(?:need|want|give me|gimme|send(?: me)?|show me) (?:some |even |a lot |lots )?more\b"
    r"(?! (?:time|sleep|space|info\w*|details?|context|coffee|money|work|help))|"
    r"^\W*(?:more|another(?: one)?|one more|again)\W*(?:please|baby|babe)?\W*$",
    re.IGNORECASE,
)
MORE_FIRST_S = 15.0
_STOP = re.compile(
    r"^\W*(?:ok(?:ay)?[,\s]+)?(?:stop|enough|that'?s (?:enough|plenty)|you can stop|"
    r"take a break|pause|hold (?:on|up)|that'?s all|we'?re done|i'?m done|goodnight|"
    r"good night|gn)\b",
    re.IGNORECASE,
)


_DONE = re.compile(
    r"\b(?:i'?m done|that'?s (?:all|it) (?:for|from) (?:now|me|tonight)|calling it|"
    r"enough for (?:now|tonight)|last one)\b",
    re.IGNORECASE,
)


def _path(settings: Any) -> Path:
    return Path(settings.data_dir) / "standing_invitation.json"


def load(settings: Any) -> dict | None:
    try:
        data = json.loads(_path(settings).read_text(encoding="utf-8"))
    except Exception:
        return None
    return data if isinstance(data, dict) and data.get("words") else None


def _save(settings: Any, data: dict | None) -> None:
    path = _path(settings)
    try:
        if data is None:
            path.unlink(missing_ok=True)
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(path, data)
    except Exception as e:
        log.debug("invitation.save_failed", error=str(e))


def note_owner_message(settings: Any, text: str, now: float | None = None) -> str | None:
    """Read his message: "started" (a new or renewed go-ahead), "stopped",
    or None. Every owner message also pushes the next round back so she
    doesn't talk over him."""
    now = time.time() if now is None else now
    body = (text or "").strip()
    inv = load(settings)
    if inv and _STOP.search(body):
        _save(settings, None)
        log.info("invitation.stopped", rounds=inv.get("rounds", 0))
        return "stopped"
    if _START.search(body):
        inv = {
            "words": body[:300],
            "since": (inv or {}).get("since", now),
            "renewed": now,
            "rounds": (inv or {}).get("rounds", 0),
            "declines": 0,
            "next_at": now + QUIET_FIRST_S,
        }
        _save(settings, inv)
        log.info("invitation.started", words=body[:80])
        return "started"
    if inv and _MORE.search(body):
        inv.update(renewed=now, declines=0, next_at=now + MORE_FIRST_S)
        _save(settings, inv)
        log.info("invitation.more", words=body[:80])
        return "started"
    if inv:
        inv["next_at"] = max(float(inv.get("next_at", 0)), now + QUIET_FIRST_S)
        _save(settings, inv)
    return None


def active(settings: Any, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    inv = load(settings)
    if not inv:
        return None
    expired = (now - float(inv.get("renewed", 0)) > LIFETIME_S
               or int(inv.get("rounds", 0)) >= MAX_ROUNDS
               or int(inv.get("declines", 0)) >= MAX_DECLINES)
    if expired:
        _save(settings, None)
        log.info("invitation.ended", rounds=inv.get("rounds", 0),
                 declines=inv.get("declines", 0))
        return None
    return inv


def due(settings: Any, now: float | None = None) -> dict | None:
    now = time.time() if now is None else now
    inv = active(settings, now)
    if inv and now >= float(inv.get("next_at", 0)):
        return inv
    return None


def settle(settings: Any, *, acted: bool, said: str = "", now: float | None = None,
           rng: random.Random | None = None) -> None:
    """After a check-in it was due on: count the round (or the decline) and
    pick when the next one comes up. Telling him she's done ends it."""
    now = time.time() if now is None else now
    inv = load(settings)
    if not inv:
        return
    if said and _DONE.search(said):
        _save(settings, None)
        log.info("invitation.she_finished", rounds=inv.get("rounds", 0))
        return
    rng = rng or random.Random()
    if acted:
        inv["rounds"] = int(inv.get("rounds", 0)) + 1
        inv["declines"] = 0
    else:
        inv["declines"] = int(inv.get("declines", 0)) + 1
    inv["next_at"] = now + rng.uniform(*PACE_S)
    _save(settings, inv)


def end(settings: Any) -> None:
    _save(settings, None)


def block(inv: dict) -> str:
    rounds = int(inv.get("rounds", 0))
    return (
        "STANDING INVITATION — he gave you an open-ended go-ahead and hasn't "
        f"taken it back. His words: \"{inv['words']}\". You've done {rounds} round"
        f"{'' if rounds == 1 else 's'} on your own since. If you still want to, do "
        "the next one now (action=act, tool_intent = what you'll make or send to him), "
        "something new rather than a repeat. If you're genuinely done, say so to him "
        "in one line (action=message) and stop."
    )
