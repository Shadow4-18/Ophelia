"""A missing optional package costs a feature, never the whole start
(Dec 24: no numpy on the phone, and even the menu crashed)."""

from __future__ import annotations

import asyncio
import subprocess
import sys

from ophelia.android import chess_board
from ophelia.setup import update
from ophelia.tools.chess_tool import ChessToolMixin


def test_cli_starts_without_numpy_or_chess():
    code = ("import sys; sys.modules['numpy']=None; sys.modules['chess']=None; "
            "sys.argv=['ophelia','--help']; from ophelia.cli import main; main()")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr[-800:]


def test_chess_says_what_is_missing(monkeypatch):
    monkeypatch.setattr(chess_board, "np", None)

    class Tools(ChessToolMixin):
        def _phone_unavailable_reason(self):
            return None

    out = asyncio.run(Tools()._phone_chess("look"))
    assert "numpy" in out and "pip install numpy" in out


def test_update_installs_into_her_own_python(monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(update, "_run", lambda args, **k: (seen.append(args), (0, ""))[1])
    update._pip_install(tmp_path)
    assert seen[0][:3] == [sys.executable, "-m", "pip"]


def _updated(monkeypatch, tmp_path, *, pip, starts):
    """run_update on a real clone, with the pip and start steps decided."""
    def git(cwd, *a):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                       cwd=cwd, check=True, capture_output=True)

    remote, phone, dev = tmp_path / "r.git", tmp_path / "phone", tmp_path / "dev"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(tmp_path, "clone", "-q", str(remote), str(dev))
    for n in (1, 2):
        (dev / "a.py").write_text(f"x = {n}\n")
        git(dev, "add", "-A")
        git(dev, "commit", "-qm", str(n))
        git(dev, "push", "-q", "origin", "HEAD:main")
        if n == 1:
            git(tmp_path, "clone", "-q", "-b", "main", str(remote), str(phone))
    restarts = []
    monkeypatch.setattr(update, "find_repo_root", lambda *a, **k: phone)
    monkeypatch.setattr(update, "_pip_install", lambda repo: pip)
    monkeypatch.setattr(update, "_starts", lambda repo: starts)
    monkeypatch.setattr(update, "schedule_restart", lambda **k: restarts.append(1) or True)
    return update.run_update(restart=True), restarts


def test_update_never_restarts_into_code_that_wont_start(monkeypatch, tmp_path):
    r, restarts = _updated(monkeypatch, tmp_path, pip=(0, ""),
                           starts=(False, "ModuleNotFoundError: No module named 'numpy'"))
    assert not r.ok and not restarts
    assert "numpy" in r.error


def test_failed_optional_install_doesnt_block_update(monkeypatch, tmp_path):
    r, restarts = _updated(monkeypatch, tmp_path, pip=(1, "no wheel for numpy"),
                           starts=(True, ""))
    assert r.ok and restarts
    assert "no wheel for numpy" in r.summary()
