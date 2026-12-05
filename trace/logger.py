from __future__ import annotations

import json
import math
import re
import os
import threading
import urllib.request
from datetime import date, datetime
from typing import Any, Optional

import pytz  # noqa: F401 (used downstream by callers)

# OTel imports — required; raises ImportError with a clear message if missing
try:
    from opentelemetry import trace as otel_trace
    from opentelemetry.sdk.trace import TracerProvider, ReadableSpan
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.trace import (NonRecordingSpan, set_span_in_context, Status, StatusCode,
                                     Link, SpanContext, TraceFlags)
    import opentelemetry.context as otel_ctx
except ImportError as _e:  # pragma: no cover
    raise ImportError(
        "opentelemetry-api and opentelemetry-sdk are required. "
        "Run: pip install opentelemetry-api opentelemetry-sdk"
    ) from _e

def _load_env_var(key: str) -> str:
    val = os.environ.get(key, "")
    if not val:
        try:
            from dotenv import load_dotenv as _ld
            _ld()
            val = os.environ.get(key, "")
        except ImportError:
            pass
    return val

_TENANT_ID    = _load_env_var("TENANT_ID")
_WORKFLOW_ID  = _load_env_var("WORKFLOW_ID")
_ARGUS_URL    = _load_env_var("ARGUS_URL").rstrip("/")
_ARGUS_API_KEY = _load_env_var("ARGUS_API_KEY")


def _emit_enabled() -> bool:
    """Whether telemetry may be sent to Provy.

    Requires ARGUS_URL + ARGUS_API_KEY AND an explicit opt-in, so a local or
    agent-driven run never writes to production Provy just because a .env carries
    prod credentials. Opt-in is PROVY_EMIT (truthy). GitHub Actions is treated as
    an automatic opt-in so the scheduled prod workflows keep reporting with no
    extra config. Default off: dev and ad-hoc runs stay silent.
    """
    if not (_ARGUS_URL and _ARGUS_API_KEY):
        return False
    if os.environ.get("PROVY_EMIT", "").strip().lower() in ("1", "true", "yes", "on"):
        return True
    if os.environ.get("GITHUB_ACTIONS", "").strip().lower() == "true":
        return True
    return False


def _record_given_on() -> bool:
    """argus#1507: whether text the caller pre-fetched and handed to a model is ALSO recorded as a tool_call step. Default OFF;
    PROVY_RECORD_GIVEN, truthy, turns it on. A separate switch from the manifest on purpose: the manifest promises to add nothing but
    an attribute, and this adds a step. Read on every call, so one repository variable flips it with no deploy."""
    return os.environ.get("PROVY_RECORD_GIVEN", "").strip().lower() in ("1", "true", "yes", "on")


def _context_on() -> bool:
    """argus#1519: whether decision steps may carry a context manifest. Default OFF; PROVY_CONTEXT_MANIFEST, truthy, turns it on.

    Read on every call, so one repository variable flips it between runs and unsetting it turns it off at the next run, with no deploy.
    Deliberately written out here and not imported from trace/context_manifest.py: with the switch off nothing of the new module runs.
    """
    try:
        return os.environ.get("PROVY_CONTEXT_MANIFEST", "").strip().lower() in ("1", "true", "yes", "on")
    except Exception:
        return False


# Token cost per million tokens (Anthropic published pricing).
# ⛔ THESE ARE LIST PRICES, NOT GUESSES. Haiku 4.5 was priced here at 0.80/4.00 for months, which
# understated every Haiku agent by 25%; the published rate is 1.00/5.00. Cache read is 0.1x input and
# cache write 1.25x input, so those are derived, not independently chosen.
# A model that runs but is missing from this table is reported UNPRICED rather than silently charged
# at some other model's rate — see _build_cost_breakdown.
_COST_PER_MTOK: dict[str, dict[str, float]] = {
    "claude-haiku-4-5-20251001": {"input": 1.00, "output":  5.00, "cache_read": 0.10, "cache_write": 1.25},
    "claude-haiku-4-5":          {"input": 1.00, "output":  5.00, "cache_read": 0.10, "cache_write": 1.25},
    "claude-sonnet-4-6":         {"input": 3.00, "output": 15.00, "cache_read": 0.30, "cache_write": 3.75},
    "claude-sonnet-5":           {"input": 3.00, "output": 15.00, "cache_read": 0.30, "cache_write": 3.75},
}


def _is_priced(model: Optional[str]) -> bool:
    """True when we can price this model from published rates rather than assuming one."""
    return bool(model) and model in _COST_PER_MTOK


