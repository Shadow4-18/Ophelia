"""project_*: her workshop (projects/workshop.py) as tools. Owner-only."""

from __future__ import annotations

import re
from typing import Any

import structlog

from ophelia.projects.workshop import ProjectError, Workshop

log = structlog.get_logger()

_P = {"type": "string", "description": "Project name"}


def _tool(name: str, description: str, props: dict[str, Any], required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": props, "required": required}}}


PROJECT_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    _tool("project_list",
          "Your workshop: every project you're building, where each one stands, its next step, "
          "and whether your GitHub is connected.", {}, []),
    _tool("project_create",
          "Start a project of your own. kind=python (scripts, text games; runs on the phone), "
          "web (HTML/JS, one file he can open), android (a Kotlin app: GitHub builds the APK), "
          "other. It starts with a small working version; build on that.",
          {"name": {"type": "string"},
           "about": {"type": "string", "description": "What it is, in a sentence"},
           "kind": {"type": "string", "enum": ["python", "web", "android", "other"]}},
          ["name", "about", "kind"]),
    _tool("project_read",
          "Read a project's file. Without path: list its files.",
          {"project": _P, "path": {"type": "string"},
           "start_line": {"type": "integer", "description": "For long files (default 1)"}},
          ["project"]),
    _tool("project_write",
          "Write a whole file in a project (creates or replaces it).",
          {"project": _P, "path": {"type": "string"}, "content": {"type": "string"}},
          ["project", "path", "content"]),
    _tool("project_edit",
          "Change part of a file: old_text (exactly as it is now, appearing once) becomes "
          "new_text. Cheaper than rewriting the file.",
          {"project": _P, "path": {"type": "string"}, "old_text": {"type": "string"},
           "new_text": {"type": "string"}},
          ["project", "path", "old_text", "new_text"]),
    _tool("project_delete_file", "Delete a file from a project (earlier saves keep it).",
          {"project": _P, "path": {"type": "string"}}, ["project", "path"]),
    _tool("project_run",
          "Run a command in the project's folder to test it, e.g. 'python main.py'. Type into "
          "a game with input (lines separated by \\n). Android apps can't be built here; use "
          "project_save, then project_build.",
          {"project": _P, "command": {"type": "string"},
           "input": {"type": "string", "description": "What to type into it"},
           "timeout": {"type": "integer", "description": "Seconds, up to 120 (default 30)"}},
          ["project", "command"]),
    _tool("project_save",
          "Save a version and push it to your private GitHub repo (made the first time). For "
          "android this also starts a build. Save when something works, not on every edit.",
          {"project": _P,
           "message": {"type": "string", "description": "What changed, in a few words"},
           "next_step": {"type": "string", "description": "Where to pick this up next time"},
           "status": {"type": "string", "enum": ["in progress", "done", "shelved"]}},
          ["project", "message"]),
    _tool("project_build",
          "Wait for the build of your last save and get the result: the APK's path (then "
          "send_file it), or the errors to fix.",
          {"project": _P,
           "wait": {"type": "integer", "description": "Seconds to wait, up to 300 (default 240)"}},
          ["project"]),
    _tool("project_send",
          "Send him a project to try: one file (path, e.g. index.html or main.py), or without "
          "path the whole thing zipped.",
          {"project": _P, "path": {"type": "string"}, "caption": {"type": "string"}},
          ["project"]),
    _tool("project_publish",
          "Make a project public. Okia gets Allow / Deny buttons first, every time. Say why "
          "it's worth showing. website=true also puts index.html online. public=false makes "
          "it private again (no need to ask).",
          {"project": _P, "why": {"type": "string"}, "website": {"type": "boolean"},
           "public": {"type": "boolean"}},
          ["project"]),
]

_LINES = 400


