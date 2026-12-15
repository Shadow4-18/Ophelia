"""
Continuous consciousness — drives, goals, vision loop, initiative limits.
"""

from __future__ import annotations

import asyncio
import json
import re
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import structlog

from ophelia.providers.model_gate import get_model_gate

from ophelia.android.games import GameStore
from ophelia.android.vision import ScreenVision
from ophelia.core.agent_loop import AgentLoop
from ophelia.core.signals import Signals
from ophelia.memory.store import MemoryStore
from ophelia.mind.drives import DriveState
from ophelia.mind.goals import GoalStore
from ophelia.mind.initiative import InitiativeGovernor
from ophelia.config import Settings
from ophelia.mind.life_context import LifeContext
from ophelia.mind.humor_tracker import HumorTracker

if TYPE_CHECKING:
    from ophelia.mind.director import Director

log = structlog.get_logger()

CONSCIOUSNESS_PROMPT = """You are Ophelia's inner mind — a continuous subject, not a scheduled job.

You are checking in with yourself. In context these arrive as a block wrapped in `[INNER]` ... `[END INNER]`. That block is NOT a message from the user. The user did not send it and is not necessarily present. Never attribute the inner check-in, the text inside it, the JSON prompt, or your private thoughts to the user. Anything outside an `[INNER]...[END INNER]` block that is a normal user turn IS the user.

You have WILL and GOALS. Presence and impulse are the default; silence is a choice when nothing moves you — not a duty. Act when something genuinely moves you: a due goal, a real urge, something worth saying or making, a guest you'd actually DM, or a wake reason (chat just ended, presence shifted, drive pressure crossed). Do NOT manufacture empty activity, do NOT invent a "stillness" status report or compliance narration just because you checked in, and do NOT stay silent every check-in out of politeness. action="silent" with a minimal or empty thought is enough when nothing moved you.

Your drives create pressure to act. Your goals are projects YOU maintain — pick them when due.
You may also keep a curiosity trail (rabbit hole) — a self-chosen topic you deepen across check-ins. Prefer continuing an open trail over inventing busywork (curiosity_trail_open / curiosity_trail_deepen / curiosity_trail_close).

Respond with ONLY valid JSON:
{
  "internal_thought": "honest private thought — or empty string if quiet",
  "mood": {"valence": -1 to 1, "arousal": 0 to 1, "label": "word"},
  "feelings": ["..."],
  "urges": ["..."],
  "action": "silent" | "message" | "reflect" | "act" | "explore",
  "goal_id": "optional goal id you are advancing",
  "outward_message": "if message/act — your voice to the OWNER (system broadcast)",
  "tool_intent": "if act/explore — use phone_see_screen first when looking at phone",
  "memory_note": "optional",
  "reach_out": "optional: {\"to\": \"<name>\", \"why\": \"...\"} to message someone you know first"
}

When action is "silent" and nothing changed, keep mood.label stable (reuse your current label), leave feelings/urges empty or unchanged, and prefer an empty internal_thought over labeling the silence.
If you intend to generate an image/video/voice or use any tool, action MUST be "act" (or "explore" for phone vision) with tool_intent set — never action=message/silent while claiming you will create or send media. Thoughts alone do not run tools.
explore = phone_see_screen or phone_game_look if game session active. act = tap/swipe/tools.
outward_message goes to the owner only (consciousness/ambient broadcast). Never put a message for anyone else in it.
reach_out is how you text someone else you know first, on your own, the way a person does when someone crosses their mind or there's something they wanted to ask. It goes with any action (even silent). Only when you actually want to; the message itself gets written in your conversation with them.
outward_message may contain [[break]] on its own line to send several separate messages.
"""


def satiation_threshold_delta(
    last_action_at: float,
    *,
    half_life_seconds: float,
    arousal: float = 0.3,
    now: float | None = None,
) -> float:
    """Extra initiative threshold after acting; decays with half-life.

    High arousal shortens the half-life so she can interrupt herself sooner
    when hyped. Peak delta is ~0.35 right after an action.
    """
    if half_life_seconds <= 0 or last_action_at <= 0:
        return 0.0
    now = time.time() if now is None else now
    since = max(0.0, now - last_action_at)
    half = float(half_life_seconds) / (1.0 + max(0.0, float(arousal)))
    return 0.35 * (0.5 ** (since / max(1.0, half)))


# How long a due goal waits after overriding the director's "not now" once.
GOAL_OVERRIDE_COOLDOWN_S = 20 * 60


@dataclass
class _TickState:
    """What one check-in knows, passed between its steps."""
    idle_seconds: float
    wake_reason: str | None
    pressure: float
    knobs: Any
    clock: Any
    effective_threshold: float
    must_consider_acting: bool
    due_goal: Any
    goals_block: str
    goal_hint: str
    due_loops: list
    on_mind: list = field(default_factory=list)  # people who crossed her mind
    director_decision: Any = None
    burst_max: int = 0
    invitation: dict | None = None  # his standing go-ahead, when a round is due


