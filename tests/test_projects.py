"""Her workshop: her own projects on her own GitHub. The API is faked; git is
real, pushing to a bare repo on disk."""

from __future__ import annotations

import io
import json
import subprocess
import zipfile

import httpx
import pytest

from ophelia.config import Settings
from ophelia.core import owner_approval
from ophelia.projects.github import GitHub, error_lines
from ophelia.projects.workshop import GOAL_ID, Workshop, add_workshop_goal
from ophelia.tools.registry import GUEST_DENIED_TOOLS, ToolRegistry

TOKEN = "ghp_" + "a1B2" * 9


class FakeGitHub:
    def __init__(self, tmp_path):
        self.tmp = tmp_path
        self.repos: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.login = "ophelia-makes"
        self.scopes = "repo, workflow"
        self.run: dict | None = None
        self.log = ""

    def __call__(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        self.calls.append((req.method, path))
        assert req.headers["authorization"] == f"Bearer {TOKEN}"
        if path == "/user":
            return httpx.Response(200, json={"login": self.login, "id": 7},
                                  headers={"x-oauth-scopes": self.scopes})
        if path == "/user/repos":
            body = json.loads(req.content)
            full = f"{self.login}/{body['name']}"
            if full in self.repos:
                return httpx.Response(422, json={"message": "Repository creation failed.",
                                                 "errors": [{"message": "name already exists"}]})
            assert body["private"] is True
            self.repos[full] = {"full_name": full, "private": True,
                                "html_url": f"https://github.com/{full}"}
            return httpx.Response(201, json=self.repos[full])
        if path.endswith("/actions/runs"):
            return httpx.Response(200, json={"workflow_runs": [self.run] if self.run else []})
        if path.endswith("/jobs"):
            return httpx.Response(200, json={"jobs": [{
                "id": 5, "name": "build", "conclusion": "failure",
                "steps": [{"name": "Run gradle", "conclusion": "failure"}]}]})
        if path.endswith("/logs"):
            return httpx.Response(200, text=self.log)
        if path.endswith("/artifacts"):
            return httpx.Response(200, json={"artifacts": [{"id": 9, "size_in_bytes": 10}]})
        if path.endswith("/zip"):
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                z.writestr("app-debug.apk", b"apk!")
            return httpx.Response(200, content=buf.getvalue())
        if path.endswith("/pages"):
            return httpx.Response(201, json={"html_url": "https://x.github.io/y/"})
        full = path.removeprefix("/repos/")
        if req.method == "PATCH":
            self.repos[full].update(json.loads(req.content))
        return httpx.Response(200, json=self.repos[full])


@pytest.fixture
def hub(tmp_path):
    return FakeGitHub(tmp_path)


@pytest.fixture
def reg(tmp_path, monkeypatch, hub):
    monkeypatch.setenv("OPHELIA_HOME", str(tmp_path))
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    # Every github.com push lands in the bare repo instead.
    cfg = tmp_path / "gitconfig"
    cfg.write_text(f'[url "{remote}"]\n\tinsteadOf = https://github.com/ophelia-makes/dice.git\n')
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(cfg))
    s = Settings(_env_file=None, OPHELIA_GITHUB_TOKEN=TOKEN, OPHELIA_DATA_DIR=str(tmp_path / "d"))
    s.data_dir = tmp_path / "d"
    r = ToolRegistry(s, tmp_path / "art")
    r.__dict__["_workshop"] = Workshop(
        s, github=GitHub(TOKEN, transport=httpx.MockTransport(hub)))
    r.remote = remote
    yield r
    owner_approval.set_asker(None)


def _asker(allow: bool, seen: list):
    async def ask(approval_id, question):
        seen.append(question)
        import asyncio

        asyncio.get_running_loop().call_soon(owner_approval.answer, approval_id, allow)
        return True

    owner_approval.set_asker(ask)


async def call(reg, tool, /, **args):
    return await reg.dispatch(tool, json.dumps(args))


def _remote(reg, *args):
    return subprocess.run(["git", "-C", str(reg.remote), *args], capture_output=True,
                          text=True).stdout


async def _dice(reg):
    assert "Started dice" in await call(reg, "project_create", name="Dice!", about="Rolls dice",
                                        kind="python")
    return reg.workshop.root / "dice"


async def test_make_run_save(reg, hub):
    await _dice(reg)
    await call(reg, "project_write", project="dice", path="main.py",
               content="n = input('bet? ')\nprint('you bet', n)\n")
    assert "you bet 5" in await call(reg, "project_run", project="dice",
                                     command="python3 main.py", input="5\n")
    out = await call(reg, "project_save", project="dice", message="First bet",
                     next_step="add payouts")
    assert "github.com/ophelia-makes/dice" in out
    assert hub.repos["ophelia-makes/dice"]["private"] is True
    assert "you bet" in _remote(reg, "show", "main:main.py")
    assert "7+ophelia-makes@users.noreply" in _remote(reg, "log", "--format=%ae", "main")
    listing = await call(reg, "project_list")
    assert "Next: add payouts" in listing and "private" in listing
    assert "No new changes" in await call(reg, "project_save", project="dice", message="x")


