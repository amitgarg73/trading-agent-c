from __future__ import annotations

from datetime import date, timedelta
from typing import Any


def _relative_strength(open_price: float, price: float, spy_open: float, spy_price: float) -> float | None:
    """The stock's percent move since the open minus SPY's, in percentage points, capped at 20 either way.

    ⛔ A DIFFERENCE, NEVER A RATIO (argus#2269). The ratio read a stock falling twice as far as a falling market as +2.0, "strong".
    One definition with core.alpaca.batch_get_intraday_signals, so the screen and the research tool cannot disagree.
    """
    if not open_price or not spy_open:
        return None
    rs = (price - open_price) / open_price * 100 - (spy_price - spy_open) / spy_open * 100
    return round(max(-20.0, min(20.0, rs)), 2)


def _is_premarket() -> bool:
    """True before 9:25 AM ET — intraday bar data is not yet available."""
    import pytz
    from datetime import datetime
    et = pytz.timezone("America/New_York")
    now_et = datetime.now(et)
    return (now_et.hour, now_et.minute) < (9, 25)


# ── Merged tools (used by the parallel per-ticker agents) ─────────────────────
# Each merged tool replaces 2-4 individual tools, cutting LLM round-trips in half.


def get_ticker_fundamentals(ticker: str) -> dict[str, Any]:
    """
    Fetch previous-day OHLC from Alpaca snapshot (one call, no yfinance).
    Float/short interest not available via Alpaca — those fields return None.
    Replaces: get_float_short_interest + get_prev_day_levels.
    """
    from core.alpaca import _dclient
    from alpaca.data.requests import StockSnapshotRequest

    result: dict[str, Any] = {
        "float_shares_m":    None,
        "short_pct_float":   None,
        "short_ratio_days":  None,
        "low_float":         None,
        "squeeze_potential": None,
    }

    try:
        snapshot_map = _dclient().get_stock_snapshot(
            StockSnapshotRequest(symbol_or_symbols=[ticker])
        )
        snap = snapshot_map.get(ticker) if snapshot_map else None
        prev = getattr(snap, "previous_daily_bar", None) if snap else None

        if prev:
            try:   # the previous daily bar's own timestamp is when these levels were current. No-op with the switch off.
                from trace.context_manifest import stamp_newest, stamp_key
                stamp_newest(stamp_key("get_ticker_fundamentals", ticker), [getattr(prev, "timestamp", None)])
            except Exception:
                pass
            pdh = round(float(prev.high),  2)
            pdl = round(float(prev.low),   2)
            pdc = round(float(prev.close), 2)
            result.update({
                "prev_day_high":      pdh,
                "prev_day_low":       pdl,
                "prev_day_close":     pdc,
                "prev_day_range_pct": round((pdh - pdl) / pdc * 100, 2) if pdc else 0.0,
            })
        else:
            result["prev_day_error"] = "no snapshot data"
    except Exception as e:
        result["prev_day_error"] = str(e)

    return result


