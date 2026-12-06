"""argus#2284: the crash rules are read at every round and block new buys only; the fixed limits are enforced in code; the paper rules only write."""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import core.safeguards as sg
from core.limits import enforce, violations
from core.params import StrategyParams

CALM = ({"value": 15.0}, {"S&P500": {"change_pct": 0.1}, "Nasdaq": {"change_pct": 0.2}, "Dow": {"change_pct": 0.1}, "avg_change_pct": 0.13})
CRASH = ({"value": 40.0}, CALM[1])
ORDERS = [{"ticker": "AAPL", "entry_price": 200.0, "position_size": 3000.0}]


def _market(monkeypatch, reads):
    monkeypatch.setattr(sg, "_read_vix_futures", lambda: reads)


def test_a_calm_market_blocks_nothing(monkeypatch):
    _market(monkeypatch, CALM)
    assert sg.screen_entries(ORDERS, "intraday") == {}


def test_a_crash_blocks_the_round(monkeypatch):
    _market(monkeypatch, CRASH)
    assert sg.screen_entries(ORDERS, "intraday")["AAPL"].startswith("vix_extreme")


def test_the_next_round_is_decided_afresh(monkeypatch):
    _market(monkeypatch, CRASH)
    assert sg.screen_entries(ORDERS, "intraday")
    _market(monkeypatch, CALM)
    assert sg.screen_entries(ORDERS, "intraday") == {}


def test_all_three_indices_down_blocks(monkeypatch):
    down = {"S&P500": {"change_pct": -1.2}, "Nasdaq": {"change_pct": -1.5}, "Dow": {"change_pct": -1.1}, "avg_change_pct": -1.27}
    _market(monkeypatch, ({"value": 20.0}, down))
    assert sg.screen_entries(ORDERS, "intraday")["AAPL"].startswith("coordinated_selloff")


def test_a_market_that_cannot_be_read_does_not_block_and_says_so(monkeypatch):
    _market(monkeypatch, ({"error": "down"}, {"error": "down"}))
    rows = []
    monkeypatch.setattr(sg, "_write", rows.extend)
    assert sg.screen_entries(ORDERS, "intraday") == {}
    assert [r["verdict"] for r in rows if r["rule"] == "crash_rules"] == ["not_run"]


def test_three_exact_zeros_is_a_read_that_did_not_happen(monkeypatch):
    zero = {"S&P500": {"change_pct": 0.0}, "Nasdaq": {"change_pct": 0.0}, "Dow": {"change_pct": 0.0}, "avg_change_pct": 0.0}
    _market(monkeypatch, ({"value": 15.0}, zero))
    assert sg.crash_state()["ran"] == "partial"


def test_the_switch_turns_blocking_off_and_still_records(monkeypatch):
    _market(monkeypatch, CRASH)
    rows = []
    monkeypatch.setattr(sg, "_write", rows.extend)
    monkeypatch.setattr(sg, "_crash_rules_on", lambda: False)
    assert sg.screen_entries(ORDERS, "intraday") == {}
    assert "off_would_block" in [r["verdict"] for r in rows]


def test_a_failing_log_never_unblocks_or_raises(monkeypatch):
    _market(monkeypatch, CRASH)
    monkeypatch.setattr(sg, "_write", MagicMock(side_effect=RuntimeError("no table")))
    assert "AAPL" in sg.screen_entries(ORDERS, "intraday", tracer=MagicMock(log_record=MagicMock(side_effect=RuntimeError("x"))))


def test_paper_rules_write_and_never_block(monkeypatch):
    rows = []
    monkeypatch.setattr(sg, "_write", rows.extend)
    _market(monkeypatch, ({"value": 28.0}, CALM[1]))
    monkeypatch.setattr("core.alpaca.get_market_move_since_open", lambda: -0.6)
    monkeypatch.setattr(sg, "announcement_today", lambda: ["CPI m/m at 08:30 ET"])
    assert sg.screen_entries(ORDERS, "intraday") == {}
    v = {r["rule"]: r["verdict"] for r in rows}
    assert v == {"crash_rules": "clear", "market_down_0_3": "would_block", "size_when_volatile": "would_resize", "announcement_day": "would_block"}