async def test_edit_needs_one_match(reg):
    d = await _dice(reg)
    assert "Error" in await call(reg, "project_edit", project="dice", path="main.py",
                                 old_text="main", new_text="go")
    assert "Changed" in await call(reg, "project_edit", project="dice", path="main.py",
                                   old_text='print("Dice!")', new_text='print("Roll")')
    assert "Roll" in (d / "main.py").read_text()


@pytest.mark.parametrize("path", ["../../secret", ".git/config", "a/../.git/hooks/x", "", "."])
async def test_paths_stay_in_the_project(reg, path):
    await _dice(reg)
    assert "Error" in await call(reg, "project_write", project="dice", path=path, content="x")


async def test_symlink_out_is_refused(reg, tmp_path):
    d = await _dice(reg)
    (tmp_path / "outside").mkdir()
    (d / "link").symlink_to(tmp_path / "outside")
    assert "Error" in await call(reg, "project_write", project="dice", path="link/x", content="x")


@pytest.mark.parametrize("leak", [TOKEN, "ghp_" + "Z" * 36, "sk-" + "q7" * 20,
                                  "-----BEGIN RSA PRIVATE KEY-----"])
async def test_keys_are_never_pushed(reg, hub, leak):
    await _dice(reg)
    await call(reg, "project_write", project="dice", path="cfg.py", content=f"K = '{leak}'")
    out = await call(reg, "project_save", project="dice", message="cfg")
    assert "Not saved" in out and leak not in out
    assert _remote(reg, "log", "main") == "" and not hub.repos


async def test_key_in_an_older_commit_is_caught(reg, hub):
    d = await _dice(reg)
    (d / "k.txt").write_text(TOKEN)
    for cmd in (["add", "-A"], ["-c", "user.name=a", "-c", "user.email=a@b.c", "commit", "-qm", "x"],
                ["rm", "-q", "k.txt"]):
        subprocess.run(["git", "-C", str(d), *cmd], check=True)
    assert "earlier version" in await call(reg, "project_save", project="dice", message="gone")
    assert _remote(reg, "log", "main") == "" and not hub.repos


async def test_code_she_runs_gets_no_keys(reg, monkeypatch):
    monkeypatch.setenv("SOME_API_KEY", "hunter2hunter2")
    await _dice(reg)
    out = await call(reg, "project_run", project="dice", command="env")
    assert "hunter2" not in out and TOKEN not in out and "PATH=" in out


async def test_reading_saved_keys_asks_first(reg):
    await _dice(reg)
    seen = []
    _asker(False, seen)
    out = await call(reg, "project_run", project="dice", command="cat ~/.ophelia/.env")
    assert "Okia said no" in out and seen
    out = await call(reg, "run_code", code="open('/root/.ophelia/.env').read()")
    assert "Okia said no" in out and len(seen) == 2


async def test_token_is_hidden_in_any_result(reg, tmp_path):
    out = await call(reg, "run_code", code="print('ghp_' + 'a1B2' * 9)")
    assert TOKEN not in out and "[your GitHub token]" in out


async def test_a_runaway_program_is_stopped(reg):
    await _dice(reg)
    out = await call(reg, "project_run", project="dice", command="sleep 60 & yes", timeout=1)
    assert "it was stopped" in out and len(out) < 8000


async def test_public_only_with_his_ok(reg, hub):
    await _dice(reg)
    seen: list[str] = []
    assert "Save it first" in await call(reg, "project_publish", project="dice")
    await call(reg, "project_write", project="dice", path="t.txt", content="for Okia")
    await call(reg, "project_save", project="dice", message="x")
    # Nobody to ask: no.
    assert "Still private" in await call(reg, "project_publish", project="dice")
    _asker(False, seen)
    out = await call(reg, "project_publish", project="dice", why="it's fun")
    assert "Still private" in out and hub.repos["ophelia-makes/dice"]["private"]
    assert "mentions: Okia" in seen[0] and "it's fun" in seen[0]
    assert not any(m == "PATCH" for m, _ in hub.calls)
    _asker(True, seen)
    out = await call(reg, "project_publish", project="dice", website=True)
    assert "is public" in out and "github.io" in out
    assert hub.repos["ophelia-makes/dice"]["private"] is False
    # Later changes that name someone ask again; others just go up.
    _asker(False, seen)
    n = len(seen)
    await call(reg, "project_write", project="dice", path="a.txt", content="plain")
    assert "Saved and on GitHub" in await call(reg, "project_save", project="dice", message="a")
    assert len(seen) == n
    await call(reg, "project_write", project="dice", path="b.txt", content="mail me@home.net")
    assert "not pushed" in await call(reg, "project_save", project="dice", message="b")
    assert "me@home.net" in seen[-1] and "me@home.net" not in _remote(reg, "log", "-p", "main")
    assert "private again" in await call(reg, "project_publish", project="dice", public=False)


