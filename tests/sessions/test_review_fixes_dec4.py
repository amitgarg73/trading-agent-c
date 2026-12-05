"""The 4 December review fixes: the stop is asked for on the shares bought (argus#2271); recording never stops a scan (argus#2272)."""
from unittest.mock import MagicMock, patch

from agents.research_agent import _record_screen
from core.exits import protect_entry, wait_for_entry_qty


def _state(qty, status="canceled"):
    return {"filled_qty": qty, "order_status": status}


def test_a_partly_filled_entry_gets_a_stop_on_what_was_bought():
    with patch("core.alpaca.get_bracket_status", return_value=_state(7)), patch("core.alpaca.submit_trailing_stop", return_value="stop-1") as stop:
        assert protect_entry("o1", "PEP", 20, 0.025) == (7, "stop-1")
    stop.assert_called_once_with("PEP", 7, 0.025)


def test_it_waits_while_the_order_is_still_working():
    with patch("core.alpaca.get_bracket_status", side_effect=[_state(3, "partially_filled"), _state(5)]), patch("core.exits.time.sleep"):
        assert wait_for_entry_qty("o1") == 5


def test_when_the_quantity_cannot_be_known_it_behaves_as_before():
    with patch("core.alpaca.get_bracket_status", side_effect=Exception("broker down")), patch("core.exits.time.sleep"), \
         patch("core.alpaca.submit_trailing_stop", return_value=None) as stop:
        assert protect_entry("o1", "PEP", 20, 0.025) == (20, None)
    stop.assert_called_once_with("PEP", 20, 0.025)


def test_a_refused_stop_is_tried_again():
    with patch("core.alpaca.get_bracket_status", return_value=_state(7)), patch("core.exits.time.sleep"), \
         patch("core.alpaca.submit_trailing_stop", side_effect=[None, "stop-2"]):
        assert protect_entry("o1", "PEP", 20, 0.025) == (7, "stop-2")


def test_a_failing_recorder_never_reaches_the_scan():
    tracer = MagicMock()
    tracer.log_record.side_effect = RuntimeError("telemetry down")
    with patch("core.alpaca.get_market_move_since_open", return_value=-0.5):
        _record_screen(tracer, {"candidates": []}, [{"ticker": "PEP", "baseline_score": 7}], MagicMock())


def test_the_record_holds_the_market_move_and_what_the_paper_rule_would_have_said():
    tracer = MagicMock()
    with patch("core.alpaca.get_market_move_since_open", return_value=-0.5):
        _record_screen(tracer, {"candidates": []}, [{"ticker": "PEP", "baseline_score": 7}], MagicMock())
    out = tracer.log_record.call_args.args[2]
    assert out["market_since_open_pct"] == -0.5 and out["would_skip_market_down_rule"] is True
    assert tracer.entry_scores == {"PEP": 7}


def test_the_record_is_not_counted_as_something_the_agent_was_given():
    from trace.logger import TraceLogger
    tracer = TraceLogger.__new__(TraceLogger)
    with patch.object(TraceLogger, "_write", return_value="span") as write, patch.object(TraceLogger, "_cm_record_tool") as manifest:
        assert tracer.log_record("research", "intraday_screen", {"a": 1}) == "span"
    manifest.assert_not_called()
    assert write.call_args.args[0]["step_type"] == "tool_call"