def get_ticker_market_data(ticker: str) -> dict[str, Any]:
    """
    Batch-fetch all market signal data in 2-3 Alpaca calls.
    Replaces: get_premarket_volume + get_intraday_signals + get_atr + get_live_price
    (was 4 LLM turns and 6 Alpaca API calls, now 1 LLM turn and 3 Alpaca calls).

    Returns:
      atr_pct, avg_daily_volume                           — from daily bars
      premarket_volume, pct_of_avg_daily, conviction      — from pre-market minute bars
      above_vwap, vwap, rs_vs_spy, today_pct_change,
      orb_pct, live_price, available                      — from intraday minute bars
    """
    from core.alpaca import _dclient
    from alpaca.data.requests import StockBarsRequest
    from alpaca.data.timeframe import TimeFrame
    from datetime import datetime, timedelta, timezone
    import pytz

    et       = pytz.timezone("America/New_York")
    now_et   = datetime.now(et)
    result: dict[str, Any] = {}
    daily_bars: list = []  # populated in step 1; used as fallback in step 2
    bar_times: list = []   # argus: each bar set's newest own timestamp; the newest is when this read was current

    # ── 1. Daily bars (50 calendar days → ~35 trading days) ──────────────────
    try:
        daily_start = (now_et - timedelta(days=50)).date()
        daily_bars  = _dclient().get_stock_bars(StockBarsRequest(
            symbol_or_symbols=[ticker],
            timeframe=TimeFrame.Day,
            start=daily_start,
        )).data.get(ticker, [])

        if daily_bars:
            bar_times.append(getattr(daily_bars[-1], "timestamp", None))
        if len(daily_bars) >= 2:
            tr_values = [
                max(float(daily_bars[i].high) - float(daily_bars[i].low),
                    abs(float(daily_bars[i].high)  - float(daily_bars[i - 1].close)),
                    abs(float(daily_bars[i].low)   - float(daily_bars[i - 1].close)))
                for i in range(1, len(daily_bars))
            ]
            atr   = sum(tr_values[-14:]) / min(14, len(tr_values))
            price = float(daily_bars[-1].close)
            result["atr_pct"] = round(atr / price * 100, 2) if price else None
        else:
            result["atr_pct"] = None

        # 20-day avg volume: exclude today's partial bar
        history = daily_bars[-21:-1] if len(daily_bars) >= 21 else daily_bars[:-1]
        result["avg_daily_volume"] = int(sum(b.volume for b in history) / len(history)) if history else None

    except Exception as e:
        result["atr_pct"]         = None
        result["avg_daily_volume"] = None
        result["daily_bars_error"] = str(e)

    # ── 2. Pre-market minute bars (4 AM – 9:25 AM ET) ────────────────────────
    try:
        pm_start     = now_et.replace(hour=4,  minute=0,  second=0, microsecond=0)
        pm_end       = now_et.replace(hour=9,  minute=25, second=0, microsecond=0)
        pm_bars      = _dclient().get_stock_bars(StockBarsRequest(
            symbol_or_symbols=[ticker],
            timeframe=TimeFrame.Minute,
            start=pm_start.astimezone(timezone.utc),
            end=(now_et if now_et < pm_end else pm_end).astimezone(timezone.utc),
        )).data.get(ticker, [])

        if pm_bars:
            bar_times.append(getattr(pm_bars[-1], "timestamp", None))
        premarket_vol = int(sum(b.volume for b in pm_bars))
        avg           = result.get("avg_daily_volume")
        pct_of_daily  = round(premarket_vol / avg * 100, 1) if avg else None
        conviction    = (
            "HIGH"     if pct_of_daily is not None and pct_of_daily >= 15 else
            "MODERATE" if pct_of_daily is not None and pct_of_daily >= 5  else
            "LOW"      if pct_of_daily is not None else "unknown"
        )
        result["premarket_volume"] = premarket_vol
        result["pct_of_avg_daily"] = pct_of_daily
        result["conviction"]       = conviction

    except Exception as e:
        result["premarket_volume"] = None
        result["premarket_error"]  = str(e)
        # Paper-account SIP limitation: minute bars blocked, but latest quote works.
        # Derive conviction from snapshot vs previous-day close so the agent isn't flying blind.
        conviction = "unknown"
        try:
            from alpaca.data.requests import StockLatestQuoteRequest
            q_map = _dclient().get_stock_latest_quote(
                StockLatestQuoteRequest(symbol_or_symbols=[ticker])
            )
            q = q_map.get(ticker)
            prev_close = float(daily_bars[-1].close) if daily_bars else None
            if q and prev_close:
                ask = float(getattr(q, "ask_price", 0) or 0)
                bid = float(getattr(q, "bid_price", 0) or 0)
                mid = (ask + bid) / 2 if ask > 0 and bid > 0 else (ask or bid)
                if mid > 0:
                    chg_pct = (mid - prev_close) / prev_close * 100
                    result["premarket_change_pct"] = round(chg_pct, 2)
                    conviction = (
                        "HIGH"     if chg_pct >= 1.0 else
                        "MODERATE" if chg_pct >= 0.3 else
                        "LOW"
                    )
        except Exception:
            pass  # best-effort; conviction stays "unknown"
        result["conviction"] = conviction

    # ── 3. Intraday minute bars (9:30 AM ET → now) with SPY ──────────────────
    if _is_premarket():
        result.update({
            "available":        False,
            "reason":           "pre-market",
            "above_vwap":       None,
            "vwap":             None,
            "rs_vs_spy":        None,
            "today_pct_change": None,
            "orb_pct":          None,
            "live_price":       None,
        })
    else:
        try:
            market_open  = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
            bars_data    = _dclient().get_stock_bars(StockBarsRequest(
                symbol_or_symbols=[ticker, "SPY"],
                timeframe=TimeFrame.Minute,
                start=market_open.astimezone(timezone.utc),
            )).data
            stock_bars   = bars_data.get(ticker, [])
            spy_bars     = bars_data.get("SPY", [])

            if stock_bars:
                bar_times.append(getattr(stock_bars[-1], "timestamp", None))
                total_pv     = sum((b.high + b.low + b.close) / 3 * b.volume for b in stock_bars)
                total_vol_s  = sum(b.volume for b in stock_bars)
                vwap         = round(total_pv / total_vol_s, 2) if total_vol_s > 0 else None
                curr         = float(stock_bars[-1].close)
                open_        = float(stock_bars[0].open)
                today_pct    = round((curr - open_) / open_ * 100, 2) if open_ else 0.0

                rs_vs_spy = None
                if spy_bars:
                    rs_vs_spy = _relative_strength(open_, curr, float(spy_bars[0].open), float(spy_bars[-1].close))

                orb_pct = None
                if len(stock_bars) >= 30:
                    orb_o   = float(stock_bars[0].open)
                    orb_pct = round(
                        (max(float(b.high) for b in stock_bars[:30]) -
                         min(float(b.low)  for b in stock_bars[:30])) / orb_o * 100, 2
                    ) if orb_o else None

                result.update({
                    "available":        True,
                    "above_vwap":       curr > vwap if vwap else None,
                    "vwap":             vwap,
                    "rs_vs_spy":        rs_vs_spy,
                    "today_pct_change": today_pct,
                    "orb_pct":          orb_pct,
                    "live_price":       round(curr, 2),
                })
            else:
                result.update({
                    "available": False,
                    "reason":    "no intraday bars",
                    "live_price": None,
                })
        except Exception as e:
            result.update({
                "available":       False,
                "intraday_error":  str(e),
                "live_price":      None,
            })

    try:   # argus: stamp the newest bar's own time. A quote read with no bar time (the latest-quote fallback) stays undated.
        from trace.context_manifest import stamp_newest, stamp_key
        stamp_newest(stamp_key("get_ticker_market_data", ticker), bar_times)
    except Exception:
        pass
    return result


