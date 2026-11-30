import json

import pytest
import yaml

from arbbot import control
from arbbot.config import load_config


def test_parse_commands():
    assert control.parse("arbbot: pause") == ("pause", [])
    assert control.parse("ArbBot:  RESUME ") == ("resume", [])
    assert control.parse("arbbot: approve | KXTIME-26-EMUS | time-poy-2026-musk") == \
        ("approve", ["KXTIME-26-EMUS", "time-poy-2026-musk"])
    for bad in ["pause", "arbbot: launch", "arbbot: approve | only-one",
                "arbbot: approve | K | slug; rm -rf /", "arbbot: approve | K | " + "x" * 200]:
        with pytest.raises(control.ControlError):
            control.parse(bad)


def test_approve_reject_edit_pairs_and_keep_header(tmp_path):
    p = tmp_path / "pairs.yaml"
    p.write_text("# my notes\n# keep me\npairs: []\n")
    msg = control.set_pair("K1", "pm-1", approved=True, path=p)
    assert "Approved" in msg
    control.set_pair("K2", "pm-2", approved=True, invert=True, path=p)
    control.set_pair("K1", "pm-1", approved=False, rejected=True, path=p)  # update in place
    text = p.read_text()
    assert text.startswith("# my notes\n# keep me\n")
    pairs = yaml.safe_load(text)["pairs"]
    assert pairs == [{"kalshi": "K1", "polymarket": "pm-1", "invert": False, "approved": False, "rejected": True},
                     {"kalshi": "K2", "polymarket": "pm-2", "invert": True, "approved": True}]
    cfg = load_config(pairs_path=p)
    assert [(x.kalshi, x.approved, x.rejected) for x in cfg.pairs] == [("K1", False, True), ("K2", True, False)]


def test_pause_resume_clears_switch_and_safety_halt(tmp_path):
    ks, st = tmp_path / "KILL_SWITCH", tmp_path / "state.json"
    control.pause(ks)
    assert ks.exists()
    st.write_text(json.dumps({"halted": True, "halt_reason": "UNHEDGED x"}))
    msg = control.resume(ks, st)
    assert not ks.exists() and json.loads(st.read_text())["halted"] is False
    assert "Resumed" in msg and "cleared safety halt" in msg


def test_rejected_pair_is_never_proposed_or_traded(monkeypatch):
    from arbbot.bot import Bot
    from arbbot.config import Pair
    from arbbot.state import default_state
    from test_bot import FakeK, FakePM, make_cfg
    monkeypatch.delenv("BOT_HALT", raising=False)
    cfg = make_cfg()
    cfg.raw["scan"]["min_match_prob"] = 0.0          # the ML would propose it...
    cfg.pairs = [Pair(kalshi="KXFED-26DEC-CUT", polymarket="fed-cut-dec", rejected=True)]
    bot = Bot(cfg, FakePM(), FakeK(), state=default_state(1000), persist=False)
    run = bot.cycle()
    assert run["trades"] == 0 and bot.state["proposed_pairs"] == []   # ...but you rejected it
