from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional

import pytz

from core.agent_config import is_trading_day, load_agent_config
from core.alerts import send_alert
from core.goals import evaluate_goals, record_goal_snapshots, update_goal_progress
from core.params import load_params
from core.protection import check_protection_status
from core.settle import (
    SettleDateError, explicit_settle_day, parse_settle_date, requested_date, set_settle_day,
    settle_day, validate_settle_date,
)
from trace.logger import TraceLogger

_ET = pytz.timezone("America/New_York")


@dataclass
class DailyPerformance:
    session_id:      str
    date:            str
    realized_pnl:    float
    trades_total:    int
    trades_won:      int
    trades_lost:     int
    win_rate:        float
    largest_win:     float
    largest_loss:    float
    avg_hold_min:    float
    vix_at_open:     Optional[float] = None
    market_signal:   Optional[str]   = None
    protection_tier: int = 0


def get_today_session_id() -> Optional[str]:
    """Return today's premarket session_id from the agent's own run record, or None."""
    from core import run_state
    day = explicit_settle_day()
    if day is None:
        return run_state.today_premarket_run_id()   # default path, unchanged
    return run_state.today_premarket_run_id(day.isoformat(), bounded=True)


def get_today_trades(session_id: str) -> list[dict]:
    """Fetch all closed positions for the day's session, whenever their sale filled (argus#2223: a re-run settles a day whose sales came later)."""
    from core.db import get_client
    rows = (
        get_client()
        .table("c_positions")
        .select("ticker,realized_pnl,entry_time,close_time,exit_reason,position_size")
        .eq("session_id", session_id)
        .eq("status", "closed")
        .execute()
        .data
    )
    return rows or []


def get_open_positions(session_id: str) -> list[dict]:
    """Fetch open positions for today's session."""
    from core.db import get_client
    rows = (
        get_client()
        .table("c_positions")
        .select("id,ticker,shares,entry_price,entry_time,alpaca_order_id,trail_order_id")
        .eq("session_id", session_id)
        .eq("status", "open")
        .eq("open_date", settle_day().isoformat())
        .execute()
        .data
    )
    return rows or []


def force_close_positions(session_id: str) -> int:
    """
    Cancel open orders, market-sell what is still held, then close the rows the broker shows as sold.

    A row whose sale has not filled stays open with no realized_pnl; a later run closes it from the
    fill (core/exits.py, argus#2223). Returns the number of open positions there were to close.
    """
    from core.alpaca import cancel_all_orders, close_all_strategy_positions
    from core.exits import settle_open_positions

    positions = get_open_positions(session_id)
    if not positions:
        return 0

    cancel_all_orders()
    close_all_strategy_positions()
    settle_open_positions()
    return len(positions)


def settle_earlier_positions() -> tuple[list[dict], list[dict]]:
    """
    Close positions from earlier days whose sales have filled since, and report those results now.

    Each result carries the day the position was opened, so it lands on that day's work. The day's
    own session signals are sent once none of its positions is still open.
    Returns (closed now, still not sold). The second list is reported every day until it is empty.
    """
    from core.db import get_client
    from core.exits import settle_open_positions
    from evals.outcomes import push_outcome_signals, push_trade_outcomes

    result = settle_open_positions(opened_before=settle_day())
    settled, stuck = result["settled"], result["pending"]
    if not settled:
        return [], stuck
    push_trade_outcomes(settled)
    client = get_client()
    for session_id in sorted({r["session_id"] for r in settled if r.get("session_id")}):
        rows = (
            client.table("c_positions")
            .select("ticker,status,realized_pnl,entry_time,close_time,exit_reason,position_size")
            .eq("session_id", session_id)
            .execute()
            .data
        ) or []
        if any(r.get("status") != "closed" for r in rows):
            continue
        total = round(sum(r.get("realized_pnl") or 0.0 for r in rows), 2)
        push_outcome_signals(session_id, total, len(rows), trades=rows)
    return settled, stuck


