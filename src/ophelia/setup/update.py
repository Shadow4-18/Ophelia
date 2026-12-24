"""Self-update: git pull + reinstall, with optional deferred restart.

Used by ``ophelia update`` and the owner-only Telegram ``/update`` command so
you can ship fixes without sitting at the phone/PC terminal.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from ophelia.platform import is_termux

log = structlog.get_logger()

_TMUX_SESSION = "ophelia"


@dataclass
class UpdateResult:
    ok: bool
    repo: Path | None = None
    branch: str | None = None
    before_sha: str | None = None
    after_sha: str | None = None
    changed: bool = False
    steps: list[str] = field(default_factory=list)
    error: str | None = None
    restart_scheduled: bool = False
    set_aside: list[str] = field(default_factory=list)  # her local edits, stashed
    set_aside_diff: str = ""  # copy of them, to review or send over
    kept_commits: list[str] = field(default_factory=list)  # commits made on the phone
    kept_branch: str = ""  # where they were kept
    kept_patch: str = ""

    def summary(self, *, max_chars: int = 3500) -> str:
        lines: list[str] = []
        if self.ok:
            lines.append("Update OK." if self.changed else "Already up to date.")
        else:
            lines.append(f"Update failed: {self.error or 'unknown error'}")
        if self.repo:
            lines.append(f"Repo: {self.repo}")
        if self.branch:
            lines.append(f"Branch: {self.branch}")
        if self.before_sha or self.after_sha:
            before = (self.before_sha or "?")[:8]
            after = (self.after_sha or "?")[:8]
            lines.append(f"Commit: {before} → {after}")
        if self.set_aside:
            lines.append("")
            lines.append(
                f"Local edits to {', '.join(self.set_aside[:6])}"
                + (f" (+{len(self.set_aside) - 6} more)" if len(self.set_aside) > 6 else "")
                + f" were set aside so the update could run. Copy: {self.set_aside_diff} "
                "(send it over to have anything worth keeping ported); the change is "
                "also in `git stash list`.")
        if self.kept_commits:
            lines.append("")
            lines.append(
                f"{len(self.kept_commits)} commit(s) made here weren't on GitHub: "
                + "; ".join(self.kept_commits[:4])
                + f". Kept on branch {self.kept_branch}, no longer in the running code. "
                f"Copy: {self.kept_patch} (send it over to have it added properly).")
        if self.steps:
            lines.append("")
            lines.extend(self.steps[-12:])
        if self.restart_scheduled:
            lines.append("")
            lines.append("Restart scheduled — I'll be back in a few seconds.")
        text = "\n".join(lines)
        return text if len(text) <= max_chars else text[: max_chars - 3] + "..."


def find_repo_root(start: Path | None = None) -> Path | None:
    """Locate the Ophelia git checkout.

    Prefers walking up from the installed package (editable ``pip install -e .``
    layout: ``…/src/ophelia/__init__.py`` → repo root). Falls back to cwd.
    """
    candidates: list[Path] = []
    if start is not None:
        candidates.append(start.resolve())
    try:
        import ophelia

        pkg = Path(ophelia.__file__).resolve().parent
        # src/ophelia -> repo ; or site-packages/ophelia (no .git)
        candidates.append(pkg.parent.parent)  # …/src → repo
        candidates.append(pkg.parent)  # flat layout
    except Exception as _err:
        log.debug("update.find_repo_root_ignored", error=str(_err))
    candidates.append(Path.cwd().resolve())

    seen: set[Path] = set()
    for base in candidates:
        cur = base
        for _ in range(8):
            if cur in seen:
                break
            seen.add(cur)
            if (cur / ".git").exists() and (
                (cur / "pyproject.toml").is_file() or (cur / "src" / "ophelia").is_dir()
            ):
                return cur
            if cur.parent == cur:
                break
            cur = cur.parent
    return None


def _run(
    args: list[str],
    *,
    cwd: Path,
    timeout: float = 300.0,
) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            args,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ},
        )
    except subprocess.TimeoutExpired:
        return 124, f"timed out after {timeout:.0f}s: {' '.join(args)}"
    except FileNotFoundError as e:
        return 127, str(e)
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    combined = out if not err else (out + "\n" + err if out else err)
    return proc.returncode, combined.strip()


def _git(repo: Path, *args: str, timeout: float = 120.0) -> tuple[int, str]:
    return _run(["git", *args], cwd=repo, timeout=timeout)


def _head_sha(repo: Path) -> str | None:
    rc, out = _git(repo, "rev-parse", "HEAD")
    return out.strip() if rc == 0 and out.strip() else None


def _current_branch(repo: Path) -> str | None:
    rc, out = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    if rc != 0:
        return None
    name = out.strip()
    return None if not name or name == "HEAD" else name


def _conflicted_files(repo: Path) -> list[str]:
    """Tracked files left mid-merge (unmerged, or with conflict markers).

    ``git pull --rebase --autostash`` exits 0 even when putting the local
    edits back conflicts: it leaves "<<<<<<< Updated upstream" in the file
    and keeps the edits in the stash. Code like that can't even import."""
    found: list[str] = []
    rc, out = _git(repo, "diff", "--name-only", "--diff-filter=U")
    if rc == 0:
        found.extend(x.strip() for x in out.splitlines() if x.strip())
    rc, out = _git(repo, "grep", "-l", "-E", "^(<<<<<<< |>>>>>>> )(Updated upstream|Stashed changes)")
    if rc == 0:
        found.extend(x.strip() for x in out.splitlines() if x.strip())
    return sorted(set(found))


