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


def _publish_state(runner, monkeypatch, **fields):
    from datetime import datetime, timezone
    st = runner / "state.json"
    st.write_text(json.dumps({"updated_at": datetime.now(timezone.utc).isoformat(), **fields}))
    assert publish.publish(force=True, path=st)


def test_server_alive_only_for_fresh_server_state(repos, monkeypatch):
    origin, phone, runner = repos
    _publish_state(runner, monkeypatch, host="github")
    assert publish.server_alive() is False
    _publish_state(runner, monkeypatch, host="server")
    assert publish.server_alive() is True
    _publish_state(runner, monkeypatch, host="server", updated_at="2026-01-01T00:00:00+00:00")
    assert publish.server_alive() is False            # stale: the server died -> GitHub takes over


def test_github_steps_aside_and_pulls_offers(monkeypatch):
    import arbbot.bot as botmod
    from arbbot.state import default_state
    from test_bot import FakeK, FakePM, make_cfg
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.delenv("ARBBOT_SERVER", raising=False)
    monkeypatch.setattr(botmod, "server_alive", lambda: True)
    b = botmod.Bot(make_cfg(), FakePM(), FakeK(), state=default_state(1000), persist=False)
    cancelled = []
    b.cancel_all_quotes = lambda run=None: cancelled.append(1)
    b.loop(minutes=5)
    assert b.yielded and cancelled
    monkeypatch.setattr(botmod, "server_alive", lambda: False)
    monkeypatch.setenv("ARBBOT_SERVER", "1")             # the server itself never yields
    b2 = botmod.Bot(make_cfg(), FakePM(), FakeK(), state=default_state(1000), persist=False)
    b2.cycle = lambda refresh=True: {"opportunities": 0, "trades": 0, "books": 0, "seconds": 0}
    b2.loop(minutes=0)
    assert not b2.yielded


def test_restart_picks_up_newer_published_state(monkeypatch, tmp_path):
    import arbbot.bot as botmod
    from test_bot import FakeK, FakePM, make_cfg
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    newer = {"updated_at": "2099-01-01T00:00:00+00:00", "paper": {"starting_bankroll": 1000, "cash": 777.0}}
    monkeypatch.setattr(botmod, "fetch_published", lambda: newer)
    monkeypatch.setattr(botmod, "load_state", lambda bankroll: {**__import__("arbbot.state", fromlist=["x"]).default_state(1000),
                                                                "updated_at": "2026-01-01T00:00:00+00:00"})
    b = botmod.Bot(make_cfg(), FakePM(), FakeK(), persist=True)
    assert b.state["paper"]["cash"] == 777.0


def test_kalshi_key_from_file(tmp_path, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ed25519
    from arbbot.kalshi import KalshiClient
    pem = ed25519.Ed25519PrivateKey.generate().private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    f = tmp_path / "k.pem"
    f.write_bytes(pem)
    monkeypatch.delenv("KALSHI_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("KALSHI_PRIVATE_KEY_FILE", str(f))
    assert KalshiClient(key_id="kid").can_trade
