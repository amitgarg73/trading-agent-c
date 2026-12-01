"""
argus#2223. A position is closed, and given a result, only from sales the broker recorded.

The two cases come from production: 27 Nov 2026 (a 1:00 pm close, no sell filled, unrealized figures written as realized) and 25 Nov 2026 (7 of 20 PEP bought, profit calculated on 20).
"""
from __future__ import annotations

from datetime import date, datetime, time, timezone
from unittest.mock import MagicMock, patch

import pytest

from core.exits import final_entry_qty, settle_open_positions


class _Query:
    def __init__(self, db):
        self.db, self.filters, self.patch = db, [], None

    def select(self, *_):
        return self

    def update(self, values):
        self.patch = values
        return self

    def eq(self, col, value):
        self.filters.append(lambda r: r.get(col) == value)
        return self

    def gte(self, col, value):
        self.filters.append(lambda r: str(r.get(col)) >= str(value))
        return self

    def execute(self):
        rows = [r for r in self.db.rows if all(f(r) for f in self.filters)]
        if self.patch is not None:
            for r in rows:
                r.update(self.patch)
        return MagicMock(data=[dict(r) for r in rows])


class _Db:
    def __init__(self, rows):
        self.rows = rows

    def table(self, name):
        assert name == "c_positions"
        return _Query(self)

    def row(self, row_id):
        return next(r for r in self.rows if r["id"] == row_id)


def _row(row_id, ticker="PEP", shares=20, entry=144.68, day="2026-11-25", at="15:35:00", status="open", **extra):
    return {"id": row_id, "session_id": f"sess-{day}", "ticker": ticker, "shares": shares, "entry_price": entry,
            "open_date": day, "entry_time": f"{day}T{at}", "alpaca_order_id": f"ord-{row_id}", "status": status, **extra}


def _sale(qty, price, at, reason="eod_forced"):
    return {"qty": qty, "price": price, "filled_at": datetime.fromisoformat(at).replace(tzinfo=timezone.utc), "reason": reason}


def _bought(qty, price=144.68, status="filled"):
    return {"filled_qty": qty, "order_status": status, "entry_price": price, "entry_filled": qty > 0}


def _settle(db, sales, entries, **kw):
    with patch("core.db.get_client", return_value=db), \
         patch("core.alpaca.get_sell_fills", side_effect=lambda ticker, since: None if sales is None else [dict(s) for s in sales.get(ticker, [])]), \
         patch("core.alpaca.get_bracket_status", side_effect=lambda oid: entries[oid]):
        return settle_open_positions(**kw)


def test_nothing_sold_leaves_the_position_open_with_no_result():
    db = _Db([_row("a", ticker="ZS", shares=8, entry=150.0, day="2026-11-27")])
    out = _settle(db, {}, {"ord-a": _bought(8, 150.0)})
    assert out["settled"] == [] and [r["id"] for r in out["pending"]] == ["a"]
    assert db.row("a")["status"] == "open"
    assert db.row("a").get("realized_pnl") is None


def test_a_sale_that_fills_the_next_trading_day_closes_it_then():
    db = _Db([_row("a", ticker="ZS", shares=8, entry=150.0, day="2026-11-27")])
    out = _settle(db, {"ZS": [_sale(8, 151.0, "2026-11-30T14:30:05")]}, {"ord-a": _bought(8, 150.0)})
    assert len(out["settled"]) == 1
    row = db.row("a")
    assert (row["status"], row["close_date"], row["realized_pnl"]) == ("closed", "2026-11-30", pytest.approx(8.0))


def test_profit_is_calculated_on_the_shares_bought_not_ordered():
    db = _Db([_row("a", shares=20)])
    _settle(db, {"PEP": [_sale(7, 144.25, "2026-11-25T20:55:30")]}, {"ord-a": _bought(7, status="canceled")})
    row = db.row("a")
    assert row["shares"] == 7
    assert row["realized_pnl"] == pytest.approx(-3.01)


def test_a_partial_sale_is_not_a_result():
    db = _Db([_row("a", shares=6)])
    out = _settle(db, {"PEP": [_sale(4, 150.0, "2026-11-25T20:55:30")]}, {"ord-a": _bought(6)})
    assert out["settled"] == [] and db.row("a")["status"] == "open"


def test_several_sales_are_averaged_by_quantity():
    db = _Db([_row("a", shares=4, entry=100.0)])
    _settle(db, {"PEP": [_sale(1, 104.0, "2026-11-25T17:00:00", "NATIVE_TRAIL"), _sale(3, 100.0, "2026-11-25T20:55:30")]},
            {"ord-a": _bought(4, 100.0)})
    row = db.row("a")
    assert (row["exit_price"], row["realized_pnl"], row["exit_reason"]) == (101.0, pytest.approx(4.0), "eod_forced")


def test_an_entry_that_bought_nothing_is_unfilled():
    db = _Db([_row("a")])
    _settle(db, {}, {"ord-a": _bought(0, status="expired")})
    assert (db.row("a")["exit_reason"], db.row("a")["realized_pnl"], db.row("a")["shares"]) == ("unfilled", 0.0, 0)


def test_an_entry_order_still_working_is_left_alone():
    db = _Db([_row("a")])
    _settle(db, {"PEP": [_sale(7, 150.0, "2026-11-25T20:00:00")]}, {"ord-a": _bought(7, status="partially_filled")})
    assert db.row("a")["status"] == "open" and db.row("a")["shares"] == 20