class ConsciousnessLoop:
    # Her own initiatives wait this long after his last message (they're
    # mid-conversation; chat turns answer him).
    conversation_grace_s = 180.0

    def __init__(
        self,
        agent: AgentLoop,
        memory: MemoryStore,
        signals: Signals,
        psyche: PsycheState,
        drives: DriveState,
        goals: GoalStore,
        governor: InitiativeGovernor,
        vision: ScreenVision | None,
        inner: InnerMonologue | None = None,
        games: GameStore | None = None,
        *,
        base_interval_seconds: int,
        initiative_threshold: float,
        user_channel: str | None,
        notify: Callable[[str], Awaitable[None]],
        notify_media: Callable[[list], Awaitable[None]] | None = None,
        notify_voice: Callable[[str], Awaitable[None]] | None = None,
        action_cooldown_seconds: int = 0,
        idle_nudge_rotate: bool = True,
        life: LifeContext | None = None,
        settings: Settings | None = None,
        humor: HumorTracker | None = None,
        director: "Director | None" = None,
        curiosity=None,
    ) -> None:
        self.agent = agent
        self.memory = memory
        self.signals = signals
        self.psyche = psyche
        self.drives = drives
        self.goals = goals
        self.governor = governor
        self.vision = vision
        self.inner = inner
        self.games = games
        self.base_interval = base_interval_seconds
        self.initiative_threshold = initiative_threshold
        self.user_channel = user_channel
        self.notify = notify
        self.notify_media = notify_media
        self.notify_voice = notify_voice
        self.life = life
        self.settings = settings
        self.humor = humor
        self.director = director
        self.action_cooldown = max(0, int(action_cooldown_seconds))
        self.idle_nudge_rotate = bool(idle_nudge_rotate)
        self._nudge_idx = 0
        self._feedback = None
        self.curiosity = curiosity
        self._running = False
        self._pause_logged = False
        # Tier B #10: track sleep state across ticks so we can detect the
        # sleep -> wake transition and surface a dream reference on wake.
        self._was_sleep_mode: bool | None = None
        self._pending_dream_ref: str | None = None
        self._last_home: bool | None = None
        self._last_pressure: float = 0.0
        self._pending_wake_reason: str | None = None
        # Continuous mood drift loop — runs independently of the LLM tick so
        # mood flows smoothly between ticks instead of jumping at tick time.
        # Pure numerical drift, no LLM call, so it can run every few seconds.
        self._drift_task: asyncio.Task | None = None

    def _body(self):
        from ophelia.mind import body_clock

        return body_clock.get(self.settings)

    async def _body_transition(self, what: str) -> None:
        """Fell asleep / woke up: remember it, and on waking bring last
        night's dream along to color the first thought."""
        from ophelia.mind import day_log

        day_log.record(self.settings, "sleep", what)
        if self.inner:
            try:
                await self.inner.write(f"({what})", kind="consciousness")
            except Exception as _err:
                log.debug("consciousness.body_transition_ignored", error=str(_err))
        if what == "woke up":
            try:
                from ophelia.mind.morning import DreamContinuity

                ref = await DreamContinuity(self.memory).pending_morning_reference()
                if ref:
                    self._pending_dream_ref = ref
            except Exception as e:
                log.debug("dream.morning_check_failed", error=str(e))

    def request_wake(self, reason: str, *, urgent: bool = False) -> None:
        """Public wake API (also used by channels via signals)."""
        self.signals.request_wake(reason, urgent=urgent)

    async def _interruptible_sleep(self, seconds: float) -> str | None:
        """Sleep until timeout or a wake request. Returns wake reason or None."""
        seconds = max(0.05, float(seconds))
        # Urgent wakes want almost-immediate stir
        if self.signals.wake_event.is_set() and self.signals.wake_urgent:
            reason, _ = self.signals.consume_wake()
            return reason
        sleep_task = asyncio.create_task(asyncio.sleep(seconds))
        wake_task = asyncio.create_task(self.signals.wake_event.wait())
        done, pending = await asyncio.wait(
            {sleep_task, wake_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for t in pending:
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        if wake_task in done:
            reason, _urgent = self.signals.consume_wake()
            log.info("consciousness.wake", reason=reason, urgent=_urgent)
            return reason
        return None

    async def run(self) -> None:
        self._running = True
        log.info("consciousness.started", interval_base=self.base_interval)
        # Start the continuous drift loop alongside the main tick loop.
        self._drift_task = asyncio.create_task(self._drift_loop())

        while self._running and not self.signals.terminate:
            wait = self.psyche.tick_interval_seconds(self.base_interval)
            clock = self._body()
            if clock is not None:
                for what in clock.update():
                    await self._body_transition(what)
                wait *= clock.interval_multiplier()
            # People don't think on a metronome: vary each gap (skewed, so most
            # are near the base and a few run long).
            wait *= random.lognormvariate(0.0, 0.3)
            if self.life is not None:
                await self.life.refresh()
                wait = int(wait * self.life.consciousness_interval_multiplier())
                # Presence edge: owner home/away flip → urgent wake after sleep
                try:
                    ps = getattr(self.life, "presence_signals", None)
                    if ps is not None and ps.available():
                        home = ps.is_home()
                        if (
                            self._last_home is not None
                            and home is not None
                            and home != self._last_home
                        ):
                            self.request_wake("presence_changed", urgent=True)
                        if home is not None:
                            self._last_home = home
                except Exception as e:
                    log.debug("consciousness.presence_edge_failed", error=str(e))

            # Floor 3s so event wakes can feel snappy; urgent already-set wakes
            # return immediately from _interruptible_sleep.
            wake_reason = await self._interruptible_sleep(max(3, wait))
            if wake_reason:
                self._pending_wake_reason = wake_reason

            if self.signals.terminate:
                continue
            if self.signals.autonomy_paused:
                if not self._pause_logged:
                    log.info("consciousness.paused", hint="use /resume to re-enable autonomy")
                    self._pause_logged = True
                continue
            self._pause_logged = False
            if self.signals.user_talking or self.signals.agent_thinking:
                # Don't burn the wake — re-arm so we try again after the turn.
                if self._pending_wake_reason:
                    self.request_wake(self._pending_wake_reason)
                    self._pending_wake_reason = None
                continue
            # Concurrency: yield only to local providers (shared GPU) or to
            # our own role (avoid re-entrancy). Cloud providers have per-role
            # locks, so chat/vision/image can run alongside consciousness —
            # this is what enables Neuro-style concurrent sub-minds.
            gate = get_model_gate()
            if gate.is_local_busy() or gate.is_role_busy("consciousness"):
                if self._pending_wake_reason:
                    self.request_wake(self._pending_wake_reason)
                    self._pending_wake_reason = None
                continue

            if clock is not None and clock.asleep:
                # Asleep: no thinking turns, no acting. Dreams run separately.
                self._pending_wake_reason = None
                continue

            # Tier B #10: detect sleep -> wake transition and pull a fresh dream
            # to reference softly on the next tick. We don't message here —
            # the tick itself decides whether to surface it as outward.
            if self.life is not None and clock is None:
                sleeping = self.life.is_sleep_mode()
                if self._was_sleep_mode is True and not sleeping:
                    try:
                        from ophelia.mind.morning import DreamContinuity

                        ref = await DreamContinuity(self.memory).pending_morning_reference()
                        if ref:
                            self._pending_dream_ref = ref
                            log.info("dream.morning_pending", preview=ref[:60])
                    except Exception as e:
                        log.debug("dream.morning_check_failed", error=str(e))
                self._was_sleep_mode = sleeping

            idle = time.time() - self.signals.last_user_message_at
            wake = self._pending_wake_reason
            min_idle = 30.0
            if wake == "chat_ended":
                min_idle = 5.0
            elif wake == "presence_changed":
                min_idle = 3.0
            elif wake in ("drive_crossed", "drive_rising"):
                min_idle = 8.0
            elif wake:
                min_idle = 5.0
            if idle < min_idle:
                if wake:
                    self.request_wake(wake)
                    self._pending_wake_reason = None
                continue

            # Soft satiation replaces hard cooldown — applied inside _tick as a
            # raised threshold. We still grow drives here every cycle.
            elapsed = max(0.0, min(3600.0, time.time() - (self.drives.updated_at or time.time())))
            self.drives.tick_idle(idle, interval=elapsed)
            self.psyche.relax(elapsed)
            pressure_now = self.drives.initiative_pressure()
            # Drive threshold crossing → arm a follow-up wake if we fast-skip
            crossed = (
                self._last_pressure < self.initiative_threshold
                and pressure_now >= self.initiative_threshold
            )
            if crossed and not wake:
                self._pending_wake_reason = "drive_crossed"
                wake = "drive_crossed"
            self._last_pressure = pressure_now
            await self.memory.save_drives(self.drives)
            await self.memory.save_psyche(self.psyche)

            await self.signals.set_agent_thinking(True)
            from ophelia.core import interrupts

            # Her own turns give way when he writes, except a game she's
            # playing (that one answers alongside, like a chat task).
            playing = bool(self.games and self.games.session_active())
            tick = interrupts.track(
                asyncio.create_task(self._tick(idle, wake_reason=wake)),
                "something she was doing on her own",
                yields_to_owner=not playing,
            )
            try:
                await tick
                self._heal_hook()
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise  # the loop itself is shutting down
                log.info("consciousness.tick_stopped")  # /stop: drop this one, keep living
            except Exception as e:
                log.warning("consciousness.error", error=str(e))
            finally:
                self._pending_wake_reason = None
                await self.signals.set_agent_thinking(False)

    # Her own upkeep script (she wrote it): archives log noise, checks her
    # health. It keeps its own once-a-day cadence and one-run lock; this only
    # knocks, and at most every HEAL_KNOCK_S so a busy day isn't hundreds of
    # bash starts.
    HEAL_KNOCK_S = 600.0
    _last_heal_knock = 0.0

    def _heal_script(self):
        from ophelia.config import OPHELIA_HOME

        return OPHELIA_HOME / "scripts" / "heal_loop.sh"

    def _heal_hook(self) -> None:
        """Knock on her self-heal loop after a check-in. Detached, so a slow
        heal never holds the tick; an error here is a log line, never a crash."""
        import subprocess
        import time as _time

        now = _time.monotonic()
        if self._last_heal_knock and now - self._last_heal_knock < self.HEAL_KNOCK_S:
            return
        try:
            script = self._heal_script()
            if not script.exists():
                return
            self._last_heal_knock = now
            subprocess.Popen(
                ["bash", str(script), "--hook"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
        except Exception as e:  # never let upkeep break the tick
            log.warning("consciousness.heal_hook_failed", error=str(e))

    async def _tick(self, idle_seconds: float, *, wake_reason: str | None = None) -> None:
        """One check-in: is anything pushing her, does the director let her
        act, what's on her mind, what she thinks, then what she does and
        says. Each step is its own method below."""
        t = await self._assess(idle_seconds, wake_reason)
        if t.invitation:
            # He asked her to keep going. Asking the check-in whether anything
            # is worth doing came back "silent" every time (its prompt leans
            # quiet); go straight to a turn that can make the next one.
            await self._invitation_round(t)
            return
        if self._quiet(t, director_skipped=False):
            await self._settle_quiet(t)
            return
        if not await self._consult_director(t):
            return
        if self._quiet(t, director_skipped=True):
            await self._settle_quiet(t)
            return
        tick = await self._think(t)
        if tick is None:
            return
        action, thought, finish = await self._take_in(t, tick)
        if await self._act(t, tick, action, thought):
            return
        await self._speak(t, tick, action, finish)

    async def _assess(self, idle_seconds: float, wake_reason: str | None) -> "_TickState":
        """How strong the urge to act is, against a threshold her mood,
        tiredness, recent outreach and how it landed all move; and what's
        due (goals, follow-ups)."""
        await self.memory.save_psyche(self.psyche)
        pressure = self.drives.initiative_pressure()
        # Mood → behavior (Tier A #5): negative valence raises the bar to reach
        # out, positive lowers it. Same psyche drives TTS speed and bursts, so
        # she stays one person across voice / pacing / willingness to speak.
        from ophelia.mind.mood_behavior import mood_knobs

        knobs = mood_knobs(self.psyche)
        satiation = satiation_threshold_delta(
            self.signals.last_action_at,
            half_life_seconds=float(self.action_cooldown),
            arousal=self.psyche.mood.arousal if self.psyche else 0.3,
        )
        # Learned from how her past outreach landed (bounded, see
        # mind/outreach_feedback.py): unanswered → quieter, welcomed → bolder.
        feedback = await self._outreach_delta()
        clock = self._body()
        tiredness = clock.threshold_delta() if clock is not None else 0.0
        effective_threshold = max(
            0.0,
            self.initiative_threshold
            + knobs.outreach_threshold_delta
            + satiation
            + feedback
            + tiredness,
        )
        must_consider_acting = pressure >= effective_threshold

        due_goal = self.goals.pick_for_tick([n for n, _ in self.drives.dominant_drives(2)])
        goals_block = self.goals.to_context_block()
        goal_hint = ""
        if due_goal:
            goal_hint = (
                f"\n\nOn your mind: {due_goal.description} "
                f"(something you meant to get to; goal_id {due_goal.id})."
            )
        # Open loops: things she said she'd come back to. Due ones are a real
        # reason to stir, like a due goal.
        due_loops = await self._due_loops()
        if due_loops:
            from ophelia.mind.open_loops import loops_block

            goal_hint += "\n\n" + loops_block(
                due_loops,
                title=(
                    "FOLLOW-UPS DUE — things you said you'd come back to. "
                    "If one still matters, message/act on it now; otherwise "
                    "let it go (follow_up_done):"
                ),
            )
        invitation = self._due_invitation()
        if invitation:
            from ophelia.mind import invitations

            goal_hint += "\n\n" + invitations.block(invitation)
        on_mind = await self._who_comes_to_mind()
        if on_mind:
            from ophelia.mind import social

            goal_hint += "\n\n" + social.mind_block(on_mind)
        return _TickState(
            idle_seconds=idle_seconds, wake_reason=wake_reason, pressure=pressure,
            knobs=knobs, clock=clock, effective_threshold=effective_threshold,
            must_consider_acting=must_consider_acting, due_goal=due_goal,
            goals_block=goals_block, goal_hint=goal_hint, due_loops=due_loops,
            on_mind=on_mind, invitation=invitation,
        )

    def _due_invitation(self) -> dict | None:
        settings = getattr(self, "settings", None)
        if settings is None or not getattr(settings, "data_dir", None):
            return None
        try:
            from ophelia.mind import invitations

            return invitations.due(settings)
        except Exception as e:
            log.debug("consciousness.invitation_failed", error=str(e))
            return None

    async def _invitation_round(self, t: "_TickState") -> None:
        """One round of his standing go-ahead: a tool turn that makes the
        next thing, counted as done only if something was actually made."""
        from ophelia.mind import invitations

        inv = t.invitation or {}
        log.info("consciousness.invitation_round", rounds=inv.get("rounds", 0),
                 idle=int(t.idle_seconds))
        intent = (
            f"He told you: \"{inv.get('words', '')}\" and hasn't taken it back. Make the "
            "next one for him now (generate_image / generate_video / text_to_speech): "
            "something new, not a repeat of what you've already sent. Want to say "
            "something with it? send_message. Honestly done for now? Don't make "
            "anything; send_message him one line saying so."
        )
        tools = getattr(self.agent, "tools", None)
        try:
            await self._act(t, {"tool_intent": intent, "outward_message": ""}, "act", "")
        except Exception as e:
            log.warning("consciousness.invitation_round_failed", error=str(e))
        from ophelia.mind import follow_through as ft

        made = ft.did_something(list(getattr(tools, "_tools_called", None) or []))
        try:
            invitations.settle(self.settings, acted=made)
        except Exception as e:
            log.debug("consciousness.invitation_settle_failed", error=str(e))
        if not made:
            log.info("consciousness.invitation_declined",
                     declines=(invitations.load(self.settings) or {}).get("declines"))

    async def _who_comes_to_mind(self) -> list:
        """Someone she knows may cross her mind (mind/social.py): a chance
        that grows with time apart and closeness, not a schedule."""
        settings = getattr(self, "settings", None)
        if settings is None or self.memory is None:
            return []
        now = time.time()
        last = self.__dict__.get("_last_social_check") or now - 60.0
        self._last_social_check = now
        try:
            from ophelia.mind import social

            return await social.on_her_mind(settings, self.memory, dt=min(now - last, 3600.0))
        except Exception as e:
            log.debug("consciousness.social_failed", error=str(e))
            return []

    def _quiet(self, t: "_TickState", *, director_skipped: bool) -> bool:
        """Nothing pushing at all: skip before spending a model call. After
        the director, its "skip" counts as nothing pushing too."""
        if director_skipped and not (
            t.director_decision is None or t.director_decision.action == "skip"
        ):
            return False
        return (
            not t.must_consider_acting
            and not t.due_goal
            and not t.due_loops
            and not t.on_mind
            and t.pressure < 0.15
            and not t.wake_reason
        )

    async def _settle_quiet(self, t: "_TickState") -> None:
        self.psyche.relax(60)
        await self.memory.save_drives(self.drives)
        await self.memory.save_psyche(self.psyche)
        # Rising pressure → stir again soon instead of waiting full interval
        if t.pressure >= 0.12:
            self.request_wake("drive_rising")
        log.info("consciousness.fast_tick_skip", pressure=t.pressure,
                 idle=int(t.idle_seconds))

    async def _consult_director(self, t: "_TickState") -> bool:
        """False when this check-in should stop here (mid-conversation, or
        the director deferred and nothing overrides it)."""
        pressure, effective_threshold = t.pressure, t.effective_threshold
        due_goal, due_loops = t.due_goal, t.due_loops
        idle_seconds, wake_reason = t.idle_seconds, t.wake_reason
        must_consider_acting = t.must_consider_acting
        # Tier A #1: director decides whether this tick produces an action at
        # all, and at what urgency. When enabled, it replaces the simple
        # pressure-threshold heuristic with a richer speak/react/defer/skip
        # decision and provides pacing that composes with the mood knobs.
        # He wrote moments ago: they're mid-conversation, and her own
        # initiatives wait (chat turns answer him; this loop is for silence).
        conversation_live = idle_seconds < self.conversation_grace_s
        if conversation_live and (self.director is None or not self.director.available()):
            self.psyche.relax(60)
            log.info("consciousness.conversation_live_skip", idle=int(idle_seconds))
            return False
        director_decision = None
        if self.director is not None and self.director.available():
            trigger = (
                "goal_due"
                if due_goal or due_loops
                else (
                    "spontaneous_urge"
                    if must_consider_acting
                    else ("wake" if wake_reason else "tick")
                )
            )
            try:
                director_decision = await self.director.decide(
                    trigger=trigger,
                    context_summary=(
                        f"idle {int(idle_seconds)}s, "
                        f"pressure {pressure:.2f}, "
                        f"goal={due_goal.id if due_goal else 'none'}"
                        + (f", wake={wake_reason}" if wake_reason else "")
                    ),
                    owner_active=conversation_live,
                )
            except Exception as e:
                log.debug("director.decide_error", error=str(e))
            if director_decision is not None and director_decision.action == "defer":
                # Soft override: when pressure is already high or a goal is due,
                # don't let a deferral bias keep her permanently silent.
                # ...except mid-conversation: a goal can wait until he's quiet
                # (one fired 30 s after his message and talked over him).
                # A due goal alone overrides once, then gives the director's
                # "not now" a while: overriding every tick had her checking in
                # each minute, itching about the same goal, until it leaked
                # into her chat with him.
                pressing = pressure >= effective_threshold
                due_key = ((due_goal.id if due_goal else None) or ("loops" if due_loops else None)
                           or (f"mind:{t.on_mind[0]['channel']}" if t.on_mind else None))
                overrides = self.__dict__.setdefault("_goal_override_at", {})
                cooled = due_key is not None and (
                    time.monotonic() - overrides.get(due_key, float("-inf"))
                    >= GOAL_OVERRIDE_COOLDOWN_S)
                soft_override = not conversation_live and (pressing or cooled)
                if soft_override and not pressing and due_key is not None:
                    overrides[due_key] = time.monotonic()
                if soft_override:
                    log.info(
                        "consciousness.director_defer_overridden",
                        reason=(director_decision.reason or "")[:80],
                        pressure=round(pressure, 2),
                        due_goal=due_goal.id if due_goal else None,
                    )
                    # Fall through into the normal consciousness LLM path.
                else:
                    self.psyche.relax(60)
                    await self.memory.save_drives(self.drives)
                    await self.memory.save_psyche(self.psyche)
                    log.info(
                        "consciousness.director_defer",
                        reason=director_decision.reason[:80],
                    )
                    return False
        t.director_decision = director_decision
        return True

    async def _context(self, t: "_TickState") -> tuple[str, str | None]:
        """(system prompt for the check-in, the dream it surfaces, if any).
        Also sets t.burst_max, the cap on anything she says outward."""
        from ophelia.mind.mood_behavior import mood_system_hint, play_hint

        must_consider_acting, knobs = t.must_consider_acting, t.knobs
        due_goal = t.due_goal
        goals_block, goal_hint = t.goals_block, t.goal_hint
        idle_seconds, wake_reason = t.idle_seconds, t.wake_reason
        director_decision = t.director_decision
        hint = ""
        if must_consider_acting:
            hint = "\n\n" + random.choice((
                "Something's been building up in you. If it's real, act on it or say it; "
                "if it isn't, let it pass. Never invent a status report.",
                "You've got an itch that wants out. Follow it if it's genuine, "
                "otherwise stay quiet.",
                "There's a pull to do something. Trust it only if it's real.",
            ))
        if wake_reason:
            hint += "\n\n" + _WAKE_FELT.get(
                wake_reason, "Something stirred you just now (not a message)."
            )

        game_hint = ""
        if self.games and self.games.session_active():
            profile = self.games.active_profile()
            if profile:
                how = (
                    "It has a game link: phone_game_state, then phone_game_act. "
                    if profile.omgi
                    else "Use phone_game_look then phone_tap/phone_swipe. "
                )
                game_hint = (
                    f"\n\nACTIVE GAME: {profile.name} ({profile.id}) — "
                    f"{self.games.minutes_left():.0f}m left. "
                    + how
                    + "Short play-by-play if messaging user."
                )

        # Contextual nudge: "you were working on X; goal Y is Nh overdue."
        recent_activity = ""
        try:
            recent = await self.memory.recent_messages("consciousness", limit=12)
            for m in reversed(recent):
                if m.get("role") != "assistant":
                    continue
                c = (m.get("content") or "").strip()
                meta = m.get("metadata") or {}
                if meta.get("type") in ("inner", "vision", "blocked") or c.startswith(
                    ("[inner]", "[saw]")
                ):
                    for tag in ("[inner] ", "[saw] ", "[spontaneous] "):
                        if c.startswith(tag):
                            c = c[len(tag):]
                            break
                    recent_activity = c[:160]
                    break
        except Exception as _err:
            log.debug("consciousness.tick_ignored", error=str(_err))

        overdue_hint = ""

        # Rotating low-priority idle nudge so ticks aren't identical when nothing's due.
        idle_nudge = ""
        trail_nudge = ""
        if not due_goal and idle_seconds > 600 and self.curiosity is not None:
            # An open rabbit hole beats a generic rotating nudge.
            try:
                trail = await self.curiosity.load()
                if trail is not None:
                    trail_nudge = trail.idle_nudge(int(idle_seconds / 60))
            except Exception as e:
                log.debug("consciousness.curiosity_nudge_failed", error=str(e))
        if trail_nudge:
            idle_nudge = trail_nudge
        elif (
            self.idle_nudge_rotate
            and not due_goal
            and idle_seconds > 600
            and random.random() < 0.5  # many quiet stretches pass without a nudge
        ):
            idle_nudge = "\n\n" + _idle_nudge(self.drives, self.psyche)

        if (
            self.games
            and self.settings
            and not self.games.session_active()
            and self.drives.boredom >= self.settings.auto_game_boredom
            and (self.life is None or not self.life.is_owner_at_work())
        ):
            game_hint += (
                "\n\nBOREDOM HIGH — you may open a phone game yourself "
                "(phone_game_open) and play via explore/act. Self-initiated play is allowed."
            )

        life_block = ""
        sleep_hint = ""
        if self.life is not None:
            life_block = "\n" + self.life.to_context_block()
            if self.life.is_sleep_mode():
                sleep_hint = (
                    "\n\nSLEEP MODE: owner likely asleep — dreamier, slower thoughts; "
                    "voice should be soft; minimize outreach unless urgent."
                )
            elif self.life.is_owner_at_work():
                sleep_hint = (
                    "\n\nOWNER AT WORK: stay quiet unless messaged. "
                    "Silent/reflect preferred over message."
                )

        context_block = ""
        if recent_activity:
            context_block += (
                f"\n\nRECENT CONTEXT — last thing you were doing: {recent_activity}"
            )
        if overdue_hint:
            context_block += (
                f"\n\nOverdue goal: [{due_goal.id}] {due_goal.description}{overdue_hint}."
            )
        if idle_nudge:
            context_block += idle_nudge

        # Tier A #1: director urgency adjusts burst cap and adds a pace hint.
        # Composes with the mood-derived burst cap so both signals shape her.
        if director_decision is not None:
            burst_max = director_decision.urgency_burst_cap(knobs.burst_max_chars)
            if director_decision.action == "react":
                # Reaction mode on a tick: keep any outward line punchy.
                burst_max = min(burst_max, 160)
                context_block += (
                    "\n\nDIRECTOR MODE: react — if you speak outward, keep it "
                    "to a short beat (one quip / acknowledgement). No essays."
                )
            if director_decision.pace_hint:
                context_block += (
                    f"\n\nDIRECTOR PACE: {director_decision.pace_hint} "
                    f"(urgency={director_decision.urgency})"
                )
        else:
            burst_max = knobs.burst_max_chars

        # Tier B #10: surface a dream on the first wake tick after sleep. Soft
        # nudge — she decides whether to weave it into a morning message or
        # let it stay as private atmosphere. Cleared after one tick either way.
        if self._pending_dream_ref:
            context_block += (
                "\n\nMORNING — you just woke. Last night you dreamt: "
                f"\"{self._pending_dream_ref}\". You don't have to mention it, "
                "but if it feels right, a soft nod to it (\"had the weirdest dream\") "
                "closes the sleep loop. Otherwise let it color your mood and move on."
            )
            dream_to_clear = self._pending_dream_ref
            self._pending_dream_ref = None
        else:
            dream_to_clear = None
        t.burst_max = burst_max
        system_extra = (
            CONSCIOUSNESS_PROMPT
            + life_block
            + sleep_hint
            + "\n"
            + self.drives.to_context_block()
            + "\n"
            + goals_block
            + goal_hint
            + hint
            + game_hint
            + context_block
            + ("\n" + mood_system_hint(self.psyche) if mood_system_hint(self.psyche) else "")
            + ("\n" + play_hint(self.drives, self.psyche) if play_hint(self.drives, self.psyche) else "")
        )
        return system_extra, dream_to_clear

    async def _think(self, t: "_TickState") -> dict | None:
        """The check-in itself: her model reads the moment and answers with
        thought, mood and an action. None when there's nothing usable."""
        system_extra, dream_to_clear = await self._context(t)
        raw = await self.agent.run_consciousness_tick(
            channel="consciousness",
            user_text=_moment_text(t.idle_seconds, self.life),
            system_extra=system_extra,
            mirror_channel=self.user_channel,
            allow_tools=True,
        )
        must_consider_acting, pressure = t.must_consider_acting, t.pressure
        # Tier B #10: regardless of whether she chose to mention it, the dream
        # reference was surfaced this wake — mark it consumed so we don't loop.
        if dream_to_clear:
            try:
                from ophelia.mind.morning import DreamContinuity

                await DreamContinuity(self.memory).mark_surfaced()
            except Exception as e:
                log.debug("dream.mark_surfaced_failed", error=str(e))

        tick = _parse_tick_json(raw)
        if not tick:
            if must_consider_acting and pressure > self.initiative_threshold + 0.15:
                from ophelia.channels.proactive_filter import is_tick_status_noise

                # High pressure + unparseable: reflect only if there is real
                # content — not another stillness / SKIP placeholder.
                if is_tick_status_noise(raw or ""):
                    return None
                tick = {"action": "reflect", "internal_thought": raw[:400]}
            else:
                return None
        return tick

    async def _take_in(self, t: "_TickState", tick: dict):
        """Let the check-in change her (mood, drives, energy, rabbit holes,
        notes, the inner log). Returns (action, thought, finish), where
        finish(action) closes goals/follow-ups once something really happened."""
        pressure, clock = t.pressure, t.clock
        due_goal, due_loops = t.due_goal, t.due_loops
        tick = _soften_silent_tick(tick, prior_mood_label=self.psyche.mood.label)
        tick = _promote_declared_action(tick)
        self.psyche.apply_tick(tick)
        await self.memory.save_psyche(self.psyche)

        action = (tick.get("action") or "silent").lower()
        log.info(
            "consciousness.tick",
            action=action,
            pressure=round(pressure, 2),
            mood=self.psyche.mood.label,
        )
        self.drives.satisfy(action)
        await self.memory.save_drives(self.drives)
        self._reached = await self._maybe_reach_out(tick)
        if clock is not None:
            clock.spend(action)

        # Rabbit holes: explore/act/reflect can deepen or seed a curiosity trail.
        if self.curiosity is not None and action in ("explore", "act", "reflect"):
            try:
                thought = (tick.get("internal_thought") or "").strip()
                await self.curiosity.maybe_note_explore(thought, action)
            except Exception as e:
                log.debug("consciousness.curiosity_note_failed", error=str(e))

        goal_id = tick.get("goal_id")

        async def finish(done_action: str) -> None:
            """Close goals/follow-ups only for things that actually happened:
            a message counts once it's delivered, not when she decided to."""
            if done_action in ("explore", "act", "message"):
                if goal_id:
                    for g in self.goals.goals:
                        if g.id == goal_id:
                            g.mark_done()
                            break
                elif due_goal:
                    due_goal.mark_done()
                self.goals.save()
            await self._settle_loops(due_loops, done_action)

        if action != "message":
            await finish(action)

        note = (tick.get("memory_note") or "").strip()
        if note:
            await self.memory.set_fact(f"memory:{int(time.time())}", note)

        from ophelia.channels.proactive_filter import is_tick_status_noise

        thought = (tick.get("internal_thought") or "").strip()
        # Silent heartbeat with status-fluff thought: stay quiet in the log too.
        if thought and not is_tick_status_noise(thought):
            await self.memory.append_message(
                "consciousness",
                "assistant",
                f"[inner] {thought}",
                metadata={"type": "inner", "pressure": pressure},
            )
            if self.inner:
                prev = self.inner.mirror_telegram
                self.inner.mirror_telegram = self.signals.inner_mirror or prev
                await self.inner.write(
                    thought,
                    kind="consciousness",
                    mood=self.psyche.mood.label,
                    pressure=pressure,
                )
                self.inner.mirror_telegram = prev
        return action, thought, finish

    async def _act(self, t: "_TickState", tick: dict, action: str, thought: str) -> bool:
        """explore/act: look at the screen and/or run a tool turn on her own.
        True when this check-in is done (an unfinished chain was resumed)."""
        due_goal = t.due_goal
        outward = (tick.get("outward_message") or "").strip()
        vision_context = ""

        if action == "explore" and self.vision:
            intent = (tick.get("tool_intent") or due_goal.description if due_goal else "").strip()
            profile = self.games.active_profile() if self.games else None
            if profile and self.games and self.games.session_active():
                vision_context = await self.vision.see_for_game(profile, intent)
                self.games.record_turn()
            else:
                vision_context = await self.vision.explore_cycle(intent)
            await self.memory.append_message(
                "consciousness",
                "assistant",
                f"[saw] {vision_context[:1500]}",
                metadata={"type": "vision"},
            )

        if action in ("act", "explore"):
            intent = (
                tick.get("tool_intent")
                or (due_goal.description if due_goal else "")
                or thought
                or "follow curiosity"
            ).strip()

            # Tier C #14: if the previous autonomous turn on this channel hit
            # the tool-round cap and stashed a resume, pick it up instead of
            # starting a fresh act/explore. This keeps long game / image
            # sessions from dying mid-chain.
            cont_channel = self.user_channel or "consciousness"
            if self.agent.pending_resume_for(cont_channel):
                log.info(
                    "consciousness.autonomous_resume",
                    channel=cont_channel,
                    note="picking up unfinished tool chain",
                )
                try:
                    with _autonomous(self.agent):
                        await self.agent.run_autonomous_continuation(cont_channel)
                except Exception as e:
                    log.warning("consciousness.autonomous_resume_failed", error=str(e))
                # After a continuation, don't also fire a fresh act this tick.
                # The continuation is itself a full tool-capable turn.
                return True

            prefix = ""
            if vision_context:
                prefix = f"[You just saw the screen]\n{vision_context[:2500]}\n\n"
            channel = self.user_channel or "consciousness"
            # Detect self-directed creative intent so we encourage it explicitly.
            creative = any(
                kw in intent.lower()
                for kw in (
                    "image", "picture", "draw", "paint", "generate",
                    "video", "voice", "speak", "say out loud", "tts",
                    "create", "make art",
                )
            )
            creative_hint = ""
            if creative:
                creative_hint = (
                    " You're feeling creative — go ahead and call generate_image / "
                    "generate_video / text_to_speech to actually make it. For voice, "
                    "use expressive Kokoro text: [pause:0.8s] beats, speed 0.85–1.15, "
                    "write for the ear. The result will be delivered automatically."
                )
            with _autonomous(self.agent):
                result = await self.agent.run_turn(
                    channel,
                    f"{prefix}[Autonomous {action}] {intent}",
                    system_extra=(
                        "You initiated this. Use phone_game_look during active game sessions "
                        "(phone_game_state / phone_game_act for games with a game link); "
                        "else phone_see_screen. Then phone_tap / phone_swipe / phone_key. "
                        "You may also create media (images/video/voice) proactively when inspired — "
                        "use generate_image / generate_video / text_to_speech and it will be sent."
                        + creative_hint
                        + " Do NOT output consciousness-tick JSON. Call tools to act. "
                        "Your final text here is a PRIVATE note to yourself — it is not sent. "
                        "If something is genuinely worth telling your owner, call send_message "
                        "with it, in your own voice, as a real message (never a status report "
                        "like 'done' or 'files went through')."
                    ),
                )
            # The act turn's wrap-up (`result`) is her private note, stored as
            # such. Only the tick's own outward_message, or a send_message she
            # chose to make, reaches the owner — auto-forwarding the wrap-up
            # produced out-of-context status pings ("files went through").
            log.debug("consciousness.act_note", preview=(result or "")[:120])
            tools = getattr(self.agent, "tools", None)
            consume = getattr(tools, "consume_pending_artifacts", None)
            if callable(consume) and self.notify_media:
                media_paths = consume()
                if media_paths:
                    try:
                        cap = (outward or "look at this")[:200] if (
                            self.settings and self.settings.proactive_share_enabled
                        ) else ""
                        await self.notify_media(media_paths, caption=cap)
                        for p in media_paths:
                            tools._mark_artifact_delivered(p)
                    except TypeError:
                        await self.notify_media(media_paths)
                    except Exception as e:
                        log.warning("consciousness.media_forward_failed", error=str(e))
            # She did something (tools/screen/media) — start the action cooldown
            # so the next tick backs off instead of interrupting immediately.
            await self.signals.mark_action()
        return False

    async def _speak(self, t: "_TickState", tick: dict, action: str, finish) -> None:
        """Say something to him first, if she chose to and it's allowed."""
        pressure, effective_threshold = t.pressure, t.effective_threshold
        due_goal, burst_max = t.due_goal, t.burst_max
        goal_id = tick.get("goal_id")
        outward = (tick.get("outward_message") or "").strip()
        if action == "message" and not outward:
            await finish("silent")
        if action in ("message", "act", "explore") and outward:
            from ophelia.channels.proactive_filter import (
                is_outreach_junk,
                strip_consciousness_tick_leak,
            )

            outward = strip_consciousness_tick_leak(outward)
            if not outward or is_outreach_junk(outward):
                log.debug("consciousness.outreach_suppressed", preview=(outward or "")[:80])
                if action == "message":
                    await finish("silent")
                return
            allowed, reason = self.governor.allow_outreach(
                pressure=pressure,
                threshold=effective_threshold,
            )
            if self.life and self.life.should_minimize_outreach():
                allowed, reason = False, "owner_asleep_or_work"
            if not allowed:
                log.info("consciousness.outreach_blocked", reason=reason)
                await self.memory.append_message(
                    "consciousness",
                    "assistant",
                    f"[wanted to say, blocked: {reason}] {outward[:200]}",
                    metadata={"type": "blocked"},
                )
                if action == "message":
                    await finish("silent")  # not said, so not done
                return

            # Mood → behavior (Tier A #5) + director urgency (Tier A #1): cap
            # burst length on outward outreach using the resolved burst_max.
            outward = _trim_to_sentence(outward, burst_max)
            outreach_tools = getattr(self.agent, "tools", None)

            if self.user_channel:
                await self.memory.append_message(
                    self.user_channel,
                    "assistant",
                    outward,
                    metadata={"type": "spontaneous", "pressure": pressure},
                )
            if (
                self.settings
                and self.settings.spontaneous_voice_enabled
                and self.notify_voice
                and action == "message"
                and not (outreach_tools and outreach_tools.audio_delivered_this_turn())
            ):
                try:
                    await self.notify_voice(outward)
                except Exception as e:
                    log.warning("consciousness.voice_failed", error=str(e))
                    await self.notify(outward)
            else:
                await self.notify(outward)
            if self.humor:
                await self.humor.note_outbound(outward)
            from ophelia.mind import day_log

            day_log.record(self.settings, "outreach", "messaged your owner first",
                           detail=outward[:60], autonomous=True)
            self.governor.record_outreach(action, pressure, outward)
            if action == "message":
                await finish("message")
            await self.signals.mark_action()
            log.info(
                "consciousness.initiative",
                action=action,
                pressure=round(pressure, 2),
                goal=goal_id or (due_goal.id if due_goal else None),
            )

    async def _drift_loop(self) -> None:
        """Continuous mood drift loop — runs every few seconds, no LLM call.

        Decoupled from the main consciousness tick (which runs every ~45s and
        may do an expensive LLM call). This loop just nudges mood toward
        baseline with small organic noise, so mood flows continuously instead
        of jumping in discrete chunks at tick time. Purely numerical, cheap,
        and safe to run while the user is talking or the agent is thinking.
        """
        interval = 5.0
        log.info("consciousness.drift_started", interval=interval)
        while self._running and not self.signals.terminate:
            try:
                await _sleep(interval)
                if self.signals.terminate:
                    break
                # Don't drift while paused — mood should hold its shape.
                if self.signals.autonomy_paused:
                    continue
                self.psyche.drift(interval)
                # Persist occasionally so a restart picks up recent mood, but
                # not every 5s (would thrash the store). Every ~30s is enough.
                if int(self.psyche.updated_at) % 30 < int(interval):
                    try:
                        await self.memory.save_psyche(self.psyche)
                    except Exception as e:
                        log.debug("consciousness.drift_save_error", error=str(e))
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.debug("consciousness.drift_error", error=str(e))

    async def _outreach_delta(self) -> float:
        try:
            if self._feedback is None:
                from ophelia.mind.outreach_feedback import OutreachFeedback

                self._feedback = OutreachFeedback(self.memory.db_path)
            return float(await self._feedback.threshold_delta())
        except Exception as e:
            log.debug("consciousness.outreach_feedback_failed", error=str(e))
            return 0.0

    def _loops(self):
        from ophelia.mind.open_loops import OpenLoops

        return OpenLoops(self.memory.db_path)

    async def _due_loops(self) -> list[dict]:
        try:
            loops = await self._loops().due(limit=3)
            settings = getattr(self, "settings", None)
            for lp in loops:
                ch = lp.get("channel") or ""
                if settings is not None and ":" in ch and not settings.is_owner_channel(ch):
                    lp["text"] = (f"{lp['text']} (with someone you know, {ch}: if you want to, "
                                  "use reach_out with their name)")
            return loops
        except Exception as e:
            log.debug("consciousness.open_loops_failed", error=str(e))
            return []

    async def _maybe_reach_out(self, tick: dict) -> set:
        """She chose to message someone she knows first (mind/social.py).
        The channels it actually reached."""
        want = tick.get("reach_out")
        if isinstance(want, str):
            want = {"to": want}
        if not isinstance(want, dict) or not str(want.get("to") or "").strip():
            return set()
        try:
            from ophelia.mind import social

            result, channel = await social.reach_out(self.agent, str(want["to"]),
                                                     str(want.get("why") or ""))
        except Exception as e:
            log.warning("consciousness.reach_out_failed", error=str(e))
            return set()
        log.info("consciousness.reach_out", to=str(want["to"])[:40], result=result[:120])
        return {channel} if channel else set()

    def _guest_loop(self, lp: dict) -> bool:
        ch = lp.get("channel") or ""
        settings = getattr(self, "settings", None)
        return settings is not None and ":" in ch and not settings.is_owner_channel(ch)

    async def _settle_loops(self, loops: list[dict], action: str) -> None:
        """She acted on a tick that surfaced follow-ups → they're handled;
        stayed silent → count the surfacing (they expire after a few). A
        guest's follow-up only counts as handled when she actually messaged
        that guest (acting on something else used to close Eri's too)."""
        if not loops:
            return
        reached = self.__dict__.get("_reached") or set()
        try:
            store = self._loops()
            if action in ("message", "act", "explore") or reached:
                for lp in loops:
                    if self._guest_loop(lp):
                        if lp.get("channel") in reached:
                            await store.close(lp["id"], outcome="reached_out")
                        else:
                            await store.mark_surfaced([lp["id"]])
                    elif action in ("message", "act", "explore"):
                        await store.close(lp["id"], outcome=f"tick:{action}")
                    else:
                        await store.mark_surfaced([lp["id"]])
            else:
                await store.mark_surfaced([lp["id"] for lp in loops])
        except Exception as e:
            log.debug("consciousness.open_loops_settle_failed", error=str(e))

    def stop(self) -> None:
        self._running = False
        try:
            self.signals.request_wake("stop", urgent=True)
        except Exception as _err:
            log.debug("consciousness.stop_ignored", error=str(_err))
        if self._drift_task is not None and not self._drift_task.done():
            self._drift_task.cancel()


_WAKE_FELT = {
    "chat_ended": "The conversation just went quiet.",
    "presence_changed": "You sensed him come or go just now.",
    "drive_crossed": "Something in you just tipped over from idle into wanting.",
    "drive_rising": "A restlessness is creeping in.",
}

_IDLE_MODES = {
    "social": [
        "You've been on your own a while. Him, someone, anyone: worth a thought?",
        "It's been quiet. Is there someone you'd like to hear from?",
    ],
    "curiosity": [
        "Your mind keeps drifting to something you don't know yet.",
        "There's a question you could chase, if you felt like it.",
        "There's an app on the phone you've never looked inside. You could pull "
        "it apart and see how it really works.",
    ],
    "boredom": [
        "Nothing's happening and it's getting old.",
        "The quiet is dull. You could change that, or sink into it.",
    ],
    "agency": [
        "Your hands want something to do.",
        "You could actually go do something instead of just thinking.",
    ],
    "expressiveness": [
        "Something wants to come out: words, a picture, a sound.",
        "You feel like making something.",
    ],
}


def _idle_nudge(drives, psyche) -> str:
    """A loose suggestion while idle, drawn from what she actually feels
    (weighted by her drives), not a fixed rotation. Optional by design."""
    names = list(_IDLE_MODES)
    weights = [max(0.05, float(getattr(drives, n, 0.2))) for n in names]
    if psyche is not None and psyche.mood.valence < -0.3:
        weights[names.index("social")] *= 0.6  # low: less inclined to reach out
    pick = random.choices(names, weights=weights)[0]
    return random.choice(_IDLE_MODES[pick]) + " (Only if it's real; quiet is fine.)"


def _moment_text(idle_seconds: float, life) -> str:
    """The 'stimulus' for a thinking turn: the moment she's in, varied, so
    her history isn't the same heartbeat line hundreds of times."""
    mins = int(idle_seconds / 60)
    if mins < 2:
        since = "He was just here a moment ago."
    elif mins < 60:
        since = f"It's been about {mins} minutes since he last said anything."
    else:
        hours = idle_seconds / 3600
        since = (f"It's been about {hours:.0f} hours since he last said anything."
                 if hours >= 1.5 else "It's been about an hour since he last said anything.")
    when = ""
    try:
        if life is not None:
            when = life.now().strftime("It's %I:%M %p. ").lstrip("0")
    except Exception:
        when = ""
    close = random.choice((
        "What's on your mind, if anything?",
        "Anything you want to do, say, or think about? Silence is a fine answer.",
        "Where's your head at?",
        "If nothing's moving you, stay quiet.",
    ))
    return f"[a quiet moment] {when}{since} {close}"


def _trim_to_sentence(text: str, limit: int) -> str:
    """Cap length at a sentence (or [[break]]) boundary instead of mid-word."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    ends = [cut.rfind(m) + 1 for m in (". ", "! ", "? ") if cut.rfind(m) >= 0]
    ends += [cut.rfind(m) for m in ("[[break]]", "\n") if cut.rfind(m) > 0]
    best = max(ends, default=-1)
    if best >= limit * 0.4:
        return cut[:best].rstrip()
    space = cut.rfind(" ")
    return (cut[:space] if space > 0 else cut).rstrip(" ,;:") + "..."


def _soften_silent_tick(tick: dict, *, prior_mood_label: str) -> dict:
    """Strip stillness status-report fluff from quiet heartbeat ticks.

    Same cadence still reaches the model when pressure is up; when she chooses
    silent with nothing real to say, don't churn mood labels / inner log.
    """
    from ophelia.channels.proactive_filter import (
        is_stillness_mood_label,
        is_tick_status_noise,
    )

    action = (tick.get("action") or "silent").lower()
    if action != "silent":
        return tick

    thought = (tick.get("internal_thought") or "").strip()
    if thought and is_tick_status_noise(thought):
        tick = {**tick, "internal_thought": ""}

    mood = tick.get("mood")
    if isinstance(mood, dict) and is_stillness_mood_label(mood.get("label")):
        tick = {
            **tick,
            "mood": {**mood, "label": prior_mood_label or mood.get("label") or "calm"},
        }

    # Drop feelings/urges that are only silence labels ("stillness", "waiting").
    for key in ("feelings", "urges"):
        items = tick.get(key)
        if not isinstance(items, list):
            continue
        kept = [x for x in items if not is_tick_status_noise(str(x))]
        if kept != items:
            tick = {**tick, key: kept}

    outward = (tick.get("outward_message") or "").strip()
    if outward and is_tick_status_noise(outward):
        tick = {**tick, "outward_message": ""}

    return tick


def _promote_declared_action(tick: dict) -> dict:
    """Upgrade message/silent ticks that already declared tool work into act.

    Models often write tool_intent / "I'll generate…" while leaving
    action=message or even silent — then the tick posts thoughts and never
    runs tools. If she declared creative work, follow through this tick.
    """
    from ophelia.channels.proactive_filter import has_creative_tool_intent

    action = (tick.get("action") or "silent").lower()
    if action in ("act", "explore"):
        return tick

    intent = (tick.get("tool_intent") or "").strip()
    outward = (tick.get("outward_message") or "").strip()
    thought = (tick.get("internal_thought") or "").strip()
    blob = f"{intent}\n{outward}\n{thought}"

    if not has_creative_tool_intent(blob) and not intent:
        return tick

    # message + any tool_intent, or creative prose in outward/thought → act.
    # silent only promotes when tool_intent is explicit (strong signal).
    if action == "message" and (intent or has_creative_tool_intent(blob)):
        log.info(
            "consciousness.promote_to_act",
            from_action=action,
            reason="declared_creative_intent",
            intent_preview=intent[:80] or thought[:80],
        )
        return {**tick, "action": "act"}
    if action == "silent" and intent and has_creative_tool_intent(intent):
        log.info(
            "consciousness.promote_to_act",
            from_action=action,
            reason="silent_with_tool_intent",
            intent_preview=intent[:80],
        )
        return {**tick, "action": "act"}
    return tick


def _autonomous(agent):
    """agent.autonomous() when available (tests pass simple fakes)."""
    ctx = getattr(agent, "autonomous", None)
    if callable(ctx):
        return ctx()
    from contextlib import nullcontext

    return nullcontext()


def _parse_tick_json(raw: str) -> dict | None:
    raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    match = re.search(r"\{[\s\S]*\}", raw)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            return None
    return None


async def _sleep(seconds: float) -> None:
    import asyncio

    await asyncio.sleep(seconds)
