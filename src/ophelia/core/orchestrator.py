from __future__ import annotations

import asyncio
import os
import shutil
from pathlib import Path

import structlog

from ophelia.core.background import spawn, supervise
from ophelia.android.factory import build_android_body
from ophelia.android.games import GameStore
from ophelia.android.harden import HealthCheckLoop
from ophelia.android.vision import ScreenVision
from ophelia.channels.hub import ChannelHub
from ophelia.config import OPHELIA_HOME, Settings, ensure_dirs
from ophelia.core.agent_loop import AgentLoop
from ophelia.core.signals import Signals
from ophelia.media.listen_loop import LocalListenLoop
from ophelia.media.wake_listen import WakeWordListenLoop
from ophelia.memory.curator import MemoryCurator
from ophelia.memory.honcho_client import HonchoClient, load_honcho_config
from ophelia.memory.store import MemoryStore
from ophelia.mind.alarms import AlarmLoop
from ophelia.mind.ambient_commentary import AmbientCommentaryLoop
from ophelia.mind.consciousness import ConsciousnessLoop
from ophelia.mind.director import Director
from ophelia.mind.dream import DreamLoop
from ophelia.mind.drives import DriveState
from ophelia.mind.goals import GoalStore
from ophelia.mind.humor_tracker import HumorTracker
from ophelia.mind.initiative import InitiativeGovernor
from ophelia.mind.inner_log import InnerMonologue
from ophelia.mind.life_context import LifeContext
from ophelia.mind.presence import PresenceSignals
from ophelia.mind.psyche import PsycheState
from ophelia.mind.schedule_learner import ScheduleLearner
from ophelia.providers.errors import api_error_detail
from ophelia.providers.router import ProviderStack, XAIBackend, build_provider_stack
from ophelia.tools.registry import ToolRegistry

log = structlog.get_logger()