def get_candidates(min_score: int = 5) -> list[dict[str, Any]]:
    """
    Return tickers from c_scan_results for today with score >= min_score.
    Returns ticker, technical_score, current_price, avg_volume only.
    The Research Agent decides which to investigate further.
    """
    try:
        from core.db import get_client
        today = date.today().isoformat()
        rows = (
            get_client()
            .table("c_scan_results")
            .select("ticker,score,price,sector")
            .eq("date", today)
            .gte("score", min_score)
            .order("score", desc=True)
            .limit(25)
            .execute()
            .data
        )
        # Normalize to field names the Research Agent expects
        return [
            {
                "ticker":          r["ticker"],
                "technical_score": r["score"],
                "current_price":   r["price"],
                "sector":          r.get("sector"),
            }
            for r in (rows or [])
        ]
    except Exception as e:
        return [{"error": str(e)}]


def get_news(ticker: str) -> dict[str, Any]:
    """
    Fetch recent headlines from Alpaca news and detect earnings blackout
    by scanning for earnings keywords in the last 3 days. No yfinance dependency.
    """
    from core.alpaca import _nclient
    from alpaca.data.requests import NewsRequest
    from datetime import datetime, timedelta, timezone

    _EARNINGS_KW = (
        "earnings", "quarterly result", " eps ", "beats estimate",
        "misses estimate", "q1 result", "q2 result", "q3 result", "q4 result",
    )

    try:
        start    = datetime.now(timezone.utc) - timedelta(days=7)
        news_set = _nclient().get_news(NewsRequest(symbols=ticker, limit=10, start=start))
        items    = news_set.data.get("news", []) if (news_set and hasattr(news_set, "data")) else []

        blackout = False
        reason: str | None = None
        headlines: list[str] = []
        recent_cutoff = datetime.now(timezone.utc) - timedelta(days=3)

        for item in items:
            headline = getattr(item, "headline", "") or ""
            headlines.append(headline)

            if not blackout:
                created_at = getattr(item, "created_at", None)
                if created_at:
                    if getattr(created_at, "tzinfo", None) is None:
                        created_at = created_at.replace(tzinfo=timezone.utc)
                    if created_at >= recent_cutoff:
                        lower = headline.lower()
                        if any(kw in lower for kw in _EARNINGS_KW):
                            blackout = True
                            reason   = f"earnings news: {headline[:60]}"

        # argus#1519: what this read knew and the return value drops. Same values, same return; a no-op with the switch off.
        try:
            from trace.context_manifest import stamp_source
            stamp_source(f"get_news:{ticker}",
                         as_of=max((c for c in (getattr(i, "created_at", None) for i in items)
                                    if c is not None and getattr(c, "tzinfo", None) is not None), default=None),
                         returned=len(items), cut=len(headlines) > 3)
        except Exception:
            pass
        return {"blackout": blackout, "reason": reason, "headlines": headlines[:3]}
    except Exception as e:
        return {"error": str(e)}


