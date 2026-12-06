"""
Market safeguards checked before each round of new buys, and the paper rules recorded beside them (argus#2284).

ONE RULE CHANGES TRADING: the three hard crash rules (agents.market_agent_v1.check_circuit_breakers). They are read again at every entry
round, they block new buys only, and a block never carries to a later round. When the market cannot be read the round goes ahead and the log
says the check did not run.

Everything else here is on paper: it writes what it would have done to c_safeguard_log and nothing reads it to decide a trade.
Nothing in this module may raise into a trade path.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

_READ_TIMEOUT_S = 15
_MARKET_DOWN_PCT = -0.3
_TOGETHER_CORRELATION = 0.7
_CORRELATION_DAYS = 90
_ANNOUNCEMENT_WORDS = ("fomc", "federal funds", "cpi ", "non-farm")
LOG_TABLE = "c_safeguard_log"


def _timed(fn):
    """The read, or {"error": ...} when it fails or takes too long. A hung data source must not hold up a round."""
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(fn).result(timeout=_READ_TIMEOUT_S)
    except Exception as e:
        return {"error": f"{type(e).__name__}: {e}"}
    finally:
        pool.shutdown(wait=False)


def _read_vix_futures() -> tuple[dict, dict]:
    from agents.tools.market_tools import get_futures, get_vix
    return _timed(get_vix), _timed(get_futures)


def crash_state() -> dict[str, Any]:
    """{"blocked", "reason", "ran": "full"|"partial"|"no", "vix", "futures"} for this moment."""
    from agents.market_agent_v1 import check_circuit_breakers
    try:
        vix, fut = _read_vix_futures()
        vix_ok = "error" not in vix and bool(vix.get("value"))
        changes = [(fut.get(n) or {}).get("change_pct") for n in ("S&P500", "Nasdaq", "Dow")]
        # get_futures answers 0.0 for an index it got too little history for, so three exact zeros is a read that did not happen.
        fut_ok = "error" not in fut and any(changes)
        blocked, reason = check_circuit_breakers(vix if vix_ok else {}, fut if fut_ok else {})
        ran = "full" if vix_ok and fut_ok else "partial" if vix_ok or fut_ok else "no"
        return {"blocked": blocked, "reason": reason, "ran": ran, "vix": vix.get("value") if vix_ok else None, "futures": fut if fut_ok else None}
    except Exception as e:
        return {"blocked": False, "reason": f"check failed: {e}", "ran": "no", "vix": None, "futures": None}


def _crash_rules_on() -> bool:
    try:
        from core.agent_config import get_config
        return str(get_config("enable_crash_rules", True)).strip().lower() not in ("false", "0", "no", "off")
    except Exception:
        return True


# ── paper rules ──────────────────────────────────────────────────────────────────────────────────

def paper_size_factor(vix: Optional[float]) -> Optional[float]:
    """The size a volatility rule would have used: half at VIX 25 and over, three quarters at 20 and over."""
    if vix is None:
        return None
    return 0.5 if vix >= 25 else 0.75 if vix >= 20 else 1.0


def announcement_today() -> Optional[list[str]]:
    """Today's Federal Reserve, inflation or jobs releases; [] when there are none, None when the calendar could not be read."""
    from agents.tools.market_tools import get_economic_calendar
    cal = _timed(get_economic_calendar)
    if "error" in cal:
        return None
    return [e for e in cal.get("high_impact_events", []) if any(w in f"{e.lower()} " for w in _ANNOUNCEMENT_WORDS)]


def _daily_closes(tickers: list[str]) -> dict[str, dict]:
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from core.alpaca import _dclient
    start = datetime.now(timezone.utc) - timedelta(days=_CORRELATION_DAYS)
    data = _dclient().get_stock_bars(StockBarsRequest(symbol_or_symbols=tickers, timeframe=TimeFrame.Day, start=start, feed="iex")).data
    return {t: {b.timestamp.date(): float(b.close) for b in bars} for t, bars in data.items()}