def _estimate_cost(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    rates = _COST_PER_MTOK.get(model, {"input": 3.00, "output": 15.00, "cache_read": 0.30, "cache_write": 3.75})
    return (
        input_tokens       * rates["input"]       +
        output_tokens      * rates["output"]       +
        cache_read_tokens  * rates["cache_read"]   +
        cache_write_tokens * rates["cache_write"]
    ) / 1_000_000


def _usage_fields(usage: Any) -> tuple[int, int, int, int]:
    """Read (input, output, cache_read, cache_write) off an Anthropic usage object or a plain dict.

    ⛔ CACHE TOKENS ARE NOT PART OF `input_tokens`. Anthropic reports cache reads and cache writes as
    their own counters, so anything that prices or reports a call from input/output alone is missing
    them entirely -- and a cached call is where the difference is largest.

    This lives in one place because it is read twice: once for the per-agent cost breakdown and once
    for the span itself. It used to exist only inside log_tokens, which is why the span never carried
    the two cache figures even though the caller had them in hand (argus#791).
    """
    if hasattr(usage, "input_tokens"):
        return (
            usage.input_tokens,
            usage.output_tokens,
            getattr(usage, "cache_read_input_tokens",     0) or 0,
            getattr(usage, "cache_creation_input_tokens", 0) or 0,
        )
    return (
        usage.get("input_tokens",  0) or 0,
        usage.get("output_tokens", 0) or 0,
        usage.get("cache_read_input_tokens",     0) or 0,
        usage.get("cache_creation_input_tokens", 0) or 0,
    )


def _ingest_post(path: str, payload: dict) -> bool:
    """POST to Argus ingest API. Non-fatal on any error.

    Returns True only if the request was actually accepted. Callers that merely
    emit telemetry can keep ignoring this; callers that report a business outcome
    must not, because a dropped outcome is a fact the fleet loses silently.
    """
    if not _emit_enabled():
        return False
    return _ingest_post_raw(path, json.dumps(payload).encode())


def _ingest_post_raw(path: str, data: bytes) -> bool:
    """POST with pre-encoded bytes. Non-fatal on any error. True if accepted.

    This used to swallow every exception and return nothing, so a caller counting
    its own loop iterations reported deliveries it never made. The retired
    argusobs host still answers 200, so a stale ARGUS_URL fails this way too:
    quietly, and looking exactly like success.
    """
    if not _emit_enabled():
        return False
    try:
        req = urllib.request.Request(
            f"{_ARGUS_URL}{path}",
            data=data,
            headers={"Content-Type": "application/json", "x-argus-key": _ARGUS_API_KEY},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300
    except Exception as e:
        print(f"[argus] POST {path} failed: {e}")
        return False


def _ingest_patch(path: str, payload: dict) -> None:
    """Fire-and-forget PATCH to Argus ingest API. Non-fatal on any error."""
    if not _emit_enabled():
        return
    try:
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            f"{_ARGUS_URL}{path}",
            data=data,
            headers={"Content-Type": "application/json", "x-argus-key": _ARGUS_API_KEY},
            method="PATCH",
        )
        urllib.request.urlopen(req, timeout=10)
    except Exception:
        pass


def _ingest_get(path: str, params: dict) -> dict:
    """GET from Argus ingest API. Returns parsed JSON or {} on any error."""
    if not _emit_enabled():
        return {}
    try:
        from urllib.parse import urlencode
        url = f"{_ARGUS_URL}{path}?{urlencode(params)}" if params else f"{_ARGUS_URL}{path}"
        req = urllib.request.Request(
            url,
            headers={"x-argus-key": _ARGUS_API_KEY},
            method="GET",
        )
        resp = urllib.request.urlopen(req, timeout=10)
        return json.loads(resp.read().decode())
    except Exception:
        return {}


# ⛔ THE BOUND ON A MESSAGE OR DECISION STEP'S RECORDED INPUT (argus#1478). Provy's judge shows at most this much of one step's given inputs
# (web/lib/judge-context.ts MAX_GIVEN_ITEM_CHARS, kept equal on purpose: a larger bound here would only be cut by Provy at a place that
# is not ours to choose). The old clip was a bare `[:4000]` on the JSON string, which cuts mid-token: the result is not JSON, Provy can only
# keep it as an unreadable string, and a shortlist's tail vanished without a word.
GIVEN_INPUT_MAX_CHARS = 2_000


def _finite(value: Any) -> Any:
    """Copy of `value` with every NaN and Infinity replaced by None (JSON null).

    json.dumps writes the bare words NaN and Infinity, which are not JSON; Provy can only keep such a string unparsed. A non-finite number
    is "no usable number", and null says exactly that. Tuples become lists, as json does.
    """
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {k: _finite(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(v) for v in value]
    return value


def _dumps(value: Any) -> str:
    return json.dumps(_finite(value), default=str, allow_nan=False)


def _bounded_input(value: Any, limit: int = GIVEN_INPUT_MAX_CHARS) -> str:
    """JSON for a step's recorded input, never longer than `limit` and always parseable.

    Fits as is: returned untouched. Too long and it is a dict (or a list, wrapped as {"items": [...]}): the longest list is shortened from
    the TAIL, because a list handed to a step is ranked best first and the head is what it mostly used, and `not_recorded` says how many
    items of which key were left off, so a reader never mistakes a short list for a complete one. Nothing to shorten: a valid object
    {"truncated": true, "text": <the start of the JSON>}. This is for steps that RECORD what they were given. A tool call keeps its own
    4,000-character clip, which is unchanged.
    """
    out = _dumps(value)
    if len(out) <= limit:
        return out
    if isinstance(value, list):
        value = {"items": value}
    if isinstance(value, dict):
        work = dict(value)
        dropped: dict[str, int] = {}
        keys = sorted((k for k, v in work.items() if isinstance(v, list) and v), key=lambda k: len(_dumps(work[k])), reverse=True)
        for k in keys:
            items = work[k]
            lo, hi = 0, len(items)                       # the most items of this list that still fit
            while lo < hi:
                mid = (lo + hi + 1) // 2
                cand = {**work, k: items[:mid], "not_recorded": {**dropped, k: len(items) - mid}}
                if len(_dumps(cand)) <= limit:
                    lo = mid
                else:
                    hi = mid - 1
            work[k] = items[:lo]
            dropped[k] = len(items) - lo
            cand = {**work, "not_recorded": dropped}
            if len(_dumps(cand)) <= limit:
                return _dumps(cand)
    text = out
    wrapped = _dumps({"truncated": True, "text": text})
    while len(wrapped) > limit and text:
        text = text[: max(0, len(text) - (len(wrapped) - limit) - 1)]
        wrapped = _dumps({"truncated": True, "text": text})
    return wrapped


# 1-5 uppercase letters, matching TICKER_SUFFIX in lib/agent-identity.ts (#668).
_VARIANT_SUFFIX = re.compile(r"^[A-Z]{1,5}$")


class TraceLogger:
    """
    Writes structured trace rows to the Argus ingest API (ag_traces, ag_sessions).

    Usage:
        tracer = TraceLogger(session_id)
        span_id = tracer.start_agent_span("market")
        tracer.log_tool_call("market", "get_vix", {}, result, latency_ms=220)
        tracer.log_agent_message("market", reasoning, "go", tokens_input=400, tokens_output=80)
        tracer.close_session("converged", trades_proposed=3, trades_approved=2, trades_executed=2)
    """

    def __init__(
        self,
        session_id: str,
        workflow_id: Optional[str] = None,
        session_type: Optional[str] = None,
        parent_session_id: Optional[str] = None,
        is_simulated: bool = False,
    ):
        self.session_id = session_id
        self._workflow_id = workflow_id or _WORKFLOW_ID or None
        self._session_type = session_type
        self._parent_session_id = parent_session_id
        self._sequence = 0
        self._tokens: dict[str, dict[str, int]] = {}
        # The model each agent's tokens were actually served by, recorded at the call site.
        # ⛔ NEVER infer this from the agent's name. It used to be guessed from a hardcoded
        # {"orchestrator", "learner"} set, which billed the research agent's Sonnet calls at Haiku
        # rates for months because research is not in that set (argus#612).
        self._models: dict[str, str] = {}
        self._pending_trades: list = []
        self._started_at = datetime.utcnow()

        # The agent's own record of this run, in its own database, written before any telemetry
        # leaves the process. Synchronous and allowed to raise: if the agent cannot remember that
        # it started a run, it must not go on to place trades it will later fail to recognise.
        # The ingest POST below is the opposite -- fire-and-forget, because a dropped trace costs
        # a dashboard row, not a position. Control flow reads this record and never reads Provy.
        from core import run_state
        run_state.open_run(
            session_id,
            session_type or "premarket",
            parent_run_id=parent_session_id,
            workflow_id=self._workflow_id,
            is_simulated=is_simulated,
        )

        # OTel setup — each TraceLogger gets its own provider so session spans
        # don't bleed across concurrent sessions.
        from trace.otel_exporter import ArgusExporter
        self._otel_provider = TracerProvider()
        if _emit_enabled():
            self._otel_provider.add_span_processor(
                SimpleSpanProcessor(ArgusExporter(api_key=_ARGUS_API_KEY, endpoint=_ARGUS_URL))
            )
        self._tracer = self._otel_provider.get_tracer("trading-agent-c")

        # Session root span — all agent spans are children of this
        self._session_span = self._tracer.start_span(
            f"session:{session_type or 'premarket'}",
            attributes={"argus.session": "true", "argus.session_id": session_id},
        )
        self._session_ctx = set_span_in_context(self._session_span)

        # Map agent name → its OTel span (kept open until close_session)
        self._agent_otel_spans: dict[str, Any] = {}
        # Newest span id per agent BASE, so a downstream call site can declare what it read
        # (argus#1009). Written in _write; read via last_span_for().
        self._last_span_by_agent: dict[str, str] = {}
        # argus#1519: what each agent has read since its last decision step. Built lazily, and only when the switch is on.
        self._cm_rec: Any = None
        self._cm_lock = threading.Lock()

        # Open session via ingest API — fire-and-forget; traces can flow immediately
        self._open_thread = threading.Thread(target=self._open_session, daemon=True)
        self._open_thread.start()

    def set_pending_trades(self, trades: list) -> None:
        self._pending_trades = trades

    # ── Public API ─────────────────────────────────────────────────────────────

    def _base(self, agent: str) -> str:
        """`research_GILD` -> `research`. Mirrors lib/agent-identity.ts on the server.

        ⛔ THE PARENT LOOKUP USED THE EXACT NAME AND SILENTLY FELL BACK TO THE SESSION ROOT.
        Only `research` ever gets a span; every `research_*` step missed and was parented to the
        session, so the fan-out arrived flat. Measured: 24 of 26 spans in one session.

        ⛔ agent.split("_")[0] IS NOT THIS RULE. It folds `market_shadow` into `market`, and
        market_shadow is a real second agent on this fleet with 104 spans of its own.
        """
        parts = agent.split("_")
        if len(parts) < 2:
            return agent
        return "_".join(parts[:-1]) if _VARIANT_SUFFIX.match(parts[-1]) else agent

    def end_agent_span(self, agent: str) -> None:
        """End this agent's span now that its work is done.

        ⛔ WITHOUT THIS, A SPAN REPORTS THE SESSION'S REMAINING TIME, NOT ITS OWN WORK. close_session
        swept every open span at the end, so `agent:risk` claimed 377s for 9.5s of work and
        `agent:research` claimed the whole session twice over. Measured across 8 sessions: 82-377s
        claimed against 9-23s actual.

        Idempotent and forgiving: ending twice, or ending an agent that never started, is a no-op,
        because a tracer must never be the reason a run fails.
        """
        # ⛔ ENDED, NOT REMOVED. Popping it made `get_agent_span` return None afterwards, which
        # four existing tests read as "no span was ever started" — they assert that a span EXISTS
        # for the agent, which is a fair thing to assert and is still true once it has ended.
        # Ending an already-ended OTel span is a no-op, so close_session's sweep stays harmless.
        span = (self._agent_otel_spans.get(self._base(agent))
                or self._agent_otel_spans.get(agent))
        if span is None:
            return
        try:
            span.end()
        except Exception:
            pass

    def start_agent_span(self, agent: str) -> str:
        """Create an OTel child span for this agent under the session root."""
        span = self._tracer.start_span(
            f"agent:{agent}",
            context=self._session_ctx,
            attributes={"argus.session_id": self.session_id, "argus.agent": agent},
        )
        self._agent_otel_spans[self._base(agent)] = span
        sc = span.get_span_context()
        return format(sc.span_id, "016x") if sc else agent

    def get_agent_span(self, agent: str) -> Optional[str]:
        span = (self._agent_otel_spans.get(self._base(agent))
                or self._agent_otel_spans.get(agent))
        if not span:
            return None
        sc = span.get_span_context()
        return format(sc.span_id, "016x") if sc else None

    def log_record(self, agent: str, name: str, data: dict) -> str:
        """A note of what the code knew, as a tool_call step (argus#2272). It is NOT counted as something the agent was given, so it never
        enters a context manifest: no model read it."""
        return self._write({
            "step_type": "tool_call", "agent": agent, "tool_name": name, "tool_input": {"record_only": True},
            "tool_output": data, "entity_id": None, "latency_ms": 0, "model": None, "outcome": None,
        })

    def log_tool_call(
        self,
        agent: str,
        tool_name: str,
        tool_input: dict,
        tool_output: Any,
        entity_id: Optional[str] = None,
        latency_ms: int = 0,
        model: Optional[str] = None,
        outcome: Optional[str] = None,
    ) -> str:
        """Log a tool call.

        `outcome` names what the call DID, in the caller's own words ("filled", "rejected"), for
        tool calls that succeed or fail in more than one way. It reaches the outcome column, so it
        can be grouped and filtered; a value buried in `tool_output` cannot be. Provy honours it as
        of argus#679 — before that the OTLP gateway derived outcome from span status alone and
        stored every non-error step as "success". Optional, and omitting it is unchanged behaviour.
        """
        if _context_on():
            self._cm_record_tool(agent, tool_name, tool_output, tool_input)
        return self._write({
            "step_type":   "tool_call",
            "agent":       agent,
            "tool_name":   tool_name,
            "tool_input":  tool_input,
            "tool_output": tool_output if isinstance(tool_output, dict) else {"value": tool_output},
            "entity_id":   entity_id,
            "latency_ms":  latency_ms,
            "model":       model,
            "outcome":     outcome,
        })

    def log_agent_message(
        self,
        agent: str,
        reasoning: str,
        outcome: str,
        entity_id: Optional[str] = None,
        tokens_input: int = 0,
        tokens_output: int = 0,
        model: Optional[str] = None,
        latency_ms: int = 0,
        payload: Optional[dict] = None,
        claim: Optional[dict] = None,
        usage: Any = None,
        inputs: Optional[list] = None,
        tool_input: Optional[dict] = None,
        context: Optional[dict] = None,
    ) -> str:
        """Log an agent's message.

        `context` is a ready-made context manifest (argus#1519). Callers rarely pass one: with PROVY_CONTEXT_MANIFEST on, a step that
        ran a model gets its manifest built here from what this logger already saw (the agent's reads, the `inputs` it declared, the
        instruction constant). Ignored, and never built, with the switch off.

        `tool_input` is the values this step was GIVEN and did not fetch with a tool call: a shortlist an earlier stage computed in code,
        a setting it read. Provy's quality judge shows them as grounding for a value this step repeats (argus#1478).

        ⛔ WHAT THE STEP WAS GIVEN, NEVER WHAT IT PRODUCED. The judge reads this field and nothing else of a message step as evidence. A
        result recorded here would ground itself, so the step's own numbers go in `payload` and its claim in `claim`. Bounded to
        GIVEN_INPUT_MAX_CHARS: a longer list loses trailing items and records how many (`not_recorded`) instead of being cut mid-string.

        `inputs` names the span ids whose OUTPUT this step consumed — use `last_span_for(agent)` to
        get one. It is a DATA dependency, not the call tree: risk does not run inside research, it
        reads what research produced. Declaring it is what lets Provy say a later failure was caused
        by an earlier one rather than merely following it (argus#1009).

        `usage` is the raw Anthropic usage object. Pass it instead of tokens_input/tokens_output and
        the span also carries the two CACHE counters, which are separate from input_tokens and were
        previously computed for the cost breakdown and then thrown away at span grain (argus#791).
        The explicit token arguments still work and are what every pre-existing caller uses.

        `payload` carries STRUCTURED scalars alongside the prose, emitted as argus.payload.<key>.

        ⛔ A NUMBER INSIDE `reasoning` IS INVISIBLE TO PROVY. The reasoning is one text blob, so
        anything stated only in there cannot be read as a signal, bound to a contract condition, or
        compared with what settled. The orchestrator computed `total_estimated_profit` for months and
        Provy never saw it: the trace registry held `entry_price` but not the estimate, so Provy fell
        back to forecasting from judge scores instead of using the agent's own number (argus#601).

        If a value is meant to be graded or compared, it goes here, not only in the prose.

        `claim` is this step's FORWARD CLAIM: {"signal", "value", "confidence"?, "entity_id"?}, or a
        list of those. It says what we expect a key to settle at, BEFORE the answer exists.

        ⛔ A CLAIM IS NOT A PAYLOAD KEY, AND PUTTING IT IN `payload` DOES NOT WORK (argus#751).
        Provy keeps the LAST value it sees for a key across the whole session. That is correct for a
        reading, because a close step supersedes earlier partials, and it destroys a claim: the risk
        agent reports realized_pnl 0 during the run, EOD reports the settled figure under the same
        key, and Provy stores the settled figure as what risk claimed. On prod every non-zero
        "claimed" value is a byte-for-byte copy of what actually settled. A claim goes in its own
        field, which nothing else writes, so nothing can overwrite it.

        ⛔ `signal` MUST NAME THE KEY THE OUTCOME SETTLES UNDER, or the two sides never meet. Our
        contract's leading condition is realized_pnl > 0, so a forward claim about this entry's
        profit is signal="realized_pnl", not signal="estimated_profit".
        """
        cache_read = cache_write = 0
        if usage is not None:
            tokens_input, tokens_output, cache_read, cache_write = _usage_fields(usage)

        if _context_on():
            context = self._cm_message_manifest(agent, inputs, bool(model) or usage is not None, context)
        return self._write({
            "context":            context,
            "inputs":             inputs,
            "step_type":          "agent_message",
            "agent":              agent,
            "agent_reasoning":    reasoning,
            "outcome":            outcome,
            "entity_id":          entity_id,
            "tokens_input":       tokens_input,
            "tokens_output":      tokens_output,
            "cache_read_tokens":  cache_read,
            "cache_write_tokens": cache_write,
            "latency_ms":         latency_ms,
            "model":              model,
            "payload":            payload,
            "claim":              claim,
            "tool_input":         tool_input,
        })

    def log_decision(
        self,
        agent: str,
        outcome: str,
        detail: Optional[dict] = None,
        latency_ms: int = 0,
        model: Optional[str] = None,
        inputs: Optional[list] = None,
        tool_input: Optional[dict] = None,
        context: Optional[dict] = None,
    ) -> str:
        """`inputs`: span ids whose output this decision consumed. `tool_input`: the values it was given. See log_agent_message.
        `context`: a ready-made manifest (argus#1519), written only with PROVY_CONTEXT_MANIFEST on; a decision never builds its own."""
        return self._write({
            "context":     context,
            "inputs":      inputs,
            "step_type":   "decision",
            "agent":       agent,
            "outcome":     outcome,
            "tool_output": detail,
            "tool_input":  tool_input,
            "latency_ms":  latency_ms,
            "model":       model,
        })

    def log_skip(
        self,
        agent: str,
        reason: str,
        skip_type: str = "design",
        entity_id: Optional[str] = None,
        detail: Optional[dict] = None,
    ) -> str:
        """Log a step that deliberately did not run.

        `entity_id` names the work item the skip belongs to (a ticker), so a skipped entry settles at
        the same grain as a submitted one (argus#865). `detail` adds structured scalars to the payload;
        it can never overwrite `reason` or `skip_type`.
        """
        payload = {**(detail or {}), "reason": reason, "skip_type": skip_type}
        return self._write({
            "step_type": "skip",
            "agent":     agent,
            "outcome":   "skipped",
            "entity_id": entity_id,
            "payload":   payload,
        })

    def log_error(
        self,
        agent: str,
        error_message: str,
        entity_id: Optional[str] = None,
    ) -> str:
        return self._write({
            "step_type": "error",
            "agent":     agent,
            "error":     error_message,
            "entity_id": entity_id,
            "outcome":   "error",
        })

    def log_tokens(self, agent: str, usage: Any, model: str) -> None:
        """Accumulate token usage for an agent, recording the model that served it.

        `model` is REQUIRED on purpose. It was previously inferred from the agent's name at
        breakdown time, so an agent whose name was not in a hardcoded set was billed at the wrong
        model's rates no matter what it actually ran (argus#612). Pass the served model
        (`response.model`), not the requested one, so a server-side substitution is visible.
        """
        inp, out, cr, cw = _usage_fields(usage)

        if agent not in self._tokens:
            self._tokens[agent] = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}
        if model:
            prior = self._models.get(agent)
            if prior and prior != model:
                # An agent that changed model mid-session cannot be priced as one model. Keep the
                # first and say so rather than silently repricing everything at the last one seen.
                print(f"[trace] {agent} served by {model} after {prior}; pricing at {prior}")
            else:
                self._models[agent] = model
        self._tokens[agent]["input"]       += inp
        self._tokens[agent]["output"]      += out
        self._tokens[agent]["cache_read"]  += cr
        self._tokens[agent]["cache_write"] += cw

    def ingest_otel_span(self, span: dict) -> None:
        """Forward an OTel span from the TypeScript News Analyst to the Argus OTLP gateway.
        The span must already carry argus.session_id as an attribute."""
        # Attach session_id if the span doesn't already have it
        attrs = span.get("attributes") or []
        has_session = any(a.get("key") == "argus.session_id" for a in attrs)
        if not has_session:
            attrs = list(attrs) + [{"key": "argus.session_id", "value": {"stringValue": self.session_id}}]
            span = {**span, "attributes": attrs}

        payload = json.dumps({"resourceSpans": [{"scopeSpans": [{"spans": [span]}]}]}).encode()
        _ingest_post_raw("/api/otlp/v1/traces", payload)

    def _build_cost_breakdown(self) -> tuple[dict[str, Any], float]:
        """The one place a per-agent cost breakdown is built.

        ⛔ THIS USED TO EXIST TWICE, in flush_cost_breakdown and close_session, character for
        character. Both guessed the model from the agent's name and both were wrong in the same way;
        fixing one would have left the other reporting the old number on the other code path.

        An agent whose served model is not in the rate table is reported with `unpriced: true` and a
        zero cost, so it shows up as missing rather than being charged at some other model's rate.
        """
        agent_costs: dict[str, Any] = {}
        for agent, v in self._tokens.items():
            model  = self._models.get(agent)
            priced = _is_priced(model)
            cost   = _estimate_cost(
                model or "",
                v["input"],
                v["output"],
                v.get("cache_read",  0),
                v.get("cache_write", 0),
            ) if priced else 0.0
            if not priced:
                print(f"[trace] {agent}: no published rate for {model!r}; reporting unpriced")
            entry: dict[str, Any] = {
                "model":       model,
                "input":       v["input"],
                "output":      v["output"],
                "cache_read":  v.get("cache_read",  0),
                "cache_write": v.get("cache_write", 0),
                "cost_usd":    round(cost, 6),
            }
            if not priced:
                entry["unpriced"] = True
            agent_costs[agent] = entry
        return agent_costs, sum(a["cost_usd"] for a in agent_costs.values())

    def flush_cost_breakdown(self) -> None:
        """Persist accumulated cost mid-session via ingest PATCH. Ensures cost is captured if process is killed."""
        if not self._tokens:
            return
        agent_costs, total_cost = self._build_cost_breakdown()
        _ingest_patch("/api/ingest/session", {
            "session_id":    self.session_id,
            "total_cost_usd": round(total_cost, 6),
            "cost_breakdown": agent_costs,
        })

    def close_session(
        self,
        terminal_reason: str,
        agents_invoked: Optional[list[str]] = None,
        loop_iterations: int = 1,
        trades_proposed: int = 0,
        trades_approved: int = 0,
        trades_executed: int = 0,
        risk_rejections: int = 0,
        retry_triggered: bool = False,
        result_summary: Optional[str] = None,
    ) -> None:
        """Close session via ingest API — triggers embeddings + diagnosis inline."""
        completed_at = datetime.utcnow()
        latency_ms   = int((completed_at - self._started_at).total_seconds() * 1000)

        metadata: dict[str, Any] = {
            "date":             date.today().isoformat(),
            "total_steps":      self._sequence,
            "trades_proposed":  trades_proposed,
            "trades_approved":  trades_approved,
            "trades_executed":  trades_executed,
            "risk_rejections":  risk_rejections,
            "retry_triggered":  retry_triggered,
            "total_latency_ms": latency_ms,
        }
        if self._pending_trades:
            metadata["pending_trades"] = self._pending_trades

        # Close the agent's own record first. Premarket's concurrency guard reads this to tell a
        # finished run from one still in flight, and the watchdog reads pending_trades from it to
        # place entries deferred past the opening bell. Both must survive Provy being unreachable.
        from core import run_state
        run_state.close_run(
            self.session_id,
            terminal_reason,
            result_summary=result_summary,
            trades_proposed=trades_proposed,
            trades_approved=trades_approved,
            trades_executed=trades_executed,
            risk_rejections=risk_rejections,
            agents_invoked=agents_invoked,
            loop_iterations=loop_iterations,
            retry_triggered=retry_triggered,
            total_steps=self._sequence,
        )
        if self._pending_trades:
            run_state.set_pending_trades(self.session_id, self._pending_trades)

        body: dict[str, Any] = {
            "session_id":     self.session_id,
            "terminal_reason": terminal_reason,
            "metadata":       metadata,
        }
        if result_summary:
            body["result_summary"] = result_summary

        if self._tokens:
            agent_costs, total_cost = self._build_cost_breakdown()
            total_input  = sum(v["input"]    for v in self._tokens.values())
            total_output = sum(v["output"]   for v in self._tokens.values())
            body.update({
                "total_tokens_in":  total_input,
                "total_tokens_out": total_output,
                "total_cost_usd":   round(total_cost, 6),
            })
            metadata.update({
                "agents_invoked":   agents_invoked or list(self._tokens.keys()),
                "loop_iterations":  loop_iterations,
                "total_tool_calls": self._count_tool_calls(),
                "cost_breakdown":   agent_costs,
            })

        # Anything end_agent_span() did not close. ⛔ A BACKSTOP, NOT THE MECHANISM:
        # a span still open here reports the session's remaining time, not its own work.
        for span in self._agent_otel_spans.values():
            try: span.end()
            except Exception: pass
        try: self._session_span.end()
        except Exception: pass

        # Force-flush the OTel provider so all spans ship before the process exits
        self._otel_provider.force_flush(timeout_millis=8000)

        # Synchronous — waits for ingest close to fire diagnosis + embeddings
        _ingest_post("/api/ingest/session/close", body)

    # ── Private ────────────────────────────────────────────────────────────────

    def _open_session(self) -> None:
        """POST to ingest session/open. Runs as daemon thread — client already holds session_id."""
        _ingest_post("/api/ingest/session/open", {
            "session_id":       self.session_id,
            "session_type":     self._session_type or "premarket",
            "parent_session_id": self._parent_session_id,
            "started_at":       self._started_at.isoformat(),
            "metadata":         {"date": date.today().isoformat()},
        })

    def _write(self, fields: dict) -> str:
        """Create an OTel span for this trace step and export it via ArgusExporter."""
        self._sequence += 1
        agent     = fields.get("agent", "orchestrator")
        step_type = fields.get("step_type", "tool_call")

        entity_id = fields.get("entity_id")
        if entity_id is None and "_" in agent and agent.split("_", 1)[0] == "research":
            entity_id = agent.split("_", 1)[1].upper()

        tokens_input  = fields.get("tokens_input",  0)
        tokens_output = fields.get("tokens_output", 0)
        cache_read    = fields.get("cache_read_tokens",  0) or 0
        cache_write   = fields.get("cache_write_tokens", 0) or 0
        model         = fields.get("model")
        cost_usd: Optional[float] = None
        served = model or self._models.get(agent)
        if (tokens_input or tokens_output) and _is_priced(served):
            cost_usd = round(_estimate_cost(
                served or "",
                tokens_input,
                tokens_output,
                cache_read,
                cache_write,
            ), 8)

        # Parent context: use agent span if it exists, else fall back to session root
        # By BASE name: research_GILD's parent is research's span (#668).
        parent_span = (self._agent_otel_spans.get(self._base(agent))
                       or self._agent_otel_spans.get(agent))
        parent_ctx  = set_span_in_context(parent_span) if parent_span else self._session_ctx

        # Build OTel span attributes — these are mapped by the OTLP normalizer
        attrs: dict[str, Any] = {
            "argus.session_id": self.session_id,
            "argus.agent":      agent,
            "argus.step_type":  step_type,
            "argus.sequence":   self._sequence,
        }
        if fields.get("tool_name")  is not None: attrs["argus.tool_name"]      = fields["tool_name"]
        if fields.get("outcome")    is not None: attrs["argus.outcome"]         = str(fields["outcome"])
        if fields.get("error")      is not None: attrs["argus.error"]           = str(fields["error"])
        if fields.get("latency_ms") is not None: attrs["argus.latency_ms"]      = int(fields["latency_ms"])
        if tokens_input:                          attrs["llm.token_count.input"]  = tokens_input
        if tokens_output:                         attrs["llm.token_count.output"] = tokens_output
        # Provy lifts these into their own columns, so they survive trace-body offload to R2.
        # Sent only when non-zero: a real 0 and "this step was not an LLM call" are different, and
        # the column is nullable so that difference is worth preserving.
        if cache_read:                            attrs["argus.cache_read_tokens"]  = cache_read
        if cache_write:                           attrs["argus.cache_write_tokens"] = cache_write
        if model:                                 attrs["argus.model"]            = model
        # What this step ran with (argus#1735): the hash of the agent's system prompt, or the commit for a step of plain code. A tool call has no instructions.
        if step_type in ("agent_message", "decision"):
            # ⛔ A LABEL NEVER BREAKS A STEP. This sits between a live order and its position record on the intraday path, so anything raising here is swallowed.
            try:
                from trace.versions import code_version, version_for
                # A step that ran a model is labelled with its prompt. A step of plain code ran no prompt, so it is labelled with the commit instead: the intraday
                # entry summary belongs to `orchestrator` but is code, and giving it the synthesis prompt's hash would claim instructions it never ran.
                _ran_model = bool(model or tokens_input or tokens_output)
                _pv = fields.get("prompt_version") or (version_for(agent, self._base(agent)) if _ran_model else code_version())
                if _pv:                           attrs["argus.prompt_version"]   = _pv
            except Exception:
                pass
        if cost_usd is not None:                  attrs["argus.cost_usd"]         = cost_usd
        if entity_id is not None:                 attrs["argus.entity_id"]        = entity_id

        # Payload fields serialised as JSON strings (OTLP attributes are scalars)
        if fields.get("agent_reasoning") is not None:
            attrs["argus.agent_reasoning"] = str(fields["agent_reasoning"])[:4000]
        if fields.get("tool_input") is not None:
            # A step that RECORDS what it was given gets a bound that keeps the JSON readable (argus#1478); a tool call keeps its clip.
            attrs["argus.tool_input"]  = (_bounded_input(fields["tool_input"]) if step_type in ("agent_message", "decision")
                                          else json.dumps(fields["tool_input"], default=str)[:4000])
        if fields.get("tool_output") is not None:
            attrs["argus.tool_output"] = json.dumps(
                fields["tool_output"] if isinstance(fields["tool_output"], dict) else {"value": fields["tool_output"]},
                default=str,
            )[:4000]
        if fields.get("payload") is not None:
            for k, v in fields["payload"].items():
                attrs[f"argus.payload.{k}"] = json.dumps(v, default=str) if not isinstance(v, (str, int, float, bool)) else v
        # The forward claim, as its own attribute (argus#747). Provy lifts this out of the span into
        # a column at ingest, so it survives trace-body offload and cannot be overwritten by a later
        # reading of the same key.
        if fields.get("claim") is not None:
            attrs["argus.claim"] = json.dumps(fields["claim"], default=str)
        # argus#1519: the context manifest, as one JSON attribute. The OTLP gateway reads `provy.context` and, as the legacy spelling,
        # `argus.context` (web/lib/otel-normalize.ts), validates and bounds it, and stores it in the span's `context` column. This is the
        # door this fleet really uses, so it is the one key that lands; a `provy_context` key in the body would not reach the column.
        # Written only with the switch on, and a manifest that cannot be serialised is left off: the step is written either way.
        if fields.get("context") is not None and _context_on():
            try:
                attrs["argus.context"] = json.dumps(fields["context"], separators=(",", ":"), default=str, allow_nan=False)
            except Exception:
                pass

        # ⛔ INPUT EDGES ARE LINKS, NOT A SECOND PARENT (argus#1009). The parent above is the CALL
        # TREE and is deliberately this agent's own base span (#668) — which is why, measured across
        # 8,337 production spans and 256 sessions, this fleet has produced ZERO edges between two
        # different agents. Every cross-agent-looking edge was `research -> research_<TICKER>`, one
        # agent fanning out per work item.
        #
        # ⛔ AND THE LOGGER DOES NOT GUESS THEM. It links only what a CALL SITE declares via
        # `inputs=`. Inferring "the previous agent in the roster" here would recreate exactly the
        # positional reasoning Provy has twice had to delete: once when every agent in a session was
        # charged with one agent's incident, an orchestrator showing an 87% incident rate having
        # caused none of them. A step that declares nothing links nothing.
        links = None
        declared = fields.get("inputs")
        if declared:
            ids = [i for i in declared if isinstance(i, str) and len(i) == 16]
            if ids and self._session_ctx is not None:
                _trace_id = otel_trace.get_current_span(self._session_ctx).get_span_context().trace_id
                if _trace_id:
                    links = [
                        Link(SpanContext(trace_id=_trace_id, span_id=int(i, 16),
                                         is_remote=False, trace_flags=TraceFlags(0x01)))
                        for i in ids
                    ]

        span = self._tracer.start_span(
            f"{step_type}:{fields.get('tool_name', agent)}",
            context=parent_ctx,
            attributes=attrs,
            links=links,
        )
        # Error steps must carry OTel ERROR status. The Argus ingest gateway derives the trace
        # outcome (and the error message) from span STATUS, not from attributes — so without this
        # an error trace is stored as outcome='success' with a null error, invisible to every
        # detector, the diagnosis, and the blind-spot check.
        if step_type == "error" or fields.get("outcome") == "error":
            span.set_status(Status(StatusCode.ERROR,
                                   str(fields.get("error") or fields.get("outcome") or "error")))
        span.end()

        sc = span.get_span_context()
        emitted = format(sc.span_id, "016x") if sc else ""
        # By BASE name, matching the parent lookup above: research_GILD's output is research's.
        if emitted:
            self._last_span_by_agent[self._base(agent)] = emitted
            if _context_on():
                self._cm_remember_span(emitted, agent, fields)
        return emitted

    # ── argus#1519: context manifest plumbing. Every method below catches everything: a manifest must never fail a step. ──────────

    def _cm_recorder(self) -> Any:
        with self._cm_lock:
            if self._cm_rec is None:
                from trace import context_manifest as _cm
                self._cm_rec = _cm.Recorder()
            return self._cm_rec

    def _cm_record_tool(self, agent: str, tool_name: str, tool_output: Any, tool_input: Any = None) -> None:
        try:
            ticker = tool_input.get("ticker") if isinstance(tool_input, dict) else None
            key = f"{tool_name}:{ticker if isinstance(ticker, str) else ''}"   # where a tool parked what it knew (stamp_source); `tool:` when it takes no ticker
            self._cm_recorder().record_tool(agent, tool_name, tool_output, key=key)
        except Exception:
            pass

    def _cm_remember_span(self, span_id: str, agent: str, fields: Optional[dict] = None) -> None:
        try:
            digest = None
            if fields:
                from trace import context_manifest as _cm
                # The step's own output, hashed in memory and dropped: a fingerprint for a downstream step's `step:*` item. Metadata only.
                content = {k: fields.get(k) for k in ("agent_reasoning", "outcome", "payload", "tool_output", "claim") if fields.get(k) is not None}
                digest = _cm.content_hash(content) if content else None
            self._cm_recorder().remember_span(span_id, agent, digest)
        except Exception:
            pass

    def note_context(self, agent: str, source: str, data: Any, used: Optional[bool] = None, kind: Optional[str] = None,
                     meta: Optional[dict] = None, record: bool = False, entity_id: Optional[str] = None) -> None:
        """Tell the manifest about something this agent was GIVEN without a tool call (news the caller pre-fetched). No-op with the
        switch off. `source` is the read's own name (`get_news`); `used=True` only when the code put it in the prompt.

        `record=True` ALSO writes the given data as an ordinary tool_call step, so a grader sees the same text the agent saw (argus#1507).
        The manifest is metadata only by design (a hash and a time); without this a claim drawn from pre-fetched text, such as a headline,
        cannot be checked against anything and reads as invented. Its own switch (PROVY_RECORD_GIVEN), and it never touches the prompt."""
        if _context_on():
            try:
                self._cm_recorder().note(agent, source, data, used=used, kind=kind, meta=meta)
            except Exception:
                pass
        if record and _record_given_on():
            try:
                self._write({
                    "step_type": "tool_call", "agent": agent, "tool_name": source,
                    "tool_input": {"prefetched": True, **({"ticker": entity_id} if entity_id else {})},
                    "tool_output": data if isinstance(data, dict) else {"value": data},
                    "entity_id": entity_id, "latency_ms": 0, "model": None, "outcome": None,
                })
            except Exception:
                pass

    def _cm_message_manifest(self, agent: str, inputs: Optional[list], has_model: bool, given: Optional[dict]) -> Optional[dict]:
        """The manifest for a message step, or whatever the caller passed. Always empties this agent's pending reads, so reads logged
        before a step that ran no model (the nightly scanner's rationale) never label the next one."""
        try:
            rec = self._cm_recorder()
            entries = rec.take(agent)
            if given is not None or not has_model:
                return given
            from trace import context_manifest as _cm
            return _cm.build(agent, entries, rec.upstream(inputs), has_model=True)
        except Exception:
            return given

    def last_span_for(self, agent: str) -> Optional[str]:
        """The newest span id this agent emitted, for a downstream step to declare as its input.

        ⛔ IT IS THE CALLER'S JOB TO KNOW IT ACTUALLY READ THAT OUTPUT. This returns what an agent
        last emitted; it does not assert anybody consumed it. Passing it to `inputs=` is a claim the
        call site is making, which is the only place the claim can honestly be made.
        """
        return self._last_span_by_agent.get(self._base(agent)) or self._last_span_by_agent.get(agent)

    def _count_tool_calls(self) -> int:
        return self._sequence

    def get_sequence(self) -> int:
        return self._sequence

    # ⛔ _agent_model() WAS HERE AND IS GONE ON PURPOSE (argus#612). It returned a model by matching
    # the agent's name against a hardcoded {"orchestrator", "learner"} set, so research (which sets
    # _MODEL = "claude-sonnet-4-6" and passes it to run_tool_loop) was recorded, priced and displayed
    # as Haiku for months. The model is now recorded at the call site in log_tokens().
    # Do not reintroduce a name-based guess: the caller always knows what it ran.


def traced_agent(agent: str):
    """End this agent's span when its function returns, however it returns (#668).

    ⛔ A DECORATOR AND NOT A LINE BEFORE EACH `return`. These eight functions have 23 returns and a
    raise between them; anything placed by hand would miss one, and the one it missed would be the
    error path — exactly when a held-open span is most misleading.

    ⛔ THE TRACER IS FOUND BY DUCK TYPING, NOT BY POSITION. Seven of the eight take it first and
    `run_scanner` does not, so matching on position would silently no-op on that one and nobody
    would notice: the symptom of a missing end call is a number that merely looks large.

    Never raises. A tracer must not be the reason a trading run fails, so a failure to close a span
    is swallowed the same way `close_session` already swallows one.
    """
    import functools

    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            finally:
                tracer = next(
                    (a for a in list(args) + list(kwargs.values())
                     if hasattr(a, "end_agent_span")), None)
                if tracer is not None:
                    try:
                        tracer.end_agent_span(agent)
                    except Exception:
                        pass
        return wrapper
    return deco
