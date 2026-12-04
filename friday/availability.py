"""Provider availability: one durable record per provider/account, and the polling policy around it.

A provider can be out of reach for different reasons (a usage window used up, a rate limit, no credits). The bot only
needs to know one thing for each provider/account: may I start work on it now, and if not, when may I look again.

* `Record` is that answer: state, `retry_at` (the reset the provider reported), `wake_at` (when we next try), the signal's
  source and `observed_at`. It is stored in the bot's `kv` table (key `avail:<provider>/<account>`), so it survives a restart.
* `SignalParser` turns what one provider emits (a stream event, an error text) into a `Signal`. Claude (the CLI), the
  Anthropic API and DeepSeek have parsers; others register with `register_parser`. The two API parsers also read a failed
  HTTP response (`from_http`: status, headers, body): 429/503/529 with `retry-after`, and "insufficient balance".
* `Availability` applies the polling policy:
    - reset time known: wake at `retry_at` plus 60 to 180 s of jitter, and nothing is tried before that;
    - limited with no hint: back off 30 s, 60 s, 120 s ... capped at 15 min;
    - credits exhausted (no reset is ever reported): probe after 15 min, 30 min, then every hour;
    - probes for one key are serialised, and each one is counted and timestamped on the record.

Time and randomness are injected (`clock`, `rng`) so tests run on a fake clock. Nothing here talks to a provider: the
"probe" is whatever the caller does when `may_probe()` turns true (for Claude, the next real turn).
"""
from __future__ import annotations

import enum
import json
import re
import time
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable, Protocol, runtime_checkable

JITTER_S = (60.0, 180.0)           # added to a reported reset time
BACKOFF_START_S = 30.0             # limited with no reset hint: 30 s, doubling
BACKOFF_CAP_S = 15 * 60.0
CREDIT_PROBE_S = (15 * 60.0, 30 * 60.0, 60 * 60.0)   # then stays at the last value

KV_PREFIX = "avail:"


class State(str, enum.Enum):
    AVAILABLE = "available"
    LIMITED = "limited"                    # out until `retry_at` (usage window, sustained rate limit)
    CREDITS_EXHAUSTED = "credits_exhausted"  # no reset is known; polled, or cleared by a human "topped up"
    UNKNOWN = "unknown"


@dataclass
class Signal:
    """What one observation says about a provider. `retry_at` is the provider's own reset time, when it gave one."""
    state: State
    retry_at: float | None = None
    source: str = ""                       # e.g. "event:five_hour", "turn-error", "probe"
    reason: str = ""
    utilization: float | None = None
    hard: bool = True                      # False: our own early stop, the rest of the window is still usable
    warning: bool = False                  # available, but the provider says the limit is close


@dataclass
class Record:
    provider: str
    account: str = "default"
    state: State = State.UNKNOWN
    retry_at: float | None = None          # the reset the provider reported (None: no hint)
    wake_at: float | None = None           # retry_at plus jitter, or the backoff time; not persisted again on re-observation
    source: str = ""
    observed_at: float = 0.0
    reason: str = ""
    utilization: float | None = None
    hard: bool = True
    backoff_n: int = 0                     # consecutive limits observed with no usable hint
    probe_count: int = 0
    last_probe_at: float | None = None
    last_probe_result: str = ""

    def to_json(self) -> str:
        d = asdict(self)
        d["state"] = self.state.value
        return json.dumps(d)

    @classmethod
    def from_json(cls, raw: str) -> "Record | None":
        try:
            d = json.loads(raw)
            if not isinstance(d, dict):  # valid JSON but not a record ("null", "[]", "123"): ignore it
                return None
            known = {f.name for f in fields(cls)}
            rec = cls(**{k: v for k, v in d.items() if k in known})
            rec.state = State(rec.state)
            return rec
        except (ValueError, TypeError):
            return None


@runtime_checkable
class SignalParser(Protocol):
    """Per-provider reading of limit signals. Both methods return None when the input says nothing about limits."""

    provider: str

    def from_event(self, info: Any) -> Signal | None:
        """A harness event that carries limit info (status, reset time, utilisation)."""

    def from_outcome(self, result: Any, text: str) -> Signal | None:
        """A finished turn's result and last text: does it report that the provider refused for a limit?"""