class Orchestrator:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.signals = Signals()
        self.signals.listen_enabled = settings.listen_enabled_default
        ensure_dirs(settings)
        self._ensure_goals_file()
        self._ensure_prompter_file()
        self._ensure_games_file()

        self.stack = build_provider_stack(settings)
        self._ollama_proc: asyncio.subprocess.Process | None = None
        self._ollama_log = None
        self._kokoro_proc: asyncio.subprocess.Process | None = None
        self._kokoro_log = None
        self.memory = MemoryStore(settings.memory_db)
        from ophelia.memory.embeddings import SemanticIndex

        self.semantic = SemanticIndex(settings, settings.memory_db)
        self.memory.semantic = self.semantic
        honcho_cfg = load_honcho_config(OPHELIA_HOME, settings.hermes_home)
        self.honcho = (
            HonchoClient(honcho_cfg, api_key=settings.honcho_api_key)
            if honcho_cfg
            else HonchoClient({"hosts": {"hermes": {"enabled": False}}}, api_key=None)
        )

        self.android = build_android_body(settings)
        self.vision = (
            ScreenVision(settings, self.android, stack=self.stack)
            if settings.vision_enabled and self.android
            else None
        )
        status_parts = [settings.runtime_line()]
        body_status = ""
        if self.android:
            body_status = self.android.status_line()
            if self.vision and self.android.mode != "termux_only":
                body_status += " | vision=on"
        elif not settings.android_enabled:
            hint = ""
            if settings.adb_device:
                hint = " — set OPHELIA_ANDROID_ENABLED=true for optional phone body"
            body_status = f"Phone body: off (optional — not required on PC/server/VPS{hint})"
        if body_status:
            status_parts.append(body_status)

        self.goals = GoalStore.load()
        if settings.projects_enabled:
            from ophelia.projects.workshop import add_workshop_goal

            try:
                add_workshop_goal(self.goals, settings)
            except Exception as e:
                log.warning("projects.goal_failed", error=str(e))
        self.games = (
            GameStore.load(
                default_session_minutes=settings.game_session_minutes,
                max_turns=settings.game_max_turns,
            )
            if settings.games_enabled
            else None
        )
        self.governor = InitiativeGovernor.from_settings(settings)
        self.curator = MemoryCurator(settings, self.memory) if settings.curator_enabled else None
        artifacts = settings.data_dir / "artifacts"
        self.psyche = PsycheState()
        self.drives = DriveState()
        goals_block = self.goals.to_context_block()
        games_block = self.games.to_context_block() if self.games else ""
        status_parts.append(self.stack.describe())
        if goals_block:
            status_parts.append(goals_block)
        if games_block:
            status_parts.append(games_block)
        self.tools = ToolRegistry(
            settings,
            artifacts,
            stack=self.stack,
            android=self.android,
            vision=self.vision,
            games=self.games,
            goals=self.goals,
            memory=self.memory,
            psyche=self.psyche,
        )
        self.tools._drives_ref = self.drives
        self.tools._governor_ref = self.governor
        self.agent = AgentLoop(
            settings,
            self.memory,
            self.tools,
            self.psyche,
            stack=self.stack,
            drives=self.drives,
            honcho=self.honcho if self.honcho.enabled else None,
            body_status="\n".join(status_parts),
        )
        self.hub = ChannelHub(
            settings,
            self.agent,
            self.signals,
            self.memory,
            self.drives,
            games=self.games,
            vision=self.vision,
        )
        # send_message tool fallback: consciousness/autonomous turns reach the user.
        self.tools.proactive_sender = self.hub.broadcast_proactive
        # send_message_to_guest tool: cross-platform DM to a specific user.
        self.tools.guest_sender = self.hub.send_to_user
        # Media DMs to a specific guest (images/videos).
        self.tools.guest_media_sender = self.hub.send_file_to_user

        async def _owner_media(path, caption: str = "") -> bool:
            await self.hub.broadcast_proactive_media(
                [path], caption=caption or "", owners_only=True
            )
            return True

        # Guest relay_to_owner with a file → owner DMs.
        self.tools.proactive_media_sender = _owner_media
        from ophelia.providers.civitai import rewrite as civitai_rewrite

        civitai_rewrite.install(self.agent)
        self.inner = (
            InnerMonologue(mirror_telegram=settings.inner_mirror_telegram)
            if settings.inner_log_enabled
            else None
        )
        if self.inner:
            self.inner.notify = self._notify_inner
            self.signals.inner_mirror = settings.inner_mirror_telegram
            self.tools.inner = self.inner
        self.consciousness: ConsciousnessLoop | None = None
        self.dream: DreamLoop | None = None
        self.listen: LocalListenLoop | None = None
        self.wake_listen: WakeWordListenLoop | None = None
        self.life = LifeContext(settings, self.signals)
        # Tier B #6: learn owner schedule from observed Telegram activity.
        self.schedule_learner = ScheduleLearner(self.memory, settings)
        self.life.schedule_learner = self.schedule_learner
        # Tier B #7: BT / router / last-seen presence signals.
        self.presence = PresenceSignals(settings)
        self.life.presence_signals = self.presence
        # Tier C #13: curator reconciliation needs the authoritative context.
        if self.curator:
            self.curator.life = self.life
        # Tier A #4: voice mind — speech-first rewrite before TTS.
        from ophelia.mind.voice_mind import VoiceMind

        self.voice_mind = VoiceMind(settings)
        self.agent.voice_mind = self.voice_mind
        # Ensemble Reaction mind — fast one-liners when director picks react.
        from ophelia.mind.reaction_mind import ReactionMind

        self.reaction_mind = ReactionMind(settings)
        self.agent.reaction_mind = self.reaction_mind
        # Tier A #1: director — fast decision layer over the ensemble.
        self.director = Director(
            settings,
            agent=self.agent,
            psyche=self.psyche,
            drives=self.drives,
        )
        self.agent.director = self.director
        self.humor = HumorTracker(self.memory)
        self.agent.life = self.life
        self.agent.humor = self.humor
        self.humor.bind_agent(self.agent)
        from ophelia.mind.curiosity import CuriosityStore

        self.curiosity = CuriosityStore(self.memory)
        self.agent.curiosity = self.curiosity
        self.tools.curiosity = self.curiosity
        self.alarms: AlarmLoop | None = None
        self.ambient: AmbientCommentaryLoop | None = None

    def _ensure_goals_file(self) -> None:
        dest = OPHELIA_HOME / "goals.yaml"
        if dest.is_file():
            return
        example = Path(__file__).resolve().parents[3] / "goals.example.yaml"
        if example.is_file():
            shutil.copy2(example, dest)

    def _ensure_prompter_file(self) -> None:
        from ophelia.mind.prompter import ensure_prompter_current

        example = Path(__file__).resolve().parents[3] / "PROMPTER.example.md"
        status = ensure_prompter_current(
            OPHELIA_HOME / "PROMPTER.md",
            example=example if example.is_file() else None,
        )
        if status.startswith("migrated"):
            log.info(
                "prompter.migrated",
                detail=status,
                note="stale flowchart/SKIP PROMPTER.md refreshed; backup kept",
            )
        elif status == "created":
            log.info("prompter.created", path=str(OPHELIA_HOME / "PROMPTER.md"))

    def _ensure_games_file(self) -> None:
        if not self.settings.games_enabled:
            return
        dest = OPHELIA_HOME / "games.yaml"
        if dest.is_file():
            return
        example = Path(__file__).resolve().parents[3] / "games.example.yaml"
        if example.is_file():
            shutil.copy2(example, dest)

    async def _oauth_refresh_loop(self) -> None:
        if not self.stack.uses_xai_oauth():
            return
        xai = self.stack.xai_backend()
        if not xai:
            return
        while not self.signals.terminate:
            try:
                await xai.bearer_fresh()
            except Exception as e:
                log.warning("oauth.refresh_background_failed", error=str(e))
            await asyncio.sleep(600)

    async def _curator_loop(self) -> None:
        if not self.curator:
            return
        interval = self.settings.curator_interval_hours * 3600
        while not self.signals.terminate:
            await asyncio.sleep(interval)
            try:
                n = await self.curator.run_cycle()
                if n:
                    self.curator.reload_agent_memories(self.agent)
                    log.info("curator.cycle_done", new_facts=n)
            except Exception as e:
                log.warning("curator.error", error=str(e))

    @staticmethod
    def _split_channel(channel: str) -> tuple[str, int] | None:
        platform, _, uid = (channel or "").partition(":")
        return (platform, int(uid)) if platform and uid.isdigit() else None

    async def _deliver_late_media(self, paths, caption: str, channel: str) -> bool:
        """Send images that finished after the chat turn to whoever asked."""
        target = self._split_channel(channel)
        if target:
            ok = True
            for p in paths:
                ok = await self.hub.send_file_to_user(target[0], target[1], p, caption=caption) and ok
            return ok
        await self.hub.broadcast_proactive_media(list(paths), caption=caption)
        return True

    async def _deliver_late_text(self, text: str, channel: str) -> None:
        target = self._split_channel(channel)
        if target:
            await self.hub.send_to_user(target[0], target[1], text)
        else:
            await self.hub.broadcast_proactive(text)

    async def _heartbeat_loop(self) -> None:
        """Write a heartbeat file every 30s for `ophelia status` / external monitors."""
        import json as _json
        import time as _t

        hb = OPHELIA_HOME / "data" / "heartbeat.json"
        hb.parent.mkdir(parents=True, exist_ok=True)
        while not self.signals.terminate:
            try:
                age = _t.time() - self.signals.last_user_message_at
                data = {
                    "ts": _t.time(),
                    "paused": self.signals.autonomy_paused,
                    "mood": self.psyche.mood.label,
                    "valence": round(self.psyche.mood.valence, 2),
                    "arousal": round(self.psyche.mood.arousal, 2),
                    "drives": {
                        "social": round(self.drives.social, 2),
                        "curiosity": round(self.drives.curiosity, 2),
                        "boredom": round(self.drives.boredom, 2),
                        "agency": round(self.drives.agency, 2),
                        "expressiveness": round(self.drives.expressiveness, 2),
                    },
                    "pressure": round(self.drives.initiative_pressure(), 2),
                    "last_user_msg_ago": round(age, 0),
                    "channels": self.hub.configured_names(),
                    "consciousness": self.settings.consciousness_on(),
                    "dream": self.settings.dream_enabled,
                }
                hb.write_text(_json.dumps(data, ensure_ascii=False), encoding="utf-8")
            except Exception as e:
                log.warning("heartbeat.failed", error=str(e))
            await asyncio.sleep(30)

    async def _pause_poll_loop(self) -> None:
        """Honor `ophelia pause` / `ophelia resume` control flags from CLI."""
        flag = OPHELIA_HOME / "data" / "pause.flag"
        was_paused = False
        while not self.signals.terminate:
            try:
                if flag.is_file() and not self.signals.autonomy_paused:
                    self.signals.autonomy_paused = True
                    log.info("autonomy.paused", source="cli_flag")
                elif not flag.is_file() and self.signals.autonomy_paused and was_paused:
                    self.signals.autonomy_paused = False
                    log.info("autonomy.resumed", source="cli_flag")
                was_paused = self.signals.autonomy_paused
            except Exception as _err:
                log.debug("orchestrator.pause_poll_loop_ignored", error=str(_err))
            await asyncio.sleep(5)

    async def _ensure_ollama_running(self) -> None:
        """Start `ollama serve` if Ophelia wants Ollama and it isn't up.

        On Termux, Ollama isn't a system service, so it must be launched each
        session. Rather than force the user to remember `ollama serve` before
        `ophelia run`, spawn it ourselves (detached) when:
          - autostart is enabled (auto-on under Termux, off elsewhere), AND
          - the `ollama` binary is on PATH, AND
          - Ollama is plausibly wanted (provider is ollama/auto, or any
            OLLAMA_*_MODEL is set), AND
          - it isn't already reachable.
        Then poll for a few seconds until the API responds.
        """
        from ophelia.providers.router import _ollama_reachable

        s = self.settings
        if not s.ollama_autostart_enabled():
            return
        if not shutil.which("ollama"):
            return
        if _ollama_reachable(s):
            return  # already up (e.g. system service on desktop)

        wanted = (
            (s.provider or "auto").strip().lower() in ("ollama", "auto")
            or any(
                (getattr(s, f"provider_{r}", None) or "").strip().lower() == "ollama"
                for r in ("chat", "consciousness", "vision", "curator", "image", "video")
            )
            or bool(s.ollama_vision_model)
            or bool(s.ollama_consciousness_model)
            or bool(s.ollama_curator_model)
            or bool(s.ollama_image_model)
        )
        if not wanted:
            return

        log.info("ollama.autostart", reason="not reachable, ollama wanted")
        log_path = OPHELIA_HOME / "ollama.log"
        # Keep models resident so infrequent roles (vision) don't reload from
        # flash on every call. Default 5m is too short; pass our keep-alive as
        # OLLAMA_KEEP_ALIVE so it applies to every endpoint Ollama serves.
        env = dict(os.environ)
        env["OLLAMA_KEEP_ALIVE"] = s.ollama_keep_alive
        if (s.ollama_num_ctx or "").strip():
            env["OLLAMA_CONTEXT_LENGTH"] = s.ollama_num_ctx.strip()
        try:
            self._ollama_log = open(log_path, "ab")  # kept open for child lifetime
            proc = await asyncio.create_subprocess_exec(
                "ollama", "serve",
                stdout=self._ollama_log,
                stderr=self._ollama_log,
                env=env,
                start_new_session=True,  # detach: survives Ophelia exit
            )
        except Exception as e:
            log.warning("ollama.autostart_failed", error=str(e))
            return
        self._ollama_proc = proc

        # Poll until the API is up (model load happens on first request).
        for _ in range(20):
            await asyncio.sleep(0.5)
            if _ollama_reachable(s):
                log.info("ollama.autostart_up", pid=proc.pid)
                return
        log.warning(
            "ollama.autostart_timeout",
            hint=f"ollama may still be starting — see {log_path}",
        )

    async def _ensure_kokoro_running(self) -> None:
        """Start `koko openai` if Kokoro TTS is configured and the server is down.

        On Termux, Kokoros often runs inside proot Ubuntu. When autostart is
        enabled we spawn it ourselves (detached) when:
          - autostart is enabled (auto-on under Termux, off elsewhere), AND
          - Kokoro is the active TTS provider, AND
          - the server is not already reachable, AND
          - we can resolve a koko binary or autostart command.
        """
        from ophelia.media.kokoro_server import (
            describe_kokoro_autostart_hint,
            kokoro_reachable,
            kokoro_wanted,
            resolve_kokoro_autostart,
        )

        s = self.settings
        if not s.kokoro_autostart_enabled():
            return
        if not kokoro_wanted(s):
            return
        if await kokoro_reachable(s):
            return

        resolved = resolve_kokoro_autostart(s)
        if not resolved:
            log.warning(
                "kokoro.autostart_skip",
                reason="no koko binary found",
                hint=describe_kokoro_autostart_hint(s),
            )
            return

        argv, cwd, mode = resolved
        log.info("kokoro.autostart", reason="not reachable, kokoro wanted", mode=mode)
        log_path = OPHELIA_HOME / "kokoro.log"
        env = dict(os.environ)
        try:
            self._kokoro_log = open(log_path, "ab")
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdout=self._kokoro_log,
                stderr=self._kokoro_log,
                env=env,
                cwd=cwd,
                start_new_session=True,
            )
        except Exception as e:
            log.warning("kokoro.autostart_failed", error=str(e))
            return
        self._kokoro_proc = proc

        for _ in range(40):
            await asyncio.sleep(0.5)
            if await kokoro_reachable(s):
                log.info("kokoro.autostart_up", pid=proc.pid, mode=mode)
                return
        log.warning(
            "kokoro.autostart_timeout",
            hint=f"kokoro may still be starting — see {log_path}",
        )

    async def _validate_models_at_startup(self) -> None:
        """Ping each chat-style role's model once. Warn loudly on failure.

        A bad model name (typo, wrong version) would otherwise fail every turn
        with a cryptic 400. Catching it here gives the user an actionable hint
        before any real work starts.
        """
        roles_to_check = ("chat", "consciousness", "reaction", "curator", "vision")
        for role in roles_to_check:
            try:
                ok, msg = await self.stack.check(role)
            except Exception as e:
                from ophelia.providers.errors import api_error_detail

                log.error(
                    "startup.model_check_error",
                    role=role,
                    provider=self.stack.name(role),  # type: ignore[arg-type]
                    model=self.stack.model(role),  # type: ignore[arg-type]
                    error=api_error_detail(e),
                )
                continue
            if not ok:
                log.error(
                    "startup.model_check_failed",
                    role=role,
                    provider=self.stack.name(role),  # type: ignore[arg-type]
                    model=self.stack.model(role),  # type: ignore[arg-type]
                    detail=msg,
                )
                if await self._replace_rejected_model(role, msg):
                    continue

    # Settings that name a DeepSeek model, any of which can hold a bad name.
    _DEEPSEEK_MODEL_FIELDS = ("deepseek_model", "deepseek_consciousness_model",
                              "deepseek_reaction_model", "deepseek_curator_model",
                              "deepseek_vision_model")

    async def _replace_rejected_model(self, role: str, detail: str) -> bool:
        """A model name the provider rejects stops every turn (Dec 21: a .env
        naming deepseek-v4.1-flash-1214, which DeepSeek doesn't take, left her
        answering every message with the 400). When the error lists the names
        it does take, run on the closest one for now and tell the owner."""
        from ophelia.providers.router import suggest_model

        if self.stack.name(role) != "deepseek":  # type: ignore[arg-type]
            return False
        bad = self.stack.model(role)  # type: ignore[arg-type]
        good = suggest_model(bad, detail)
        if not good or good == bad:
            return False
        changed = [f for f in self._DEEPSEEK_MODEL_FIELDS
                   if (getattr(self.settings, f, None) or "").strip() == bad]
        if not changed:
            return False
        for f in changed:
            setattr(self.settings, f, good)
        self.stack._backends.clear()
        env = ", ".join(f.upper() for f in changed)
        # Save the fix too: he may not be near a terminal to edit .env, and
        # the rejected name can only ever fail. Only lines holding exactly
        # that name are touched.
        saved = False
        try:
            from ophelia.setup.env_io import read_env_key, write_env_updates

            fix = {f.upper(): good for f in changed if read_env_key(f.upper()) == bad}
            if fix:
                write_env_updates(fix)
                saved = True
        except Exception as e:
            log.warning("startup.model_fix_not_saved", error=str(e))
        log.warning("startup.model_replaced", bad=bad, using=good, settings=env, saved=saved)
        note = (f"Heads up: DeepSeek doesn't accept the model name {bad} (it was in "
                f"{env}), so I switched to {good}"
                + (" and saved that in ~/.ophelia/.env." if saved else
                   ". Fix ~/.ophelia/.env so it sticks after a restart."))
        if not hasattr(self, "_startup_notes"):
            self._startup_notes = []
        self._startup_notes.append(note)
        return True

    async def _send_startup_notes(self) -> None:
        notes = list(getattr(self, "_startup_notes", []))
        if not notes:
            return
        await asyncio.sleep(15)  # let the channels connect
        for note in dict.fromkeys(notes):
            try:
                await self._notify_spontaneous(note)
            except Exception as e:
                log.warning("startup.note_failed", error=str(e))

    async def _log_served_models(self) -> None:
        """Startup log line with the exact model each role is answered by."""
        from ophelia.providers.router import served_models

        try:
            rows = await served_models(self.stack)
        except Exception as e:
            log.debug("llm.served_models_failed", error=str(e))
            return
        for row in rows:
            if row.get("served"):
                log.info("llm.model_served", role=row["role"], provider=row["provider"],
                         requested=row["requested"], served=row["served"])
            else:
                log.warning("llm.model_check_failed", role=row["role"],
                            provider=row["provider"], requested=row["requested"],
                            error=row.get("error", "no model in the response"))

    async def _greet_on_start(self) -> None:
        """Proactive hello when she comes online — first visible sign of autonomy.

        Owner-only: the greet is a 'hi, I'm up' for the person who runs her,
        not a broadcast to everyone on the allowlist (guests don't need a
        ping every time she restarts). Sends to each owner channel across
        all configured platforms.
        """
        await asyncio.sleep(3.0)
        try:
            channel = self.settings.primary_user_channel() or "consciousness"
            with self.agent.autonomous():
                text = await self.agent.run_turn(
                    channel,
                    "[system] You just came online. Greet your user briefly in your own "
                    "voice — one or two sentences. No task questions, just presence.",
                )
            sent_any = False
            for owner_channel in self.settings.owner_channels():
                if ":" not in owner_channel:
                    continue
                platform, _, uid_s = owner_channel.partition(":")
                try:
                    uid = int(uid_s)
                except ValueError:
                    continue
                ok = await self.hub.send_to_user(platform, uid, text)
                if ok:
                    sent_any = True
                    log.info("greet.sent", channel=owner_channel)
            if not sent_any:
                # No owner channel was reachable — fall back to broadcast so
                # the greet isn't silently lost (e.g. owner id misconfigured).
                await self.hub.broadcast_proactive(text)
                log.info("greet.sent", channel="broadcast_fallback")
            await self.agent.record_spoken(channel, text, kind="greeting")
        except Exception as e:
            log.warning("greet.failed", error=api_error_detail(e))

    async def _run_public_site(self) -> None:
        """Serve Ophelia's public wiki/blog (read-only for visitors)."""
        try:
            from ophelia.site.server import run_site

            await run_site(self.settings)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.warning("site.failed", error=str(e))

    async def _notify_spontaneous(self, text: str) -> None:
        await self.hub.broadcast_proactive(text)

    async def _notify_spontaneous_voice(self, text: str) -> None:
        await self.hub.broadcast_proactive_voice(text)

    async def _notify_spontaneous_media(
        self, paths: list, *, caption: str = ""
    ) -> None:
        await self.hub.broadcast_proactive_media(paths, caption=caption)

    async def _notify_inner(self, text: str) -> None:
        from ophelia.channels.proactive_filter import is_outreach_junk

        if is_outreach_junk(text):
            return
        await self.hub.mirror_inner_thought(text)
        if self.settings.inner_mirror_telegram or self.signals.inner_mirror:
            preview = text[:500]
            if preview.strip():
                await self.hub.broadcast_proactive(preview)

    async def _notify_inner_mirror(self, text: str) -> None:
        await self._notify_inner(text)

    async def _load_persisted_state(self) -> None:
        # Load INTO the instances built in __init__: the tool registry, channel
        # hub, director and agent already hold references to them, and
        # rebinding here would leave those on stale defaults (owner messages
        # would then bump — and save over — a throwaway DriveState).
        self.psyche.__dict__.update((await self.memory.load_psyche()).__dict__)
        self.drives.__dict__.update((await self.memory.load_drives()).__dict__)

    async def start(self) -> None:
        from ophelia.core.crashlog import install_asyncio_handler

        try:
            install_asyncio_handler()
        except Exception as _err:
            log.debug("orchestrator.start_ignored", error=str(_err))

        await self.memory.init()
        await self._load_persisted_state()

        if self.stack.uses_xai_oauth():
            xai = self.stack.xai_backend()
            if xai:
                try:
                    await xai.bearer_fresh()
                except Exception as e:
                    log.warning("oauth.startup_refresh_failed", error=str(e))

        # Validate that each configured chat-role model is actually accepted by
        # its provider. A bad model name (e.g. a typo) would otherwise fail
        # every single turn with a cryptic 400. Warn loudly here instead.
        await self._ensure_ollama_running()
        await self._ensure_kokoro_running()
        self._startup_notes: list[str] = []
        await self._validate_models_at_startup()
        spawn(self._send_startup_notes(), name="startup_notes")

        # Preload the Ollama vision model (if it's the vision provider) so the
        # first photo a user sends isn't a multi-second cold load. Runs in the
        # background — never blocks startup.
        try:
            from ophelia.media.vision_input import warmup_vision
            spawn(warmup_vision(self.settings, stack=self.stack), name="warmup_vision")
        except Exception as e:
            log.warning("vision.warmup_skip", error=str(e))

        tasks: list[asyncio.Task] = [
            supervise("oauth_refresh_loop", self._oauth_refresh_loop),
            supervise("heartbeat_loop", self._heartbeat_loop),
            supervise("pause_poll_loop", self._pause_poll_loop),
        ]
        # Optional semantic recall: indexes while the local model is idle; a
        # no-op loop when embeddings are off / unavailable (default on Termux).
        if self.semantic.mode != "off":
            tasks.append(supervise("semantic", lambda: self.semantic.run()))
        # Backups of who she is (daily local; optional off-phone to the owner).
        self.backup_loop = None
        if self.settings.backup_enabled:
            from ophelia.backup import BackupLoop

            self.backup_loop = BackupLoop(
                self.settings, offsite_sender=self.hub.send_owner_document
            )
            tasks.append(supervise("backup_loop", lambda: self.backup_loop.run()))
        # Keep data/ from eating the phone (old vision screenshots etc.).
        from ophelia.storage import HousekeepingLoop

        self.housekeeping = HousekeepingLoop(self.settings)
        tasks.append(supervise("housekeeping", lambda: self.housekeeping.run()))
        # Civitai images that outlived the chat wait: deliver when done.
        if self.settings.civitai_api_key:
            from ophelia.providers.civitai.pending import PendingLoop

            self.civitai_pending = PendingLoop(
                self.settings,
                deliver_media=self._deliver_late_media,
                deliver_text=self._deliver_late_text,
            )
            tasks.append(supervise("civitai_pending", lambda: self.civitai_pending.run()))
        # Daily diary entry (one short curator call per day, when idle).
        from ophelia.mind.narrative import DailyNarrative

        self.narrative = DailyNarrative(self.agent, self.memory, inner=self.inner)
        if self.settings.diary_enabled:
            self.agent.narrative = self.narrative
            tasks.append(supervise("narrative", lambda: self.narrative.run()))
        # Episodic memory: each day/week written down as the story of it.
        self.episodes = None
        if getattr(self.settings, "episodic_memory", True):
            from ophelia.mind.episodes import EpisodicMemory

            self.episodes = EpisodicMemory(self.agent, self.memory, inner=self.inner,
                                           settings=self.settings)
            self.agent.episodes = self.episodes
            self.agent.tools.episodes = self.episodes
            tasks.append(supervise("episodes", lambda: self.episodes.run()))

        # Tier C #12: Android kill-switch health check. Runs every 10min on
        # Termux and re-applies the wake-lock / boot script if they vanish.
        # No-op off Termux.
        self.health_check = HealthCheckLoop(self.settings, self.signals)
        tasks.append(supervise("health_check", lambda: self.health_check.run()))

        if self.curator:
            tasks.append(supervise("curator_loop", self._curator_loop))
            try:
                n = await self.curator.run_cycle()
                if n:
                    self.curator.reload_agent_memories(self.agent)
            except Exception as e:
                log.warning("curator.startup", error=str(e))

        if self.hub.configured_names():
            try:
                await self.hub.prepare()
            except Exception as e:
                log.warning("hub.prepare_failed", error=str(e))
            if (
                self.settings.telegram_enabled
                and self.settings.telegram_bot_token
                and not self.settings.allowed_telegram_users()
            ):
                log.warning(
                    "telegram.allowlist_missing",
                    hint="set TELEGRAM_ALLOWED_USER_IDS in ~/.ophelia/.env and /start your bot",
                )

        if self.settings.consciousness_on():
            self.consciousness = ConsciousnessLoop(
                self.agent,
                self.memory,
                self.signals,
                self.psyche,
                self.drives,
                self.goals,
                self.governor,
                self.vision,
                self.inner,
                games=self.games,
                base_interval_seconds=self.settings.consciousness_interval(),
                initiative_threshold=self.settings.initiative_threshold,
                user_channel=self.settings.primary_user_channel(),
                notify=self._notify_spontaneous,
                notify_media=self._notify_spontaneous_media,
                notify_voice=self._notify_spontaneous_voice,
                action_cooldown_seconds=self.settings.tick_action_cooldown_seconds,
                idle_nudge_rotate=self.settings.tick_idle_nudge_rotate,
                life=self.life,
                settings=self.settings,
                humor=self.humor,
                director=self.director,
                curiosity=self.curiosity,
            )
            tasks.append(supervise("consciousness", lambda: self.consciousness.run()))

        if self.settings.dream_enabled:
            self.dream = DreamLoop(
                self.agent,
                self.memory,
                self.signals,
                self.inner,
                interval_hours=self.settings.dream_interval_hours,
                notify=self._notify_spontaneous,
            )
            tasks.append(supervise("dream", lambda: self.dream.run()))

        self.wake_listen = WakeWordListenLoop(self.settings, self.agent, self.signals)
        if self.wake_listen.available():
            tasks.append(supervise("wake_listen", lambda: self.wake_listen.run()))
        else:
            self.listen = LocalListenLoop(self.settings, self.agent, self.signals)
            if self.listen.available():
                tasks.append(supervise("listen", lambda: self.listen.run()))

        if self.settings.alarms.strip():
            self.alarms = AlarmLoop(
                self.settings,
                self.agent,
                self.signals,
                self.life,
                notify_text=self._notify_spontaneous,
                notify_voice=self._notify_spontaneous_voice,
            )
            tasks.append(supervise("alarms", lambda: self.alarms.run()))

        if self.vision and self.settings.ambient_commentary_enabled:
            self.ambient = AmbientCommentaryLoop(
                self.settings,
                self.agent,
                self.signals,
                self.life,
                self.governor,
                self.vision,
                notify=self._notify_spontaneous,
            )
            tasks.append(supervise("ambient", lambda: self.ambient.run()))

        if self.settings.greet_on_start and self.hub.configured_names():
            tasks.append(spawn(self._greet_on_start(), name="greet_on_start"))

        if self.settings.site_enabled:
            tasks.append(supervise("public_site", self._run_public_site))

        log.info(
            "ophelia.starting",
            provider=self.settings.provider,
            channels=self.hub.configured_names(),
            consciousness=self.settings.consciousness_on(),
            dream=self.settings.dream_enabled,
            listen=self.wake_listen.available()
            if self.wake_listen
            else bool(self.listen and self.listen.available()),
            curator=bool(self.curator),
            inner=bool(self.inner),
            games=bool(self.games),
            site=bool(self.settings.site_enabled),
        )
        # Log the resolved media providers so the owner can see at startup
        # which backend image/video will use — catches misconfigurations
        # (e.g. xAI key missing → silent Pollinations fallback) early.
        try:
            log.info(
                "ophelia.media_providers",
                image=self.stack.name("image"),
                image_model=self.stack.image_model_for(self.stack.name("image")),
                video=self.stack.name("video"),
                video_model=self.stack.model("video"),
                xai_api_key_set=bool(self.settings.xai_api_key),
                xai_oauth_available=self.stack.uses_xai_oauth(),
            )
        except Exception as e:
            log.debug("ophelia.media_providers_failed", error=str(e))
        tasks.append(spawn(self._log_served_models(), name="served_models"))
        # Clean shutdown on SIGTERM/SIGINT (e.g. systemd, reboot) so psyche/drives flush.
        import signal as _signal

        loop = asyncio.get_running_loop()
        for sig in (_signal.SIGINT, _signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self._request_shutdown)
            except (NotImplementedError, RuntimeError):
                # Windows/unsupported — KeyboardInterrupt still works.
                pass
        try:
            await self.hub.run()
        finally:
            self.signals.terminate = True
            if self.consciousness:
                self.consciousness.stop()
            if self.dream:
                self.dream.stop()
            if self.listen:
                self.listen.stop()
            if self.wake_listen:
                self.wake_listen.stop()
            if self.alarms:
                self.alarms.stop()
            if self.ambient:
                self.ambient.stop()
            if self.health_check:
                self.health_check.stop()
            self.semantic.stop()
            if self.backup_loop:
                self.backup_loop.stop()
            self.housekeeping.stop()
            self.narrative.stop()
            if getattr(self, "episodes", None):
                self.episodes.stop()
            # MCP servers she started (local programs) shut down with her.
            mcp = getattr(getattr(self, "tools", None), "mcp", None)
            if mcp is not None and hasattr(mcp, "close"):
                try:
                    await asyncio.wait_for(mcp.close(), timeout=10)
                except Exception as _err:
                    log.debug("mcp.close_failed", error=str(_err))
            # Final flush of psyche/drives.
            try:
                await self.memory.save_psyche(self.psyche)
                await self.memory.save_drives(self.drives)
            except Exception as _err:
                log.debug("orchestrator.start_ignored", error=str(_err))
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def _request_shutdown(self) -> None:
        log.info("ophelia.shutdown_requested")
        self.signals.terminate = True