def test_an_unreadable_broker_writes_nothing():
    db = _Db([_row("a")])
    out = _settle(db, None, {"ord-a": _bought(20)})
    assert out["settled"] == [] and db.row("a")["status"] == "open"


def test_the_oldest_position_takes_the_sale_first():
    db = _Db([_row("old", shares=5, day="2026-11-27"), _row("new", shares=5, day="2026-11-30")])
    _settle(db, {"PEP": [_sale(5, 150.0, "2026-11-30T20:00:00")]}, {"ord-old": _bought(5), "ord-new": _bought(5)})
    assert db.row("old")["status"] == "closed"
    assert db.row("new")["status"] == "open"


def test_a_sale_already_used_by_a_closed_position_is_not_used_again():
    """Friday's queued sale fills Monday after Monday's own buy of the same name. It belongs to Friday's position."""
    db = _Db([_row("old", shares=5, day="2026-11-27", status="closed", exit_reason="eod_forced", close_time="2026-11-30T14:30:00+00:00"),
              _row("new", shares=5, day="2026-11-30", at="14:00:00")])
    out = _settle(db, {"PEP": [_sale(5, 150.0, "2026-11-30T14:30:00")]}, {"ord-new": _bought(5)})
    assert out["settled"] == [] and db.row("new")["status"] == "open"


def test_a_closed_position_does_not_claim_a_later_sale():
    db = _Db([_row("old", shares=5, day="2026-11-27", status="closed", exit_reason="eod_forced", close_time="2026-11-27T20:57:00"),
              _row("new", shares=5, day="2026-11-30", at="15:00:00")])
    out = _settle(db, {"PEP": [_sale(5, 150.0, "2026-11-30T20:55:00")]}, {"ord-new": _bought(5)})
    assert [r["id"] for r in out["settled"]] == ["new"]


def test_a_stale_open_record_does_not_take_a_later_closed_positions_sale():
    db = _Db([_row("stale", shares=5, day="2026-11-24"),
              _row("done", shares=5, day="2026-11-30", status="closed", exit_reason="eod_forced", close_time="2026-11-30T20:57:00")])
    out = _settle(db, {"PEP": [_sale(5, 150.0, "2026-11-30T20:55:00")]}, {"ord-stale": _bought(5)})
    assert out["settled"] == [] and db.row("stale")["status"] == "open"


def test_a_sale_before_the_buy_does_not_close_a_position():
    db = _Db([_row("a", shares=5, day="2026-11-30", at="16:30:00")])
    _settle(db, {"PEP": [_sale(5, 150.0, "2026-11-30T14:30:00")]}, {"ord-a": _bought(5)})
    assert db.row("a")["status"] == "open"


def test_only_earlier_days_when_asked():
    db = _Db([_row("old", day="2026-11-27"), _row("today", day="2026-11-30")])
    out = _settle(db, {}, {"ord-old": _bought(20)}, opened_before=date(2026, 11, 30))
    assert [r["id"] for r in out["pending"]] == ["old"]


@pytest.mark.parametrize("status,qty,expected", [
    ("filled", 20, 20), ("canceled", 7, 7), ("expired", 0, 0), ("partially_filled", 7, None), ("new", 0, None), ("filled", None, None),
])
def test_final_entry_qty(status, qty, expected):
    assert final_entry_qty({"order_status": status, "filled_qty": qty}) == expected


# ── broker reads ───────────────────────────────────────────────────────────────

def _order(**kw):
    o = MagicMock()
    for k, v in {"symbol": "PEP", "side": "sell", "filled_qty": "7", "filled_avg_price": "144.25", "order_type": "market",
                 "status": "filled", "legs": [], "filled_at": datetime(2026, 11, 25, 20, 55, tzinfo=timezone.utc), **kw}.items():
        setattr(o, k, v)
    return o


def test_sell_fills_ignore_buys_and_orders_that_sold_nothing():
    orders = [_order(), _order(side="buy"), _order(filled_qty="0", filled_avg_price=None), _order(order_type="trailing_stop", filled_qty="2")]
    with patch("core.alpaca._client") as mc:
        mc.return_value.get_orders.return_value = orders
        from core.alpaca import get_sell_fills
        fills = get_sell_fills("PEP", datetime(2026, 11, 25, tzinfo=timezone.utc))
    assert [(f["qty"], f["reason"]) for f in fills] == [(7.0, "eod_forced"), (2.0, "NATIVE_TRAIL")]


def test_sell_fills_none_when_the_broker_cannot_be_read():
    with patch("core.alpaca._client", side_effect=Exception("down")):
        from core.alpaca import get_sell_fills
        assert get_sell_fills("PEP", datetime(2026, 11, 25, tzinfo=timezone.utc)) is None


def test_a_partly_filled_trailing_stop_is_not_an_exit():
    with patch("core.alpaca._client") as mc:
        mc.return_value.get_order_by_id.return_value = _order(order_type="trailing_stop", status="OrderStatus.PARTIALLY_FILLED")
        from core.alpaca import get_order_fill
        assert get_order_fill("trail-1") == (None, None)


def test_a_cancelled_entry_that_bought_some_shares_counts_as_filled():
    with patch("core.alpaca._client") as mc:
        mc.return_value.get_order_by_id.return_value = _order(side="buy", status="OrderStatus.CANCELED", filled_qty="7")
        from core.alpaca import get_bracket_status
        out = get_bracket_status("ord-1")
    assert (out["entry_filled"], out["filled_qty"], out["order_status"]) == (True, 7.0, "canceled")