class StatusEventParser:
    """Reads the `status / resets_at / utilization / rate_limit_type` shape a harness reports as limit info.

    Used as the base of the Claude parser, and for a provider with no parser of its own that still reports the same shape.
    `from_outcome` finds nothing here: only a provider that knows its own error texts can say that a turn hit a limit.
    """

    def __init__(self, provider: str = "generic") -> None:
        self.provider = provider

    def from_event(self, info: Any) -> Signal | None:
        status = getattr(info, "status", None)
        resets = getattr(info, "resets_at", None)
        util = getattr(info, "utilization", None)
        kind = getattr(info, "rate_limit_type", None) or "window"
        src = f"event:{kind}"
        if status == "rejected":
            return Signal(State.LIMITED, float(resets) if resets else None, src, "rejected", util, hard=True)
        if status == "allowed_warning":
            return Signal(State.AVAILABLE, float(resets) if resets else None, src, "warning", util, warning=True)
        if status == "allowed":
            return Signal(State.AVAILABLE, None, src, "allowed", util)
        return None

    def from_outcome(self, result: Any, text: str) -> Signal | None:
        return None


class ClaudeParser(StatusEventParser):
    """Claude: `RateLimitEvent.rate_limit_info`, plus the error shapes a rate-limited CLI turn ends with."""

    LIMIT_RE = re.compile(r"rate.?limit|usage limit|limit reached|too many requests|\b429\b", re.I)
    NO_RESULT_RE = re.compile(r"rate.?limit|usage limit|429", re.I)

    def __init__(self) -> None:
        super().__init__("claude")

    def from_outcome(self, result: Any, text: str) -> Signal | None:
        if result is None or not result.is_error:
            hit = result is None and bool(self.NO_RESULT_RE.search(text))
        else:
            blob = f"{result.subtype} {result.errors or ''} {text}"
            hit = result.api_error_status == 429 or bool(self.LIMIT_RE.search(blob))
        return Signal(State.LIMITED, None, "turn-error", "rate limited") if hit else None