def _correlation(a: dict, b: dict) -> Optional[float]:
    days = sorted(set(a) & set(b))
    if len(days) < 30:
        return None
    ra = [a[d] / a[p] - 1 for p, d in zip(days, days[1:])]
    rb = [b[d] / b[p] - 1 for p, d in zip(days, days[1:])]
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    va, vb = sum((x - ma) ** 2 for x in ra), sum((y - mb) ** 2 for y in rb)
    if not va or not vb:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(ra, rb)) / (va * vb) ** 0.5


def moves_with(tickers: list[str]) -> dict[str, list[str]]:
    """For each candidate, the held or earlier-in-this-round names whose daily moves track it (correlation over 0.7). {} when it cannot be read."""
    try:
        from core.alpaca import get_open_alpaca_tickers
        held = sorted(get_open_alpaca_tickers())
        closes = _timed(lambda: _daily_closes(sorted(set(tickers) | set(held))))
        if "error" in closes:
            return {}
        out, before = {}, list(held)
        for t in tickers:
            out[t] = [o for o in before if o != t and (c := _correlation(closes.get(t, {}), closes.get(o, {}))) is not None and c > _TOGETHER_CORRELATION]
            before.append(t)
        return out
    except Exception:
        return {}


# ── the log ──────────────────────────────────────────────────────────────────────────────────────

def _write(rows: list[dict]) -> None:
    from core.db import get_client
    if rows:
        get_client().table(LOG_TABLE).insert(rows).execute()


def _row(rule: str, verdict: str, path: str, session_id: Optional[str], ticker: Optional[str] = None,
         price: Optional[float] = None, size: Optional[float] = None, detail: Optional[dict] = None) -> dict:
    return {"trade_date": date.today().isoformat(), "session_id": session_id, "path": path, "ticker": ticker,
            "rule": rule, "verdict": verdict, "price": price, "position_size": size, "detail": detail or {}}


def screen_entries(orders: list[dict], path: str, tracer=None, session_id: Optional[str] = None) -> dict[str, str]:
    """
    Called with the buys about to be sent. Returns {ticker: reason} for the ones a crash rule blocks; {} means send them.
    The paper rules are written to the log on the way through.
    """
    if not orders:
        return {}
    state = crash_state()
    on = _crash_rules_on()
    blocked = {o["ticker"]: state["reason"] for o in orders} if on and state["blocked"] else {}
    if state["ran"] != "full":
        print(f"  [safeguards] crash rules check {'did not run' if state['ran'] == 'no' else 'ran on part of the data'}")
    if blocked:
        print(f"  [safeguards] BLOCKING {len(blocked)} new buy(s) this round: {state['reason']}")

    try:
        from core.alpaca import get_market_move_since_open
        move = get_market_move_since_open()
        news = announcement_today()
        together = moves_with([o["ticker"] for o in orders])
        factor = paper_size_factor(state["vix"])
        crash_verdict = "blocked" if blocked else "off_would_block" if state["blocked"] else "not_run" if state["ran"] == "no" else "clear"
        rows = []
        for o in orders:
            t, price, size = o["ticker"], o.get("entry_price"), o.get("position_size")
            def add(rule, verdict, detail):
                rows.append(_row(rule, verdict, path, session_id, t, price, size, detail))
            add("crash_rules", crash_verdict, {"reason": state["reason"], "ran": state["ran"], "vix": state["vix"], "futures": state["futures"]})
            add("market_down_0_3", "not_run" if move is None else "would_block" if move <= _MARKET_DOWN_PCT else "clear", {"market_since_open_pct": move})
            add("size_when_volatile", "not_run" if factor is None else "would_resize" if factor < 1 else "clear", {"vix": state["vix"], "size_factor": factor})
            add("announcement_day", "not_run" if news is None else "would_block" if news else "clear", {"events": news})
            if t in together:
                add("moves_together", "would_block" if together[t] else "clear", {"moves_with": together[t]})
        _write(rows)
    except Exception as e:
        print(f"  [safeguards] paper rules not recorded: {e}")

    try:
        if tracer:
            tracer.log_record("orchestrator", "market_safeguards", {
                "round": path, "crash_rules_on": on, "crash_rules_ran": state["ran"], "blocked": sorted(blocked), "reason": state["reason"]})
    except Exception as e:
        print(f"  [safeguards] not traced: {e}")
    return blocked