def batch_fetch_news(tickers: list[str], max_workers: int = 4) -> dict[str, dict]:
    """Pre-fetch news for all tickers in parallel before the investigation thread pool."""
    from concurrent.futures import ThreadPoolExecutor, as_completed as _as_completed
    results: dict[str, dict] = {}
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {pool.submit(get_news, t): t for t in tickers}
        for fut in _as_completed(futures):
            ticker = futures[fut]
            try:
                results[ticker] = fut.result()
            except Exception as exc:
                results[ticker] = {"blackout": False, "reason": None, "headlines": [], "error": str(exc)}
    return results



def get_intraday_signals(ticker: str) -> dict[str, Any]:
    """
    Compute VWAP, relative strength vs SPY, and today's % change from Alpaca 1-min bars.
    Returns available: false before market open (9:25 AM ET) — no bars exist yet.
    """
    if _is_premarket():
        return {
            "available":        False,
            "reason":           "pre-market",
            "above_vwap":       None,
            "vwap":             None,
            "rs_vs_spy":        None,
            "today_pct_change": None,
        }
    try:
        from core.alpaca import _dclient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        from datetime import datetime, timezone
        import pytz

        et = pytz.timezone("America/New_York")
        market_open = datetime.now(et).replace(hour=9, minute=30, second=0, microsecond=0)

        req = StockBarsRequest(
            symbol_or_symbols=[ticker, "SPY"],
            timeframe=TimeFrame.Minute,
            start=market_open.astimezone(timezone.utc),
        )
        bars_by_symbol = _dclient().get_stock_bars(req).data

        stock_bars = bars_by_symbol.get(ticker, [])
        spy_bars   = bars_by_symbol.get("SPY", [])

        if not stock_bars:
            return {"error": "no intraday data"}

        # Cumulative VWAP = sum((H+L+C)/3 * vol) / sum(vol)
        total_pv  = sum((b.high + b.low + b.close) / 3 * b.volume for b in stock_bars)
        total_vol = sum(b.volume for b in stock_bars)
        vwap = round(total_pv / total_vol, 2) if total_vol > 0 else 0.0

        try:   # argus#1519: the newest bar's own timestamp is when this quote was current. No-op with the switch off.
            from trace.context_manifest import stamp_source
            stamp_source(f"get_intraday_signals:{ticker}", as_of=getattr(stock_bars[-1], "timestamp", None))
        except Exception:
            pass
        curr_price       = float(stock_bars[-1].close)
        open_price       = float(stock_bars[0].open)
        above_vwap       = curr_price > vwap
        today_pct_change = round((curr_price - open_price) / open_price * 100, 2) if open_price else 0.0

        rs_vs_spy: float | None = None
        if spy_bars:
            rs_vs_spy = _relative_strength(open_price, curr_price, float(spy_bars[0].open), float(spy_bars[-1].close))

        return {
            "above_vwap":       above_vwap,
            "vwap":             vwap,
            "rs_vs_spy":        rs_vs_spy,
            "today_pct_change": today_pct_change,
        }
    except Exception as e:
        return {"error": str(e)}


