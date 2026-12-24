"""She fixed her site's links and committed it on the phone (Dec 23): the file
never reached the export, and the commit blocked every later update."""

from __future__ import annotations

import subprocess
from pathlib import Path

from ophelia.setup import update
from ophelia.site.templates import render_not_found, write_static_assets


def test_export_ships_the_link_shim(tmp_path):
    write_static_assets(tmp_path)
    assert (tmp_path / "static" / "site.css").is_file()
    assert (tmp_path / "static" / "link-shim.js").is_file()


def test_static_404_loads_the_shim_from_any_address():
    tag = '<script src="/static/link-shim.js"></script>'
    assert tag in render_not_found({}, base_path=".", static_prefix=".")
    assert tag not in render_not_found({})  # the live server has real routes


def git(cwd, *a):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout


def _phone(monkeypatch, tmp_path, *, upstream_moves=True):
    remote, phone, dev = tmp_path / "r.git", tmp_path / "phone", tmp_path / "dev"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(remote))
    git(tmp_path, "clone", "-q", str(remote), str(dev))
    (dev / "a.py").write_text("x = 1\n")
    git(dev, "add", "-A")
    git(dev, "commit", "-qm", "one")
    git(dev, "push", "-q", "origin", "HEAD:main")
    git(tmp_path, "clone", "-q", "-b", "main", str(remote), str(phone))
    (phone / "shim.js").write_text("hers\n")
    git(phone, "add", "-A")
    git(phone, "commit", "-qm", "her fix")
    if upstream_moves:
        (dev / "a.py").write_text("x = 2\n")
        git(dev, "commit", "-qam", "two")
        git(dev, "push", "-q", "origin", "HEAD:main")
    monkeypatch.setenv("OPHELIA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(update, "find_repo_root", lambda *a, **k: phone)
    monkeypatch.setattr(update, "_pip_install", lambda repo: (0, ""))
    monkeypatch.setattr(update, "_starts", lambda repo: (True, ""))
    return phone


def test_her_commit_is_kept_and_update_goes_through(monkeypatch, tmp_path):
    phone = _phone(monkeypatch, tmp_path)
    r = update.run_update()
    assert r.ok and r.changed, r.error
    assert (phone / "a.py").read_text() == "x = 2\n"
    assert not (phone / "shim.js").exists()
    assert git(phone, "show", f"{r.kept_branch}:shim.js") == "hers\n"
    assert "+hers" in Path(r.kept_patch).read_text()
    assert "her fix" in r.summary() and r.kept_patch in r.summary()


def test_her_commit_stays_live_when_nothing_new_upstream(monkeypatch, tmp_path):
    phone = _phone(monkeypatch, tmp_path, upstream_moves=False)
    r = update.run_update()
    assert r.ok, r.error
    assert (phone / "shim.js").exists() and not r.kept_commits


def test_nothing_touched_if_her_commit_cant_be_saved(monkeypatch, tmp_path):
    phone = _phone(monkeypatch, tmp_path)
    (tmp_path / "home").write_text("not a folder")
    r = update.run_update()
    assert not r.ok
    assert (phone / "shim.js").exists()