def _restore_upstream(repo: Path, files: list[str]) -> bool:
    """Put the pulled version of conflicted files back. The local edits stay
    in the stash (``git stash list``)."""
    _git(repo, "reset", "-q", "--", *files)
    rc, _ = _git(repo, "checkout", "HEAD", "--", *files)
    return rc == 0 and not _conflicted_files(repo)


def _compiles(repo: Path) -> tuple[bool, str]:
    """Byte-compile the package so a broken tree never gets restarted into."""
    src = repo / "src" / "ophelia"
    if not src.is_dir():
        return True, ""
    rc, out = _run([sys.executable, "-m", "compileall", "-q", str(src)], cwd=repo,
                   timeout=300.0)
    return rc == 0, out


def _working_tree_dirty(repo: Path) -> bool:
    # Only edits to tracked files block an update. New untracked files (her
    # own creations, tool caches like .wrangler/) don't stop `git pull`.
    rc, out = _git(repo, "status", "--porcelain", "--untracked-files=no")
    return rc == 0 and bool(out.strip())


def _dirty_files(repo: Path) -> list[str]:
    rc, out = _git(repo, "diff", "--name-only", "HEAD")
    return [ln.strip() for ln in out.splitlines() if ln.strip()] if rc == 0 else []


def _pip_install(repo: Path) -> tuple[int, str]:
    # Always the Python she runs on. The phone has two, and the `pip` on PATH
    # belongs to the other one: packages went there and the update said ok.
    return _run(
        [sys.executable, "-m", "pip", "install", "-e", ".", "-q"],
        cwd=repo,
        timeout=600.0,
    )


def _starts(repo: Path) -> tuple[bool, str]:
    """Load the updated code in a fresh process, as a restart would. Compiling
    doesn't catch a missing package; this does."""
    rc, out = _run([sys.executable, "-m", "ophelia", "--help"], cwd=repo, timeout=120.0)
    return rc == 0, out