def get_atr(ticker: str) -> dict[str, Any]:
    """
    Compute 14-day ATR as % of price, and opening range breakout % (first 30 min).
    Uses Alpaca daily + 1-min bars.
    """
    try:
        from core.alpaca import _dclient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        from datetime import datetime, timedelta, timezone
        import pytz

        start = (datetime.now(timezone.utc) - timedelta(days=45)).date()
        req = StockBarsRequest(
            symbol_or_symbols=[ticker],
            timeframe=TimeFrame.Day,
            start=start,
        )
        bars = _dclient().get_stock_bars(req).data.get(ticker, [])

        if len(bars) < 2:
            return {"error": "insufficient history"}

        tr_values = []
        for i in range(1, len(bars)):
            h      = float(bars[i].high)
            lo     = float(bars[i].low)
            prev_c = float(bars[i - 1].close)
            tr_values.append(max(h - lo, abs(h - prev_c), abs(lo - prev_c)))

        atr     = sum(tr_values[-14:]) / min(14, len(tr_values))
        price   = float(bars[-1].close)
        atr_pct = round(atr / price * 100, 2) if price else 0.0

        # ORB: first 30 min of today's session
        orb_pct: float | None = None
        try:
            et = pytz.timezone("America/New_York")
            market_open = datetime.now(et).replace(hour=9, minute=30, second=0, microsecond=0)
            intra_req = StockBarsRequest(
                symbol_or_symbols=[ticker],
                timeframe=TimeFrame.Minute,
                start=market_open.astimezone(timezone.utc),
                limit=30,
            )
            intra_bars = _dclient().get_stock_bars(intra_req).data.get(ticker, [])
            if len(intra_bars) >= 30:
                orb_high = max(float(b.high) for b in intra_bars[:30])
                orb_low  = min(float(b.low)  for b in intra_bars[:30])
                orb_open = float(intra_bars[0].open)
                if orb_open:
                    orb_pct = round((orb_high - orb_low) / orb_open * 100, 2)
        except Exception:
            pass

        return {"atr_pct": atr_pct, "orb_pct": orb_pct}
    except Exception as e:
        return {"error": str(e)}


def get_premarket_snapshot(tickers: list[str]) -> list[dict[str, Any]]:
    """
    Fetch current pre-market quotes for a list of tickers in one Alpaca batch call.
    Returns overnight % change vs scanner price (yesterday's close), sorted best to worst.
    Call after get_candidates() with all returned tickers before deciding which to investigate.
    """
    try:
        from core.alpaca import _dclient
        from alpaca.data.requests import StockLatestQuoteRequest
        from core.db import get_client
        from datetime import date

        today = date.today().isoformat()
        rows = (
            get_client()
            .table("c_scan_results")
            .select("ticker,score,price")
            .eq("date", today)
            .in_("ticker", tickers)
            .execute()
            .data
        ) or []
        scanner_map = {r["ticker"]: r for r in rows}

        req = StockLatestQuoteRequest(symbol_or_symbols=tickers)
        quotes = _dclient().get_stock_latest_quote(req)

        result = []
        for ticker in tickers:
            q = quotes.get(ticker)
            row = scanner_map.get(ticker, {})
            scanner_price = row.get("price")
            score = row.get("score")

            premarket_price = None
            if q:
                ask = float(getattr(q, "ask_price", 0) or 0)
                bid = float(getattr(q, "bid_price", 0) or 0)
                px = ask if ask > 0 else bid
                premarket_price = round(px, 2) if px > 0 else None

            change_pct = None
            if premarket_price and scanner_price:
                change_pct = round((premarket_price - scanner_price) / scanner_price * 100, 2)

            result.append({
                "ticker":               ticker,
                "score":                score,
                "scanner_price":        scanner_price,
                "premarket_price":      premarket_price,
                "premarket_change_pct": change_pct,
            })

        return sorted(result, key=lambda x: (x["premarket_change_pct"] or -99), reverse=True)
    except Exception as e:
        return [{"error": str(e)}]


def get_premarket_volume(ticker: str) -> dict[str, Any]:
    """
    Compute total pre-market volume (4 AM–9:25 AM ET) vs 20-day avg daily volume.
    HIGH conviction (>= 15% of avg daily) confirms the pre-market move is institutional.
    LOW conviction (< 5%) means the move could be thin and fade at open.
    """
    try:
        from core.alpaca import _dclient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        import pytz
        from datetime import datetime, timezone, timedelta

        et = pytz.timezone("America/New_York")
        now_et = datetime.now(et)
        pm_start = now_et.replace(hour=4, minute=0, second=0, microsecond=0)
        pm_end   = now_et.replace(hour=9, minute=25, second=0, microsecond=0)
        effective_end = now_et if now_et < pm_end else pm_end

        pm_req = StockBarsRequest(
            symbol_or_symbols=[ticker],
            timeframe=TimeFrame.Minute,
            start=pm_start.astimezone(timezone.utc),
            end=effective_end.astimezone(timezone.utc),
        )
        pm_bars = _dclient().get_stock_bars(pm_req).data.get(ticker, [])
        premarket_vol = int(sum(b.volume for b in pm_bars))

        daily_start = (now_et - timedelta(days=30)).date()
        daily_req = StockBarsRequest(
            symbol_or_symbols=[ticker],
            timeframe=TimeFrame.Day,
            start=daily_start,
        )
        daily_bars = _dclient().get_stock_bars(daily_req).data.get(ticker, [])
        recent = daily_bars[-20:] if len(daily_bars) >= 20 else daily_bars
        avg_daily_vol = int(sum(b.volume for b in recent) / len(recent)) if recent else None

        pct_of_daily = round(premarket_vol / avg_daily_vol * 100, 1) if avg_daily_vol else None
        if pct_of_daily is None:
            conviction = "unknown"
        elif pct_of_daily >= 15:
            conviction = "HIGH"
        elif pct_of_daily >= 5:
            conviction = "MODERATE"
        else:
            conviction = "LOW"

        return {
            "premarket_volume":  premarket_vol,
            "avg_daily_volume":  avg_daily_vol,
            "pct_of_avg_daily":  pct_of_daily,
            "conviction":        conviction,
        }
    except Exception as e:
        return {"error": str(e)}