def record_ai_view(report: dict, session_id: Optional[str]) -> None:
    """The market agent's morning opinion, kept so it can be scored against what the day then did. It never blocks."""
    try:
        decision = str(report.get("decision") or "").upper()
        verdict = "not_run" if not decision else "would_block" if decision == "SKIP" else "clear"
        _write([_row("ai_market_view", verdict, "premarket", session_id, detail={"decision": decision, "bias": report.get("bias"),
                                                                                "skip_reason": report.get("skip_reason")})])
    except Exception as e:
        print(f"  [safeguards] market view not recorded: {e}")


# ── the missed-trade tally ───────────────────────────────────────────────────────────────────────

def replay_pct(bars: list, entry: float, trail_pct: float) -> Optional[float]:
    """What a buy at `entry` would have returned over the bars after it: out at the trailing stop, otherwise at the last close."""
    if not bars or not entry:
        return None
    high = entry
    for b in bars:
        stop = high * (1 - trail_pct)
        if float(b.low) <= stop:
            return (min(stop, float(b.open)) / entry - 1) * 100
        high = max(high, float(b.high))
    return (float(bars[-1].close) / entry - 1) * 100


def _bars_after(ticker: str, since: datetime) -> list:
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from core.alpaca import _dclient
    return _dclient().get_stock_bars(StockBarsRequest(symbol_or_symbols=[ticker], timeframe=TimeFrame.Minute, start=since,
                                                      feed="iex")).data.get(ticker, [])


def settle_log(trail_pct: float, day: Optional[date] = None) -> int:
    """
    End of day: write beside each of today's rows what the buy came to. A buy that was made carries its real profit; one that was not made
    carries an estimate from the day's prices. The morning market view carries the day's total. Returns the rows settled.
    """
    try:
        from core.db import get_client
        day = day or date.today()
        client = get_client()
        rows = client.table(LOG_TABLE).select("id,created_at,ticker,rule,price,position_size").eq("trade_date", day.isoformat()).is_("outcome_kind", "null").execute().data or []
        if not rows:
            return 0
        trades = client.table("c_positions").select("ticker,realized_pnl,status").eq("open_date", day.isoformat()).execute().data or []
        real = {t["ticker"]: t.get("realized_pnl") for t in trades if t.get("status") == "closed" and t.get("realized_pnl") is not None}
        held = {t["ticker"] for t in trades}
        done = 0
        for r in rows:
            pnl = kind = None
            if r["rule"] == "ai_market_view":
                pnl, kind = round(sum(real.values()), 2), "day_total"
            elif r["ticker"] in real:
                pnl, kind = real[r["ticker"]], "actual"
            elif r["ticker"] not in held and r.get("price"):
                since = datetime.fromisoformat(r["created_at"].replace("Z", "+00:00"))
                pct = replay_pct(_bars_after(r["ticker"], since), float(r["price"]), trail_pct)
                if pct is not None:
                    pnl, kind = round(pct / 100 * float(r.get("position_size") or 0), 2), "estimated"
            if kind:
                client.table(LOG_TABLE).update({"outcome_pnl": pnl, "outcome_kind": kind}).eq("id", r["id"]).execute()
                done += 1
        return done
    except Exception as e:
        print(f"  [safeguards] tally not settled: {e}")
        return 0