def reconcile_positions(session_id: str) -> dict:
    """
    Reconcile open DB positions against Alpaca fills — runs BEFORE force_close so that
    positions already exited via bracket or trailing stop are captured with correct
    exit_reason and exit_price rather than being force-closed with eod_forced.

    Steps per position:
      1. Backfill actual entry_price if bracket filled at a different price.
      2. Check bracket exit legs (take-profit / stop).
      3. If bracket hasn't exited, check standalone trailing stop (trail_order_id).

    Returns {"entry_updated": int, "exits_synced": int, "errors": int}.
    """
    from core.alpaca import get_bracket_status, get_order_fill
    from core.db import get_client
    from core.exits import final_entry_qty

    positions = get_open_positions(session_id)
    if not positions:
        return {"entry_updated": 0, "exits_synced": 0, "errors": 0}

    today         = settle_day().isoformat()
    now_          = datetime.utcnow().isoformat()
    client        = get_client()
    entry_updated = exits_synced = errors = 0

    for pos in positions:
        order_id       = pos.get("alpaca_order_id")
        trail_order_id = pos.get("trail_order_id")
        updates: dict  = {}

        if order_id:
            status = get_bracket_status(order_id)
            if "error" in status:
                print(f"  [reconcile] {pos['ticker']} bracket_status error: {status['error']}")
                errors += 1
                continue

            if status["entry_filled"] and status["entry_price"]:
                stored = float(pos.get("entry_price") or 0)
                actual = status["entry_price"]
                if abs(actual - stored) > 0.001:
                    updates["entry_price"] = actual
                    entry_updated += 1
                    print(f"  [reconcile] {pos['ticker']} entry_price {stored} → {actual}")

            bought = final_entry_qty(status)
            if bought and bought != int(pos.get("shares") or 0):
                updates["shares"] = bought
                print(f"  [reconcile] {pos['ticker']} entry bought {bought} of {pos.get('shares')} shares")

            if status["exit_filled"] and status["exit_price"]:
                effective_entry = updates.get("entry_price") or float(pos.get("entry_price") or 0)
                shares          = int(updates.get("shares") or pos.get("shares") or 0)
                realized        = round(
                    (status["exit_price"] - effective_entry) * shares, 2
                ) if effective_entry and shares else 0.0
                updates.update({
                    "status":       "closed",
                    "exit_reason":  status["exit_reason"] or "bracket_exit",
                    "exit_price":   status["exit_price"],
                    "close_date":   today,
                    "close_time":   now_,
                    "realized_pnl": realized,
                })
                exits_synced += 1
                print(f"  [reconcile] {pos['ticker']} bracket exit: "
                      f"{status['exit_reason']} @ ${status['exit_price']}, P&L ${realized:+.2f}")

        # Trailing stop check — only if position not already resolved above
        if updates.get("status") != "closed" and trail_order_id:
            fill_price, exit_reason = get_order_fill(trail_order_id)
            if fill_price is not None:
                effective_entry = updates.get("entry_price") or float(pos.get("entry_price") or 0)
                shares          = int(updates.get("shares") or pos.get("shares") or 0)
                realized        = round(
                    (fill_price - effective_entry) * shares, 2
                ) if effective_entry and shares else 0.0
                updates.update({
                    "status":       "closed",
                    "exit_reason":  exit_reason or "NATIVE_TRAIL",
                    "exit_price":   fill_price,
                    "close_date":   today,
                    "close_time":   now_,
                    "realized_pnl": realized,
                })
                exits_synced += 1
                print(f"  [reconcile] {pos['ticker']} trail exit: "
                      f"{exit_reason} @ ${fill_price}, P&L ${realized:+.2f}")

        if updates:
            client.table("c_positions").update(updates).eq("id", pos["id"]).execute()

    return {"entry_updated": entry_updated, "exits_synced": exits_synced, "errors": errors}


