"""argus#2223. On a 1:00 pm close the selling happens before the bell, and a day with unsold positions reports no session result."""
from __future__ import annotations

from datetime import date, datetime, time
from unittest.mock import MagicMock, patch

import pytest
import pytz

from core import market_calendar

_ET = pytz.timezone("America/New_York")
_XMAS_EVE = date(2026, 12, 24)
_NORMAL = date(2026, 12, 23)


@pytest.fixture(autouse=True)
def _no_calendar_api():
    market_calendar._close_cache.clear()
    with patch("core.alpaca.get_session_close", side_effect=Exception("offline")):
        yield
    market_calendar._close_cache.clear()


def test_static_early_closes_are_used_when_the_calendar_cannot_be_read():
    assert market_calendar.close_time(_XMAS_EVE) == time(13, 0)
    assert market_calendar.close_time(date(2026, 11, 27)) == time(13, 0)
    assert market_calendar.close_time(_NORMAL) == time(16, 0)


def test_the_exchange_calendar_wins_over_the_static_list():
    with patch("core.alpaca.get_session_close", return_value=time(13, 0)):
        assert market_calendar.close_time(date(2028, 7, 3)) == time(13, 0)


@pytest.mark.parametrize("day,at,due", [
    (_XMAS_EVE, time(12, 30), False), (_XMAS_EVE, time(12, 40), True), (_XMAS_EVE, time(12, 59), True),
    (_XMAS_EVE, time(13, 0), False), (_NORMAL, time(12, 45), False), (_NORMAL, time(15, 45), False),
])
def test_early_close_window(day, at, due):
    from sessions.position_watchdog import _early_close_due
    assert _early_close_due(_ET.localize(datetime.combine(day, at))) is due


def test_entries_stop_an_hour_before_an_early_close():
    from sessions.intraday import _entry_cutoff
    assert _entry_cutoff(_XMAS_EVE) == time(12, 0)
    assert _entry_cutoff(_NORMAL) == time(13, 0)


def test_watchdog_sells_before_an_early_close_even_when_trading_is_suspended():
    now = _ET.localize(datetime.combine(_XMAS_EVE, time(12, 45)))
    with patch("sessions.position_watchdog.datetime", wraps=datetime) as dt, \
         patch("sessions.position_watchdog.is_trading_day", return_value=True), \
         patch("core.market_calendar.check_market_day", return_value=MagicMock(open=True)), \
         patch("sessions.position_watchdog.get_premarket_session_id", return_value="sess-1"), \
         patch("sessions.position_watchdog.check_protection_status", return_value=MagicMock(suspended=True)) as protection, \
         patch("sessions.eod.force_close_positions", return_value=3) as sell:
        dt.now.return_value = now
        from sessions.position_watchdog import _poll
        _poll()
    sell.assert_called_once_with("sess-1")
    protection.assert_not_called()


def _run_eod(open_after_close, stuck=None):
    from core.protection import ProtectionStatus
    clear = ProtectionStatus(tier=0, action="none", reason="", suspended=False)
    returns = {
        "sessions.eod.is_trading_day": True, "core.market_calendar.check_market_day": MagicMock(open=True),
        "sessions.eod.settle_earlier_positions": ([], stuck or []), "sessions.eod.get_today_session_id": "sess-1",
        "sessions.eod.load_agent_config": {"enable_learning_agent": False}, "sessions.eod.load_params": MagicMock(),
        "sessions.eod.TraceLogger": MagicMock(), "sessions.eod.reconcile_positions": {"entry_updated": 0, "exits_synced": 0, "errors": 0},
        "core.position_report.run_report": {"status": "match", "ok": True}, "sessions.eod.force_close_positions": 1,
        "sessions.eod.get_open_positions": open_after_close, "sessions.eod.get_today_trades": [], "sessions.eod.save_performance": None,
        "core.scoring.score_trades": {}, "evals.outcomes.push_trade_outcomes": 0, "evals.outcomes.push_outcome_signals": True,
        "evals.outcomes.backfill_server_judge": None, "sessions.eod.check_protection_status": clear,
        "sessions.eod.update_goal_progress": None, "sessions.eod.record_goal_snapshots": None, "sessions.eod.send_alert": None,
    }
    patchers = {name: patch(name, return_value=value) for name, value in returns.items()}
    mocks = {name: p.start() for name, p in patchers.items()}
    try:
        from sessions.eod import main
        main()
    finally:
        patch.stopall()
    return mocks["evals.outcomes.push_outcome_signals"], mocks["sessions.eod.send_alert"], mocks["sessions.eod.TraceLogger"]


def test_a_day_with_an_unsold_position_sends_no_session_result_and_says_so():
    signals, alert, _ = _run_eod([{"ticker": "ZS"}])
    signals.assert_not_called()
    assert "NOT SOLD YET" in alert.call_args[0][1] and "ZS" in alert.call_args[0][1]


def test_a_day_with_everything_sold_sends_its_result():
    signals, alert, _ = _run_eod([])
    signals.assert_called_once()
    assert "NOT SOLD YET" not in alert.call_args[0][1]


def test_an_earlier_position_still_unsold_is_named_every_day():
    _, alert, _ = _run_eod([], stuck=[{"ticker": "GILD", "open_date": "2026-11-27"}])
    assert "STILL NOT SOLD" in alert.call_args[0][1] and "GILD (opened 2026-11-27)" in alert.call_args[0][1]


def test_earlier_positions_report_on_the_day_they_were_opened():
    settled = [{"id": "a", "session_id": "sess-27", "ticker": "ZS", "realized_pnl": 8.0, "entry_time": "2026-11-27T15:31:00",
                "close_time": "2026-11-30T14:30:05+00:00", "exit_reason": "eod_forced", "open_date": "2026-11-27", "status": "closed"}]
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.execute.return_value = MagicMock(data=settled)
    with patch("core.exits.settle_open_positions", return_value={"settled": settled, "pending": []}), \
         patch("core.db.get_client", return_value=db), \
         patch("trace.logger._ingest_post", return_value=True) as post, \
         patch("evals.outcomes.push_outcome_signals", return_value=True) as signals:
        from sessions.eod import settle_earlier_positions
        settle_earlier_positions()
    assert post.call_args[0][1]["business_date"] == "2026-11-27"
    signals.assert_called_once_with("sess-27", 8.0, 1, trades=settled)


def test_session_result_waits_while_one_position_of_that_day_is_still_open():
    settled = [{"id": "a", "session_id": "sess-27", "ticker": "ZS", "realized_pnl": 8.0, "entry_time": "2026-11-27T15:31:00"}]
    db = MagicMock()
    db.table.return_value.select.return_value.eq.return_value.execute.return_value = MagicMock(
        data=[{"status": "closed", "realized_pnl": 8.0}, {"status": "open", "realized_pnl": None}])
    with patch("core.exits.settle_open_positions", return_value={"settled": settled, "pending": []}), \
         patch("core.db.get_client", return_value=db), \
         patch("evals.outcomes.push_trade_outcomes", return_value=1), \
         patch("evals.outcomes.push_outcome_signals") as signals:
        from sessions.eod import settle_earlier_positions
        settle_earlier_positions()
    signals.assert_not_called()
