"""
The fixed portfolio limits, applied in code after the risk agent has answered (argus#2284).

The risk agent is asked to apply these and usually does. Asking is not enforcing: this runs on its verdicts and can only turn APPROVED into
REJECTED, never the reverse. If the portfolio cannot be read the limits cannot be checked, and nothing new is approved that round.
"""
from __future__ import annotations

from typing import Any

from core.params import StrategyParams


def _size(p: dict) -> float:
    return float(p.get("position_size") or (p.get("shares") or 0) * (p.get("entry_price") or 0))


def _read() -> dict[str, Any]:
    from agents.tools.risk_tools import get_buying_power, get_open_positions, get_today_pnl
    open_rows, pnl, cash = get_open_positions(), get_today_pnl(), get_buying_power()
    errors = [x["error"] for x in [*open_rows, pnl, cash] if "error" in x]
    return {"error": errors[0]} if errors else {"open": open_rows, "pnl": pnl, "cash": cash}


def violations(proposals: dict, approved: list[str], params: StrategyParams) -> dict[str, str]:
    """{ticker: the limit it breaks}, taking the approved buys in order so each one counts against the next."""
    from scanner.universe import get_sector
    if not approved:
        return {}
    try:
        book = _read()
    except Exception as e:
        book = {"error": str(e)}
    if "error" in book:
        return {t: f"limits could not be checked: {book['error']}" for t in approved}
    if book["pnl"]["limit_hit"]:
        return {t: f"daily loss limit hit: ${book['pnl']['realized_pnl']:.2f} against ${book['pnl']['loss_limit']:.0f}" for t in approved}

    by_ticker = {p["ticker"]: p for p in proposals.get("proposals", [])}
    held = {r["ticker"] for r in book["open"]}
    count = len(book["open"])
    cash, capital = float(book["cash"]["buying_power"]), float(book["cash"]["total_capital"])
    sectors: dict[str, float] = {}
    for r in book["open"]:
        sectors[get_sector(r["ticker"])] = sectors.get(get_sector(r["ticker"]), 0) + float(r.get("position_size") or 0)

    out: dict[str, str] = {}
    for t in approved:
        p = by_ticker.get(t)
        if p is None:
            out[t] = "approved without a proposal"
            continue
        size, sector = _size(p), get_sector(t)
        share = (sectors.get(sector, 0) + size) / capital if capital else 1.0
        if t in held:
            out[t] = "already held today"
        elif size <= 0:
            out[t] = "no position size"
        elif size > cash:
            out[t] = f"insufficient capital: ${size:,.0f} needed, ${cash:,.0f} free"
        elif sector != "Other" and share > params.max_sector_concentration:
            out[t] = f"{sector} would reach {share:.0%} of capital, over the {params.max_sector_concentration:.0%} cap"
        elif count >= params.max_positions:
            out[t] = f"position count limit of {params.max_positions} reached"
        else:
            held.add(t)
            count += 1
            cash -= size
            sectors[sector] = sectors.get(sector, 0) + size
    return out


def enforce(proposals: dict, result: dict, params: StrategyParams, tracer=None) -> dict:
    """The risk agent's result with any approval that breaks a limit turned into a rejection that says which."""
    verdicts = result.get("verdicts") or []
    broken = violations(proposals, [v["ticker"] for v in verdicts if v.get("verdict") == "APPROVED"], params)
    if not broken:
        return result
    for v in verdicts:
        if v.get("verdict") == "APPROVED" and v["ticker"] in broken:
            v["verdict"], v["reason"] = "REJECTED", f"limit enforced in code: {broken[v['ticker']]}"
            print(f"  [risk] {v['ticker']} rejected by a code limit: {broken[v['ticker']]}")
    try:
        if tracer:
            tracer.log_record("risk", "limits_enforced", {"rejected": broken})
    except Exception as e:
        print(f"  [risk] enforced limits not traced: {e}")
    return result
