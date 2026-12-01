from arbbot import learner


def trades(edge, pnl, n, strategy="value", source="crypto"):
    return [{"strategy": strategy, "source": source, "mode": "paper", "status": "closed", "edge": edge,
             "realized_pnl": pnl, "cost": 10, "fees": 0.2} for _ in range(n)]


def test_small_edges_that_win_lower_the_bar():
    lr = learner.learn(trades(0.03, 0.4, 10), {"value": 0.05})
    assert lr["by_strategy"]["value:crypto"]["min_edge"] == 0.03


def test_small_edges_that_lose_keep_the_bar_high():
    ps = trades(0.02, -0.6, 10) + trades(0.07, 0.5, 10)
    lr = learner.learn(ps, {"value": 0.05})
    assert lr["by_strategy"]["value:crypto"]["min_edge"] == 0.07   # only 7c+ edges have paid


def test_losing_everywhere_raises_the_bar():
    lr = learner.learn(trades(0.06, -0.5, 12), {"value": 0.05})
    assert lr["by_strategy"]["value:crypto"]["min_edge"] == 0.07


def test_too_few_trades_keeps_default_and_sources_learn_separately():
    lr = learner.learn(trades(0.03, 0.5, 3) + trades(0.03, 0.5, 10, source="sports"), {"value": 0.05})
    assert lr["by_strategy"]["value:crypto"]["min_edge"] == 0.05
    assert lr["by_strategy"]["value:sports"]["min_edge"] == 0.03


def test_exploration_trades_do_not_prove_the_real_money_rule():
    lr = {"by_strategy": {"value:crypto": {"min_edge": 0.05}}}
    assert not learner.counts_for_promotion({"strategy": "value", "source": "crypto", "edge": 0.02}, lr, 0.05)
    assert learner.counts_for_promotion({"strategy": "value", "source": "crypto", "edge": 0.06}, lr, 0.05)


def test_starting_knowledge_avoids_long_shots_until_proven():
    lr = learner.learn([], {"value": 0.05})
    assert learner.blocked_by({"entry": 0.08}, lr, "value:crypto") == "price long shot <15c"
    assert learner.blocked_by({"entry": 0.50}, lr, "value:crypto") is None
    ps = trades(0.06, 1.0, 40)
    for p in ps:
        p["entry"] = 0.10
    assert learner.blocked_by({"entry": 0.08}, learner.learn(ps, {"value": 0.05}), "value:crypto") is None


def test_learns_losing_patterns_by_itself():
    ps = trades(0.06, -1.0, 12)
    for p in ps:
        p.update(entry=0.5, feat={"mins": 5})
    lr = learner.learn(ps + [dict(p, feat={"mins": 300}, realized_pnl=1.0) for p in ps], {"value": 0.05})
    assert learner.blocked_by({"entry": 0.5, "feat": {"mins": 4}}, lr, "value:crypto") == "minutes_left <10 min"
    assert learner.blocked_by({"entry": 0.5, "feat": {"mins": 400}}, lr, "value:crypto") is None
