"""Small direct API calls with per-call token accounting.

Classification, summaries and titles do not need a Claude CLI session (a process, a transcript, a tool loop). This module
sends them straight to the Anthropic Messages API or the DeepSeek API over httpx, and records what each call cost:

* one thin client per provider (`AnthropicClient`, `DeepSeekClient`): it builds the request and reads the response, and does
  no I/O of its own;
* `SmallCalls` is the one place that does I/O: it refuses when the provider is waiting (friday/availability.py), sends the
  request, feeds a limit or credit failure back to the availability tracker, and stores one `api_calls` row per call
  (input, output, cache-write and cache-read tokens, model, latency, estimated cost; see `Store.api_usage`);
* the feature is off by default (`[providers] api_calls` in friday.toml). Keys come from the environment (`.env`):
  `ANTHROPIC_API_KEY`, `DEEPSEEK_API_KEY`. They are never logged, stored or put in an exception message.

Prompt caching (docs/ARCHITECTURE.md, "Direct API calls"):

* Requests are laid out by `friday/layers.py` (L0 system and sorted tools -> L1 repo -> L2 context -> L4 volatile prompt).
* Anthropic caches only where a `cache_control` breakpoint says so, over the prefix tools -> system -> messages: the system
  text (breakpoint 1), an optional `repo` block, an optional `context` block that repeats across calls, then the volatile
  `prompt` with no breakpoint. At most three of the four allowed. The TTL is 5 minutes by
  default (writes cost 1.25x input, reads 0.1x); `choose_ttl` picks 1 hour (writes 2x) only when enough calls will reuse it.
* DeepSeek caches the prefix automatically; there is nothing to place. The same stable-first order keeps the prefix identical,
  and the response's `prompt_cache_hit_tokens` / `prompt_cache_miss_tokens` are what we record.

Time is injected (`clock`) and the HTTP transport can be replaced (`transport`), so tests run with no network.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Sequence

import httpx

from friday import availability, layers

log = logging.getLogger("workbot.llmapi")

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
KEY_ENV = {"anthropic": "ANTHROPIC_API_KEY", "deepseek": "DEEPSEEK_API_KEY"}
# the availability provider name for each API (the CLI's subscription window is the separate "claude")
AVAIL_PROVIDER = {"anthropic": availability.ANTHROPIC_API.provider, "deepseek": availability.DEEPSEEK.provider}

# $ per million tokens: (input, output). A model not listed here falls back to the provider's first row. These are
# estimates for the dashboard, not a bill; the provider's own invoice is the truth.
_ANTHROPIC_PRICES = {"sonnet": (2.0, 10.0), "haiku": (0.10, 0.50), "opus": (4.0, 20.0)}   # same table as bot.PRICES
_DEEPSEEK_PRICES = {"deepseek": (0.28, 0.42)}       # cache hit = 0.1x input
CACHE_READ_X = 0.1
CACHE_WRITE_X = {"5m": 1.25, "1h": 2.0}


class ApiError(Exception):
    """A call that did not produce a result. `status` is the HTTP status (0 = no response). Never carries a key."""

    def __init__(self, provider: str, status: int, message: str, signal: availability.Signal | None = None) -> None:
        super().__init__(f"{provider} API {status or 'unreachable'}: {message}")
        self.provider, self.status, self.signal = provider, status, signal


class ApiUnavailable(ApiError):
    """Refused before sending: disabled, no key, or the provider is waiting on a limit or credits (`blocked_until`)."""

    def __init__(self, provider: str, message: str, blocked_until: float | None = None) -> None:
        super().__init__(provider, 0, message)
        self.blocked_until = blocked_until


@dataclass
class Usage:
    """Tokens of one call. `input` is the UNCACHED input only; cache writes and reads are counted apart."""
    input: int = 0
    output: int = 0
    cache_write: int = 0
    cache_write_1h: int = 0     # the part of cache_write that was written with the 1-hour TTL
    cache_read: int = 0

    @property
    def total_input(self) -> int:
        return self.input + self.cache_write + self.cache_read


@dataclass
class ApiResult:
    provider: str
    model: str
    text: str
    usage: Usage
    latency_ms: int = 0
    cost_usd: float = 0.0
    stop_reason: str = ""


def _price(table: dict[str, tuple[float, float]], model: str) -> tuple[float, float]:
    return next((v for k, v in table.items() if k in model), next(iter(table.values())))


def estimate_cost(provider: str, model: str, u: Usage) -> float:
    """Dollar estimate of one call from its usage."""
    if provider == "deepseek":
        pin, pout = _price(_DEEPSEEK_PRICES, model)
        return (u.input * pin + u.cache_read * pin * CACHE_READ_X + u.output * pout) / 1e6
    pin, pout = _price(_ANTHROPIC_PRICES, model)
    w1 = min(u.cache_write_1h, u.cache_write)
    return (u.input * pin + u.output * pout + u.cache_read * pin * CACHE_READ_X
            + (u.cache_write - w1) * pin * CACHE_WRITE_X["5m"] + w1 * pin * CACHE_WRITE_X["1h"]) / 1e6


def choose_ttl(expected_gap_s: float, expected_calls: int = 2) -> str | None:
    """The Anthropic cache TTL for a prefix that will be re-sent after about `expected_gap_s` seconds, `expected_calls` times
    in all (docs/ARCHITECTURE.md; roadmap 7.5): "5m" when the next call is inside the default window; "1h" only when it is
    past 5 minutes, inside an hour, and at least 3 calls will read it (2x write + 0.1x reads beats 1x per call from the third
    call); None (do not pay to keep it warm) for a longer wait, e.g. one on a human."""
    if expected_gap_s <= 270:
        return "5m"
    if expected_gap_s <= 3300 and expected_calls >= 3:
        return "1h"
    return None


def extract_json(text: str) -> Any:
    """The JSON value in a model reply, tolerating a ```json fence or prose around it. ValueError when there is none."""
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, re.S)
    if m:
        t = m.group(1).strip()
    try:
        return json.loads(t)
    except ValueError:
        pass
    for open_c, close_c in ("{}", "[]"):
        a, b = t.find(open_c), t.rfind(close_c)
        if 0 <= a < b:
            try:
                return json.loads(t[a:b + 1])
            except ValueError:
                continue
    raise ValueError("no JSON in the reply")


class AnthropicClient:
    provider = "anthropic"
    url = ANTHROPIC_URL

    def headers(self, key: str) -> dict[str, str]:
        return {"x-api-key": key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}

    def build_request(self, model: str, prompt: str, *, system: str = "", context: str = "", repo: str = "",
                      tools: Sequence[dict] = (), max_tokens: int = 1024, ttl: str | None = "5m",
                      temperature: float | None = None) -> dict:
        """Laid out by `layers.Layers`: system (L0, breakpoint) -> repo (L1) -> context (L2, breakpoint) -> prompt (L4, never
        cached). Tool definitions are L0, sorted and canonical. `ttl=None` places no breakpoint."""
        cc: dict[str, str] | None = None
        if ttl:
            cc = {"type": "ephemeral"} if ttl == "5m" else {"type": "ephemeral", "ttl": ttl}
        body: dict[str, Any] = {"model": model, "max_tokens": max_tokens}
        body.update(layers.Layers(l0=system, l1=repo, l2=context, l4=prompt, tools=tools).render().anthropic(cc))
        if temperature is not None:
            body["temperature"] = temperature
        return body

    def parse_response(self, body: dict) -> tuple[str, Usage, str]:
        text = "".join(b.get("text", "") for b in body.get("content") or [] if b.get("type") == "text")
        u = body.get("usage") or {}
        cc = u.get("cache_creation") or {}
        write = int(u.get("cache_creation_input_tokens") or 0)
        usage = Usage(input=int(u.get("input_tokens") or 0), output=int(u.get("output_tokens") or 0), cache_write=write,
                      cache_write_1h=int(cc.get("ephemeral_1h_input_tokens") or 0), cache_read=int(u.get("cache_read_input_tokens") or 0))
        return text, usage, str(body.get("stop_reason") or "")


class DeepSeekClient:
    provider = "deepseek"
    url = DEEPSEEK_URL

    def headers(self, key: str) -> dict[str, str]:
        return {"authorization": f"Bearer {key}", "content-type": "application/json"}

    def build_request(self, model: str, prompt: str, *, system: str = "", context: str = "", repo: str = "",
                      tools: Sequence[dict] = (), max_tokens: int = 1024, ttl: str | None = None,
                      temperature: float | None = None) -> dict:
        """Automatic prefix caching: no markers. The same layer order (system, repo, context, then the volatile prompt). Tool
        definitions are not sent on this path."""
        msgs = layers.Layers(l0=system, l1=repo, l2=context, l4=prompt).render().chat()
        body: dict[str, Any] = {"model": model, "messages": msgs, "max_tokens": max_tokens, "stream": False}
        if temperature is not None:
            body["temperature"] = temperature
        return body

    def parse_response(self, body: dict) -> tuple[str, Usage, str]:
        choice = (body.get("choices") or [{}])[0]
        text = (choice.get("message") or {}).get("content") or ""
        u = body.get("usage") or {}
        hit = u.get("prompt_cache_hit_tokens")
        miss = u.get("prompt_cache_miss_tokens")
        if hit is None and miss is None:          # a response without the cache fields: all of the prompt counts as uncached
            hit, miss = 0, int(u.get("prompt_tokens") or 0)
        usage = Usage(input=int(miss or 0), output=int(u.get("completion_tokens") or 0), cache_read=int(hit or 0))
        return text, usage, str(choice.get("finish_reason") or "")


CLIENTS: dict[str, Any] = {"anthropic": AnthropicClient(), "deepseek": DeepSeekClient()}


@dataclass(frozen=True)
class SmallCallConfig:
    enabled: bool = False
    provider: str = "anthropic"
    anthropic_model: str = "claude-haiku-5-5"
    deepseek_model: str = "deepseek-chat"
    cache_ttl: str = "5m"

    @classmethod
    def from_settings(cls, p: Any) -> "SmallCallConfig":
        return cls(p.api_calls, p.api_provider, p.api_anthropic_model, p.api_deepseek_model, p.api_cache_ttl)

    def model_for(self, provider: str) -> str:
        return self.anthropic_model if provider == "anthropic" else self.deepseek_model


class SmallCalls:
    """Make small API calls, account for each, and keep the availability tracker informed.

    `store` needs `record_api_call`; `avail` is a `friday.availability.Availability`. Both are the bot's own."""

    def __init__(self, store: Any, avail: Any, cfg: SmallCallConfig | None = None, *, env: Mapping[str, str] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, clock: Callable[[], float] = time.time,
                 timeout: float = 60.0, account: str = "default") -> None:
        self.store, self.avail, self.cfg = store, avail, cfg or SmallCallConfig()
        self.env = os.environ if env is None else env
        self.transport, self.clock, self.timeout, self.account = transport, clock, timeout, account

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled

    def has_key(self, provider: str | None = None) -> bool:
        return bool(self.env.get(KEY_ENV[provider or self.cfg.provider], "").strip())

    def ready(self, provider: str | None = None) -> bool:
        """Enabled, a key is set, and the provider is not waiting. The cheap check a caller makes before choosing this path."""
        p = provider or self.cfg.provider
        return self.enabled and self.has_key(p) and self.avail.blocked_until(AVAIL_PROVIDER[p], self.account) is None

    def _record(self, provider: str, model: str, purpose: str, task_id: str | None, usage: Usage, ms: int, cost: float,
                ok: bool, error: str = "") -> None:
        self.store.record_api_call(provider=provider, model=model, purpose=purpose, task_id=task_id, input_tokens=usage.input,
                                   output_tokens=usage.output, cache_write_tokens=usage.cache_write, cache_read_tokens=usage.cache_read,
                                   latency_ms=ms, cost_usd=cost, ok=ok, error=error)

    async def complete(self, purpose: str, prompt: str, *, system: str = "", context: str = "", task_id: str | None = None,
                       provider: str | None = None, model: str | None = None, max_tokens: int = 1024,
                       ttl: str | None | object = ..., temperature: float | None = None, repo: str = "",
                       tools: Sequence[dict] = ()) -> ApiResult:
        """One call, laid out by friday/layers.py: `system` (L0), `repo` (L1) and `context` (L2) are the stable parts (cache them);
        `prompt` is the volatile tail (L4). `ttl=...` uses the
        configured TTL, None turns Anthropic breakpoints off. Raises ApiUnavailable (nothing sent) or ApiError."""
        p = provider or self.cfg.provider
        if not self.enabled:
            raise ApiUnavailable(p, "direct API calls are disabled ([providers] api_calls = false)")
        key = str(self.env.get(KEY_ENV[p], "")).strip()
        if not key:
            raise ApiUnavailable(p, f"{KEY_ENV[p]} is not set")
        ap = AVAIL_PROVIDER[p]
        until = self.avail.blocked_until(ap, self.account)
        if until is not None:
            raise ApiUnavailable(p, "provider is waiting on a limit or credits", until)
        client = CLIENTS[p]
        mdl = model or self.cfg.model_for(p)
        req = client.build_request(mdl, prompt, system=system, context=context, repo=repo, tools=tools,
                                   max_tokens=max_tokens, ttl=self.cfg.cache_ttl if ttl is ... else ttl, temperature=temperature)
        t0 = time.monotonic()
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=self.timeout) as http:
                resp = await http.post(client.url, headers=client.headers(key), json=req)
        except httpx.HTTPError as e:
            ms = int((time.monotonic() - t0) * 1000)
            self._record(p, mdl, purpose, task_id, Usage(), ms, 0.0, False, type(e).__name__)
            raise ApiError(p, 0, type(e).__name__) from None         # never str(e): keep anything sensitive out of logs
        ms = int((time.monotonic() - t0) * 1000)
        try:
            body = resp.json()
        except ValueError:
            body = None
        if resp.status_code >= 300 or not isinstance(body, dict):
            parser = availability.parser_for(ap)
            assert isinstance(parser, availability.HttpApiParser)
            sig = parser.from_http(resp.status_code, resp.headers, body, self.clock())
            if sig is not None:
                self.avail.observe(ap, self.account, sig)
            err = parser.message(body)
            self._record(p, mdl, purpose, task_id, Usage(), ms, 0.0, False, f"{resp.status_code} {err}".strip())
            raise ApiError(p, resp.status_code, err or "request failed", sig)
        text, usage, stop = client.parse_response(body)
        cost = estimate_cost(p, mdl, usage)
        self._record(p, mdl, purpose, task_id, usage, ms, cost, True)
        self.avail.mark_available(ap, self.account, source="api-call")
        return ApiResult(p, mdl, text, usage, ms, cost, stop)

    async def complete_json(self, purpose: str, prompt: str, **kw: Any) -> tuple[Any, ApiResult]:
        """`complete`, then parse the reply as JSON (ValueError when it is not)."""
        r = await self.complete(purpose, prompt, **kw)
        return extract_json(r.text), r


def format_usage(rows: list[dict]) -> str:
    """One line per provider/model for /status; "" when there were no calls."""
    lines = []
    for r in rows:
        hit = f", cache hit {r['cache_hit']:.0%}" if r.get("cache_hit") is not None else ""
        fail = f", {int(r['failed'])} failed" if r.get("failed") else ""
        lines.append(f"{r['provider']}/{r['model']}: {int(r['calls'])} calls{fail}, in {int(r['input_tokens'])} · out "
                     f"{int(r['output_tokens'])} · cache w/r {int(r['cache_write_tokens'])}/{int(r['cache_read_tokens'])}{hit}, "
                     f"~${r['cost_usd']:.4f}")
    return "\n".join(lines)