def compute_performance(session_id: str, trades: list[dict]) -> DailyPerformance:
    """Compute daily performance metrics from closed trades."""
    pnl_values = [t.get("realized_pnl") or 0.0 for t in trades]
    won        = [p for p in pnl_values if p > 0]
    lost       = [p for p in pnl_values if p <= 0]

    avg_hold = 0.0
    hold_mins = []
    for t in trades:
        try:
            entry = datetime.fromisoformat(t["entry_time"].replace("Z", "+00:00"))
            close = datetime.fromisoformat(t["close_time"].replace("Z", "+00:00"))
            hold_mins.append((close - entry).total_seconds() / 60)
        except Exception:
            pass
    if hold_mins:
        avg_hold = sum(hold_mins) / len(hold_mins)

    total = len(trades)
    return DailyPerformance(
        session_id    = session_id,
        date          = settle_day().isoformat(),
        realized_pnl  = round(sum(pnl_values), 2),
        trades_total  = total,
        trades_won    = len(won),
        trades_lost   = len(lost),
        win_rate      = round(len(won) / total, 4) if total else 0.0,
        largest_win   = round(max(won),  2) if won  else 0.0,
        largest_loss  = round(min(lost), 2) if lost else 0.0,
        avg_hold_min  = round(avg_hold, 1),
    )


def save_performance(perf: DailyPerformance) -> None:
    from core.db import get_client
    row: dict = {
        "session_id":      perf.session_id,
        "date":            perf.date,
        "realized_pnl":    perf.realized_pnl,
        "trades_total":    perf.trades_total,
        "trades_won":      perf.trades_won,
        "trades_lost":     perf.trades_lost,
        "win_rate":        perf.win_rate,
        "largest_win":     perf.largest_win,
        "largest_loss":    perf.largest_loss,
        "avg_hold_min":    perf.avg_hold_min,
        "protection_tier": perf.protection_tier,
    }
    if perf.vix_at_open is not None:
        row["vix_at_open"] = perf.vix_at_open
    if perf.market_signal is not None:
        row["market_signal"] = perf.market_signal
    get_client().table("c_daily_performance").upsert(row).execute()


def build_daily_summary(
    perf: DailyPerformance,
    trades: list[dict],
    learnings: Optional[dict],
) -> str:
    sign = "+" if perf.realized_pnl >= 0 else ""
    lines = [
        f"P&L: {sign}${perf.realized_pnl:.2f}  |  "
        f"Trades: {perf.trades_won}W / {perf.trades_lost}L  |  "
        f"Win rate: {perf.win_rate * 100:.0f}%",
        "",
    ]
    winners = [t for t in trades if (t.get("realized_pnl") or 0) > 0]
    losers  = [t for t in trades if (t.get("realized_pnl") or 0) <= 0]
    if winners:
        lines.append("Winners:")
        for t in winners:
            lines.append(f"  {t['ticker']:6}  +${t.get('realized_pnl', 0):.2f}")
    if losers:
        lines.append("Losers:")
        for t in losers:
            lines.append(f"  {t['ticker']:6}   ${t.get('realized_pnl', 0):.2f}")
    if learnings:
        lines += [
            "",
            "Learning Agent:",
            f"  Wrote {learnings.get('learnings_written', 0)} observation(s), "
            f"{learnings.get('params_adjusted', 0)} adjustment(s).",
            f"  {learnings.get('context_for_tomorrow', '')}",
        ]
    return "\n".join(lines)


def _opening_entry_report(trades: list[dict]) -> str:
    """Proof metric for the entry redesign (design/entry-redesign-premarket-open.md): average entry
    price vs the day's open across today's fills. In opening-entry mode every entry is an opening
    auction, so the basis should trend to ~0 (chasing ran ~+1.6%). Returns '' when the flag is off or
    no basis can be computed. Best-effort; never blocks the EOD alert."""
    try:
        from sessions.premarket import _opening_entry_enabled
        if not _opening_entry_enabled():
            return ""
        from core.alpaca import get_day_open
        bases = []
        for t in trades:
            ep = t.get("entry_price")
            if not ep:
                continue
            op = get_day_open(t["ticker"])
            if op:
                bases.append(float(ep) / op - 1.0)
        if not bases:
            return ""
        avg = sum(bases) / len(bases)
        return (f"\n\nEntry basis vs open: {avg * 100:+.2f}% across {len(bases)} fill(s)  "
                f"[target ~0; the old chase ran ~+1.6% above open]")
    except Exception as e:
        return f"\n\n(entry-basis report unavailable: {e})"