async def test_changes_made_on_github_are_merged(reg, tmp_path):
    await _dice(reg)
    await call(reg, "project_save", project="dice", message="one")
    other = tmp_path / "other"
    for cmd in (["clone", "-q", str(reg.remote), str(other)],):
        subprocess.run(["git", *cmd], check=True)
    (other / "note.txt").write_text("from the website")
    subprocess.run(["git", "-C", str(other), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(other), "-c", "user.name=o", "-c", "user.email=o@o.o",
                    "commit", "-qm", "note"], check=True)
    subprocess.run(["git", "-C", str(other), "push", "-q", "origin", "main"], check=True)
    await call(reg, "project_write", project="dice", path="b.py", content="b = 1\n")
    assert "Saved and on GitHub" in await call(reg, "project_save", project="dice", message="two")
    files = _remote(reg, "ls-tree", "--name-only", "main")
    assert "note.txt" in files and "b.py" in files


async def test_android_build(reg, hub):
    await call(reg, "project_create", name="dice", about="An app", kind="android")
    assert "It's building" in await call(reg, "project_save", project="dice", message="start")
    assert "hasn't started" in await call(reg, "project_build", project="dice", wait=0)
    hub.run = {"id": 1, "run_number": 3, "status": "in_progress"}
    assert "Still building" in await call(reg, "project_build", project="dice", wait=0)
    hub.log = ("2026-01-01T00:00:00.0Z fine\n" * 50
               + "2026-01-01T00:00:01.0Z e: MainActivity.kt:9:5 Unresolved reference 'foo'.\n")
    hub.run.update(status="completed", conclusion="failure")
    out = await call(reg, "project_build", project="dice", wait=0)
    assert "Unresolved reference 'foo'" in out and "Run gradle" in out and "fine" not in out
    hub.run.update(conclusion="success")
    out = await call(reg, "project_build", project="dice", wait=0)
    assert (reg.workshop.builds / "dice-3.apk").read_bytes() == b"apk!" and "send_file" in out


async def test_daily_builds_run_out(reg):
    reg.settings.projects_daily_builds = 0
    await call(reg, "project_create", name="dice", about="An app", kind="android")
    assert "daily limit" in await call(reg, "project_save", project="dice", message="start")


async def test_own_time_is_limited_but_his_requests_arent(reg):
    from ophelia.core.agent_loop import _AUTONOMOUS

    await _dice(reg)
    reg.settings.projects_daily_steps = 1
    tok = _AUTONOMOUS.set(True)
    try:
        assert "main.py" in await call(reg, "project_read", project="dice")
        assert "enough workshop" in await call(reg, "project_read", project="dice")
    finally:
        _AUTONOMOUS.reset(tok)
    assert "main.py" in await call(reg, "project_read", project="dice")


async def test_wrong_tokens_are_explained(reg, hub, monkeypatch):
    hub.scopes = "repo"
    assert "missing: workflow" in await call(reg, "project_list")
    reg.workshop.github._me = None
    hub.scopes = "repo, workflow"

    async def owner():
        return "ophelia-makes"

    monkeypatch.setattr(reg.workshop, "_source_owner", owner)
    assert "your own source code" in await call(reg, "project_list")


async def test_works_without_github(reg):
    reg.workshop.github = None
    await _dice(reg)
    assert "on the phone" in await call(reg, "project_save", project="dice", message="x")
    assert "isn't connected" in await call(reg, "project_list")


async def test_guests_cant_use_it(reg):
    reg.set_owner(False)
    reg.set_friend(True)
    assert "owner-only" in await call(reg, "project_list")
    assert "project_publish" in GUEST_DENIED_TOOLS


async def test_send_zip_leaves_out_git_and_env(reg):
    d = await _dice(reg)
    (d / ".env").write_text("X=1")
    await call(reg, "project_send", project="dice")
    names = zipfile.ZipFile(reg.workshop.builds / "dice.zip").namelist()
    assert "dice/main.py" in names and not any(".git/" in n or ".env" in n for n in names)


def test_goal_is_added_once(tmp_path):
    from ophelia.mind.goals import GoalStore

    s = Settings(_env_file=None, OPHELIA_GITHUB_TOKEN="")
    s.data_dir = tmp_path
    goals = GoalStore(path=tmp_path / "goals.yaml")
    assert not add_workshop_goal(goals, s)
    s.github_token = TOKEN
    assert add_workshop_goal(goals, s) and goals.get(GOAL_ID)
    goals.remove(GOAL_ID)
    assert not add_workshop_goal(goals, s) and not goals.get(GOAL_ID)


def test_log_tail_when_nothing_looks_wrong():
    assert error_lines("a\nb") == "a\nb"


@pytest.mark.parametrize("arguments", ["", "{}", '{"project": "dice"}'])
async def test_a_call_with_parts_missing_is_handed_back(reg, arguments):
    """Dec 26: project_run came with nothing in it; the TypeError ended her
    turn mid-game and went to the chat."""
    out = await reg.dispatch("project_run", arguments)
    assert "didn't run" in out and "command" in out


async def test_a_tool_that_breaks_doesnt_end_the_turn(reg):
    async def boom():
        raise RuntimeError("no " + TOKEN)

    reg._handlers["project_list"] = boom
    out = await call(reg, "project_list")
    assert "project_list broke" in out and TOKEN not in out
