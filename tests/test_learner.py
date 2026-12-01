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