def _stuck_line(stuck: list[dict]) -> str:
    names = ", ".join(f"{r['ticker']} (opened {r.get('open_date')})" for r in stuck)
    return f"STILL NOT SOLD from an earlier day, check the broker account: {names}"


def _unsold_report(unsold: list[dict], earlier: list[dict], stuck: Optional[list[dict]] = None) -> str:
    """What the day's total leaves out, and what earlier days have now added. '' when neither applies."""
    lines = []
    if stuck:
        lines.append(_stuck_line(stuck))
    if unsold:
        lines.append(f"NOT SOLD YET (not in the total above): {', '.join(sorted(r['ticker'] for r in unsold))}")
    if earlier:
        total = sum(r.get("realized_pnl") or 0.0 for r in earlier)
        lines.append(f"Sold since an earlier day (not in the total above): "
                     + ", ".join(f"{r['ticker']} ${r.get('realized_pnl') or 0:+.2f} (opened {r.get('open_date')})" for r in earlier)
                     + f"; together ${total:+.2f}")
    return ("\n\n" + "\n".join(lines)) if lines else ""


def _parse_args(argv: list[str]):
    import argparse
    ap = argparse.ArgumentParser(prog="eod.py", description="Strategy C end-of-day session.")
    ap.add_argument("--date", metavar="YYYY-MM-DD", default=None,
                    help="settle this past trading day instead of today (also: EOD_DATE env var)")
    ap.add_argument("--dry-run", action="store_true",
                    help="print what would happen for the day; place and write nothing")
    return ap.parse_args(argv)


def _select_settle_day(cli_date: Optional[str]) -> Optional[date]:
    """Resolve and validate an explicit settle date (argus#1566). None = settle today, unchanged."""
    raw = requested_date(cli_date)
    if raw is None:
        return None
    from core import market_calendar
    try:
        d = parse_settle_date(raw)
        validate_settle_date(
            d,
            is_trading_weekday=is_trading_day,
            market_open_on=lambda x: market_calendar.check_market_day(x).open,
        )
    except SettleDateError as e:
        print(f"[eod] REFUSED: {e}")
        raise SystemExit(2)
    set_settle_day(d)
    print(f"[eod] *** settling {d.isoformat()} as a re-run (explicit date; "
          f"today is {date.today().isoformat()}) ***")
    return d


def _dry_run(session_id: str) -> None:
    """Print what an EOD run would do for the settle day. Reads only: no orders, no writes."""
    from core import alpaca
    from core.position_report import format_report, run_report

    day = settle_day().isoformat()
    print(f"[eod] DRY RUN for {day} (session {session_id}). Nothing will be placed or written.")
    rows = get_open_positions(session_id)
    print(f"[eod] Database: {len(rows)} position(s) open for {day}:")
    for r in rows:
        print(f"        {r['ticker']:6} {r.get('shares')} sh @ {r.get('entry_price')}")
    prev = alpaca.preview_strategy_closes()
    if prev is None:
        print("[eod] Broker: could not read holdings, so the close list cannot be previewed.")
    else:
        print(f"[eod] Broker holds {len(prev['holdings'])} symbol(s): "
              f"{', '.join(f'{k} {v:g}' for k, v in sorted(prev['holdings'].items())) or 'none'}")
        print(f"[eod] Would cancel ALL open broker orders first "
              f"({prev['open_orders'] if prev['open_orders'] >= 0 else 'unknown number of'} open), "
              f"which removes bracket protection from every holding.")
        print(f"[eod] Would submit market closes for ({prev['filter']}): "
              f"{', '.join(prev['would_close']) or 'nothing'}")
        if prev["not_owned"]:
            print(f"[eod] Held but NOT selected (no stratc_ order in the last 2 days): "
                  f"{', '.join(prev['not_owned'])}")
        db_tickers = {r["ticker"] for r in rows}
        extra = sorted(set(prev["would_close"]) - db_tickers)
        if extra:
            print(f"[eod] Would also close holdings with no open row for {day}: {', '.join(extra)}")
        missing = sorted(db_tickers - set(prev["would_close"]))
        if missing:
            print(f"[eod] Open rows the close would NOT touch: {', '.join(missing)} "
                  f"(they stay open until the broker shows a sale).")
        try:
            market_open = alpaca._is_market_open()
        except Exception:
            market_open = None
        if market_open is False:
            print("[eod] Market is closed now: closes would QUEUE for the next open and the "
                  "holdings would sit unprotected until then.")
    print("[eod] " + format_report(run_report()).replace("\n", "\n[eod] "))
    print("[eod] Dry run complete. Nothing was placed and nothing was written.")


