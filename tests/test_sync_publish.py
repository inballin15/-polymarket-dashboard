import json
import subprocess

import pytest

import arbbot.config as config
import arbbot.publish as publish


def sh(cwd, *args):
    return subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repos(tmp_path, monkeypatch):
    """origin (bare) <- phone pushes here; runner = the bot's checkout."""
    origin, phone, runner = tmp_path / "origin.git", tmp_path / "phone", tmp_path / "runner"
    sh(tmp_path, "git", "init", "-q", "--bare", "-b", "main", str(origin))
    sh(tmp_path, "git", "clone", "-q", str(origin), str(phone))
    for k, v in (("user.email", "t@t"), ("user.name", "t")):
        sh(phone, "git", "config", k, v)
    (phone / "config.yaml").write_text("mode: paper\n")
    (phone / "pairs.yaml").write_text("pairs: []\n")
    sh(phone, "git", "add", "-A"); sh(phone, "git", "commit", "-qm", "init"); sh(phone, "git", "push", "-q", "origin", "HEAD:main")
    sh(tmp_path, "git", "clone", "-q", str(origin), str(runner))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(config, "ROOT", runner)
    monkeypatch.setattr(config, "KILL_SWITCH_PATH", runner / "KILL_SWITCH")
    monkeypatch.setattr(config, "RESUME_PATH", runner / "resume.txt")
    monkeypatch.setattr(publish, "ROOT", runner)
    return origin, phone, runner


def test_sync_picks_up_phone_commands_mid_run(repos):
    origin, phone, runner = repos
    assert config.sync_from_main() is False                     # nothing new yet
    (phone / "config.yaml").write_text("mode: live\n")          # "Go live"
    (phone / "KILL_SWITCH").write_text("paused\n")              # "Pause"
    sh(phone, "git", "add", "-A"); sh(phone, "git", "commit", "-qm", "phone"); sh(phone, "git", "push", "-q")
    assert config.sync_from_main() is True
    assert (runner / "config.yaml").read_text() == "mode: live\n" and (runner / "KILL_SWITCH").exists()
    sh(phone, "git", "rm", "-q", "KILL_SWITCH"); (phone / "resume.txt").write_text("2026-12-01T00:00:00+00:00\n")
    sh(phone, "git", "add", "-A"); sh(phone, "git", "commit", "-qm", "resume"); sh(phone, "git", "push", "-q")
    assert config.sync_from_main() is True
    assert not (runner / "KILL_SWITCH").exists() and (runner / "resume.txt").exists()


def test_publish_force_pushes_single_commit_branch(repos):
    origin, phone, runner = repos
    st = runner / "state.json"
    for i in range(3):
        st.write_text(json.dumps({"n": i}))
        assert publish.publish(force=True, path=st)
    assert sh(origin, "git", "rev-list", "--count", "bot-state") == "1"         # never grows
    assert json.loads(sh(origin, "git", "show", "bot-state:state.json")) == {"n": 2}
    assert sh(origin, "git", "log", "-1", "--format=%s", "main") == "init"       # main untouched
    st.write_text("{}")
    assert publish.publish(path=st) is False                                     # rate-limited


def test_noop_outside_github_actions(repos, monkeypatch):
    monkeypatch.delenv("GITHUB_ACTIONS")
    assert config.sync_from_main() is False
    assert publish.publish(force=True, path=repos[2] / "config.yaml") is False


def test_resume_clears_safety_halt(tmp_path, monkeypatch):
    from arbbot import bot as botmod
    from arbbot.state import default_state
    from test_bot import FakeK, FakePM, make_cfg
    monkeypatch.setattr(botmod, "RESUME_PATH", tmp_path / "resume.txt")
    b = botmod.Bot(make_cfg(), FakePM(), FakeK(), state=default_state(1000), persist=False)
    b.state.update(halted=True, halt_reason="UNHEDGED", halted_at="2026-11-30T10:00:00+00:00")
    (tmp_path / "resume.txt").write_text("2026-11-30T09:00:00+00:00\n")   # older resume: stays halted
    b._maybe_resume(); assert b.state["halted"]
    (tmp_path / "resume.txt").write_text("2026-11-30T11:00:00+00:00\n")
    b._maybe_resume(); assert not b.state["halted"]