def schedule_restart(*, delay_sec: float = 3.0) -> bool:
    """Detach a process that restarts Ophelia after ``delay_sec``.

    Termux: stop/start the ``ophelia`` tmux session (no TUI prompts).
    Elsewhere: start a new ``ophelia run --restart`` after this process exits
    (caller should exit soon so the run-lock is released).
    """
    delay = max(1.0, float(delay_sec))
    python = sys.executable
    if is_termux():
        # Run outside the current tmux session so killing it doesn't kill us first.
        prefix = os.environ.get("PREFIX", "/data/data/com.termux/files/usr")
        path_export = f'export PATH="{prefix}/bin:$PATH"'
        # Resolve install cwd from repo if possible
        repo = find_repo_root()
        cwd = str(repo) if repo else str(Path.cwd())
        script = (
            f"{path_export}; "
            f"sleep {delay:.1f}; "
            f"tmux kill-session -t {_TMUX_SESSION} 2>/dev/null || true; "
            f"sleep 1; "
            f"termux-wake-lock 2>/dev/null || true; "
            f"tmux new-session -d -s {_TMUX_SESSION} "
            f"'{path_export}; cd {cwd} && ophelia run --restart'"
        )
        try:
            subprocess.Popen(
                ["bash", "-lc", script],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            log.info("update.restart_scheduled", mode="termux-tmux", delay=delay)
            return True
        except Exception as e:
            log.warning("update.restart_schedule_failed", error=str(e))
            return False

    # PC / server: new process waits for our lock to clear, then runs.
    script = f"sleep {delay:.1f}; exec {python} -m ophelia run --restart"
    try:
        subprocess.Popen(
            ["bash", "-lc", script],
            start_new_session=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            cwd=str(find_repo_root() or Path.cwd()),
        )
        log.info("update.restart_scheduled", mode="exec-run", delay=delay)
        return True
    except Exception as e:
        log.warning("update.restart_schedule_failed", error=str(e))
        return False


def _self_edits_dir() -> Path:
    home = Path(os.environ.get("OPHELIA_HOME") or (Path.home() / ".ophelia"))
    return home / "data" / "self_edits"


def _set_aside(repo: Path, files: list[str]) -> Path | None:
    """Save the local edits as a .diff (to review or port) and stash them.
    The saved path, or None if git couldn't do it."""
    rc, diff = _git(repo, "diff", "HEAD")
    if rc != 0:
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    out = _self_edits_dir() / f"{stamp}.diff"
    try:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(diff or "", encoding="utf-8")
    except OSError:
        return None
    rc, msg = _git(repo, "stash", "push", "-m", f"ophelia self-edits {stamp}")
    if rc != 0 or _working_tree_dirty(repo):
        log.warning("update.set_aside_failed", error=(msg or "")[:200])
        return None
    log.info("update.set_aside", files=files[:20], diff=str(out))
    return out


def _keep_local_commits(repo: Path, upstream: str, result: UpdateResult) -> str | None:
    """When both this copy and GitHub have new commits, `pull --ff-only`
    refuses, and so did every update after she committed a site fix (Dec 23).
    Keep her commits on their own branch and as a patch file, then move to
    GitHub's version. Returns an error, or None when there's nothing to say."""
    rc, ours = _git(repo, "log", "--format=%h %s", f"{upstream}..HEAD")
    rc2, theirs = _git(repo, "rev-list", "--count", f"HEAD..{upstream}")
    if rc or rc2 or not ours or theirs == "0":
        return None
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"ophelia-commits-{stamp}"
    patch = _self_edits_dir() / f"{stamp}-commits.patch"
    rc, text = _git(repo, "log", "-p", "--reverse", f"{upstream}..HEAD")
    if rc == 0:
        try:
            patch.parent.mkdir(parents=True, exist_ok=True)
            patch.write_text(text + "\n", encoding="utf-8")
        except OSError as e:
            return f"couldn't save the local commits: {e}"
        rc, text = _git(repo, "branch", name)
    if rc != 0:  # not safely kept: leave everything as it is
        return f"couldn't save the local commits: {text[:300]}"
    rc, out = _git(repo, "reset", "--hard", upstream)
    if rc != 0:
        return f"git reset failed: {out[:300]}"
    result.kept_commits = ours.splitlines()
    result.kept_branch = name
    result.kept_patch = str(patch)
    log.info("update.kept_commits", branch=name, commits=result.kept_commits[:10])
    return None


def run_update(
    *,
    branch: str | None = None,
    restart: bool = False,
    allow_dirty: bool = False,
    remote: str = "origin",
) -> UpdateResult:
    """Pull latest code and reinstall the package.

    ``branch`` — if set, checkout/track that branch before pulling.
    ``restart`` — schedule a deferred process restart after success.
    ``allow_dirty`` — proceed even with local uncommitted changes (uses
    ``git pull --rebase --autostash`` when dirty).
    """
    result = UpdateResult(ok=False)
    repo = find_repo_root()
    if repo is None:
        result.error = (
            "Couldn't find an Ophelia git checkout. "
            "Run from the repo, or reinstall with: pip install -e /path/to/Ophelia"
        )
        return result
    result.repo = repo

    if shutil.which("git") is None:
        result.error = "git is not installed / not on PATH"
        return result

    dirty = _working_tree_dirty(repo)
    if dirty and not allow_dirty:
        # Her own edits to her source (she writes them with run_code) used to
        # stop every update. Set them aside instead: a copy for review, the
        # change itself in `git stash`, and the update goes ahead clean.
        files = _dirty_files(repo)
        saved = _set_aside(repo, files)
        if saved is None:
            shown = ", ".join(files[:8]) + (f" (+{len(files) - 8} more)"
                                            if len(files) > 8 else "")
            result.error = (
                f"Uncommitted local changes in: {shown or 'tracked files'}, and they "
                "couldn't be set aside. `/update dirty` updates anyway (if they clash, "
                "the update wins and your changes are kept in `git stash list`)."
            )
            result.steps.append("git status: dirty")
            return result
        dirty = False
        result.set_aside = files
        result.set_aside_diff = str(saved)
        result.steps.append(
            f"set aside local edits to {', '.join(files[:8])}"
            + (f" (+{len(files) - 8} more)" if len(files) > 8 else "")
            + f": copy in {saved}, change in `git stash list`")

    result.before_sha = _head_sha(repo)
    result.branch = branch or _current_branch(repo)

    # Fetch
    rc, out = _git(repo, "fetch", remote, "--prune", timeout=180.0)
    result.steps.append(f"git fetch {remote}: " + ("ok" if rc == 0 else out[:200]))
    if rc != 0:
        result.error = f"git fetch failed: {out[:500]}"
        return result

    if branch:
        # Checkout requested branch (create tracking branch if needed)
        rc, out = _git(repo, "checkout", branch)
        if rc != 0:
            rc, out = _git(
                repo, "checkout", "-B", branch, f"{remote}/{branch}"
            )
        result.steps.append(
            f"git checkout {branch}: " + ("ok" if rc == 0 else out[:200])
        )
        if rc != 0:
            result.error = f"git checkout {branch} failed: {out[:500]}"
            return result
        result.branch = branch

    pull_args = ["pull", "--ff-only", remote]
    cur = _current_branch(repo)
    if cur:
        pull_args.append(cur)
    if cur == "main" and not dirty:
        problem = _keep_local_commits(repo, f"{remote}/{cur}", result)
        if problem:
            result.error = problem
            return result
    if dirty and allow_dirty:
        pull_args = ["pull", "--rebase", "--autostash", remote] + (
            [cur] if cur else []
        )

    rc, out = _git(repo, *pull_args, timeout=180.0)
    snippet = (out or "ok")[:240].replace("\n", " | ")
    result.steps.append(f"git {' '.join(pull_args)}: {snippet}")
    if rc != 0:
        result.error = f"git pull failed: {out[:500]}"
        return result

    conflicted = _conflicted_files(repo)
    if conflicted:
        names = ", ".join(conflicted[:6])
        if _restore_upstream(repo, conflicted):
            result.steps.append(
                f"local edits clashed with the update in {names}: kept the updated "
                "files; your edits are saved in `git stash list`"
            )
            log.warning("update.autostash_conflict", files=conflicted)
        else:
            result.error = (f"Update left merge conflicts in {names}. Fix with: "
                            "git reset --hard (your edits are in `git stash list`)")
            return result

    ok, out = _compiles(repo)
    if not ok:
        result.error = f"Updated code doesn't compile, not restarting: {out[-500:]}"
        result.steps.append("compile check: failed")
        return result

    result.after_sha = _head_sha(repo)
    result.changed = bool(
        result.before_sha and result.after_sha and result.before_sha != result.after_sha
    ) or ("Already up to date" not in (out or "") and "up to date" not in (out or "").lower())

    # Reinstall so console scripts / package code match the tree
    rc, out = _pip_install(repo)
    result.steps.append(
        "pip install -e .: " + ("ok" if rc == 0 else (out or "failed")[:240])
    )
    pip_failed = f"pip install failed: {out[-500:]}" if rc != 0 else ""

    ok, out = _starts(repo)
    result.steps.append("start check: " + ("ok" if ok else "failed"))
    if not ok:
        result.error = ("The updated code doesn't start, so I'm not restarting into it: "
                        + out[-400:] + (f"\n{pip_failed}" if pip_failed else ""))
        return result
    # A package that wouldn't install but isn't needed to start costs a
    # feature, not the update; the pip step above says so.
    if pip_failed:
        log.warning("update.pip_failed_but_starts", detail=pip_failed)

    result.ok = True
    # If SHAs equal and pull said up to date, mark unchanged
    if result.before_sha and result.after_sha and result.before_sha == result.after_sha:
        result.changed = False

    if restart:
        result.restart_scheduled = schedule_restart(delay_sec=3.0)
        if not result.restart_scheduled:
            result.steps.append(
                "Could not schedule restart — run `ophelia restart` (Termux) "
                "or restart the process manually."
            )
    return result


def request_process_exit_soon(delay_sec: float = 2.5) -> None:
    """Exit this process after a short delay so a scheduled restart can take the lock.

    Safe to call from a Telegram handler after the reply is sent. On Termux the
    tmux kill from ``schedule_restart`` usually ends us first; this is a backup
    for PC/server runs.
    """

    def _exit() -> None:
        time.sleep(max(0.5, delay_sec))
        log.info("update.process_exit")
        os._exit(0)

    import threading

    threading.Thread(target=_exit, name="ophelia-update-exit", daemon=True).start()