def parse_retry_after(value: Any, now: float) -> float | None:
    """The epoch a `retry-after` header names: delta-seconds or an HTTP date. None for anything else or a past time."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        secs = float(text)
        return now + secs if secs > 0 else None
    except ValueError:
        pass
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(text).timestamp()
        return when if when > now else None
    except (TypeError, ValueError, IndexError):
        return None


class HttpApiParser:
    """Base for a provider reached over its HTTP API. `from_http(status, headers, body, now)` is the one reading that matters;
    the harness-event and finished-turn methods of `SignalParser` find nothing here.

    * rate limit / overloaded statuses -> LIMITED, with the `retry-after` reset when the provider sent one (else backoff);
    * a balance error -> CREDITS_EXHAUSTED (no reset is ever reported; polled, or cleared by "topped up");
    * any other failure (bad key, bad request, 5xx we do not know) says nothing about availability: None.
    """

    provider = "generic_api"
    LIMIT_STATUSES: tuple[int, ...] = (429,)
    CREDIT_STATUSES: tuple[int, ...] = ()
    CREDIT_RE = re.compile(r"credit balance|insufficient (balance|credit)|billing|out of credit", re.I)

    def from_event(self, info: Any) -> Signal | None:
        return None

    def from_outcome(self, result: Any, text: str) -> Signal | None:
        return None

    @staticmethod
    def _headers(headers: Any) -> dict[str, str]:
        return {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}

    def message(self, body: Any) -> str:
        err = body.get("error") if isinstance(body, dict) else None
        if isinstance(err, dict):
            return f"{err.get('type', '')} {err.get('message', '')}".strip()
        return str(err or "") if err else ""

    def from_http(self, status: int, headers: Any, body: Any, now: float) -> Signal | None:
        h = self._headers(headers)
        msg = self.message(body)
        src = f"http:{status}"
        if status in self.CREDIT_STATUSES or (status in (400, 402, 403) and self.CREDIT_RE.search(msg)):
            return Signal(State.CREDITS_EXHAUSTED, None, src, "insufficient credits")
        if status in self.LIMIT_STATUSES:
            reason = "overloaded" if status in (503, 529) else "rate limited"
            return Signal(State.LIMITED, parse_retry_after(h.get("retry-after"), now), src, reason)
        return None


class AnthropicApiParser(HttpApiParser):
    """The Anthropic Messages API: 429 `rate_limit_error` (with `retry-after`), 529 `overloaded_error`, and the low-balance
    400 `invalid_request_error` ("Your credit balance is too low ...") or a `billing_error`. Kept apart from "claude" (the CLI
    on a subscription window): credits and a usage window are different pools."""

    provider = "anthropic_api"
    LIMIT_STATUSES = (429, 529)
    CREDIT_STATUSES = (402,)


class DeepSeekParser(HttpApiParser):
    """The DeepSeek API: 402 "Insufficient Balance", 429 rate limit, 503 server overloaded."""

    provider = "deepseek"
    LIMIT_STATUSES = (429, 503)
    CREDIT_STATUSES = (402,)


CLAUDE = ClaudeParser()
ANTHROPIC_API = AnthropicApiParser()
DEEPSEEK = DeepSeekParser()
_PARSERS: dict[str, SignalParser] = {"claude": CLAUDE, ANTHROPIC_API.provider: ANTHROPIC_API, DEEPSEEK.provider: DEEPSEEK}


def register_parser(parser: SignalParser) -> None:
    _PARSERS[parser.provider] = parser


def parser_for(provider: str) -> SignalParser:
    """The registered parser, else the generic status-event reader."""
    return _PARSERS.get(provider) or StatusEventParser(provider)


class Availability:
    """The per provider/account records, durable in `store` (anything with kv_get/kv_set/kv_keys)."""

    def __init__(self, store: Any, clock: Callable[[], float] = time.time,
                 rng: Callable[[float, float], float] | None = None) -> None:
        import random
        self.store = store
        self.clock = clock
        self.rng = rng or random.uniform
        self._probing: set[str] = set()

    # ── storage ──
    @staticmethod
    def key(provider: str, account: str = "default") -> str:
        return f"{KV_PREFIX}{provider}/{account or 'default'}"

    def get(self, provider: str, account: str = "default") -> Record | None:
        raw = self.store.kv_get(self.key(provider, account))
        return Record.from_json(raw) if raw else None

    def _put(self, rec: Record) -> Record:
        self.store.kv_set(self.key(rec.provider, rec.account), rec.to_json())
        return rec

    def records(self) -> list[Record]:
        out = []
        for k in self.store.kv_keys(KV_PREFIX):
            raw = self.store.kv_get(k)
            rec = Record.from_json(raw) if raw else None
            if rec is not None:
                out.append(rec)
        return out

    def clear(self, provider: str, account: str = "default") -> None:
        self._probing.discard(self.key(provider, account))
        self.store.kv_set(self.key(provider, account), None)

    # ── observing ──
    def observe(self, provider: str, account: str, sig: Signal, *, jitter: bool = True) -> Record:
        """Fold one signal into the record and return it.

        A limit never shortens a wait that is already running (a later event for the same window keeps the first jitter);
        an "available" signal only lifts a wait once its `wake_at` has passed.
        """
        now = self.clock()
        rec = self.get(provider, account) or Record(provider, account or "default")
        waiting = rec.state in (State.LIMITED, State.CREDITS_EXHAUSTED) and rec.wake_at is not None and now < rec.wake_at
        rec.source, rec.observed_at, rec.reason = sig.source, now, sig.reason
        if sig.utilization is not None:
            rec.utilization = sig.utilization
        if sig.state in (State.LIMITED, State.CREDITS_EXHAUSTED):
            # A fresh limit ends any probe in flight (e.g. the probe turn itself was rate-limited and re-queued).
            self._probing.discard(self.key(provider, account))
        if sig.state is State.LIMITED:
            self._limited(rec, sig, now, waiting, jitter)
        elif sig.state is State.CREDITS_EXHAUSTED:
            if not (waiting and rec.state is State.CREDITS_EXHAUSTED):
                delay = CREDIT_PROBE_S[min(rec.backoff_n, len(CREDIT_PROBE_S) - 1)]
                rec.backoff_n += 1
                rec.state, rec.retry_at, rec.wake_at = State.CREDITS_EXHAUSTED, None, now + delay
        elif sig.state is State.AVAILABLE:
            if not waiting:
                rec.state, rec.retry_at, rec.wake_at, rec.backoff_n, rec.hard = State.AVAILABLE, None, None, 0, True
        else:
            if not waiting:
                rec.state = State.UNKNOWN
        return self._put(rec)

    def _limited(self, rec: Record, sig: Signal, now: float, waiting: bool, jitter: bool) -> None:
        hint = sig.retry_at if sig.retry_at and sig.retry_at > now else None
        if waiting and rec.state is State.LIMITED:
            rec.hard = rec.hard or sig.hard
            if hint is None or (rec.retry_at is not None and hint <= rec.retry_at):
                return                                            # nothing new: keep the running wait and its jitter
        else:
            rec.hard = sig.hard
        rec.state = State.LIMITED
        if hint is not None:
            rec.retry_at = hint
            rec.wake_at = hint + (self.rng(*JITTER_S) if jitter else 0.0)
            rec.backoff_n = 0
        else:
            delay = min(BACKOFF_START_S * 2 ** rec.backoff_n, BACKOFF_CAP_S)
            rec.backoff_n += 1
            rec.retry_at, rec.wake_at = None, now + delay

    def mark_available(self, provider: str, account: str = "default", source: str = "turn") -> None:
        """A real call succeeded: the provider is usable. Drops an old record's wait, probe counts stay for the audit."""
        rec = self.get(provider, account)
        if rec is None or rec.state is State.AVAILABLE:
            return
        rec.state, rec.retry_at, rec.wake_at, rec.backoff_n, rec.hard = State.AVAILABLE, None, None, 0, True
        rec.source, rec.observed_at = source, self.clock()
        self._probing.discard(self.key(provider, account))
        self._put(rec)

    # ── asking ──
    def blocked_until(self, provider: str, account: str = "default") -> float | None:
        """The time before which nothing should start on this provider/account, or None when it may be used now.
        UNKNOWN and AVAILABLE never block."""
        rec = self.get(provider, account)
        if rec is None or rec.state not in (State.LIMITED, State.CREDITS_EXHAUSTED) or rec.wake_at is None:
            return None
        return rec.wake_at if self.clock() < rec.wake_at else None

    def may_probe(self, provider: str, account: str = "default") -> bool:
        """True when a wait has run out and nobody is probing this key yet. Never true before `wake_at`."""
        rec = self.get(provider, account)
        if rec is None or rec.state not in (State.LIMITED, State.CREDITS_EXHAUSTED) or rec.wake_at is None:
            return False
        return self.clock() >= rec.wake_at and self.key(provider, account) not in self._probing

    def begin_probe(self, provider: str, account: str = "default") -> bool:
        """Claim the one probe for this key. False when it is too early or another probe is running."""
        if not self.may_probe(provider, account):
            return False
        rec = self.get(provider, account)
        assert rec is not None
        self._probing.add(self.key(provider, account))
        rec.probe_count += 1
        rec.last_probe_at = self.clock()
        self._put(rec)
        return True

    def finish_probe(self, provider: str, account: str, ok: bool, signal: Signal | None = None) -> None:
        """Record a probe's result: success makes the provider available; failure re-observes the new signal."""
        self._probing.discard(self.key(provider, account))
        rec = self.get(provider, account)
        if rec is not None:
            rec.last_probe_result = "ok" if ok else (signal.reason if signal and signal.reason else "failed")
            self._put(rec)
        if ok:
            self.mark_available(provider, account, source="probe")
        elif signal is not None:
            self.observe(provider, account, signal)

    def request_probe(self, provider: str, account: str = "default") -> None:
        """A human said it is back (credits topped up): the next probe may run now."""
        rec = self.get(provider, account)
        if rec is not None and rec.state in (State.LIMITED, State.CREDITS_EXHAUSTED):
            rec.wake_at, rec.source, rec.observed_at = self.clock(), "human", self.clock()
            self._put(rec)