def main(argv: Optional[list[str]] = None) -> None:
    args = _parse_args(argv or [])
    from agents.learning_agent import run_learning_agent

    explicit = _select_settle_day(args.date)

    now_et  = datetime.now(_ET)
    # Default path: the weekday and market-day checks are about the clock, exactly as before.
    # An explicit date was validated above against its own weekday and the market calendar.
    check_date = explicit or now_et.date()
    weekday = check_date.strftime("%a").upper()[:3] if explicit else now_et.strftime("%a").upper()[:3]

    if not is_trading_day(weekday):
        print(f"[eod] Not a trading day ({weekday}). Exiting.")
        return

    # argus#865. On a closed day premarket has already recorded the day as `market_closed` under the
    # session id EOD would reuse; closing it again as eod_complete would overwrite that with a day
    # that never happened, and the force-close below would queue market sells for the next open.
    from core import market_calendar
    market_day = market_calendar.check_market_day(check_date)
    if not market_day.open:
        print(f"[eod] Market closed {market_day.day.isoformat()} "
              f"({market_day.reason or 'closed'}, via {market_day.source}). Exiting.")
        return

    # argus#2223. Positions an earlier day could not sell before it ended. Independent of whether today has a session.
    earlier: list[dict] = []
    stuck: list[dict] = []
    if not args.dry_run:
        try:
            earlier, stuck = settle_earlier_positions()
        except Exception as e:
            print(f"[eod] Could not settle earlier positions (continuing): {e}")

    session_id = get_today_session_id()
    if not session_id:
        if stuck:
            send_alert("Strategy C — Positions not sold", _stuck_line(stuck))
        print("[eod] No premarket session today. Exiting.")
        return

    if args.dry_run:
        _dry_run(session_id)
        return

    config = load_agent_config()
    params = load_params()
    tracer = TraceLogger(session_id, session_type="eod")
    print(f"[eod] Session {session_id} — {now_et.strftime('%Y-%m-%d %H:%M ET')}")

    # Reconcile first — catches positions that exited via bracket/trail between last poll and now
    recon = reconcile_positions(session_id)
    tracer.log_decision("orchestrator", "reconcile_complete", detail=recon)
    if recon["exits_synced"] or recon["entry_updated"]:
        print(f"[eod] Reconciled: {recon['entry_updated']} entry fill(s), "
              f"{recon['exits_synced']} exit(s).")

    # argus#1567. Read-only comparison of the broker against the open database rows, taken after
    # the reconcile above (so bracket exits are already synced) and before the force-close. It
    # places nothing and writes nothing to c_positions; it can only tell us about a difference.
    from core.position_report import format_report, run_report
    holdings_report = run_report()
    tracer.log_decision("orchestrator", "broker_reconciliation", detail=holdings_report)
    holdings_text = format_report(holdings_report)
    print(f"[eod] {holdings_text}")

    # Force-close anything still open after reconcile
    n_forced = force_close_positions(session_id)
    tracer.log_decision(
        "orchestrator",
        "forced_close",
        detail={"count": n_forced} if n_forced else {"status": "nothing_open"},
    )
    unsold = get_open_positions(session_id) if n_forced else []
    if n_forced:
        print(f"[eod] Sell orders sent for {n_forced} position(s); {n_forced - len(unsold)} sold.")
    if unsold:
        names = sorted(r["ticker"] for r in unsold)
        tracer.log_decision("orchestrator", "positions_not_sold", detail={"count": len(names), "tickers": names})
        print(f"[eod] NOT SOLD YET: {', '.join(names)}. No profit or loss is recorded for these until the sale fills.")

    # Daily performance
    trades = get_today_trades(session_id)
    perf   = compute_performance(session_id, trades)
    save_performance(perf)
    tracer.log_decision("orchestrator", "performance_saved",
                        detail={"pnl": perf.realized_pnl, "trades": perf.trades_total})

    # Post-session decision quality scoring
    from core.scoring import score_trades
    scoring = score_trades(session_id)
    tracer.log_decision("orchestrator", "trades_scored", detail=scoring)

    # Report outcomes to Provy over its API. There is no direct write to Provy's tables: the old
    # ag_outcomes insert went to Provy's pre-production project and failed on every EOD after the
    # 2026-07-25 database split (see evals/outcomes.py). This run's record is c_positions and
    # c_daily_performance, written above.
    from evals.outcomes import push_trade_outcomes, push_outcome_signals, _NO_TRADE_EXITS
    today_trades = get_today_trades(session_id)
    # Push each closed trade's realized P&L to the Argus Outcome Ledger so the trace-based
    # prediction for that ticker reconciles against the real result.
    # Deliberately NOT pinning session_id. It looks like the safer call and it is not: Argus
    # writes ledger predictions from whichever session judged the ticker, and 45 of 288 rows
    # on production belong to INTRADAY sessions, including 21 of the 29 that have ever
    # settled. `session_id` here is today's PREMARKET session, so pinning it would fail to
    # find precisely the rows that currently reconcile. The server's fallback (most recent
    # unanswered row for the entity) is load-bearing until Argus matches on entity plus
    # business date instead.
    pushed = push_trade_outcomes(today_trades)
    reportable = sum(
        1 for t in today_trades
        if (t.get("exit_reason") or "") not in _NO_TRADE_EXITS and t.get("realized_pnl") is not None
    )
    # Record what was accepted AND what was owed, so a shortfall is visible in the trace
    # rather than only in the ledger weeks later.
    if reportable or pushed:
        tracer.log_decision("orchestrator", "ledger_outcomes_pushed",
                            detail={"count": pushed, "reportable": reportable,
                                    "dropped": reportable - pushed})

    # Report the SESSION's settled risk signals, which the per-trade push above cannot carry.
    # Without this the contract's risk conditions grade from nothing and its P&L conditions grade
    # from the agents' own trace payloads, i.e. from an estimate rather than from what settled.
    # Runs on every EOD including a zero-trade day, where "no drawdown, within limits" is a real
    # result and not an absence of one.
    # argus#2223: with a position still unsold the day has no result yet. Sending the sold part as the day's total would report a figure that is not the day's.
    if unsold:
        tracer.log_decision("orchestrator", "outcome_signals_held", detail={"unsold": len(unsold)})
    else:
        signals_ok = push_outcome_signals(
            session_id, perf.realized_pnl, perf.trades_total, trades=today_trades,
        )
        tracer.log_decision("orchestrator", "outcome_signals_pushed", detail={"accepted": signals_ok})

    # Principal protection check
    # check_protection_status() records its own event internally when a tier fires,
    # so EOD only acts on the returned status — do not re-record it here.
    protection = check_protection_status()
    if protection.tier and protection.tier > 0:
        tracer.log_decision("orchestrator", f"tier_{protection.tier}_triggered",
                            detail={"reason": protection.reason})
        if protection.tier >= 4:
            send_alert(
                f"[ALERT] Strategy C — Protection Tier {protection.tier}",
                f"Action: {protection.action}\nReason: {protection.reason}",
            )

    # Update goals with today's final P&L
    update_goal_progress(perf.realized_pnl)
    record_goal_snapshots(settle_day(), perf.realized_pnl)
    tracer.log_decision("orchestrator", "goals_updated",
                        detail={"pnl": perf.realized_pnl})

    # Learning Agent
    learnings = None
    if config.get("enable_learning_agent", True) and perf.trades_total > 0:
        try:
            learnings = run_learning_agent(tracer, session_id, params)
            tracer.log_decision("orchestrator", "learning_completed",
                                detail={
                                    "learnings_written": learnings.get("learnings_written", 0),
                                    # Rows the database accepted, not the model's own count (#583).
                                    "learnings_confirmed": learnings.get("learnings_confirmed"),
                                    "params_adjusted":   learnings.get("params_adjusted", 0),
                                })
            if learnings.get("params_adjusted", 0) > 0:
                send_alert(
                    "Strategy C — Params Adjusted",
                    f"{learnings['params_adjusted']} param(s) changed.\n"
                    f"{learnings.get('top_finding', '')}",
                )
            if learnings.get("goal_recommended"):
                send_alert("Strategy C — Goal Recommended",
                           "New goal recommendation — review in c_goals.")
        except Exception as e:
            # ⛔ The agent traces as "learner" (learning_agent.py run_tool_loop). This error path
            # used "learning", so every failure emitted an agent name nothing else uses. Once the
            # Learning Agent started failing every run (argus#583), Provy auto-discovered that name
            # as a NEW agent whose only spans are errors. Keep this identical to agent_name= above.
            tracer.log_error("learner", f"Learning Agent failed: {e}")
            print(f"[eod] Learning Agent error (continuing): {e}")
        tracer.flush_cost_breakdown()
    else:
        reason = "no_trades" if perf.trades_total == 0 else "disabled"
        tracer.log_decision("orchestrator", "learning_skipped", detail={"reason": reason})

    # Daily summary alert
    pnl_sign    = "+" if perf.realized_pnl >= 0 else ""
    alert_prefix = "[ALERT] " if perf.protection_tier >= 3 else ""
    subject = (
        f"{alert_prefix}Strategy C — EOD {check_date.strftime('%Y-%m-%d')} "
        f"({pnl_sign}${perf.realized_pnl:.2f})"
    )
    send_alert(subject, build_daily_summary(perf, trades, learnings) + _opening_entry_report(trades)
               + _unsold_report(unsold, earlier, stuck) + "\n\n" + holdings_text)

    # Finalize session
    pnl_sign = "+" if perf.realized_pnl >= 0 else ""
    tracer.close_session(
        terminal_reason="eod_complete",
        trades_executed=perf.trades_total,
        result_summary=f"{perf.trades_total} trade(s), P&L {pnl_sign}${perf.realized_pnl:.2f}",
    )
    tracer.log_decision("orchestrator", "eod_complete",
                        detail={"pnl": perf.realized_pnl, "trades": perf.trades_total})

    # Safety net: judge the day's sessions server-side. Provy grades a session at close, so this
    # catches a close whose background grading was dropped rather than being the primary path.
    # Safe to keep after Provy #730 removed the per-session triggers: it runs hours after the
    # closes it covers, so it cannot race them. Idempotent and best-effort; must not affect EOD.
    try:
        from evals.outcomes import backfill_server_judge
        backfill_server_judge()
    except Exception as e:
        print(f"[eod] server judge backfill error (continuing): {e}")

    # argus#2284: the missed-trade tally. Writes what each of today's screened buys came to. Never affects EOD.
    try:
        from core.safeguards import settle_log
        from core import params as strategy_params
        print(f"[eod] safeguard tally: {settle_log(strategy_params.load_params().trail_pct)} row(s) settled.")
    except Exception as e:
        print(f"[eod] safeguard tally error (continuing): {e}")

    print(f"[eod] Complete. P&L=${pnl_sign}{perf.realized_pnl:.2f}, "
          f"{perf.trades_total} trade(s).")


if __name__ == "__main__":
    import sys
    try:
        main(sys.argv[1:])
    except Exception as e:
        import traceback as _tb
        try:
            from core.alerts import send_alert
            send_alert("Strategy C — EOD Crashed", f"{e}\n\n{_tb.format_exc()[-2000:]}")
        except Exception:
            pass
        raise
