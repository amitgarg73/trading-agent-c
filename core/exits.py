"""
Closing a position in c_positions from what the broker actually sold (argus#2223).

A position is closed, and given a realized_pnl, only when the broker shows sell fills for all the shares its entry order bought. Until then the row stays `open` with no realized_pnl, and a
later run closes it when the fills exist. Nothing here estimates a price.

Two things went wrong before this existed:
  - 27 Nov 2026, a 1:00 pm ET close: end of day ran at 3:55 pm, no sell filled, and the unrealized figure was written as realized profit.
  - 25 Nov 2026: entry orders filled in part (7 of 20 PEP) and profit was calculated on the shares ordered.

Sales are shared out first in, first out across every row for the ticker, including rows already closed, so one fill is never counted twice.
"""
from __future__ import annotations

import time
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional

import pytz

_ET = pytz.timezone("America/New_York")
_EPSILON = 1e-6
# entry_time is stamped after the entry fill poll returns, a few minutes after the order was placed.
_ENTRY_SLACK = timedelta(minutes=5)
# close_time is stamped when a close is noticed, at or just after the fill.
_CLOSE_SLACK = timedelta(minutes=2)
# How far back to look for earlier positions whose sales could otherwise be counted again.
_LOOKBACK = timedelta(days=7)
# An entry order in one of these states will not buy any more shares.
_DONE_STATES = frozenset({"filled", "canceled", "cancelled", "expired", "rejected", "done_for_day"})


def final_entry_qty(bracket: dict) -> Optional[int]:
    """Shares the entry order bought, once it can buy no more. None while it is still working or when the broker did not say."""
    qty = bracket.get("filled_qty")
    if qty is None or bracket.get("order_status") not in _DONE_STATES:
        return None
    return int(round(float(qty)))


def protect_entry(order_id: str, ticker: str, ordered: int, trail_pct: float, attempts: int = 3) -> tuple[int, Optional[str]]:
    """(shares to record, stop order id or None) for an entry that has just filled. Retries a refused stop twice."""
    from core.alpaca import submit_trailing_stop
    bought = wait_for_entry_qty(order_id)
    shares = bought if bought else ordered
    for attempt in range(attempts if bought else 1):
        stop_id = submit_trailing_stop(ticker, shares, trail_pct)
        if stop_id:
            return shares, stop_id
        if bought and attempt < attempts - 1:
            time.sleep(3)
    print(f"  [exits] {ticker}: no stop placed yet, the next position check will try again")
    return shares, None


def wait_for_entry_qty(order_id: str, tries: int = 5, pause: float = 2.0) -> Optional[int]:
    """Shares the entry order bought, asked a few times just after it was placed (argus#2271). None when it cannot be known yet; never raises.

    A partly filled bracket is cancelled when its legs are, a moment later. Without waiting for that, the stop was left to the next
    15 minute check. When None, the caller carries on as before and that check places the stop.
    """
    from core.alpaca import get_bracket_status
    for attempt in range(tries):
        try:
            bracket = get_bracket_status(order_id)
            if "error" not in bracket:
                qty = final_entry_qty(bracket)
                if qty is not None:
                    return qty
        except Exception as e:
            print(f"  [exits] entry quantity read failed for {order_id}: {e}")
        if attempt < tries - 1:
            time.sleep(pause)
    return None


def _parse(ts) -> Optional[datetime]:
    if isinstance(ts, datetime):
        value = ts
    elif isinstance(ts, str) and ts:
        try:
            value = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _bought_at(row: dict) -> datetime:
    stamped = _parse(row.get("entry_time"))
    if stamped:
        return stamped - _ENTRY_SLACK
    return _parse(f"{row.get('open_date')}T00:00:00+00:00") or datetime.min.replace(tzinfo=timezone.utc)


def _take(fills: list[dict], since: datetime, shares: float, until: Optional[datetime] = None) -> list[tuple[float, dict]]:
    """Consume up to `shares` from the oldest fills between `since` and `until`. Mutates the fills' `left`."""
    taken = []
    need = shares
    for f in fills:
        if need <= _EPSILON:
            break
        if f["filled_at"] < since or f["left"] <= _EPSILON or (until and f["filled_at"] > until):
            continue
        q = min(f["left"], need)
        f["left"] -= q
        need -= q
        taken.append((q, f))
    return taken


def _entry_state(row: dict) -> tuple[Optional[int], Optional[float]]:
    """(final shares bought, average buy price). Shares is None when they cannot be known yet."""
    order_id = row.get("alpaca_order_id")
    price = row.get("entry_price")
    if not order_id:
        return int(row.get("shares") or 0), float(price) if price else None
    from core.alpaca import get_bracket_status
    bracket = get_bracket_status(order_id)
    if "error" in bracket:
        return None, None
    actual = bracket.get("entry_price") or price
    return final_entry_qty(bracket), float(actual) if actual else None