def test_replay_takes_the_trailing_stop():
    bar = lambda o, h, l, c: SimpleNamespace(open=o, high=h, low=l, close=c)
    assert round(sg.replay_pct([bar(100, 104, 100, 104), bar(103, 103, 100, 101)], 100.0, 0.025), 2) == 1.4
    assert round(sg.replay_pct([bar(100, 101, 99, 101)], 100.0, 0.025), 2) == 1.0


def _book(open_rows=(), pnl=0.0, cash=50_000.0):
    return {"open": list(open_rows), "pnl": {"limit_hit": pnl <= -500, "realized_pnl": pnl, "loss_limit": -500.0},
            "cash": {"buying_power": cash, "total_capital": 50_000.0}}


def _props(*tickers, size=3000.0):
    return {"proposals": [{"ticker": t, "position_size": size, "entry_price": 100.0} for t in tickers]}


def test_the_daily_loss_limit_rejects_everything():
    with patch("core.limits._read", return_value=_book(pnl=-520.0)):
        assert set(violations(_props("AAPL", "JNJ"), ["AAPL", "JNJ"], StrategyParams())) == {"AAPL", "JNJ"}


def test_the_sector_cap_counts_the_buys_in_the_same_round():
    held = [{"ticker": "MSFT", "position_size": 12_000.0}]
    with patch("core.limits._read", return_value=_book(held)):
        out = violations(_props("AAPL", "NVDA", "JNJ"), ["AAPL", "NVDA", "JNJ"], StrategyParams())
    assert list(out) == ["NVDA"] and "Technology" in out["NVDA"]


def test_cash_duplicates_and_count():
    with patch("core.limits._read", return_value=_book([{"ticker": "AAPL", "position_size": 3000.0}], cash=3500.0)):
        out = violations(_props("AAPL", "JNJ", "XOM"), ["AAPL", "JNJ", "XOM"], StrategyParams())
    assert "already held" in out["AAPL"] and "JNJ" not in out and "insufficient capital" in out["XOM"]
    with patch("core.limits._read", return_value=_book([{"ticker": "AAPL", "position_size": 100.0}])):
        assert "position count" in violations(_props("JNJ"), ["JNJ"], StrategyParams(max_positions=1))["JNJ"]


def test_a_portfolio_that_cannot_be_read_approves_nothing():
    with patch("core.limits._read", return_value={"error": "timeout"}):
        assert "could not be checked" in violations(_props("AAPL"), ["AAPL"], StrategyParams())["AAPL"]


def test_enforcing_only_ever_takes_an_approval_away():
    result = {"verdicts": [{"ticker": "AAPL", "verdict": "APPROVED", "reason": "ok"}, {"ticker": "JNJ", "verdict": "REJECTED", "reason": "no"}]}
    with patch("core.limits._read", return_value=_book(pnl=-600.0)):
        out = enforce(_props("AAPL", "JNJ"), result, StrategyParams())
    assert [v["verdict"] for v in out["verdicts"]] == ["REJECTED", "REJECTED"] and out["verdicts"][1]["reason"] == "no"


def test_the_pool_knows_the_sector_of_every_name_in_it():
    from agents.tools.risk_tools import _get_sector
    from scanner.universe import get_tickers
    names = get_tickers()
    assert len(names) == len(set(names)) == 132 and all(_get_sector(t) != "Other" for t in names)
    assert "COST" not in names and "ORCL" in names


def test_both_order_paths_send_nothing_on_a_crash(monkeypatch):
    _market(monkeypatch, CRASH)
    from sessions.intraday import _place_intraday_trades
    from sessions.premarket import _execute_trades
    p = {"ticker": "AAPL", "entry_price": 200.0, "position_size": 3000.0, "target_price": 216.0, "stop_loss": 196.0, "confidence": "HIGH"}
    with patch("core.alpaca.submit_bracket_order") as send, patch("core.alpaca.get_open_alpaca_tickers", return_value=set()), \
         patch("core.db.get_client"):
        outcomes = {}
        assert _place_intraday_trades({"proposals": [p]}, {"AAPL"}, "s", 0.025, outcomes=outcomes) == 0
        trades = [dict(p)]
        _execute_trades(trades, "s", 0.025)
    send.assert_not_called()
    assert outcomes == {"AAPL": "skipped:market_crash_rule"} and trades == []
