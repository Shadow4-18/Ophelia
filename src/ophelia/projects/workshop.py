"""Her projects: folders on the phone, each with its own git history, kept as
private repos on her own GitHub account.

What holds here, whatever she asks for:
- a repo is always created private; going public needs Okia's tap;
- nothing is pushed while a key or password is in it (whole unpushed history,
  not just the current files);
- the token is only ever handed to git and the API, never to code she runs
  and never written into a project.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import signal
import time
import zipfile
from pathlib import Path
from typing import Any, Awaitable, Callable

import structlog

from ophelia.fileio import atomic_write_json
from ophelia.projects import secrets, templates
from ophelia.projects.github import GitHub, GitHubError

log = structlog.get_logger()

MAX_FILE = 25 * 1024 * 1024
_SKIP_DIRS = {".git", "__pycache__", "node_modules", ".gradle", "build", ".venv"}


class ProjectError(Exception):
    """Something she should be told in plain words."""


def slugify(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-")[:40].strip("-")


class Workshop:
    def __init__(self, settings: Any, *, github: GitHub | None = None) -> None:
        self.settings = settings
        self.root = Path(settings.data_dir) / "projects"
        self.builds = Path(settings.data_dir) / "project_builds"
        self._index = Path(settings.data_dir) / "projects.json"
        self._locks: dict[str, asyncio.Lock] = {}
        token = (getattr(settings, "github_token", None) or "").strip()
        self._token = token
        self.github = github or (GitHub(token) if token else None)

    # ── index ────────────────────────────────────────────────────────

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self._index.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        except (OSError, ValueError) as e:
            # Don't let the next save wipe a list that only failed to load.
            log.warning("projects.index_unreadable", error=str(e))
            try:
                shutil.copy2(self._index, self._index.with_suffix(".broken.json"))
            except OSError:
                pass
            data = {}
        if not isinstance(data, dict):
            data = {}
        data.setdefault("projects", {})
        # A folder that lost its entry is still hers.
        if self.root.is_dir():
            for d in self.root.iterdir():
                if d.is_dir() and (d / ".git").exists() and d.name not in data["projects"]:
                    data["projects"][d.name] = {"title": d.name, "kind": "other", "about": "",
                                                "status": "in progress", "next": ""}
        return data

    def store(self, data: dict[str, Any]) -> None:
        self._index.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self._index, data)

    def set(self, slug: str, **fields: Any) -> dict[str, Any]:
        data = self.load()
        entry = data["projects"].setdefault(slug, {})
        entry.update(fields, updated=time.time())
        self.store(data)
        return entry

    def get(self, project: str) -> tuple[str, Path, dict[str, Any]]:
        slug = slugify(project)
        entry = self.load()["projects"].get(slug)
        d = self.root / slug
        if not slug or entry is None or not d.is_dir():
            have = ", ".join(sorted(self.load()["projects"])) or "none yet"
            raise ProjectError(f"No project called '{project}'. You have: {have}.")
        return slug, d, entry

    def lock(self, slug: str) -> asyncio.Lock:
        return self._locks.setdefault(slug, asyncio.Lock())

    # ── daily limits ─────────────────────────────────────────────────

    def _day(self) -> str:
        from ophelia.timeutil import now_in_timezone

        try:
            return now_in_timezone(getattr(self.settings, "timezone", None)).date().isoformat()
        except Exception:
            return time.strftime("%Y-%m-%d")

    def used_today(self, what: str) -> int:
        use = self.load().get("use") or {}
        return int(use.get(what, 0)) if use.get("day") == self._day() else 0

    def count(self, what: str) -> None:
        data = self.load()
        use = data.get("use") or {}
        if use.get("day") != self._day():
            use = {"day": self._day()}
        use[what] = int(use.get(what, 0)) + 1
        data["use"] = use
        self.store(data)

    # ── files ────────────────────────────────────────────────────────

    def path_in(self, d: Path, path: str) -> Path:
        base = d.resolve()
        p = (base / (path or "").strip().lstrip("/")).resolve()
        if p == base or base not in p.parents:
            raise ProjectError(f"'{path}' isn't a file inside the project.")
        if ".git" in p.relative_to(base).parts:
            raise ProjectError("The .git folder looks after itself; leave it alone.")
        return p

    def files(self, d: Path) -> list[Path]:
        out = []
        for here, dirs, names in os.walk(d):
            dirs[:] = sorted(x for x in dirs if x not in _SKIP_DIRS)
            out += [Path(here) / n for n in sorted(names)]
        return out

    # ── git ──────────────────────────────────────────────────────────

    async def git(self, d: Path, *args: str, auth: bool = False,
                  timeout: float = 120.0) -> tuple[int, str]:
        rc, out = await self.git_bytes(d, *args, auth=auth, timeout=timeout)
        return rc, out.decode("utf-8", errors="replace").strip()

    async def git_bytes(self, d: Path, *args: str, auth: bool = False,
                        timeout: float = 120.0) -> tuple[int, bytes]:
        env = secrets.clean_env()
        env["GIT_TERMINAL_PROMPT"] = "0"
        if auth:
            # Through the environment, so the token isn't in the process list
            # or in .git/config; only sent to github.com.
            cred = base64.b64encode(f"x-access-token:{self._token}".encode()).decode()
            env.update(GIT_CONFIG_COUNT="1",
                       GIT_CONFIG_KEY_0="http.https://github.com/.extraheader",
                       GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {cred}")
        # No hooks: a script in the project must never run with the token.
        proc = await asyncio.create_subprocess_exec(
            "git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
            "-c", "core.quotePath=false", *args, cwd=str(d), env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except BaseException as e:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()
            if isinstance(e, (TimeoutError, asyncio.TimeoutError)):
                return 124, f"git {args[0]} took longer than {timeout:.0f}s".encode()
            raise
        return proc.returncode or 0, out

    async def _identity(self, d: Path) -> None:
        name, email = "Ophelia", "ophelia@users.noreply.github.com"
        if self.github:
            try:
                me = await self.github.me()
                name = me.get("login") or name
                email = f"{me['id']}+{me['login']}@users.noreply.github.com"
            except (GitHubError, KeyError):
                pass
        await self.git(d, "config", "user.name", name)
        await self.git(d, "config", "user.email", email)

    # ── account ──────────────────────────────────────────────────────

    async def account(self) -> dict:
        """Her GitHub account, checked to be hers and usable."""
        if self.github is None:
            raise ProjectError(
                "Your GitHub isn't connected yet, so this stays on the phone for now. Okia "
                "connects it by saving your token as OPHELIA_GITHUB_TOKEN (setup menu → Her "
                "GitHub); never ask for the token in chat.")
        try:
            me = await self.github.me()
        except GitHubError as e:
            raise ProjectError(f"GitHub: {e}.") from e
        if str(me.get("login") or "").lower() == await self._source_owner():
            raise ProjectError(
                "The saved token belongs to the account that holds your own source code, not "
                "to your own account. Okia needs to make the token while signed in as you.")
        scopes = self.github.scopes
        if scopes is not None:
            missing = {"repo", "workflow"} - scopes
            if missing:
                raise ProjectError(f"The GitHub token is missing: {', '.join(sorted(missing))}. "
                                   "Okia can tick that box on the token's page on GitHub.")
        return me

    async def _source_owner(self) -> str:
        """Whose account her own code comes from ("" if unknown)."""
        src = Path(__file__).resolve().parents[3]
        if not (src / ".git").exists():
            return ""
        _, url = await self.git(src, "config", "--get", "remote.origin.url")
        m = re.search(r"github\.com[:/]([^/\s]+)/", url)
        return m.group(1).lower() if m else ""

    # ── making and saving ────────────────────────────────────────────

    async def create(self, name: str, about: str, kind: str) -> tuple[str, Path]:
        slug = slugify(name)
        if not slug:
            raise ProjectError("Give it a name with letters or numbers in it.")
        if kind not in templates.KINDS:
            raise ProjectError(f"kind is one of: {', '.join(templates.KINDS)}.")
        d = self.root / slug
        if d.exists():
            raise ProjectError(f"You already have a project called {slug}.")
        d.mkdir(parents=True)
        for path, data in templates.files_for(kind, slug, name.strip(), about).items():
            p = d / path
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        rc, out = await self.git(d, "init", "-q")
        if rc:
            shutil.rmtree(d, ignore_errors=True)
            raise ProjectError(f"git couldn't start the project: {out[-300:]}")
        await self.git(d, "symbolic-ref", "HEAD", "refs/heads/main")
        self.set(slug, title=name.strip(), kind=kind, about=about.strip(),
                 status="in progress", next="", created=time.time())
        return slug, d

    async def head(self, d: Path) -> str:
        rc, out = await self.git(d, "rev-parse", "--verify", "-q", "HEAD")
        return out if rc == 0 else ""

    async def check_files(self, d: Path) -> None:
        """Refuse to commit keys or huge files (what `git add -A` would take)."""
        rc, raw = await self.git_bytes(d, "ls-files", "-z", "-c", "-o", "--exclude-standard")
        if rc:
            raise ProjectError(f"git: {raw.decode(errors='replace')[-300:]}")
        known = secrets.known_values(self.settings)
        bad = []
        for name in filter(None, raw.decode("utf-8", errors="replace").split("\0")):
            p = d / name
            if p.is_symlink() or not p.is_file():
                continue
            if p.stat().st_size > MAX_FILE:
                raise ProjectError(f"{name} is over {MAX_FILE // 2**20} MB; add it to "
                                   ".gitignore or make it smaller.")
            for what in secrets.find_secrets(p.read_bytes().decode("utf-8", "replace"), known):
                bad.append(f"{name} has {what} in it")
        if bad:
            raise ProjectError("Not saved: " + "; ".join(bad[:5]) + ". Take it out (read it "
                               "from an environment variable or a setting instead).")

    async def history_text(self, d: Path, since: str = "") -> str:
        """Everything a push would reveal: messages, authors, file names and
        every version of every file, for the commits after ``since``."""
        span = [f"{since}..HEAD"] if since else ["HEAD"]
        if since and (await self.git(d, "merge-base", "--is-ancestor", since, "HEAD"))[0]:
            span = ["HEAD"]
        rc, out = await self.git(d, "log", "-p", "-m", "--text", "--no-color", "--no-ext-diff",
                                 "--no-textconv", "--format=%an %ae%n%B", *span)
        if rc:
            raise ProjectError(f"Couldn't check the project's history: {out[-300:]}")
        return out

    async def check_history(self, d: Path, since: str = "") -> str:
        text = await self.history_text(d, since)
        found = secrets.find_secrets(text, secrets.known_values(self.settings))
        if found:
            raise ProjectError(
                f"Not pushed: an earlier version of a file still has {', '.join(found[:4])} in "
                "it, and pushing sends the whole history. Copy the clean files into a new "
                "project and save that instead.")
        return text

    async def commit(self, d: Path, message: str) -> bool:
        """True when there was something new to save."""
        await self.check_files(d)
        msg = (message or "").strip() or "Work in progress"
        if secrets.find_secrets(msg, secrets.known_values(self.settings)):
            raise ProjectError("Not saved: there's a key or password in the message.")
        await self._identity(d)
        rc, out = await self.git(d, "add", "-A")
        if rc:
            raise ProjectError(f"git add failed: {out[-300:]}")
        if not (await self.git(d, "status", "--porcelain"))[1]:
            return False
        rc, out = await self.git(d, "commit", "-q", "-m", msg)
        if rc:
            raise ProjectError(f"git commit failed: {out[-300:]}")
        return True

    async def ensure_repo(self, slug: str, entry: dict[str, Any]) -> dict:
        """Its GitHub repo as it is right now; made (private) when missing."""
        assert self.github is not None
        if entry.get("repo"):
            return await self.github.repo(entry["repo"])
        for n in range(1, 6):
            name = slug if n == 1 else f"{slug}-{n}"
            try:
                repo = await self.github.create_repo(name, entry.get("about") or "")
            except GitHubError as e:
                if e.status == 422 and "exist" in str(e).lower():
                    continue
                raise
            self.set(slug, repo=repo["full_name"])
            log.info("projects.repo_created", repo=repo["full_name"])
            return repo
        raise ProjectError(f"There are already several repos called {slug} on your GitHub.")

    async def push(self, slug: str, d: Path, *,
                   ask: Callable[[str], Awaitable[str]], names: list[str]) -> str:
        """Push the saved work. Returns the repo's address."""
        await self.account()
        assert self.github is not None
        entry = self.load()["projects"].get(slug) or {}
        since = entry.get("pushed") or ""
        head = await self.head(d)
        await self.check_history(d, since)
        try:
            repo = await self.ensure_repo(slug, entry)
        except GitHubError as e:
            if e.status == 404:
                raise ProjectError(f"GitHub can't find {entry.get('repo')}: it was deleted or "
                                   "renamed there. Tell Okia; the files here are safe.") from e
            raise ProjectError(f"Saved on the phone, but GitHub said: {e}.") from e
        full = repo["full_name"]
        if head and head == since:
            return repo["html_url"]
        url = f"https://github.com/{full}.git"
        if not repo.get("private", True):
            await self._ask_if_personal(d, since, slug, ask, names)
        rc, out = await self.git(d, "push", url, "HEAD:refs/heads/main", auth=True, timeout=300)
        if rc and re.search(r"non-fast-forward|fetch first|rejected", out):
            # Edited on GitHub itself: take those changes in, then push.
            rc, out = await self.git(d, "fetch", url, "main", auth=True, timeout=300)
            if rc == 0:
                rc, out = await self.git(d, "merge", "--no-edit", "FETCH_HEAD")
                if rc:
                    await self.git(d, "merge", "--abort")
                    raise ProjectError("Saved on the phone, not pushed: the copy on GitHub was "
                                       "changed in the same places. " + out[-300:])
                rc, out = await self.git(d, "push", url, "HEAD:refs/heads/main", auth=True,
                                         timeout=300)
        if rc:
            raise ProjectError(f"Saved on the phone, but the push failed: {out[-400:]}")
        self.set(slug, pushed=await self.head(d), public=not repo.get("private", True))
        log.info("projects.pushed", repo=full)
        return repo["html_url"]

    async def _ask_if_personal(self, d: Path, since: str, slug: str,
                               ask: Callable[[str], Awaitable[str]], names: list[str]) -> None:
        found = secrets.find_personal(self._without_authors(await self.history_text(d, since)),
                                      names)
        if not found:
            return
        answer = await ask(f"⚠️ {slug} is public, and Ophelia's new changes mention: "
                           f"{', '.join(found[:8])}.\n\nPublish them?")
        if answer != "allowed":
            raise ProjectError(f"Saved on the phone, not pushed: this project is public and the "
                               f"changes mention {', '.join(found[:8])}. {_no(answer)}")

    @staticmethod
    def _without_authors(text: str) -> str:
        return re.sub(r"\S+@users\.noreply\.github\.com", "", text)

    async def publish(self, slug: str, d: Path, *, why: str, website: bool,
                      ask: Callable[[str], Awaitable[str]], names: list[str]) -> str:
        """Ask Okia, and only on his yes make the repo public."""
        me = await self.account()
        assert self.github is not None
        entry = self.load()["projects"].get(slug) or {}
        head = await self.head(d)
        if not head or head != entry.get("pushed") or \
                (await self.git(d, "status", "--porcelain"))[1]:
            raise ProjectError("Save it first (project_save), then publish what was saved.")
        full = entry["repo"]
        try:
            repo = await self.github.repo(full)
            already = not repo.get("private", True)
            if not already:
                text = self._without_authors(await self.check_history(d))
                found = secrets.find_personal(text, names)
                n = len(self.files(d))
                question = (
                    f"🌍 Ophelia wants to make her project public: {entry.get('title') or slug}\n"
                    f"{entry.get('about') or ''}\n\n"
                    + (f"Why: {why.strip()[:300]}\n" if why.strip() else "")
                    + f"Anyone could see all {n} files and every earlier version, at "
                    f"{repo['html_url']}"
                    + (" (you can look now, signed in as her)" if me else "") + ".\n"
                    + (f"⚠️ It mentions: {', '.join(found[:10])}\n" if found
                       else "No keys, and no names of people she knows, found in it.\n")
                    + "\nMake it public?")
                answer = await ask(question)
                if answer != "allowed":
                    raise ProjectError(f"Still private. {_no(answer)}")
                await self.github.set_private(full, False)
                self.set(slug, public=True)
                log.info("projects.published", repo=full)
            out = f"{full} is public: {repo['html_url']}"
            if website:
                try:
                    page = await self.github.enable_pages(full)
                    out += f"\nIts web page: {page} (takes a minute or two to appear)"
                except GitHubError as e:
                    out += f"\nThe web page didn't switch on: {e}"
            return out
        except GitHubError as e:
            raise ProjectError(f"GitHub: {e}.") from e

    async def unpublish(self, slug: str) -> str:
        await self.account()
        assert self.github is not None
        entry = self.load()["projects"].get(slug) or {}
        if not entry.get("repo"):
            return "It was never on GitHub."
        try:
            await self.github.set_private(entry["repo"], True)
        except GitHubError as e:
            raise ProjectError(f"GitHub: {e}.") from e
        self.set(slug, public=False)
        return f"{entry['repo']} is private again."

    # ── running and building ─────────────────────────────────────────

    async def run(self, d: Path, command: str, stdin: str, timeout: float) -> str:
        env = secrets.clean_env()
        env["PYTHONUNBUFFERED"] = "1"
        proc = await asyncio.create_subprocess_exec(
            shutil.which("bash") or shutil.which("sh") or "sh", "-c", command,
            cwd=str(d), env=env, start_new_session=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT)
        chunks: list[bytes] = []
        size = 0

        async def pump() -> None:
            nonlocal size
            assert proc.stdin and proc.stdout
            try:
                proc.stdin.write(stdin.encode())
                await proc.stdin.drain()
                proc.stdin.close()
            except (BrokenPipeError, ConnectionResetError):
                pass
            while chunk := await proc.stdout.read(65536):
                # Keep the start and drop the flood (a game loop can print
                # megabytes before it's stopped).
                if size < 200_000:
                    chunks.append(chunk)
                size += len(chunk)
            await proc.wait()

        timed_out = False
        try:
            await asyncio.wait_for(pump(), timeout)
        except (TimeoutError, asyncio.TimeoutError):
            timed_out = True
        finally:
            # The whole group: whatever it started stops with it.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            if proc.returncode is None:
                await proc.wait()
        text = b"".join(chunks).decode("utf-8", errors="replace").strip()
        if len(text) > 6000:
            text = text[:2500] + "\n…\n" + text[-3500:]
        head = (f"Still running after {timeout:.0f}s, so it was stopped."
                if timed_out else f"Exit code {proc.returncode}.")
        return f"{head}\n{text or '(no output)'}"

    async def build(self, slug: str, d: Path, wait: float, *, poll: float = 10.0) -> str:
        await self.account()
        assert self.github is not None
        entry = self.load()["projects"].get(slug) or {}
        if not entry.get("pushed"):
            raise ProjectError("Nothing's on GitHub to build yet: project_save it first.")
        if not (d / ".github" / "workflows").is_dir():
            raise ProjectError("This project has no build (no .github/workflows). Only android "
                               "projects start with one.")
        full, sha = entry["repo"], entry["pushed"]
        end = time.monotonic() + wait
        try:
            while True:
                run = await self.github.run_for(full, sha)
                if run and run.get("status") == "completed":
                    break
                if time.monotonic() >= end:
                    if run:
                        return ("Still building. Check again in a few minutes with "
                                "project_build (follow_up can remind you).")
                    return ("GitHub hasn't started a build for what you last saved. If this "
                            "stays, look at .github/workflows.")
                await asyncio.sleep(min(poll, max(0.1, end - time.monotonic())))
            if run.get("conclusion") != "success":
                if run.get("conclusion") == "cancelled":
                    return "That build was cancelled (a newer save replaces it)."
                return "The build failed.\n" + await self.github.failure(full, run["id"])
            dest = self.builds / f"{slug}-{run.get('run_number', run['id'])}.apk"
            apk = dest if dest.is_file() else await self.github.fetch_apk(full, run["id"], dest)
        except GitHubError as e:
            raise ProjectError(f"GitHub: {e}.") from e
        if apk is None:
            return "The build worked, but it didn't make an APK."
        # The newest three per project are plenty on a phone.
        old = sorted(self.builds.glob(f"{slug}-*.apk"), key=lambda p: p.stat().st_mtime)
        for p in old[:-3]:
            if re.fullmatch(rf"{re.escape(slug)}-\d+\.apk", p.name):
                p.unlink(missing_ok=True)
        return (f"The build worked. APK: {apk} ({apk.stat().st_size / 2**20:.1f} MB). "
                "Give it to him with send_file, and say what to try.")

    def pack(self, slug: str, d: Path) -> Path:
        self.builds.mkdir(parents=True, exist_ok=True)
        out = self.builds / f"{slug}.zip"
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
            for p in self.files(d):
                if p.is_file() and not p.is_symlink() and not p.name.startswith(".env"):
                    zf.write(p, f"{slug}/{p.relative_to(d)}")
        return out


def _no(answer: str) -> str:
    return {
        "denied": "Okia said no; don't try another way, ask him about it if it matters.",
        "timeout": "Okia didn't answer in time; bring it up in chat.",
    }.get(answer, "It needs Okia's OK and there's no way to ask him right now.")


GOAL_ID = "build-something"


def add_workshop_goal(goals: Any, settings: Any) -> bool:
    """Once, when her GitHub is connected: time for her own projects becomes
    one of her goals. If she or Okia removes it later, it stays removed."""
    if not (getattr(settings, "github_token", None) or "").strip() \
            or not getattr(settings, "projects_own_time", True):
        return False
    shop = Workshop(settings)
    data = shop.load()
    if data.get("goal_added") or goals.get(GOAL_ID):
        return False
    goals.add(
        "Work on something of my own in the workshop (project_* tools): pick up a project's "
        "next step, or start something new I'm curious about: a game, a tool, an app, a "
        "page. Leave it working and note the next step. Show Okia when it's worth trying.",
        id=GOAL_ID, priority=0.55, cadence_hours=10,
        tags=["curiosity", "boredom", "agency", "expressiveness"])
    data["goal_added"] = True
    shop.store(data)
    return True