def _closed_update(taken: list[tuple[float, dict]], shares: int, entry: float) -> dict:
    sold = sum(q for q, _ in taken)
    price = sum(q * f["price"] for q, f in taken) / sold
    last = taken[-1][1]
    return {
        "status":       "closed",
        "exit_reason":  last.get("reason") or "unknown",
        "exit_price":   round(price, 4),
        "close_date":   last["filled_at"].astimezone(_ET).date().isoformat(),
        "close_time":   last["filled_at"].astimezone(timezone.utc).isoformat(),
        "realized_pnl": round((price - entry) * shares, 2),
    }


def _settle_ticker(client, ticker: str, wanted: list[dict], result: dict) -> None:
    from core.alpaca import get_sell_fills
    first_day = date.fromisoformat(min(str(r.get("open_date") or date.today().isoformat()) for r in wanted))
    look_from = first_day - _LOOKBACK
    history = (
        client.table("c_positions").select("*").eq("ticker", ticker).gte("open_date", look_from.isoformat()).execute().data
    ) or []
    by_id = {r["id"]: r for r in history if r.get("ticker") == ticker}
    by_id.update({r["id"]: r for r in wanted})
    rows = sorted(by_id.values(), key=_bought_at)

    since = _parse(f"{look_from.isoformat()}T00:00:00+00:00") - timedelta(days=1)
    fills = get_sell_fills(ticker, since)
    if fills is None:
        result["pending"].extend(wanted)
        return
    fills = sorted(({**f, "left": float(f["qty"])} for f in fills), key=lambda f: f["filled_at"])
    wanted_ids = {r["id"] for r in wanted}

    # Positions already closed claim their sales first, only those made while they were open. What is left is shared among the open ones, oldest first.
    for row in rows:
        closed_at = _parse(row.get("close_time"))
        if row["id"] not in wanted_ids and row.get("status") == "closed" and row.get("exit_reason") != "unfilled" and closed_at:
            _take(fills, _bought_at(row), float(row.get("shares") or 0), until=closed_at + _CLOSE_SLACK)

    for row in rows:
        if row["id"] not in wanted_ids:
            continue

        shares, entry = _entry_state(row)
        if shares is None:
            result["pending"].append(row)
            continue
        if shares == 0:
            update = {"status": "closed", "exit_reason": "unfilled", "exit_price": entry, "shares": 0,
                      "close_date": str(row.get("open_date")), "close_time": datetime.now(timezone.utc).isoformat(),
                      "realized_pnl": 0.0}
            closed = True
        else:
            update = {}
            if shares != int(row.get("shares") or 0):
                print(f"  [exits] {ticker} entry bought {shares} of {row.get('shares')} shares")
                update["shares"] = shares
            if entry and abs(entry - float(row.get("entry_price") or 0)) > 0.001:
                update["entry_price"] = entry
            taken = _take(fills, _bought_at(row), shares)
            closed = bool(entry) and sum(q for q, _ in taken) >= shares - _EPSILON
            if closed:
                update.update(_closed_update(taken, shares, entry))

        if update:
            try:
                client.table("c_positions").update(update).eq("id", row["id"]).execute()
            except Exception as e:
                print(f"  [exits] {ticker} DB update failed: {e}")
                result["pending"].append(row)
                continue
        merged = {**row, **update}
        if closed:
            result["settled"].append(merged)
            print(f"  [exits] {ticker} closed ({merged['exit_reason']}): {merged['shares']} sh, realized ${merged['realized_pnl']:+.2f}")
        else:
            result["pending"].append(merged)
            print(f"  [exits] {ticker} not fully sold yet — left open, no profit or loss recorded")


def settle_open_positions(*, opened_before: Optional[date] = None, tickers: Optional[Iterable[str]] = None) -> dict:
    """
    Close every open row whose shares the broker shows as sold.

    opened_before limits it to rows from earlier days; tickers limits it to those names.
    Returns {"settled": [rows as written], "pending": [rows still open]}.
    """
    from core.db import get_client
    client = get_client()
    rows = (client.table("c_positions").select("*").eq("status", "open").execute().data) or []
    if opened_before is not None:
        rows = [r for r in rows if str(r.get("open_date") or "") < opened_before.isoformat()]
    if tickers is not None:
        names = set(tickers)
        rows = [r for r in rows if r.get("ticker") in names]

    result: dict = {"settled": [], "pending": []}
    for ticker in sorted({r["ticker"] for r in rows if r.get("ticker")}):
        wanted = [r for r in rows if r.get("ticker") == ticker]
        try:
            _settle_ticker(client, ticker, wanted, result)
        except Exception as e:
            print(f"  [exits] {ticker} could not be settled: {e}")
            done = {r["id"] for r in result["settled"] + result["pending"]}
            result["pending"].extend(r for r in wanted if r["id"] not in done)
    return result
