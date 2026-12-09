"""Moving her to a new phone: export, import, root hardening."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from ophelia import backup, migrate


def _home(tmp_path) -> Path:
    import sqlite3

    home = tmp_path / "old" / ".ophelia"
    (home / "data").mkdir(parents=True)
    (home / "scripts").mkdir()
    (home / "SOUL.md").write_text("I am Ophelia.")
    (home / ".env").write_text("TELEGRAM_BOT_TOKEN=secret\n")
    (home / "openai_oauth.json").write_text('{"refresh_token": "r"}')
    (home / "self_heal.sh").write_text("#!/bin/sh\n")
    (home / "scripts" / "heal_loop.sh").write_text("#!/bin/sh\n")
    (home / "data" / "artifacts").mkdir()
    (home / "data" / "artifacts" / "big.png").write_bytes(b"x" * 10)
    with sqlite3.connect(home / "data" / "memory.db") as db:
        db.execute("CREATE TABLE m (t TEXT)")
        db.execute("INSERT INTO m VALUES ('remember me')")
    return home


def test_export_has_everything_she_needs(tmp_path):
    home = _home(tmp_path)
    out = migrate.export(tmp_path / "dl", home=home)
    assert out.name.startswith("ophelia-move-")
    manifest = backup.read_manifest(out)
    paths = {f["path"] for f in manifest["files"]}
    assert {"SOUL.md", ".env", "openai_oauth.json", "self_heal.sh", "scripts/heal_loop.sh",
            "data/memory.db"} <= paths
    assert "data/artifacts/big.png" not in paths  # replaceable media stays behind
    assert manifest["includes_secrets"] is True
    assert manifest["move"]["python"] and "optional_packages" in manifest["move"]


def test_import_on_the_new_phone(tmp_path, monkeypatch):
    import sqlite3

    out = migrate.export(tmp_path / "dl", home=_home(tmp_path))
    new_home = tmp_path / "new" / ".ophelia"
    monkeypatch.setattr(migrate.importlib.util, "find_spec", lambda name: None)
    summary, todo = migrate.import_(out, home=new_home)
    assert "Restored" in summary
    assert (new_home / "SOUL.md").read_text() == "I am Ophelia."
    assert (new_home / ".env").read_text().startswith("TELEGRAM_BOT_TOKEN")
    assert (new_home / "scripts" / "heal_loop.sh").is_file()
    with sqlite3.connect(new_home / "data" / "memory.db") as db:
        assert db.execute("SELECT t FROM m").fetchone() == ("remember me",)
    assert isinstance(todo, list)


def test_find_archive_picks_the_newest_in_downloads(tmp_path, monkeypatch):
    dl = tmp_path / "dl"
    dl.mkdir()
    (dl / "ophelia-move-20261201-000000.tar.gz").write_bytes(b"")
    (dl / "ophelia-move-20261209-000000.tar.gz").write_bytes(b"")
    monkeypatch.setattr(migrate, "downloads_dir", lambda: dl)
    assert migrate.find_archive(None).name == "ophelia-move-20261209-000000.tar.gz"
    assert migrate.find_archive("ophelia-move-20261201-000000.tar.gz").parent == dl
    with pytest.raises(FileNotFoundError):
        migrate.find_archive("nope.tar.gz")


def _fake_su(tmp_path, monkeypatch, *, root=True):
    log = tmp_path / "su.log"
    su = tmp_path / "bin" / "su"
    su.parent.mkdir()
    su.write_text("#!/bin/sh\n[ \"$1\" = \"-c\" ] && shift\n"
                  f"echo \"$*\" >> {log}\n"
                  + ('case "$1" in id) echo "uid=0(root)";; "pm list"*) '
                     'printf "package:com.termux\\npackage:com.termux.boot\\n";; esac\n'
                     if root else 'echo "Permission denied" >&2; exit 1\n'))
    su.chmod(su.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{su.parent}:{os.environ['PATH']}")
    return log


def test_harden_with_root(tmp_path, monkeypatch):
    log = _fake_su(tmp_path, monkeypatch)
    results = migrate.harden()
    assert results and all(ok for _, ok, _ in results)
    ran = log.read_text()
    assert "settings put global settings_enable_monitor_phantom_procs false" in ran
    assert "max_phantom_processes 2147483647" in ran
    assert "deviceidle whitelist +com.termux" in ran and "+com.termux.boot" in ran
    assert "RUN_ANY_IN_BACKGROUND allow" in ran
    assert "com.termux.api" not in ran  # not installed: left alone


def test_harden_without_root_says_so(tmp_path, monkeypatch):
    _fake_su(tmp_path, monkeypatch, root=False)
    results = migrate.harden()
    assert len(results) == 1 and results[0][1] is False