def get_float_short_interest(ticker: str) -> dict[str, Any]:
    """
    Fetch float shares, short % of float, and days-to-cover from yfinance.
    Low float (< 20M shares) + high short interest (> 15%) = squeeze candidate.
    Squeeze setups have asymmetric upside on positive catalysts.
    """
    try:
        import yfinance as yf
        info = yf.Ticker(ticker).info
        float_shares   = info.get("floatShares")
        short_pct      = info.get("shortPercentOfFloat")
        short_ratio    = info.get("shortRatio")

        float_m        = round(float_shares / 1_000_000, 1) if float_shares else None
        short_pct_disp = round(short_pct * 100, 1) if short_pct is not None else None
        low_float      = float_m is not None and float_m < 20
        high_short     = short_pct is not None and short_pct > 0.15

        return {
            "float_shares_m":    float_m,
            "short_pct_float":   short_pct_disp,
            "short_ratio_days":  short_ratio,
            "low_float":         low_float,
            "squeeze_potential": low_float and high_short,
        }
    except Exception as e:
        return {"error": str(e)}


def get_prev_day_levels(ticker: str) -> dict[str, Any]:
    """
    Return previous trading day's high, low, close, and range %.
    PDH/PDL are the most-watched intraday technical levels.
    Price breaking above PDH on volume = bullish continuation.
    Price below PDL = distribution, avoid entry.
    """
    try:
        import yfinance as yf
        hist = yf.Ticker(ticker).history(period="5d")
        if len(hist) < 2:
            return {"error": "insufficient history"}
        prev = hist.iloc[-1]
        pdh  = round(float(prev["High"]),  2)
        pdl  = round(float(prev["Low"]),   2)
        pdc  = round(float(prev["Close"]), 2)
        return {
            "prev_day_high":      pdh,
            "prev_day_low":       pdl,
            "prev_day_close":     pdc,
            "prev_day_range_pct": round((pdh - pdl) / pdc * 100, 2) if pdc else 0.0,
        }
    except Exception as e:
        return {"error": str(e)}


def get_position_history(ticker: str, days: int = 30) -> dict[str, Any]:
    """Fetch recent trade history for a ticker from c_positions."""
    try:
        from core.db import get_client
        cutoff = (date.today() - timedelta(days=days)).isoformat()
        rows = (
            get_client()
            .table("c_positions")
            .select("ticker,realized_pnl,exit_reason,status,close_date")
            .eq("ticker", ticker)
            .eq("status", "closed")
            .gte("close_date", cutoff)
            .execute()
            .data
        ) or []

        trades   = len(rows)
        wins     = sum(1 for r in rows if (r.get("realized_pnl") or 0) > 0)
        win_rate = round(wins / trades * 100, 1) if trades else 0.0
        avg_pnl  = round(sum(r.get("realized_pnl") or 0 for r in rows) / trades, 2) if trades else 0.0
        last_row = rows[-1] if rows else None
        last_exit = last_row.get("exit_reason") if last_row else None

        try:   # the newest close_date is when this history was current (day grain). No rows: nothing to date. No-op with the switch off.
            from trace.context_manifest import stamp_newest, stamp_key
            stamp_newest(stamp_key("get_position_history", ticker), [r.get("close_date") for r in rows])
        except Exception:
            pass
        return {
            "trades":       trades,
            "wins":         wins,
            "win_rate_pct": win_rate,
            "avg_pnl":      avg_pnl,
            "last_exit":    last_exit,
        }
    except Exception as e:
        return {"error": str(e)}
