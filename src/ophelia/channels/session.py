"""Shared user message handling for all chat gateways."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import structlog

from ophelia.core.background import spawn
from ophelia.android.games import GameStore
from ophelia.channels.chat_actions import ChatActions
from ophelia.channels.chat_log import ChatLogger
from ophelia.channels.media_reply import artifact_paths_in_text
from ophelia.channels.message_split import split_messages
from ophelia.android.vision import ScreenVision
from ophelia.core.agent_loop import AgentLoop
from ophelia.core.signals import Signals
from ophelia.memory.store import MemoryStore
from ophelia.media.tts_context import tts_turn_extra

log = structlog.get_logger()

ReplyFn = Callable[[str], Awaitable[None]]
MediaReplyFn = Callable[[Path, str], Awaitable[bool]]
LogHookFn = Callable[[dict], Awaitable[None]]
SendToGuestFn = Callable[[str, int, str], Awaitable[bool]]


def _sender_id(channel: str) -> str:
    """Extract the platform id from a 'platform:id' channel string."""
    return channel.split(":", 1)[1] if ":" in channel else channel


def guest_welcome_message() -> str:
    """The first-visit welcome shown to a newly-approved guest.

    Prepended to the guest's first real reply (not replacing it) so they get
    expectations set without losing the answer to the thing they actually
    asked. Mentioned capabilities match what guest mode actually allows:
    chat, web search, sharing images and short videos (1:1, lower res), and
    occasional voice notes. Excluded: owner's personal info, identity-shaping
    tools, phone control.
    """
    return (
        "Hey — you're talking to Ophelia. Quick heads-up on how this works:\n"
        "• I'll chat with you, search the web, and share what I know.\n"
        "• I can make images and short videos for you (square, standard quality).\n"
        "• Sometimes I'll send a voice note if it fits.\n"
        "• I won't share my owner's personal info, and you can't change who I am "
        "or poke at my phone.\n"
        "Otherwise — I'm around. What's up?"
    )


# "stop", "now", "wait"...: he's not asking, the task stops.
import re as _re  # noqa: E402

_FORCE_INTERRUPT = _re.compile(
    r"^\s*(stop|wait|hold on|hang on|pause|cancel|nevermind|never mind|forget it|"
    r"enough)\b|\b(right now|stop (that|it|what you'?re doing)|drop (it|that))\b", _re.I)
# Said when she chose without a line of her own.
_CHOICE_LINES = {
    "interrupt": "Dropping that for now. What's up?",
    "fold": "Adding that in.",
    "finish": "Nearly done, give me a minute.",
    "deadline": "Okay, that's taking too long. Stopping it.",
}
_STOP_WAIT_S = 120.0  # longest a stop waits for the current step to finish


@dataclass
class _ChatTurn:
    """One incoming message being answered."""
    channel: str
    text: str
    reply: Any
    is_owner: bool
    media_reply: Any
    log_context: dict | None
    actions: Any
    started: float
    sender_id: Any
    logger: Any
    sent: int = 0  # chunks sent so far (the first one is paced differently)
    is_friend: bool = False  # a guest the owner trusts more (channels/friends.py)


class ChannelSession:
    """Run agent turns and shared slash/bang commands."""

    WELCOME = (
        "Ophelia online.\n"
        "Commands: /status /pause /resume /update /voice /listen /inner /game /models /help\n"
        "(Telegram: /command — Discord: !command)"
    )

    def __init__(
        self,
        agent: AgentLoop,
        signals: Signals,
        memory: MemoryStore,
        drives: DriveState,
        *,
        games: GameStore | None = None,
        vision: ScreenVision | None = None,
    ) -> None:
        self.agent = agent
        self.signals = signals
        self.memory = memory
        self.drives = drives
        self.games = games
        self.vision = vision
        # Set by ChannelHub after construction so /tell, /suggest, and the
        # send_message_to_guest tool can route cross-platform DMs through the
        # correct gateway. None when running without a hub (e.g. CLI mode).
        self.hub: Any = None
        self._voice_reply: dict[str, bool] = {}
        self._chat_logger: ChatLogger | None = None
        self._side_locks: dict[str, asyncio.Lock] = {}
        self._following_through: set[str] = set()
        self._log_hooks: list[LogHookFn] = []
        self._current_log_context: dict | None = None

    def add_log_hook(self, hook: LogHookFn) -> None:
        self._log_hooks.append(hook)

    async def _emit_log_hook(self, entry: dict) -> None:
        for hook in self._log_hooks:
            try:
                await hook(entry)
            except Exception as e:
                log.warning("channel.log_hook_failed", error=str(e))

    def _logger(self) -> ChatLogger | None:
        if not self.agent.settings.chat_log_enabled:
            return None
        if self._chat_logger is None:
            self._chat_logger = ChatLogger.from_settings(self.agent.settings)
        return self._chat_logger

    async def log_outgoing(
        self,
        *,
        channel: str,
        text: str = "",
        media_path: Path | str | None = None,
        media_kind: str | None = None,
        role: str = "assistant",
    ) -> None:
        """Log an outbound message that DIDN'T come from a handle_chat reply.

        Proactive messages (consciousness ticks), guest DMs sent via
        send_message_to_guest / /tell, spontaneous voice notes, and
        proactive media all go through the gateway's send_proactive /
        send_to_user paths — which bypass handle_chat entirely. Without
        this, those sends are invisible to the chat log (the logging
        server), so the owner can't see what Ophelia said on her own
        initiative or to guests. This closes that gap.
        """
        logger = self._logger()
        if not logger:
            return
        settings = self.agent.settings
        is_owner = settings.is_owner_channel(channel)
        sender_id = _sender_id(channel)
        entry = {
            "channel": channel,
            "direction": "out",
            "text": text or None,
            "media_path": media_path,
            "media_kind": media_kind,
            "sender_id": sender_id,
            "is_owner": is_owner,
            "role": role,
            "log_context": None,
        }
        await logger.log(
            **{k: v for k, v in entry.items() if k != "log_context"}
        )
        await self._emit_log_hook(entry)

    def voice_enabled(self, channel: str, default: bool = False) -> bool:
        return self._voice_reply.get(channel, default)

    def set_voice(self, channel: str, enabled: bool) -> None:
        self._voice_reply[channel] = enabled

    async def _pace(self, chunk: str, *, first: bool, elapsed: float,
                    actions: ChatActions | None) -> None:
        """Wait like a person typing (channels/pacing.py), showing typing."""
        from ophelia.channels import pacing

        settings = self.agent.settings
        if not pacing.enabled(settings):
            return
        wait = pacing.typing_seconds(chunk, first=first, elapsed=elapsed)
        if first:
            wait += pacing.sleepy_seconds(settings)
        typing = actions.typing if actions is not None else None
        end = time.time() + wait
        while (left := end - time.time()) > 0.05:
            if typing is not None:
                try:
                    await typing()
                except Exception:
                    typing = None
            await asyncio.sleep(min(left, 4.5))

    async def _hold_while_quiet(self, channel: str, text: str, q, *, reply: ReplyFn,
                                media_reply: MediaReplyFn | None, log_context: dict | None,
                                actions: ChatActions | None, is_owner: bool = True) -> None:
        """She's giving him the silent treatment: keep his message (history,
        log) without answering, and come back to it when the time is up."""
        q.waiting.append(text)
        q.resume = {"reply": reply, "media_reply": media_reply, "log_context": log_context,
                    "actions": actions}
        self.signals.last_user_message_at = time.time()
        await self._log_inbound(channel, text, is_owner=is_owner, log_context=log_context)
        try:
            if is_owner:
                await self.agent.memory.append_message(channel, "user", text,
                                                       metadata={"type": "while_quiet"})
            else:  # a friend: their history lives with the other guests'
                await self.agent.memory.append_guest_message(channel, "user", text)
        except Exception as e:
            log.debug("quiet.store_failed", error=str(e))
        log.info("quiet.holding", channel=channel, waiting=len(q.waiting))
        if not q.comeback_scheduled:
            q.comeback_scheduled = True
            spawn(self._comeback(channel, q), name="comeback")

    async def _comeback(self, channel: str, q) -> None:
        from ophelia.mind import quiet

        await asyncio.sleep(max(0.0, q.until - time.time()))
        if quiet.active(channel) is not None or quiet._quiet.get(channel) is not q:
            return  # extended, ended early or replaced
        quiet.end(channel)
        plumbing = q.resume
        if not q.waiting or not plumbing.get("reply"):
            return
        await self.handle_chat(channel, quiet.comeback_note(q), plumbing["reply"],
                               media_reply=plumbing.get("media_reply"),
                               log_context=plumbing.get("log_context"),
                               actions=plumbing.get("actions"))

    async def note_reaction(self, channel: str, note: str, emoji: str) -> None:
        """He reacted to a message: it goes in their history (she sees it next
        time she replies, like noticing a ❤ on your message) and counts as
        feedback for her humor. No reply: people don't answer reactions."""
        settings = self.agent.settings
        is_owner = settings.is_owner_channel(channel)
        try:
            if is_owner:
                await self.agent.memory.append_message(
                    channel, "user", note, metadata={"type": "reaction_received"})
            else:
                await self.agent.memory.append_guest_message(channel, "user", note)
        except Exception as e:
            log.debug("reaction.note_failed", error=str(e))
        if is_owner and getattr(self.agent, "humor", None):
            try:
                await self.agent.humor.note_sticker_reaction(emoji)
            except Exception as e:
                log.debug("reaction.humor_failed", error=str(e))
        logger = self._logger()
        if logger:
            try:
                await logger.log(channel=channel, direction="in", text=note,
                                 sender_id=_sender_id(channel), is_owner=is_owner, role="user")
            except Exception as _err:
                log.debug("session.note_reaction_ignored", error=str(_err))
        log.info("reaction.received", channel=channel, emoji=emoji)

    async def _needs_action(self, channel: str, text: str, *, is_owner: bool) -> bool:
        """The tool-less reaction path can only talk. Skip it when he's asking
        her to act, or her last line promised something (mind/follow_through)."""
        from ophelia.mind import follow_through

        her_last = ""
        try:
            memory = self.agent.memory
            hist = await (memory.recent_messages(channel, limit=4) if is_owner
                          else memory.recent_guest(channel, limit=4))
            her_last = next((m.get("content") or "" for m in reversed(hist)
                             if m.get("role") == "assistant"), "")
        except Exception as _err:
            log.debug("session.needs_action_ignored", error=str(_err))
        if follow_through.needs_action(text, her_last):
            log.info("reaction.skipped_for_action", channel=channel, preview=text[:60])
            return True
        return False

    async def try_interject(
        self,
        channel: str,
        text: str,
        *,
        reply: ReplyFn | None = None,
        log_context: dict | None = None,
    ) -> bool:
        """If she's mid-task in a chat turn with the owner on ``channel``,
        handle ``text`` without waiting for the task: in parallel mode she
        answers at once while the task keeps going; in pause mode the task
        answers between steps. True when handled; False means run it as a
        normal turn."""
        from ophelia.core import interjections

        settings = self.agent.settings
        mode = settings.interjection_mode_resolved() if hasattr(
            settings, "interjection_mode_resolved") else "pause"
        if mode == "off" or not getattr(settings, "interjections_enabled", True):
            return False
        if not settings.is_owner_channel(channel) or text.strip().startswith("/"):
            return False
        self._owner_spoke()
        if not interjections.accepting(channel):
            return False
        self.signals.last_user_message_at = time.time()
        if mode == "choose" and reply is not None:
            return await self._choose_interjection(channel, text, reply,
                                                   log_context=log_context)
        if mode == "parallel" and reply is not None and await self._side_reply(
            channel, text, reply, log_context=log_context
        ):
            return True
        if not await interjections.offer(channel, text):
            return False
        await self._log_inbound(channel, text, is_owner=True, log_context=log_context)
        return True

    async def _choose_interjection(self, channel: str, text: str, reply: ReplyFn, *,
                                   log_context: dict | None) -> bool:
        """choose mode: she decides what his mid-task message gets, says so,
        and does it. True when handled here; False runs it as a normal turn
        (after the task stopped or finished)."""
        from ophelia.core import interjections

        settings = self.agent.settings
        if interjections.holding(channel):
            # He wrote again while she was finishing: no more waiting.
            choice, say, why = "interrupt", "", "he wrote again"
        elif _FORCE_INTERRUPT.search(text):
            choice, say, why = "interrupt", "", "he asked"
        else:
            choice, say = await self.agent.choose_interjection(channel, text)
            why = "her call"
        say = say or _CHOICE_LINES[choice]
        log.info("interjection.choice", channel=channel, choice=choice, why=why,
                 preview=text[:60])
        await self._send_logged(channel, reply, say, log_context=log_context)
        await self.agent._store(channel, "assistant", say, is_owner=True,
                                metadata={"type": "interjection_choice", "choice": choice})

        if choice == "fold":
            if await interjections.offer(channel, text):
                await self._log_inbound(channel, text, is_owner=True, log_context=log_context)
                return True
            return False  # the task ended first: a normal turn answers it
        if choice == "finish":
            interjections.hold(channel)
            try:
                deadline = float(getattr(settings, "interjection_finish_deadline_s", 180))
                if await interjections.wait_until_done(channel, deadline):
                    return False
                # Out of time: what she promised becomes an interrupt.
                log.info("interjection.deadline_hit", channel=channel, waited=deadline)
                await self._send_logged(channel, reply, _CHOICE_LINES["deadline"],
                                        log_context=log_context)
            finally:
                interjections.release(channel)
        interjections.request_stop(channel)
        await interjections.wait_until_done(channel, _STOP_WAIT_S)
        return False

    def _owner_spoke(self) -> None:
        """His message comes first: something she started on her own (a
        voice note, a thought) stops instead of landing on top of her reply."""
        from ophelia.core import interrupts

        interrupts.yield_to_owner()

    async def _side_reply(
        self, channel: str, text: str, reply: ReplyFn, *, log_context: dict | None
    ) -> bool:
        """Parallel mode: answer now while the task runs, then let the task
        know what was said. False (fall back to pause mode) on any failure."""
        from ophelia.core import interjections

        lock = self._side_locks.setdefault(channel, asyncio.Lock())
        async with lock:  # one quick reply at a time, in order
            try:
                answer = await self.agent.side_reply(channel, text)
            except Exception as e:
                log.warning("interjection.side_reply_failed", error=str(e))
                return False
            if not answer:
                return False
            await self._log_inbound(channel, text, is_owner=True, log_context=log_context)
            await self._send_logged(channel, reply, answer, log_context=log_context)
            interjections.post_answered(channel, text, answer)
            return True

    async def _send_logged(
        self, channel: str, reply: ReplyFn, text: str, *, log_context: dict | None
    ) -> None:
        """Send a reply outside a turn: humanized like turn replies, split,
        and logged."""
        from ophelia.channels import humanize
        from ophelia.channels.message_split import split_messages

        settings = self.agent.settings
        voice = self.voice_enabled(channel, settings.voice_reply_default)
        logger = self._logger()
        for chunk in split_messages(text):
            if humanize.enabled(settings) and not voice:
                chunk = humanize.humanize(chunk)
            if not chunk:
                continue
            await reply(chunk)
            if logger:
                entry = {"channel": channel, "direction": "out", "text": chunk,
                         "sender_id": _sender_id(channel), "is_owner": True,
                         "role": "assistant", "log_context": log_context}
                await logger.log(**{k: v for k, v in entry.items() if k != "log_context"})
                await self._emit_log_hook(entry)

    async def _log_inbound(
        self, channel: str, text: str, *, is_owner: bool, log_context: dict | None
    ) -> None:
        """Log an inbound message (text + any referenced photo path) for owner
        oversight. The "[User sent a photo — saved <path>]" prompt text
        carries the inbound media filename; we capture it explicitly too."""
        logger = self._logger()
        if not logger:
            return
        settings = self.agent.settings
        inbound_media = self._extract_inbound_media(text, settings)
        media_kind = None
        if inbound_media:
            from ophelia.channels.inbound_media import classify_attachment

            media_kind = classify_attachment(filename=inbound_media) or "file"
            if media_kind == "image":
                media_kind = "photo"  # keep chat-log convention
        inbound_entry = {
            "channel": channel,
            "direction": "in",
            "text": text,
            "media_path": inbound_media,
            "media_kind": media_kind,
            "sender_id": _sender_id(channel),
            "is_owner": is_owner,
            "role": "user",
            "log_context": log_context,
        }
        await logger.log(**{k: v for k, v in inbound_entry.items() if k != "log_context"})
        await self._emit_log_hook(inbound_entry)

    async def handle_chat(
        self,
        channel: str,
        text: str,
        reply: ReplyFn,
        *,
        media_reply: MediaReplyFn | None = None,
        log_context: dict | None = None,
        actions: ChatActions | None = None,
    ) -> None:
        """One message, start to finish: screen it (/stop, her silent
        treatment, an interjection into a running turn), set the turn up, let
        the director shape the reply, compose it, deliver it, clean up."""
        is_owner = self.agent.settings.is_owner_channel(channel)
        if is_owner:
            try:
                from ophelia.mind import invitations

                invitations.note_owner_message(self.agent.settings, text)
            except Exception as e:
                log.debug("invitation.note_failed", error=str(e))
        is_friend = False
        if not is_owner:
            from ophelia.channels import friends

            is_friend = await friends.is_friend(self.agent.settings,
                                                getattr(self.agent, "memory", None), channel)
        screened = await self._screen_inbound(
            channel, text, reply, is_owner=is_owner, media_reply=media_reply,
            log_context=log_context, actions=actions, is_friend=is_friend)
        if screened is None:
            return
        turn = _ChatTurn(channel=channel, text=screened, reply=reply, is_owner=is_owner,
                         media_reply=media_reply, log_context=log_context, actions=actions,
                         started=time.time(), sender_id=_sender_id(channel),
                         logger=self._logger(), is_friend=is_friend)
        self._current_log_context = log_context
        await self._begin_turn(turn)
        director_decision = await self._direct(turn)
        await self._log_inbound(channel, screened, is_owner=is_owner, log_context=log_context)
        send = self._text_sender(turn)
        send_media = self._media_sender(turn)
        # Wire mid-turn senders AFTER the logged wrappers exist so send_message
        # and preamble delivery hit the chat log / Discord mirror too.
        self.agent.tools.set_message_sender(send)
        if send_media is not None:
            self.agent.tools.set_media_sender(send_media)
        try:
            out = await self._compose(turn, director_decision)
            await self._deliver(turn, out, send)
        except Exception as e:
            log.exception("channel.chat_error", channel=channel)
            await send(f"Error: {e}")
        finally:
            await self._end_turn(turn, send_media)

    async def _screen_inbound(self, channel: str, text: str, reply: ReplyFn, *,
                              is_owner: bool, media_reply, log_context,
                              actions, is_friend: bool = False) -> str | None:
        """The message to answer (with a comeback note if it broke her silent
        treatment), or None when it's already been dealt with."""
        if is_owner and text.strip().lower() in ("/stop", "/stop@ophelia"):
            # Surfaces without a command router (Discord, etc.) land here.
            from ophelia.core import interrupts

            stopped = interrupts.stop_all(except_task=asyncio.current_task())
            from ophelia.mind import quiet

            if quiet.end_all():
                stopped.append("silent treatment")
            await reply("Stopped. (" + ", ".join(stopped) + ")" if stopped
                        else "Nothing was running.")
            return None
        if is_owner:
            self._owner_spoke()
        if is_owner or is_friend:
            from ophelia.mind import quiet

            q = quiet.active(channel)
            if q is not None:
                if not quiet.breaks_silence(text):
                    await self._hold_while_quiet(channel, text, q, reply=reply,
                                                 media_reply=media_reply,
                                                 log_context=log_context, actions=actions,
                                                 is_owner=is_owner)
                    return None
                quiet.end(channel)
                text = f"{quiet.comeback_note(q, broken_by=text)}\n{text}"
        if await self.try_interject(channel, text, reply=reply, log_context=log_context):
            return None
        return text

    async def _begin_turn(self, turn: "_ChatTurn") -> None:
        """Mark the turn as live and give the tools this turn's context."""
        channel, is_owner, actions = turn.channel, turn.is_owner, turn.actions
        self.signals.last_user_message_at = time.time()
        await self.signals.set_user_talking(True)
        await self.signals.set_agent_thinking(True)
        self.agent.tools.begin_turn_artifacts()
        self.agent.tools.set_owner(is_owner)
        if hasattr(self.agent.tools, "set_friend"):
            self.agent.tools.set_friend(turn.is_friend)
        self.agent.tools.set_chat_actions(actions)
        # Record who's speaking so guest-self-only tools (e.g. set_guest_name)
        # can verify the sender matches the target.
        self.agent.tools._current_sender_channel = channel

        # Tier B #6: log owner activity so the schedule learner can infer
        # quiet/active windows from observed patterns, not just .env schedule.
        if is_owner and getattr(self.agent, "life", None) is not None:
            learner = getattr(self.agent.life, "schedule_learner", None)
            if learner is not None:
                try:
                    await learner.record_owner_activity()
                except Exception as e:
                    log.debug("schedule_learner.record_failed", error=str(e))

    async def _direct(self, turn: "_ChatTurn"):
        """Tier A #1: the director's urgency and pacing for this reply. The
        owner is active by definition here, so it won't defer: it shapes how
        she answers, not whether."""
        text = turn.text
        director_decision = None
        director = getattr(self.agent, "director", None)
        if director is not None and director.available():
            try:
                director_decision = await director.decide(
                    trigger="user_message",
                    context_summary=text[:300],
                    owner_active=True,
                )
            except Exception as e:
                log.debug("director.chat_decide_error", error=str(e))
        return director_decision

    def _text_sender(self, turn: "_ChatTurn"):
        """send(chunk): humanize, pace, send, then log (and mirror any file
        the gateway delivered from the text)."""
        channel, is_owner, actions = turn.channel, turn.is_owner, turn.actions
        reply, logger, sender_id = turn.reply, turn.logger, turn.sender_id
        log_context, settings = turn.log_context, self.agent.settings

        # Wrap the reply/media senders so every outbound chunk + media file is
        # logged too — including mid-turn send_message / preamble delivery.
        # Previously set_message_sender(reply) used the raw gateway reply, so
        # mid-turn text reached Discord/Telegram but never the chat log / dm-*
        # mirror channels.
        async def _logged_reply(chunk: str) -> None:
            # Send first, then log — so the dm-* mirror reflects what actually
            # reached the user, not what we hoped to send.
            tools = self.agent.tools
            already_delivered: set[Path] = set()
            if tools is not None:
                already_delivered = set(tools._delivered_artifacts)
            # Text replies lose AI tells (em dashes, bracket narration, voice
            # markup). Voice replies keep them — they shape the speech.
            from ophelia.channels import humanize

            if humanize.enabled(settings) and not self.voice_enabled(
                channel, settings.voice_reply_default
            ):
                chunk = humanize.humanize(chunk)
                if not chunk:
                    return
            await self._pace(chunk, first=turn.sent == 0,
                             elapsed=time.time() - turn.started, actions=actions)
            turn.sent += 1
            await reply(chunk)
            if logger:
                out_entry = {
                    "channel": channel,
                    "direction": "out",
                    "text": chunk,
                    "sender_id": sender_id,
                    "is_owner": is_owner,
                    "role": "assistant",
                    "log_context": log_context,
                }
                await logger.log(
                    **{k: v for k, v in out_entry.items() if k != "log_context"}
                )
                await self._emit_log_hook(out_entry)
                # Media auto-delivered mid-turn is already mirrored via
                # _logged_media. Only log paths newly delivered by the
                # gateway's text-scan backup (_send_discord_media / Telegram
                # equivalent) during this reply call.
                for p in artifact_paths_in_text(chunk):
                    if tools is None or not tools.is_artifact_delivered(p):
                        continue
                    try:
                        resolved = p.expanduser().resolve()
                    except (OSError, ValueError):
                        continue
                    if resolved in already_delivered:
                        continue
                    media_entry = {
                        "channel": channel,
                        "direction": "out",
                        "text": f"[media sent: {p.name}]",
                        "media_path": p,
                        "media_kind": "generated",
                        "sender_id": sender_id,
                        "is_owner": is_owner,
                        "role": "media",
                        "log_context": log_context,
                    }
                    await logger.log(
                        **{k: v for k, v in media_entry.items() if k != "log_context"}
                    )
                    await self._emit_log_hook(media_entry)

        return _logged_reply

    def _media_sender(self, turn: "_ChatTurn"):
        """send_media(path, caption) -> bool: send a file, and log it only if
        it actually went through. None when the channel can't take files."""
        channel, is_owner, media_reply = turn.channel, turn.is_owner, turn.media_reply
        logger, sender_id, log_context = turn.logger, turn.sender_id, turn.log_context
        logged_media_reply: MediaReplyFn | None = None
        if media_reply is not None:
            async def _logged_media(path: Path, caption: str) -> bool:
                ok = await media_reply(path, caption)
                # Only mirror successful uploads — logging on failure made the
                # dm-* channel show images the user never received.
                if ok and logger:
                    media_entry = {
                        "channel": channel,
                        "direction": "out",
                        "text": caption or f"[media sent: {path.name}]",
                        "media_path": path,
                        "media_kind": "file",
                        "sender_id": sender_id,
                        "is_owner": is_owner,
                        "role": "media",
                        "log_context": log_context,
                    }
                    await logger.log(
                        **{k: v for k, v in media_entry.items() if k != "log_context"}
                    )
                    await self._emit_log_hook(media_entry)
                return ok
            logged_media_reply = _logged_media
        return logged_media_reply

    async def _compose(self, turn: "_ChatTurn", director_decision) -> str:
        """Her reply: the fast reaction mind when the director says react,
        otherwise a full turn; tick-JSON leaks and junk stripped, her drives
        moved by what he said, and a claimed-but-unsent picture caught."""
        channel, text, is_owner = turn.channel, turn.text, turn.is_owner
        settings = self.agent.settings
        voice_on = self.voice_enabled(channel, settings.voice_reply_default)
        turn_extra = tts_turn_extra(settings, voice_reply=voice_on)
        # Tier A #1: director pace hint composes with the TTS turn extra.
        if director_decision is not None and director_decision.pace_hint:
            turn_extra = (
                (turn_extra + "\n" if turn_extra else "")
                + f"# Director pacing (urgency={director_decision.urgency})\n"
                + director_decision.pace_hint
            )
        if is_owner and self.agent.humor:
            await self.agent.humor.score_inbound_reply(text)
        # Ensemble Reaction: director "react" → fast one-liner; fall back
        # to full chat if the reaction mind is off / empty / errors.
        out = ""
        used_reaction = False
        reaction = getattr(self.agent, "reaction_mind", None)
        if (
            director_decision is not None
            and director_decision.is_fast_reaction
            and reaction is not None
            and getattr(reaction, "enabled", False)
            and not await self._needs_action(channel, text, is_owner=is_owner)
        ):
            try:
                out = await self.agent.run_reaction_turn(
                    channel,
                    text,
                    is_owner=is_owner,
                    decision=director_decision,
                )
                used_reaction = bool(out)
                from ophelia.mind import follow_through as _ft

                if out and _ft.claimed_relay(out):
                    # The reaction path has no tools: a "told him" there is
                    # always a lie. Let the full turn do it for real.
                    log.info("reaction.dropped_relay_claim", channel=channel)
                    out, used_reaction = "", False
            except Exception as e:
                log.debug("reaction.chat_path_failed", error=str(e))
                out = ""
        tools = self.agent.tools
        if hasattr(tools, "_tools_called"):
            tools._tools_called = []  # what this turn actually does
            tools._doing_results = []
        if not out:
            out = await self.agent.run_turn(
                channel, text, is_owner=is_owner, system_extra=turn_extra
            )
        elif used_reaction:
            log.info(
                "reaction.chat_fast_path",
                channel=channel,
                chars=len(out),
                urgency=director_decision.urgency if director_decision else None,
            )
        from ophelia.channels.proactive_filter import (
            is_empty_reply,
            strip_consciousness_tick_leak,
        )

        # Models sometimes echo consciousness-tick JSON into chat replies
        # after seeing raw ticks in history. Strip before the owner sees it.
        out = strip_consciousness_tick_leak(out or "")
        if is_empty_reply(out):
            out = ""
        # Only the owner's messages shape her drives/will. Guests don't.
        if is_owner:
            self.drives.on_user_message(text)
            await self.memory.save_drives(self.drives)
        if out:
            # Guests too: a guest was told five times that pictures went out
            # when she never made them, and nothing checked.
            out = await self._catch_phantom(channel, text, out, turn_extra,
                                            is_owner=is_owner)
        if out:
            out = await self._catch_relay(channel, text, out, is_owner, turn_extra)
        return out

    async def _catch_relay(self, channel: str, text: str, out: str, is_owner: bool,
                           turn_extra: str = "") -> str:
        """She was asked to pass something to the other conversation and says
        she did, but no relay tool ran: redo the turn once so it really goes."""
        from ophelia.channels.proactive_filter import strip_consciousness_tick_leak
        from ophelia.mind import follow_through as ft

        if channel in self._following_through or not ft.relay_expected(text):
            return out
        tools = self.agent.tools
        if ft.relayed(list(getattr(tools, "_tools_called", None) or [])):
            return out
        claimed = ft.claimed_relay(out)
        if not claimed:
            return out
        log.warning("follow_through.relay_phantom", channel=channel, line=claimed[:80],
                    is_owner=is_owner)
        self._following_through.add(channel)
        try:
            again = await self.agent.run_turn(channel, ft.relay_note(claimed, is_owner=is_owner),
                                              is_owner=is_owner, system_extra=turn_extra)
        except Exception as e:
            log.warning("follow_through.relay_retry_failed", error=str(e))
            return out
        finally:
            self._following_through.discard(channel)
        again = strip_consciousness_tick_leak(again or "")
        done = ft.relayed(list(getattr(tools, "_tools_called", None) or []))
        log.info("follow_through.relay_retry", channel=channel, relayed=done)
        if not done:
            # Still nothing sent: never leave the claim standing.
            again = "\n".join(ln for ln in again.splitlines()
                              if not ft.claimed_relay(ln)).strip()
        return again

    async def _deliver(self, turn: "_ChatTurn", out: str, send) -> None:
        """Send the reply in pieces, then follow-through and humor bookkeeping."""
        channel, is_owner = turn.channel, turn.is_owner
        reply, media_reply = turn.reply, turn.media_reply
        log_context, actions = turn.log_context, turn.actions
        from ophelia.channels.proactive_filter import (
            is_empty_reply,
            strip_consciousness_tick_leak,
        )

        self.signals.last_agent_message_at = time.time()
        sent = 0
        for i, chunk in enumerate(split_messages(out)):
            cleaned = strip_consciousness_tick_leak(chunk)
            if is_empty_reply(cleaned):
                continue
            if i:
                await asyncio.sleep(1.2)
            await send(cleaned)
            sent += 1
        if not sent:
            # Often fine (she reacted, or sent it with a tool); in the log so
            # a reply that went missing can be told apart.
            log.info("channel.no_text_sent", channel=channel,
                     tools=list(getattr(self.agent.tools, "_tools_called", None) or [])[-5:])
        if is_owner:
            self._maybe_follow_through(
                channel, out, reply=reply, media_reply=media_reply,
                log_context=log_context, actions=actions)
        # Tier B #8: track jokes/quips in her normal chat replies (owner
        # only) so her humor can be calibrated from everyday conversation,
        # not just spontaneous outreach.
        if is_owner and self.agent.humor:
            try:
                await self.agent.humor.note_chat_reply(out)
            except Exception as e:
                log.debug("humor.note_chat_reply_failed", error=str(e))

    async def _end_turn(self, turn: "_ChatTurn", send_media) -> None:
        """Always runs: send files still queued, clear the turn's context, and
        stir her consciousness soon after the chat."""
        if send_media is not None:
            for path in self.agent.tools.consume_pending_artifacts():
                try:
                    ok = await send_media(path, "")
                    if ok:
                        self.agent.tools._mark_artifact_delivered(path)
                except Exception as e:
                    log.warning("channel.flush_media_failed", path=str(path), error=str(e))
        self.agent.tools.clear_message_sender()
        self.agent.tools.clear_media_sender()
        self.agent.tools.clear_owner()
        self.agent.tools._current_sender_channel = None
        await self.signals.set_user_talking(False)
        await self.signals.set_agent_thinking(False)
        self._current_log_context = None
        # Event-driven will: after a chat turn, stir consciousness soon so
        # she can react/impulse without waiting for the full clock interval.
        spawn(self._wake_after_chat(), name="wake_after_chat")
        self._schedule_followup_scan(turn.channel, turn.is_owner)

    def _schedule_followup_scan(self, channel: str, is_owner: bool) -> None:
        """Once this conversation has been quiet a while, note what's worth
        checking back on with them (mind/followups). Each new message pushes
        it back, so it runs once per stretch of talking."""
        if not channel or channel == "consciousness":
            return
        from ophelia.mind import followups

        tasks = self.__dict__.setdefault("_followup_scans", {})
        old = tasks.pop(channel, None)
        if old is not None and not old.done():
            old.cancel()

        async def later() -> None:
            await asyncio.sleep(followups.QUIET_S)
            tasks.pop(channel, None)
            try:
                await followups.scan(self.agent, channel, is_owner=is_owner)
            except Exception as e:
                log.debug("followups.scan_error", error=str(e))

        tasks[channel] = spawn(later(), name="followup_scan")

    def _maybe_follow_through(self, channel: str, out: str, **plumbing) -> None:
        """She ended on "give me thirty seconds" / "I'll do it properly" and
        did nothing yet: go and do it after about that long, without waiting
        for him. Once per promise (never from a follow-through itself); his
        own next message takes over instead."""
        from ophelia.mind import follow_through as ft

        if channel in self._following_through:
            return
        called = list(getattr(self.agent.tools, "_tools_called", None) or [])
        if ft.did_something(called):
            return
        line = ft.imminent_promise(out)
        if not line:
            return
        delay = ft.follow_through_delay(line)
        log.info("follow_through.scheduled", channel=channel, line=line[:80],
                 delay=round(delay))
        spawn(self._follow_through(channel, line, delay, time.time(), plumbing),
              name="follow_through")

    async def _catch_phantom(self, channel: str, owner_text: str, out: str,
                             turn_extra: str = "", *, is_owner: bool = True) -> str:
        """Her reply says she sent a picture but nothing went out (no tool ran,
        or it failed): don't send that. Redo the turn once with the truth, so
        he gets the image (or an honest reason) instead of a claim."""
        from ophelia.channels.proactive_filter import strip_consciousness_tick_leak
        from ophelia.mind import follow_through as ft

        if channel in self._following_through:
            return out
        claimed = ft.claimed_delivery(out, owner_text)
        if not claimed or not ft.delivery_expected(owner_text):
            return out
        tools = self.agent.tools
        status, why = ft.delivery_status(
            list(getattr(tools, "_doing_results", None) or []),
            delivered=len(getattr(tools, "_delivered_artifacts", None) or ()),
            queued=len(getattr(tools, "_pending_artifacts", None) or ()),
        )
        if status == "ok":
            return out
        log.warning("follow_through.phantom_caught", channel=channel, status=status,
                    line=claimed[:80], why=why[:160] or None)
        note = ft.failed_note(claimed, why) if status == "failed" else ft.phantom_note(claimed)
        self._following_through.add(channel)
        try:
            if hasattr(tools, "_tools_called"):
                tools._tools_called = []
                tools._doing_results = []
            again = await self.agent.run_turn(channel, note, is_owner=is_owner,
                                              system_extra=turn_extra)
        except Exception as e:
            log.warning("follow_through.phantom_retry_failed", error=str(e))
            return out
        finally:
            self._following_through.discard(channel)
        again = strip_consciousness_tick_leak(again or "")
        status2, _ = ft.delivery_status(
            list(getattr(tools, "_doing_results", None) or []),
            delivered=len(getattr(tools, "_delivered_artifacts", None) or ()),
            queued=len(getattr(tools, "_pending_artifacts", None) or ()),
        )
        log.info("follow_through.phantom_retry", channel=channel, status=status2)
        if status2 != "ok" and ft.claimed_delivery(again, owner_text):
            # Still claiming with nothing sent: keep only the lines that don't.
            keep = [ln for ln in (again or "").splitlines()
                    if not ft.claimed_delivery(ln, owner_text)]
            again = "\n".join(keep).strip()
        return again

    async def _follow_through(self, channel: str, line: str, delay: float, since: float,
                              plumbing: dict, note: str = "") -> None:
        from ophelia.mind import follow_through as ft

        try:
            await asyncio.sleep(delay)
            for _ in range(60):  # let a turn in progress finish first
                if not (self.signals.user_talking or self.signals.agent_thinking):
                    break
                await asyncio.sleep(1)
            if self.signals.last_user_message_at > since:
                return  # he wrote; that turn answers (and acts)
            if self.signals.user_talking or self.signals.agent_thinking:
                return
            self._following_through.add(channel)
            log.info("follow_through.run", channel=channel, line=line[:80])
            await self.handle_chat(channel, note or ft.follow_through_note(line),
                                   plumbing["reply"],
                                   media_reply=plumbing.get("media_reply"),
                                   log_context=plumbing.get("log_context"),
                                   actions=plumbing.get("actions"))
        except Exception as e:
            log.warning("follow_through.failed", error=str(e))
        finally:
            self._following_through.discard(channel)

    async def _wake_after_chat(self) -> None:
        """Delayed consciousness wake so we don't interrupt our own send."""
        try:
            await asyncio.sleep(2.0)
            if self.signals.autonomy_paused or self.signals.terminate:
                return
            if self.signals.user_talking or self.signals.agent_thinking:
                # Another turn started — they'll wake us when they finish.
                return
            self.signals.request_wake("chat_ended")
        except Exception as e:
            log.debug("channel.wake_after_chat_failed", error=str(e))

    @staticmethod
    def _extract_inbound_media(text: str, settings) -> str | None:
        """Pull the saved-photo path out of the gateway's photo prompt text.

        Gateways write either "saved to /abs/path/in_123.jpg" (preferred —
        the agent can pass it straight to media tools) or the legacy
        "saved in_123.jpg" form (filename only, resolved under telegram_media).
        """
        marker = "saved "
        idx = text.find(marker)
        if idx < 0:
            return None
        rest = text[idx + len(marker) :]
        # Skip an optional "to " between "saved" and the path.
        if rest.startswith("to "):
            rest = rest[3:]
        end = rest.find("]")
        token = rest[:end] if end >= 0 else rest.split()[0]
        token = token.strip().strip(".")
        if not token:
            return None
        # Absolute path: use it directly (gateways now surface the full path).
        p = Path(token)
        if p.is_absolute():
            return str(p) if p.is_file() else token
        # Legacy filename-only form: resolve under the gateway media dir.
        resolved = settings.data_dir / "telegram_media" / token
        return str(resolved) if resolved.is_file() else token

    async def cmd_pause(self, reply: ReplyFn) -> None:
        self.signals.autonomy_paused = True
        await reply("Consciousness outreach paused.")

    async def cmd_resume(self, reply: ReplyFn) -> None:
        self.signals.autonomy_paused = False
        await reply("Consciousness outreach resumed.")

    async def cmd_listen(self, arg: str, reply: ReplyFn) -> None:
        arg = (arg or "status").lower()
        if arg == "on":
            self.signals.listen_enabled = True
            await reply(
                "Local listen on — phone mic (Termux:API required)."
            )
        elif arg == "off":
            self.signals.listen_enabled = False
            await reply("Local listen off.")
        else:
            await reply(
                f"Local listen: {'on' if self.signals.listen_enabled else 'off'}"
            )

    async def cmd_inner(self, arg: str, reply: ReplyFn) -> None:
        from ophelia.mind.inner_log import InnerMonologue

        arg = (arg or "status").lower()
        if arg == "on":
            self.signals.inner_mirror = True
            await reply("Inner thought mirror: on.")
        elif arg == "off":
            self.signals.inner_mirror = False
            await reply("Inner mirror off (still logged to file).")
        elif arg == "tail":
            await reply(InnerMonologue().tail(30)[:4000] or "(empty)")
        else:
            await reply(
                f"Inner mirror: {'on' if self.signals.inner_mirror else 'off'}"
            )

    async def cmd_voice(self, channel: str, arg: str, reply: ReplyFn, *, default: bool) -> None:
        arg = (arg or "status").lower()
        if arg == "on":
            self.set_voice(channel, True)
            await reply("Voice replies enabled.")
        elif arg == "off":
            self.set_voice(channel, False)
            await reply("Voice replies disabled.")
        else:
            on = self.voice_enabled(channel, default)
            await reply(f"Voice replies: {'on' if on else 'off'}")

    async def cmd_game(
        self,
        arg: str,
        rest: list[str],
        reply: ReplyFn,
        *,
        primary_channel: str | None,
        android_factory,
    ) -> None:
        if not self.games:
            await reply("Games layer disabled (OPHELIA_GAMES=false).")
            return

        arg = (arg or "status").lower()

        if arg == "list" or arg == "status":
            await reply(self.games.format_list()[:4000])
            return
        if arg == "stop":
            await reply(self.games.stop_session())
            return
        if arg == "look":
            if not self.vision:
                await reply("Vision unavailable — set up Shizuku/ADB.")
                return
            profile = self.games.active_profile()
            intent = ""
            if rest:
                named = self.games.get(rest[0])
                if named:
                    profile = named
                    intent = " ".join(rest[1:])
                else:
                    intent = " ".join(rest)
            if not profile:
                await reply(
                    "No active session. game play <id> first.\n"
                    + self.games.format_list()
                )
                return
            text = await self.vision.see_for_game(profile, intent)
            self.games.record_turn()
            await reply(text[:4000])
            return
        if arg == "play":
            if not rest:
                await reply("Usage: game play <game_id> [minutes]")
                return
            game_id = rest[0]
            minutes = float(rest[1]) if len(rest) > 1 else None
            android = android_factory() if android_factory else None
            msg = await self.games.start_session(
                game_id, minutes=minutes, android=android
            )
            await reply(msg[:4000])
            if primary_channel:
                await self.memory.append_message(
                    primary_channel,
                    "assistant",
                    f"[game session started: {game_id}] {msg[:500]}",
                    metadata={"type": "game"},
                )
            return
        await reply("Usage: game list | play <id> [min] | stop | look | status")

    async def cmd_status(self, channel: str, reply: ReplyFn, *, default_voice: bool = False) -> None:
        """Remote-control snapshot: what's on, what's running, anything pending."""
        s = self.signals
        lines = [
            f"autonomy: {'PAUSED' if s.autonomy_paused else 'active'}",
            f"thinking: {s.agent_thinking} | listening(mic): {s.listen_enabled} | inner-mirror: {s.inner_mirror}",
            f"voice replies: {'on' if self.voice_enabled(channel, default_voice) else 'off'}",
            f"max_tool_rounds: {self.agent.settings.max_tool_rounds} (resume: {self.agent.settings.tool_loop_resume})",
        ]
        pending = list(getattr(self.agent, "_pending_resume", {}).keys())
        lines.append(f"resume pending: {','.join(pending) if pending else 'none'}")
        try:
            from ophelia.providers.router import build_provider_stack
            stack = build_provider_stack(self.agent.settings)
            lines.append(f"chat provider: {stack.name('chat')} / {stack.model('chat')}")
        except Exception as e:
            lines.append(f"chat provider: ? ({e})")
        try:
            from ophelia.providers.router import _ollama_reachable
        except Exception:
            _ollama_reachable = None  # type: ignore
        if _ollama_reachable is not None:
            try:
                lines.append(f"ollama reachable: {_ollama_reachable(self.agent.settings)}")
            except Exception as _err:
                log.debug("session.cmd_status_ignored", error=str(_err))
        await reply("\n".join(lines)[:4000])

    async def cmd_models(self, reply: ReplyFn) -> None:
        """Show the per-role provider/model routing — handy when away from the terminal."""
        from ophelia.providers.router import build_provider_stack
        try:
            stack = build_provider_stack(self.agent.settings)
        except Exception as e:
            await reply(f"models: ? ({e})")
            return
        roles = ["chat", "consciousness", "reaction", "curator", "vision", "image", "video"]
        lines = []
        for role in roles:
            try:
                name = stack.name(role)  # type: ignore[arg-type]
                model = stack.model(role)  # type: ignore[arg-type]
                lines.append(f"{role}: {name} / {model}")
            except Exception as e:
                lines.append(f"{role}: ? ({e})")
        await reply("\n".join(lines)[:4000])

    async def cmd_help(self, reply: ReplyFn) -> None:
        await reply(
            "Commands:\n"
            "/status — what's on / running / pending\n"
            "/pause — pause autonomous outreach\n"
            "/resume — resume autonomous outreach\n"
            "/update [branch] — pull + reinstall (+ restart). Owner-only.\n"
            "         add `dirty` to allow local uncommitted changes\n"
            "         add `norestart` to skip restart\n"
            "/voice on|off — voice replies\n"
            "/listen on|off — local mic listening (Termux:API)\n"
            "/inner on|off|tail — inner-monologue mirror\n"
            "/game list|play <id>|stop|look\n"
            "/models — per-role provider/model routing\n"
            "/continue — resume an unfinished tool chain\n"
            "/tell <guest> <message> — relay an exact message to a guest\n"
            "/suggest <guest> <topic> — nudge her to reach out to a guest in her own words\n"
            "/revoke <guest> — instantly block a guest from messaging you\n"
            "/help — this list"
        )

    async def cmd_update(self, args: list[str], reply: ReplyFn) -> None:
        """Owner-only: git pull + pip install -e ., then schedule restart."""
        import asyncio

        from ophelia.setup.update import request_process_exit_soon, run_update

        branch: str | None = None
        allow_dirty = False
        restart = True
        for tok in args:
            low = tok.lower()
            if low in ("dirty", "--allow-dirty", "allow-dirty"):
                allow_dirty = True
            elif low in ("norestart", "no-restart", "--no-restart"):
                restart = False
            elif low in ("restart", "--restart"):
                restart = True
            elif not tok.startswith("-"):
                branch = tok

        await reply(
            "Updating"
            + (f" (branch `{branch}`)" if branch else "")
            + " — git pull + reinstall"
            + (" + restart" if restart else "")
            + ". Hang on…"
        )

        result = await asyncio.to_thread(
            run_update,
            branch=branch,
            restart=restart,
            allow_dirty=allow_dirty,
        )
        await reply(result.summary())
        if result.ok and result.restart_scheduled:
            request_process_exit_soon(2.5)

    async def _send_to_user(self, platform: str, user_id: int, message: str,
                            gateway_sender: SendToGuestFn | None = None) -> bool:
        """Send a DM to a user on any platform. Uses the hub (which knows all
        gateways) when available; falls back to the single-platform
        gateway_sender passed by the calling command handler."""
        if self.hub is not None:
            return await self.hub.send_to_user(platform, user_id, message)
        if gateway_sender is not None:
            return await gateway_sender(platform, user_id, message)
        log.warning("session.send_to_user_no_route", platform=platform, user=user_id)
        return False

    async def cmd_tell(
        self, args: list[str], reply: ReplyFn, *, send_to_guest: SendToGuestFn
    ) -> None:
        """Relay an exact message from the owner to a specific guest.

        No agent turn, no model — pure relay. Routes through the hub when
        available so the owner can message guests on any platform; falls back
        to the calling gateway's sender otherwise.
        """
        from ophelia.memory.guests import resolve_guest_target

        if len(args) < 2:
            await reply("Usage: /tell <guest> <message>")
            return
        target_query = args[0]
        message = " ".join(args[1:]).strip()
        if not message:
            await reply("Usage: /tell <guest> <message>")
            return
        resolved = await resolve_guest_target(self.agent.settings, self.memory, target_query)
        if not resolved:
            await reply(
                f"Couldn't resolve '{target_query}' to a known guest. "
                "Use a channel like 'telegram:111', a numeric id, or the "
                "guest's name (as you've named them or as they introduced themselves)."
            )
            return
        platform, user_id = resolved
        ok = await self._send_to_user(platform, user_id, message, send_to_guest)
        if ok:
            await reply(f"Sent to {platform}:{user_id}.")
        else:
            await reply(
                f"Failed to send to {platform}:{user_id}. "
                + (
                    "The guest may not have messaged the bot yet "
                    "(they need to /start it first on Telegram)."
                    if platform == "telegram"
                    else "Discord couldn't DM that user."
                )
            )

    async def cmd_suggest(
        self, args: list[str], reply: ReplyFn, *, send_to_guest: SendToGuestFn
    ) -> None:
        """Nudge Ophelia to reach out to a guest about a topic, in her own words.

        Spawns a real agent turn with a system nudge; the resulting message is
        sent to the guest AND cc'd to the owner (per user preference)."""
        from ophelia.memory.guests import (
            get_guest_name,
            resolve_guest_target,
        )

        if len(args) < 2:
            await reply("Usage: /suggest <guest> <topic>")
            return
        target_query = args[0]
        topic = " ".join(args[1:]).strip()
        if not topic:
            await reply("Usage: /suggest <guest> <topic>")
            return
        resolved = await resolve_guest_target(self.agent.settings, self.memory, target_query)
        if not resolved:
            await reply(
                f"Couldn't resolve '{target_query}' to a known guest. "
                "Use a channel like 'telegram:111', a numeric id, or the "
                "guest's name (as you've named them or as they introduced themselves)."
            )
            return
        platform, user_id = resolved
        name = await get_guest_name(
            self.memory, platform, user_id, data_dir=self.agent.settings.data_dir
        ) or f"{platform}:{user_id}"
        # Compose a one-shot agent turn that produces a short outbound message.
        prompt = (
            f"The owner suggests you reach out to {name} ({platform}:{user_id}) "
            f"about: {topic}. Compose a short, warm message to {name} — in your "
            "own voice, as if texting them. Just the message body, no preamble, "
            "no quotes, no 'hey this is ophelia'. One or two sentences."
        )
        try:
            outbound = await self.agent.compose_message(
                channel=f"{platform}:{user_id}",
                user_text=prompt,
                is_owner=True,  # the owner issued this; full context
            )
        except Exception as e:
            log.warning("session.suggest_compose_failed", error=str(e))
            await reply(f"Couldn't compose a message: {e}")
            return
        outbound = (outbound or "").strip()
        if not outbound:
            await reply("She didn't produce a message — try rephrasing the topic.")
            return
        ok = await self._send_to_user(platform, user_id, outbound, send_to_guest)
        if ok:
            # CC the owner a copy (per user preference).
            await reply(f"To {name} ({platform}:{user_id}):\n\n{outbound}")
        else:
            await reply(
                f"Failed to send to {platform}:{user_id}. "
                + (
                    "The guest may not have messaged the bot yet "
                    "(they need to /start it first on Telegram)."
                    if platform == "telegram"
                    else "Discord couldn't DM that user."
                )
                + f" Draft was:\n\n{outbound}"
            )

    async def cmd_revoke(
        self, args: list[str], reply: ReplyFn, *, guest_approvals
    ) -> None:
        """Instantly revoke a guest's access: remove from allowlist + mark denied.

        The owner's kill switch — no need to edit .env and restart. The guest
        is immediately locked out on their next message. `guest_approvals` is
        the GuestApprovals instance from the gateway.
        """
        from ophelia.channels.guest_approval import remove_user_from_allowlist
        from ophelia.memory.guests import resolve_guest_target

        if not args:
            await reply("Usage: /revoke <guest>")
            return
        target_query = args[0].strip()
        resolved = await resolve_guest_target(
            self.agent.settings, self.memory, target_query
        )
        if not resolved:
            # Even if they're not currently in the allowlist (already revoked?),
            # allow revoking by raw channel form so the owner can be sure.
            if ":" in target_query:
                platform, _, id_s = target_query.partition(":")
                if id_s.isdigit():
                    resolved = (platform.lower(), int(id_s))
            if not resolved:
                await reply(
                    f"Couldn't resolve '{target_query}'. Use a channel like "
                    "'telegram:111', a numeric id, or the guest's name."
                )
                return
        platform, user_id = resolved
        # Don't let the owner revoke themselves.
        if self.agent.settings.is_owner_channel(f"{platform}:{user_id}"):
            await reply("That's you — can't revoke the owner.")
            return
        removed = remove_user_from_allowlist(self.agent.settings, platform, user_id)
        guest_approvals.set_status(platform, user_id, "denied")
        action = "removed from allowlist and blocked" if removed else "blocked (wasn't in allowlist)"
        await reply(f"{platform}:{user_id} — {action}. They can't message you anymore.")
