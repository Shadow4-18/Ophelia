from __future__ import annotations

import asyncio
import time
from pathlib import Path

import structlog

from ophelia.core.background import spawn
from ophelia.channels.guest_approval import (
    GuestApprovals,
    append_user_to_allowlist,
)
from ophelia.channels.discord_log_channels import DiscordLogChannels
from ophelia.channels.media_reply import artifact_paths_in_text, media_kind
from ophelia.channels.session import ChannelSession
from ophelia.config import Settings
from ophelia.core.signals import Signals
from ophelia.providers.router import build_provider_stack

log = structlog.get_logger()


class DiscordGateway:
    platform = "discord"

    def __init__(
        self,
        settings: Settings,
        session: ChannelSession,
        signals: Signals,
    ) -> None:
        self.settings = settings
        self.session = session
        self.signals = signals
        self._bot = None
        self._task: asyncio.Task | None = None
        self._guest_approvals = GuestApprovals()
        self._log_channels = DiscordLogChannels(settings)
        self._terminal_task: asyncio.Task | None = None
        self._media_dir = settings.data_dir / "discord_media"

    def register_log_hooks(self, session: ChannelSession) -> None:
        if not self._log_channels.enabled():
            return

        async def _mirror(entry: dict) -> None:
            if self._bot:
                await self._log_channels.mirror_chat_entry(self._bot, entry)

        session.add_log_hook(_mirror)

    def _log_context(self, message) -> dict:
        author = message.author
        return {
            "platform": "discord",
            "display_name": str(author),
            "is_dm": message.guild is None,
            "guild_id": message.guild.id if message.guild else None,
            "guild_name": message.guild.name if message.guild else None,
        }

    async def mirror_consciousness(self, text: str) -> None:
        if self._bot and self._log_channels.enabled():
            await self._log_channels.log_consciousness(self._bot, text)

    async def mirror_inner_thought(self, text: str) -> None:
        if self._bot and self._log_channels.enabled():
            await self._log_channels.log_inner_thought(self._bot, text)

    async def _mirror_web(self, entry: dict) -> None:
        """Each search / page she opens, posted to #web-history."""
        if not (self._bot and self._log_channels.enabled()):
            return
        from ophelia.mind import web_history

        try:
            await self._log_channels.log_web(
                self._bot, web_history.format_entry(entry, self.settings))
        except Exception as e:
            log.debug("discord_log.web_failed", error=str(e))

    async def _terminal_pump(self, bot) -> None:
        """Stream new log lines into #terminal every few seconds (batched,
        rate-limited, secrets redacted by log_tap)."""
        from ophelia import log_tap

        log_tap.register_settings_secrets(self.settings)
        level = log_tap.level_number(getattr(self.settings, "discord_terminal_level", "info"))
        seq, _ = log_tap.since(0)
        backlog = log_tap.tail(40, min_level=level)  # what led up to startup
        if backlog:
            await self._log_channels.post_terminal(bot, ["-- started --", *backlog])
        while True:
            await asyncio.sleep(4)
            try:
                seq, lines = log_tap.since(seq, min_level=level)
                if not lines:
                    continue
                if len(lines) > 60:
                    lines = [f"... {len(lines) - 60} lines skipped (busy) ...", *lines[-60:]]
                await self._log_channels.post_terminal(bot, lines)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(10)

    def is_configured(self) -> bool:
        return bool(self.settings.discord_bot_token)

    def _allowed(self, user_id: int) -> bool:
        """Owner-only gate for control commands."""
        return self.settings.is_owner_channel(f"discord:{user_id}")

    def _owner_discord_ids(self) -> list[int]:
        ids: list[int] = []
        for c in self.settings.owner_channels():
            if c.startswith("discord:"):
                raw = c.split(":", 1)[1]
                if raw.isdigit():
                    ids.append(int(raw))
        allowed = self.settings.allowed_discord_users() or set()
        return ids or sorted(allowed)

    async def _send_owner_dm(self, text: str) -> None:
        if not self._bot:
            return
        for uid in self._owner_discord_ids():
            try:
                user = await self._bot.fetch_user(uid)
                await user.send(text[:2000])
            except Exception as e:
                log.warning("discord.owner_dm_failed", user=uid, error=str(e))

    async def _admit_discord(self, message) -> str:
        """Decide what to do with an inbound Discord chat message.
        Returns 'ok' | 'held' | 'rejected' (see TelegramGateway._admit_chat)."""
        author = message.author
        if author.bot:
            return "rejected"
        uid = author.id
        if self.settings.is_owner_channel(f"discord:{uid}"):
            return "ok"
        allowed = self.settings.allowed_discord_users()
        if allowed is not None and uid in allowed:
            return "ok"
        mode = (self.settings.guest_admission or "approve").lower()
        if mode == "open":
            return "ok"
        if mode == "reject":
            await message.channel.send("Unauthorized.")
            return "rejected"
        # approve mode
        if self._guest_approvals.is_denied("discord", uid):
            await message.channel.send("Sorry — the owner hasn't approved this chat.")
            return "rejected"
        if self._guest_approvals.is_pending("discord", uid):
            await message.channel.send(
                "I've asked my owner to OK our chat — still waiting. Hang tight 💙"
            )
            return "held"
        name = str(author)
        preview = message.content.strip()[:300] or "(media)"
        added = self._guest_approvals.add_pending("discord", uid, name, preview)
        if added:
            await self._send_owner_dm(
                f"🌙 Someone new wants to talk to me on Discord:\n\n"
                f"Name: {name}\nDiscord ID: {uid}\nFirst message: {preview}\n\n"
                f"Reply with `!approve {uid}` to add them as a sandboxed guest, "
                f"or `!deny {uid}` to decline."
            )
        await message.channel.send(
            "Hi! I'm Ophelia 🌙 I've asked my owner to OK our chat — once they "
            "say yes I'll be able to talk with you. Give me a moment."
        )
        return "held"

    def _build_bot(self):
        import discord
        from discord.ext import commands

        intents = discord.Intents.default()
        intents.message_content = True
        intents.dm_messages = True
        bot = commands.Bot(command_prefix="!", intents=intents, help_command=None)
        gw = self

        @bot.event
        async def on_ready() -> None:
            log.info("discord.ready", user=str(bot.user))
            await gw._log_channels.setup(bot)
            if gw._log_channels.enabled():
                from ophelia.mind import web_history

                web_history.subscribe(gw._mirror_web)
            if gw._terminal_task is None and gw._log_channels.enabled() and getattr(
                    gw.settings, "discord_terminal_enabled", False) is True:
                gw._terminal_task = asyncio.create_task(gw._terminal_pump(bot))

        @bot.event
        async def on_guild_join(guild) -> None:
            await gw._log_channels.on_guild_join(bot, guild)

        async def _check(ctx) -> bool:
            if ctx.author.bot:
                return False
            if not gw._allowed(ctx.author.id):
                await ctx.send("Unauthorized.")
                return False
            return True

        @bot.command(name="start")
        async def cmd_start(ctx) -> None:
            if not await _check(ctx):
                return
            await ctx.send(gw.session.WELCOME[:2000])

        @bot.command(name="pause")
        async def cmd_pause(ctx) -> None:
            if not await _check(ctx):
                return
            await gw.session.cmd_pause(lambda t: ctx.send(t[:2000]))

        @bot.command(name="resume")
        async def cmd_resume(ctx) -> None:
            if not await _check(ctx):
                return
            await gw.session.cmd_resume(lambda t: ctx.send(t[:2000]))

        @bot.command(name="listen")
        async def cmd_listen(ctx, arg: str = "status") -> None:
            if not await _check(ctx):
                return
            await gw.session.cmd_listen(arg, lambda t: ctx.send(t[:2000]))

        @bot.command(name="inner")
        async def cmd_inner(ctx, arg: str = "status") -> None:
            if not await _check(ctx):
                return
            await gw.session.cmd_inner(arg, lambda t: ctx.send(t[:2000]))

        @bot.command(name="voice")
        async def cmd_voice(ctx, arg: str = "status") -> None:
            if not await _check(ctx):
                return
            channel = f"discord:{ctx.author.id}"
            await gw.session.cmd_voice(
                channel,
                arg,
                lambda t: ctx.send(t[:2000]),
                default=gw.settings.voice_reply_default,
            )

        @bot.command(name="game")
        async def cmd_game(ctx, arg: str = "status", *rest: str) -> None:
            if not await _check(ctx):
                return
            from ophelia.android.factory import build_android_body

            def _android():
                if gw.settings.android_enabled:
                    return build_android_body(gw.settings)
                return None

            await gw.session.cmd_game(
                arg,
                list(rest),
                lambda t: ctx.send(t[:2000]),
                primary_channel=gw.settings.primary_user_channel(),
                android_factory=_android,
            )

        @bot.command(name="approve")
        async def cmd_approve(ctx, user_id: str = "") -> None:
            if not gw._allowed(ctx.author.id):
                await ctx.send("Owner only.")
                return
            uid_s = user_id.strip()
            if not uid_s.isdigit():
                await ctx.send("Usage: !approve <discord user id>")
                return
            uid = int(uid_s)
            append_user_to_allowlist(gw.settings, "discord", uid)
            rec = gw._guest_approvals.set_status("discord", uid, "approved") or {}
            name = rec.get("display_name") or str(uid)
            await ctx.send(f"✅ Approved {name} (discord:{uid}) — added as a guest.")
            # Notify the guest with the full first-visit welcome, then replay
            # their first held message so they actually get an answer.
            try:
                from ophelia.channels.session import guest_welcome_message

                user = await bot.fetch_user(uid)
                await user.send(
                    "Good news — my owner said yes 💙 I'm around now.\n\n"
                    + guest_welcome_message()
                )
                first_msg = rec.get("first_message") or ""
                if first_msg:

                    async def _reply(t: str) -> None:
                        await user.send(t[:2000])

                    async def _media(path: Path, caption: str) -> bool:
                        return await gw._send_discord_file_to_user(user, path, caption)

                    spawn(
                        gw.session.handle_chat(
                            f"discord:{uid}",
                            first_msg,
                            _reply,
                            media_reply=_media,
                            log_context={
                                "platform": "discord",
                                "display_name": name,
                                "is_dm": True,
                            },
                        )
                    )
            except Exception as e:
                log.warning("discord.approve_notify_failed", error=str(e))

        @bot.command(name="deny")
        async def cmd_deny(ctx, user_id: str = "") -> None:
            if not gw._allowed(ctx.author.id):
                await ctx.send("Owner only.")
                return
            uid_s = user_id.strip()
            if not uid_s.isdigit():
                await ctx.send("Usage: !deny <discord user id>")
                return
            uid = int(uid_s)
            rec = gw._guest_approvals.set_status("discord", uid, "denied") or {}
            name = rec.get("display_name") or str(uid)
            await ctx.send(f"❌ Declined {name} (discord:{uid}).")

        @bot.command(name="tell")
        async def cmd_tell(ctx, guest: str = "", *, message: str = "") -> None:
            """Relay an exact message to a guest: !tell <guest> <message>"""
            if not gw._allowed(ctx.author.id):
                await ctx.send("Owner only.")
                return
            if not guest or not message:
                await ctx.send("Usage: !tell <guest> <message>")
                return
            await gw.session.cmd_tell(
                [guest, message],
                lambda t: ctx.send(t[:2000]),
                send_to_guest=gw._send_to_guest,
            )

        @bot.command(name="suggest")
        async def cmd_suggest(ctx, guest: str = "", *, topic: str = "") -> None:
            """Nudge her to reach out to a guest in her own words: !suggest <guest> <topic>"""
            if not gw._allowed(ctx.author.id):
                await ctx.send("Owner only.")
                return
            if not guest or not topic:
                await ctx.send("Usage: !suggest <guest> <topic>")
                return
            await gw.session.cmd_suggest(
                [guest, topic],
                lambda t: ctx.send(t[:2000]),
                send_to_guest=gw._send_to_guest,
            )

        @bot.command(name="revoke")
        async def cmd_revoke(ctx, guest: str = "") -> None:
            """Instantly block a guest: !revoke <guest>"""
            if not gw._allowed(ctx.author.id):
                await ctx.send("Owner only.")
                return
            if not guest:
                await ctx.send("Usage: !revoke <guest>")
                return
            await gw.session.cmd_revoke(
                [guest],
                lambda t: ctx.send(t[:2000]),
                guest_approvals=gw._guest_approvals,
            )

        @bot.command(name="update")
        async def cmd_update(ctx, *args: str) -> None:
            """Pull + reinstall (+ restart): !update [branch] [dirty] [norestart]"""
            if not gw._allowed(ctx.author.id):
                await ctx.send("Owner only.")
                return
            await gw.session.cmd_update(
                list(args),
                lambda t: ctx.send(t[:2000]),
            )

        @bot.event
        async def on_message(message) -> None:
            if message.author.bot:
                return
            if message.content.startswith("!"):
                await bot.process_commands(message)
                return
            admission = await gw._admit_discord(message)
            if admission != "ok":
                return
            channel = f"discord:{message.author.id}"
            ctx = gw._log_context(message)

            async def _reply(text: str) -> None:
                # Send any media artifacts referenced in the reply text first.
                await gw._send_discord_media(message, text)
                # Then the text itself (split to Discord's 2000-char limit).
                if not text:
                    return
                for i in range(0, len(text), 2000):
                    await message.channel.send(text[i : i + 2000])

            async def _media_reply(path: Path, caption: str) -> bool:
                return await gw._send_discord_file(message, path, caption)

            # Capture attachments: images get vision; videos/zips are saved
            # with an absolute path so she can site_add_asset / relay them.
            media_prompt = await gw._save_and_describe_attachments(message)
            prompt_text = message.content.strip()
            if media_prompt:
                prompt_text = f"{media_prompt}\n\n{prompt_text}" if prompt_text else media_prompt

            from ophelia.core import interrupts

            current = asyncio.current_task()
            if current is not None:
                interrupts.track(current, f"reply to {channel}")  # so /stop can end it
            async with message.channel.typing():
                await gw.session.handle_chat(
                    channel,
                    prompt_text,
                    _reply,
                    media_reply=_media_reply,
                    log_context=ctx,
                )

        self._bot = bot
        return bot

    async def _save_and_describe_attachments(self, message) -> str | None:
        """Download inbound Discord attachments (images, videos, zip/docs).

        Images also get a vision description. Non-images are saved and the
        absolute path is surfaced so tools like site_add_asset can use them.
        """
        from ophelia.channels.inbound_media import (
            classify_attachment,
            inbound_prompt_label,
            safe_inbound_ext,
        )

        wanted = []
        for a in message.attachments:
            kind = classify_attachment(
                filename=a.filename or "",
                mime=a.content_type or "",
            )
            if kind:
                wanted.append((a, kind))
        if not wanted:
            return None

        from ophelia.media.vision_input import describe_image_file

        self._media_dir.mkdir(parents=True, exist_ok=True)
        parts: list[str] = []
        caption = (message.content or "").strip()
        for att, kind in wanted:
            ext = safe_inbound_ext(att.filename or "", kind=kind)
            path = self._media_dir / f"in_{message.author.id}_{message.id}_{att.id}{ext}"
            try:
                await att.save(str(path))
            except Exception as e:
                log.warning("discord.attachment_save_failed", att=att.id, error=str(e))
                continue
            label = inbound_prompt_label(kind)
            if kind == "image":
                description = await describe_image_file(
                    self.settings,
                    path,
                    question=caption
                    or (
                        "The user sent this image on Discord. Describe it and "
                        "respond to what they likely want."
                    ),
                )
                parts.append(
                    f"[User sent an image — saved to {path}]\n"
                    f"Caption: {caption or '(none)'}\n\n"
                    f"Vision analysis:\n{description}"
                )
            elif kind == "audio":
                from ophelia.channels.inbound_media import audio_prompt

                parts.append(audio_prompt(path, name=att.filename or path.name,
                                          caption=caption))
            else:
                parts.append(
                    f"[User sent a {label} — saved to {path}]\n"
                    f"Filename: {att.filename or path.name}\n"
                    f"Caption: {caption or '(none)'}\n"
                    f"Use site_add_asset(path=\"{path}\") to put it on your public site, "
                    "list_inbox_files to find recent uploads, or send_file to relay it."
                )
        return "\n\n".join(parts) if parts else None

    async def _save_and_describe_image_attachments(self, message) -> str | None:
        """Backward-compatible alias — now saves videos/files too."""
        return await self._save_and_describe_attachments(message)

    async def _send_discord_media(self, message, text: str) -> None:
        """Send media artifacts detected in a reply blob (Image/Video/TTS saved to ...)."""
        tools = getattr(self.session.agent, "tools", None)
        for path in artifact_paths_in_text(text):
            if tools is not None and tools.is_artifact_delivered(path):
                continue
            await self._send_discord_file(message, path, "")

    async def _send_discord_file(self, message, path: Path, caption: str) -> bool:
        """Send a file to the originating Discord channel as an attachment.

        Discord's bot upload limit is 25MB (or lower on non-boosted servers).
        Videos from xAI Grok at 720p can exceed this, so we check and notify
        the user instead of failing silently.
        """
        import discord

        tools = getattr(self.session.agent, "tools", None)
        try:
            p = Path(path).expanduser()
            if not p.is_file():
                log.warning("discord.send_file_missing", path=str(p))
                return False
            if tools is not None and tools.is_artifact_delivered(p):
                return True
            # Discord's file upload limit. 25MB is the standard bot limit;
            # non-boosted servers may be lower but we can't detect that here.
            size = p.stat().st_size
            if size > 25 * 1024 * 1024:
                await message.channel.send(
                    f"Generated {p.name} ({size // (1024*1024)}MB) but it's too "
                    "big for Discord's upload limit. Saved to disk — ask the "
                    "owner to retrieve it."
                )
                log.warning("discord.send_file_too_large", path=str(p), size_mb=size // (1024 * 1024))
                # Do NOT mark delivered — the file never uploaded. Marking here
                # made later retries / tool results claim "sent to the user"
                # while Discord never got the attachment.
                return False
            await message.channel.send(
                content=caption[:2000] if caption else None,
                file=discord.File(str(p)),
            )
            if tools is not None:
                tools._mark_artifact_delivered(p)
            log.info("discord.send_file", path=str(p))
            return True
        except discord.HTTPException as e:
            # Surface Discord-specific errors (rate limits, permission issues,
            # file too large for this server's boost level) to the user.
            err_msg = str(e)
            log.warning("discord.send_file_http_error", path=str(path), error=err_msg, status=getattr(e, 'status', None))
            try:
                await message.channel.send(
                    f"Couldn't upload {Path(path).name} to Discord ({err_msg[:200]})."
                )
            except Exception as _err:
                log.debug("discord_bot.send_discord_file_ignored", error=str(_err))
            return False
        except Exception as e:
            log.warning("discord.send_file_failed", path=str(path), error=str(e))
            return False

    async def _send_discord_file_to_user(self, user, path: Path, caption: str) -> bool:
        """Send a file to a specific Discord user's DM (used when replaying a
        newly-approved guest's first message)."""
        import discord

        try:
            p = Path(path).expanduser()
            if not p.is_file():
                return False
            await user.send(
                content=caption[:2000] if caption else None,
                file=discord.File(str(p)),
            )
            log.info(
                "discord.dm_media_sent",
                user=getattr(user, "id", None),
                path=str(p),
            )
            return True
        except Exception as e:
            log.warning("discord.send_file_to_user_failed", path=str(path), error=str(e))
            return False

    async def run(self) -> None:
        token = self.settings.discord_bot_token
        if not token:
            raise RuntimeError("Set DISCORD_BOT_TOKEN in ~/.ophelia/.env")
        bot = self._build_bot()
        await bot.start(token)

    async def stop(self) -> None:
        if self._bot and not self._bot.is_closed():
            await self._bot.close()

    def _proactive_recipients(self, *, owners_only: bool = True) -> list[int]:
        """Who gets spontaneous Discord DMs.

        owners_only=True (default): only owner Discord IDs from
        settings.owner_channels(). Guests stay allowlisted for chat and
        intentional DMs (send_to_user), but system consciousness/ambient
        pings are owner-directed.
        """
        if owners_only:
            out: list[int] = []
            for chan in self.settings.owner_channels():
                if not chan.startswith("discord:"):
                    continue
                _, _, uid_s = chan.partition(":")
                try:
                    out.append(int(uid_s))
                except ValueError:
                    continue
            if out:
                return sorted(set(out))
            allowed = self.settings.allowed_discord_users()
            if allowed:
                return [sorted(allowed)[0]]
            return []
        allowed = self.settings.allowed_discord_users()
        return sorted(allowed) if allowed else []

    async def send_proactive(self, text: str, *, owners_only: bool = True) -> int:
        from ophelia.channels.proactive_filter import is_outreach_junk

        if is_outreach_junk(text):
            log.debug("discord.proactive_suppressed", preview=(text or "")[:80])
            return 0
        if not self._bot:
            return 0
        recipients = self._proactive_recipients(owners_only=owners_only)
        if not recipients:
            log.warning("discord.notify_skipped", reason="no DISCORD_ALLOWED_USER_IDS")
            return 0
        sent = 0
        for uid in recipients:
            try:
                user = await self._bot.fetch_user(uid)
                await user.send(text[:2000])
                log.info(
                    "discord.notify_sent",
                    user=uid,
                    chars=len(text),
                    owners_only=owners_only,
                )
                await self.session.log_outgoing(
                    channel=f"discord:{uid}",
                    text=text,
                )
                sent += 1
            except Exception as e:
                log.warning("discord.notify_failed", user=uid, error=str(e))
        return sent

    async def _send_to_guest(self, platform: str, user_id: int, message: str) -> bool:
        """Send a DM to a specific user on the given platform. Returns True on
        success. Only Discord is supported here (Telegram has its own)."""
        if platform != "discord":
            log.warning("discord.send_to_guest_unsupported_platform", platform=platform)
            return False
        return await self.send_to_user(user_id, message)

    async def send_to_user(self, user_id: int, message: str) -> bool:
        """Send a DM to a specific Discord user by id. Returns True on success."""
        if not self._bot:
            return False
        try:
            user = await self._bot.fetch_user(user_id)
            await user.send(message[:2000])
            log.info(
                "discord.dm_sent",
                user=user_id,
                chars=len(message),
                preview=message[:80],
            )
            await self.session.log_outgoing(
                channel=f"discord:{user_id}",
                text=message,
            )
            return True
        except Exception as e:
            log.warning("discord.send_to_user_failed", user=user_id, error=str(e))
            return False

    async def send_file_to_user(
        self, user_id: int, path, *, caption: str = ""
    ) -> bool:
        """Send a media file to a specific Discord user by id."""
        if not self._bot:
            return False
        try:
            user = await self._bot.fetch_user(user_id)
            ok = await self._send_discord_file_to_user(user, Path(path), caption or "")
            if ok:
                await self.session.log_outgoing(
                    channel=f"discord:{user_id}",
                    text=caption,
                    media_path=Path(path),
                )
            return ok
        except Exception as e:
            log.warning(
                "discord.send_file_to_user_failed",
                user=user_id,
                path=str(path),
                error=str(e),
            )
            return False

    async def send_owner_document(self, path, caption: str = "") -> bool:
        """DM a file (e.g. a backup archive) to the owner. Discord DMs cap
        uploads at ~10 MB, so larger files are skipped (Telegram allows 50)."""
        if not self._bot:
            return False
        import discord

        p = Path(path).expanduser()
        if not p.is_file() or p.stat().st_size > 10 * 1024 * 1024:
            return False
        sent = False
        for uid in self._proactive_recipients(owners_only=True):
            try:
                user = await self._bot.fetch_user(uid)
                await user.send(content=(caption or "")[:2000] or None, file=discord.File(str(p)))
                sent = True
            except Exception as e:
                log.warning("discord.owner_document_failed", user=uid, error=str(e))
        return sent

    async def send_proactive_media(
        self, path, *, caption: str = "", owners_only: bool = True
    ) -> None:
        """Send a generated media file (image/video/audio/doc) to recipients.

        Tier C #11: Discord parity — captioned media like Telegram. Discord
        attaches the file with the caption as the message content.
        """
        if not self._bot:
            return
        import discord

        p = Path(path).expanduser()
        if not p.is_file():
            return
        recipients = self._proactive_recipients(owners_only=owners_only)
        if not recipients:
            return
        cap = (caption or "")[:2000] or None
        for uid in recipients:
            try:
                user = await self._bot.fetch_user(uid)
                await user.send(content=cap, file=discord.File(str(p)))
                log.info("discord.notify_media_sent", user=uid, path=str(p))
                await self.session.log_outgoing(
                    channel=f"discord:{uid}",
                    text=cap or f"[media sent: {p.name}]",
                    media_path=p,
                    media_kind="file",
                    role="media",
                )
            except Exception as e:
                log.warning("discord.notify_media_failed", user=uid, error=str(e))

    async def send_proactive_voice(self, text: str, *, owners_only: bool = True) -> None:
        """Tier C #11: Discord parity — spontaneous voice notes.

        Synthesizes the text via the configured TTS backend (Kokoro / ElevenLabs
        / OpenAI / xAI) and DMs the audio file to each recipient. Mirrors
        TelegramGateway.send_proactive_voice so spontaneous consciousness
        messages reach Discord users as voice, not just text.
        """
        if not self._bot or not text.strip():
            return
        from ophelia.media.voice import resolve_tts_provider, synthesize
        from ophelia.mind.mood_behavior import mood_knobs

        recipients = self._proactive_recipients(owners_only=owners_only)
        if not recipients:
            return

        # Voice mind rewrite (Tier A #4) + mood-derived speed, same as Telegram.
        spoken = text
        voice_mind = getattr(self.session.agent, "voice_mind", None)
        if voice_mind is not None and voice_mind.enabled:
            try:
                spoken = await voice_mind.rewrite_for_speech(
                    text[:800],
                    psyche=self.session.agent.psyche,
                    agent=self.session.agent,
                )
            except Exception as e:
                log.debug("discord.voice_mind_failed", error=str(e))

        bearer = None
        if resolve_tts_provider(self.settings) == "xai":
            xai = build_provider_stack(self.settings).xai_backend()
            if xai:
                try:
                    bearer = await xai.bearer_fresh()
                except Exception as e:
                    log.warning("discord.voice_auth_failed", error=str(e))
                    await self.send_proactive(text, owners_only=owners_only)
                    return
        out = self.settings.data_dir / "discord_media" / f"spontaneous_{int(time.time())}.mp3"
        speed = None
        if hasattr(self.session.agent, "life") and self.session.agent.life:
            psyche = getattr(self.session.agent, "psyche", None)
            speed = self.session.agent.life.voice_speed(psyche=psyche)
        try:
            audio_path = await synthesize(
                spoken[:1000],
                out,
                settings=self.settings,
                xai_bearer=bearer,
                speed=speed,
            )
        except Exception as e:
            log.warning("discord.proactive_voice_tts_failed", error=str(e))
            await self.send_proactive(text, owners_only=owners_only)
            return

        import discord

        for uid in recipients:
            try:
                user = await self._bot.fetch_user(uid)
                await user.send(file=discord.File(str(audio_path)))
                log.info(
                    "discord.notify_voice_sent",
                    user=uid,
                    path=str(audio_path),
                    owners_only=owners_only,
                )
                await self.session.log_outgoing(
                    channel=f"discord:{uid}",
                    text=f"[voice note: {audio_path.name}]",
                    media_path=audio_path,
                    media_kind="audio",
                    role="media",
                )
            except Exception as e:
                log.warning("discord.notify_voice_failed", user=uid, error=str(e))
