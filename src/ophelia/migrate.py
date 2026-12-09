"""Moving her to a new phone (the S21 Ultra to a rooted Pixel 8 Pro).

On the old phone, ``ophelia migrate export`` writes one archive with
everything that is her (backup.py's full set: identity, memories, skills,
site, databases snapshotted consistently, her own scripts) plus the
secrets a backup normally leaves out (.env, OAuth logins), and notes about
what this install had (Python, optional packages, Kokoro, the code
revision). It goes to Downloads, to carry over by hand (Quick Share, USB).

On the new phone, ``scripts/pixel-setup.sh`` installs Termux packages and
Ophelia, then ``ophelia migrate import`` restores the archive, and
``ophelia migrate harden`` (root) stops Android from killing her: the
phantom-process limit, the battery whitelist, background running.

She must only run on one phone at a time: two copies polling one Telegram
bot token fight over every message.
"""

from __future__ import annotations

import importlib.util
import platform as _platform
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import structlog

from ophelia import backup
from ophelia.config import OPHELIA_HOME

log = structlog.get_logger()

MOVE_PREFIX = "ophelia-move-"
# Things in ~/.ophelia outside the normal backup that she made or relies on.
EXTRA_FILES = ("self_heal.sh",)
OPTIONAL_PACKAGES = ("mcp", "edge_tts", "playwright", "psutil")
TERMUX_APPS = ("com.termux", "com.termux.boot", "com.termux.api")

# (what it does, shell command) — run as root on the new phone.
HARDEN_COMMANDS: tuple[tuple[str, str], ...] = (
    ("stop Android killing her child processes (phantom-process monitor)",
     "settings put global settings_enable_monitor_phantom_procs false"),
    ("keep the phantom-process limit from being reset",
     "device_config set_sync_disabled_for_tests persistent"),
    ("raise the phantom-process limit",
     "device_config put activity_manager max_phantom_processes 2147483647"),
)


def downloads_dir() -> Path:
    for cand in (Path.home() / "storage" / "downloads", Path("/sdcard/Download"),
                 Path("/storage/emulated/0/Download")):
        if cand.is_dir():
            return cand
    return backup.default_backup_dir()


def _code_revision() -> str:
    root = Path(__file__).resolve().parents[2]
    try:
        r = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def install_notes(home: Path = OPHELIA_HOME) -> dict[str, Any]:
    """What this install has, so the new one can match it."""
    return {
        "python": _platform.python_version(),
        "code_revision": _code_revision(),
        "optional_packages": [p for p in OPTIONAL_PACKAGES if importlib.util.find_spec(p)],
        "kokoro": (Path.home() / "Kokoros").is_dir(),
        "shizuku": any((Path.home() / n).is_file() for n in ("rish", "phone_control.sh")),
        "machine": _platform.machine(),
    }


def export(dest_dir: Path | None = None, *, home: Path = OPHELIA_HOME) -> Path:
    """One archive with everything she needs on the new phone. Sync."""
    dest = dest_dir or downloads_dir()
    notes = {"move": {**install_notes(home), "exported_at": time.time()}}
    out = backup.create_backup(dest, home=home, include_secrets=True, keep=99,
                               prefix=MOVE_PREFIX, extra_manifest=notes,
                               extra_files=EXTRA_FILES)
    log.info("migrate.exported", path=str(out), bytes=out.stat().st_size)
    return out


def find_archive(given: str | None) -> Path:
    """The archive to import: the path given, or the newest move archive in
    Downloads."""
    if given:
        p = Path(given).expanduser()
        if p.is_file():
            return p
        cand = downloads_dir() / given
        if cand.is_file():
            return cand
        raise FileNotFoundError(f"No such archive: {given}")
    found = sorted(downloads_dir().glob(f"{MOVE_PREFIX}*.tar.gz"), reverse=True)
    if not found:
        raise FileNotFoundError(f"No {MOVE_PREFIX}*.tar.gz in {downloads_dir()}")
    return found[0]


def import_(archive: Path, *, home: Path = OPHELIA_HOME) -> tuple[str, list[str]]:
    """Restore a move archive. (summary, things still to do)."""
    manifest = backup.read_manifest(archive)
    summary = backup.restore_backup(archive, home=home)
    move = manifest.get("move") or {}
    todo: list[str] = []
    missing = [p for p in move.get("optional_packages", []) if not importlib.util.find_spec(p)]
    if "mcp" in missing:
        todo.append('python -m pip install "mcp>=1.9,<2"   (her MCP tools, e.g. the music remote)')
    for p in missing:
        if p != "mcp":
            todo.append(f"python -m pip install {p.replace('_', '-')}   (was installed on the old phone)")
    if move.get("kokoro") and not (Path.home() / "Kokoros").is_dir():
        todo.append("bash scripts/termux-kokoro-setup.sh   (her Kokoro voice; then it starts on its own)")
    if not manifest.get("includes_secrets"):
        todo.append("this archive has no .env / logins: copy ~/.ophelia/.env over by hand")
    log.info("migrate.imported", archive=str(archive), todo=len(todo))
    return summary, todo


def _su(command: str, timeout: float = 20.0) -> tuple[bool, str]:
    if not shutil.which("su"):
        return False, "no su (not rooted, or Magisk hasn't granted Termux root)"
    try:
        r = subprocess.run(["su", "-c", command], capture_output=True, text=True, timeout=timeout)
    except Exception as e:
        return False, str(e)
    out = (r.stdout + r.stderr).strip()
    return r.returncode == 0, out


def installed_termux_apps() -> list[str]:
    ok, out = _su("pm list packages com.termux")
    if not ok:
        return ["com.termux"]
    pkgs = {line.split(":", 1)[-1].strip() for line in out.splitlines() if ":" in line}
    return [a for a in TERMUX_APPS if a in pkgs] or ["com.termux"]


def harden() -> list[tuple[str, bool, str]]:
    """Root settings that keep Android from killing her. [(what, ok, output)]."""
    ok, out = _su("id")
    if not ok or "uid=0" not in out:
        return [("root access", False, out or "su didn't give root")]
    results: list[tuple[str, bool, str]] = []
    steps = list(HARDEN_COMMANDS)
    for app in installed_termux_apps():
        steps.append((f"battery: never put {app} to sleep",
                      f"dumpsys deviceidle whitelist +{app}"))
        steps.append((f"let {app} run in the background",
                      f"cmd appops set {app} RUN_ANY_IN_BACKGROUND allow"))
    for what, cmd in steps:
        ok, out = _su(cmd)
        results.append((what, ok, out[:200]))
    log.info("migrate.hardened", ok=sum(1 for r in results if r[1]), of=len(results))
    return results


def running_here() -> bool:
    """Is she running on this phone right now (her tmux session)?"""
    if not shutil.which("tmux"):
        return False
    try:
        r = subprocess.run(["tmux", "has-session", "-t", "ophelia"], capture_output=True,
                           timeout=5)
        return r.returncode == 0
    except Exception:
        return False