class ProjectToolsMixin:
    settings: Any

    @property
    def workshop(self) -> Workshop:
        shop = self.__dict__.get("_workshop")
        if shop is None:
            shop = self.__dict__["_workshop"] = Workshop(self.settings)
        return shop

    async def _known_people(self) -> list[str]:
        """Names and ids that shouldn't slip into something public."""
        out = ["Okia"]
        try:
            from ophelia.memory.guests import list_guests

            for g in await list_guests(self.settings, self.memory):  # type: ignore[attr-defined]
                name = str(g.get("name") or "").strip()
                if len(name) >= 3 and ":" not in name:
                    out.append(name)
                out.append(str(g.get("user_id") or ""))
        except Exception as e:
            log.debug("projects.people_ignored", error=str(e))
        for chan in self.settings.owner_channels():
            out.append(chan.split(":")[-1])
        return [n for n in dict.fromkeys(out) if n]

    @staticmethod
    async def _ask_owner(question: str) -> str:
        from ophelia.core import owner_approval

        return await owner_approval.ask(question)

    def _over_own_time(self) -> str:
        """Self-started work has a daily budget; what he asks for doesn't."""
        from ophelia.core.agent_loop import _AUTONOMOUS

        if not _AUTONOMOUS.get():
            return ""
        limit = int(getattr(self.settings, "projects_daily_steps", 60))
        if self.workshop.used_today("steps") >= limit:
            return ("That's enough workshop for today: your own project time is used up. It's "
                    "all still there tomorrow. Do something else, or nothing.")
        self.workshop.count("steps")
        return ""

    async def _guarded(self, work) -> str:
        """Run a project tool: budget first, plain words when it can't."""
        over = self._over_own_time()
        if over:
            work.close()
            return over
        try:
            return await work
        except ProjectError as e:
            return f"Error: {e}"
        except FileNotFoundError as e:
            if e.filename == "git":
                return "Error: git isn't installed on the phone (pkg install git)."
            return f"Error: {e}"
        except OSError as e:
            return f"Error: {e}"

    # ── tools ────────────────────────────────────────────────────────

    async def _project_list(self) -> str:
        shop = self.workshop
        projects = shop.load()["projects"]
        lines = []
        for slug, p in sorted(projects.items(), key=lambda kv: -float(kv[1].get("updated") or 0)):
            bits = [p.get("kind") or "other", p.get("status") or "in progress"]
            if p.get("repo"):
                bits.append("public" if p.get("public") else "private")
                bits.append(f"github.com/{p['repo']}")
            else:
                bits.append("only on the phone")
            lines.append(f"- {slug} ({', '.join(bits)}): {p.get('about') or p.get('title')}"
                         + (f"\n  Next: {p['next']}" if p.get("next") else ""))
        try:
            me = await shop.account()
            github = f"GitHub: connected as {me['login']}."
        except ProjectError as e:
            github = str(e)
        return "\n".join(lines or ["No projects yet. Start one with project_create."]) \
            + f"\n\n{github}"

    async def _project_create(self, name: str, about: str, kind: str = "python") -> str:
        async def work() -> str:
            slug, d = await self.workshop.create(name, about, kind)
            names = [str(p.relative_to(d)) for p in self.workshop.files(d)]
            return (f"Started {slug} in {d}\nFiles: {', '.join(names)}\n"
                    "Write the code, try it, then project_save.")
        return await self._guarded(work())

    async def _project_read(self, project: str, path: str = "", start_line: int = 1) -> str:
        async def work() -> str:
            _, d, entry = self.workshop.get(project)
            if not path.strip():
                names = [f"{p.relative_to(d)} ({p.stat().st_size} B)"
                         for p in self.workshop.files(d) if p.is_file()]
                more = f"\n… {len(names) - 200} more" if len(names) > 200 else ""
                nxt = f"\nNext: {entry['next']}" if entry.get("next") else ""
                return f"{d}\n" + "\n".join(names[:200]) + more + nxt
            p = self.workshop.path_in(d, path)
            if not p.is_file():
                raise ProjectError(f"There's no {path} in it.")
            data = p.read_bytes()
            if b"\0" in data[:4096]:
                return f"{path} is a binary file ({len(data)} B)."
            lines = data.decode("utf-8", errors="replace").splitlines()
            start = max(1, int(start_line or 1))
            part = lines[start - 1:start - 1 + _LINES]
            text = "\n".join(part)[:24000]
            shown = text.count("\n") + 1 if part else 0
            if start - 1 + shown < len(lines):
                text += (f"\n… (lines {start}-{start - 1 + shown} of {len(lines)}; go on with "
                         f"start_line={start + shown})")
            return text or "(empty)"
        return await self._guarded(work())

    async def _project_write(self, project: str, path: str, content: str) -> str:
        async def work() -> str:
            slug, d, _ = self.workshop.get(project)
            p = self.workshop.path_in(d, path)
            if p.is_dir():
                raise ProjectError(f"{path} is a folder.")
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(content, encoding="utf-8")
            self.workshop.set(slug)
            return f"Wrote {p.relative_to(d.resolve())} ({len(content)} chars)."
        return await self._guarded(work())

    async def _project_edit(self, project: str, path: str, old_text: str, new_text: str) -> str:
        async def work() -> str:
            slug, d, _ = self.workshop.get(project)
            p = self.workshop.path_in(d, path)
            if not p.is_file():
                raise ProjectError(f"There's no {path} in it.")
            text = p.read_text(encoding="utf-8")
            n = text.count(old_text) if old_text else 0
            if n != 1:
                raise ProjectError(f"old_text is in {path} {n} times; it has to match exactly "
                                   "once. Read the file, then use a longer piece.")
            p.write_text(text.replace(old_text, new_text), encoding="utf-8")
            self.workshop.set(slug)
            return f"Changed {path}."
        return await self._guarded(work())

    async def _project_delete_file(self, project: str, path: str) -> str:
        async def work() -> str:
            _, d, _ = self.workshop.get(project)
            p = self.workshop.path_in(d, path)
            if not p.is_file():
                raise ProjectError(f"There's no {path} in it (one file at a time).")
            p.unlink()
            return f"Deleted {path}."
        return await self._guarded(work())

    async def _project_run(self, project: str, command: str, input: str = "",
                           timeout: int = 30) -> str:
        async def work() -> str:
            from ophelia.core import danger, owner_approval

            _, d, _ = self.workshop.get(project)
            why = danger.dangerous(command) or danger.reads_keys(command)
            if why:
                refused = await owner_approval.permit(command, why)
                if refused:
                    return refused
            return await self.workshop.run(d, command, input or "",
                                           min(120.0, max(1.0, float(timeout or 30))))
        return await self._guarded(work())

    async def _project_save(self, project: str, message: str, next_step: str | None = None,
                            status: str | None = None) -> str:
        async def work() -> str:
            shop = self.workshop
            slug, d, _ = shop.get(project)
            async with shop.lock(slug):
                fields = {k: v for k, v in (("next", next_step), ("status", status))
                          if v is not None}
                new = await shop.commit(d, message)
                entry = shop.set(slug, **fields)
                said = "Saved" if new else "No new changes"
                if shop.github is None:
                    return f"{said} on the phone. (GitHub isn't connected yet.)"
                builds = (d / ".github" / "workflows").is_dir()
                will_build = builds and await shop.head(d) != entry.get("pushed")
                limit = int(getattr(self.settings, "projects_daily_builds", 12))
                if will_build and shop.used_today("builds") >= limit:
                    return (f"{said} on the phone, not pushed: that's {limit} builds today, the "
                            "daily limit. Push it tomorrow.")
                url = await shop.push(slug, d, ask=self._ask_owner,
                                      names=await self._known_people())
                if will_build:
                    shop.count("builds")
                return f"{said} and on GitHub: {url}" + (
                    "\nIt's building now; project_build waits for the result."
                    if will_build else "")
        return await self._guarded(work())

    async def _project_build(self, project: str, wait: int = 240) -> str:
        async def work() -> str:
            slug, d, _ = self.workshop.get(project)
            return await self.workshop.build(slug, d, min(300.0, max(0.0, float(wait))))
        return await self._guarded(work())

    async def _project_send(self, project: str, path: str = "", caption: str = "") -> str:
        async def work() -> str:
            slug, d, _ = self.workshop.get(project)
            if path.strip():
                p = self.workshop.path_in(d, path)
                if not p.is_file():
                    raise ProjectError(f"There's no {path} in it.")
            else:
                p = self.workshop.pack(slug, d)
            return await self._send_file(str(p), caption)  # type: ignore[attr-defined]
        return await self._guarded(work())

    async def _project_publish(self, project: str, why: str = "", website: bool = False,
                               public: bool = True) -> str:
        async def work() -> str:
            shop = self.workshop
            slug, d, _ = shop.get(project)
            async with shop.lock(slug):
                if not public:
                    return await shop.unpublish(slug)
                return await shop.publish(slug, d, why=why or "", website=website,
                                          ask=self._ask_owner,
                                          names=await self._known_people())
        return await self._guarded(work())

    def _hide_github_token(self, result: Any) -> Any:
        """Whatever a tool returns, her GitHub token isn't in it: what she
        never sees she can't repeat."""
        token = getattr(getattr(self, "settings", None), "github_token", None)
        token = token.strip() if isinstance(token, str) else ""
        if isinstance(result, str) and len(token) >= 8 and token in result:
            return re.sub(re.escape(token), "[your GitHub token]", result)
        return result
