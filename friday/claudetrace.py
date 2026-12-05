"""What Claude is actually doing on a task: read straight from its session transcript (~/.claude/projects/<cwd>/<session>.jsonl),
not from what the bot chose to tell us. Read-only. Everything is passed through `redact` first (tool output can hold tokens).

An event is {n, ts, kind, text, tool?, ok?}: kind is one of  say (assistant text) | think | tool (a call) | result (its output) |
you (a prompt that went in). `n` is the 0-based position among the *kept* entries, so a viewer can ask for `since=n`."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

MAX_TEXT = 4000          # per event, after redaction
MAX_EVENTS = 400         # per request

# ───────────────────────────── redaction ─────────────────────────────
# `redact(text)` runs four passes, each linear in len(text):
#   1. private-key blocks (`-----BEGIN ... PRIVATE KEY-----` to its END line, or to the end of the text when it is cut off);
#   2. well-known token formats (_TOKENS, _SCHEME_TOKENS);
#   3. `scheme://user:password@` in URLs (the password; the user and host are kept);
#   4. a hand-written key/value scanner (`_scan`) for `NAME=value`, `"name": "value"`, `Name: value` headers and friends.
#
# Linear time, and why. Python's `re` backtracks, so every pattern here has one of two shapes:
#   (a) a literal prefix, then ONE character class repeated, with nothing after an unbounded repeat but a bounded check
#       (the Bearer / Basic runs are possessive, `{16,}+`, then at most `={0,2}`).
#       An attempt reads one run; it starts only at the literal prefix, consecutive attempts read different runs, and
#       `re.sub` resumes after a match, so every character is read O(1) times;
#   (b) a pattern that may only start at the beginning of a run of its own class (a negative look-behind for that class)
#       and reads a bounded number of such runs from there. Runs do not overlap, so each run is read by O(1) attempts.
# No pattern nests quantifiers or repeats an alternation whose branches overlap. The scanner finds candidate key names
# with one pattern of shape (b) (an identifier start, then either a run of 121+ identifier characters or a run of at most
# 120 containing a secret word stem), then does its work with `str.find`, anchored `match` calls and short Python loops.
# Its value readers are bounded (a decision never reads more than 300 characters past a value start unless the value is then
# redacted and consumed; a quoted value is read for at most _QUOTED_CAP characters), and scanning resumes after whatever was
# consumed, so the total work is O(n). tests/test_offline.py times 1 MB pathological inputs.
#
# What counts as a secret name (`_kind`). A name is split into words on `_`, `.`, `-` and camelCase (`proxyAuthorization` ->
# proxy, authorization; `APIKey` -> api, key). Then:
#   * Authorization: the last word ends in `authorization` (Authorization, Proxy-Authorization, proxy_authorization, ...);
#   * Cookie: the last word ends in `cookie` (Cookie, Set-Cookie, setCookie);
#   * password-like: the name contains password / passwd / passphrase / passcode, a word is `pwd`, or `pass` is the last
#     word of a longer name (DB_PASS, db.pass). Numeric values are still secrets for these;
#   * bare `pass` or `auth`: only with `=` or as a quoted key (`pass: all green` is prose; `{"auth": "..."}` is not);
#   * generic: the name contains secret / token / credential / authorization / apikey / accesskey / privatekey / sessionid,
#     or ends in the word `key` after a word that is not a database-style one (sort_key, cache_key, public_key, ... are left
#     alone; api_key, signing_key, x-api-key are secrets). A name whose last word is a descriptor such as _type, _count,
#     _url, _file, _name, _expires is not a secret (token_type, password_file, secret_name).
# The separator is `=`, `:`, `:=`, `=>` or URL-encoded `%3D` / `%3A`, with optional spaces, after an optional closing quote
# of a quoted key (`"key"`, `'key'`, `\"key\"` inside an escaped JSON string, `env["KEY"]`). In escaped text a key right after
# `\n`, `\r` or `\t` does not include that letter (`\tsort_key` is `sort_key`).
#
# Values.
#   * Quoted: "...", '...', `...`, bash $'...', and escaped quotes \"...\" inside another string. In "..." / `...` / $'...'
#     a backslash escapes the next character; in '...' it does not (shell rules), so 'abc\' ends at that quote. A value
#     that opened with k backslashes before its quote (k=1 for JSON inside a JSON string) ends at the same quote with the
#     matching escape level. A quoted value may span lines: it runs to its closing quote, except that it stops at a line
#     break when the next line starts like a new key (`NAME=`, `"name":`), so a stray quote does not swallow the next
#     setting; a line break is never consumed as an escaped character (CRLF stays intact). If the quote is never closed
#     the value runs to the end of the text, but at most _QUOTED_CAP (4096) characters are redacted; scanning then
#     resumes, so one stray quote cannot blank a whole transcript. Shorter than 3 characters: not redacted.
#   * Unquoted: up to whitespace, a quote, `,`, `;` or an escaped line break / tab / quote (`\n`, `\r`, `\t`, `\"`) (and `&`, `?`, `#` in a URL query, i.e. after `?` / `&`, or with a
#     URL-encoded separator). Shorter than 6 characters: not redacted. A scheme word (Bearer, Basic, Token, HMAC, OAuth,
#     SSWS, ApiKey, Digest, Negotiate, ...) followed by a credential is written as `Token [redacted]`.
#   * Header shape: `Authorization:`, `Cookie:`, `Set-Cookie:` (and any secret name with `:`) at the start of a line
#     (after indentation and the markers `-`, `>`, `<`, `*`, `#`, `|`, as in YAML lists or `curl -v` output), or at the
#     start of a quoted string (`curl -H "Authorization: ..."`): the whole rest of the line (or of that string) is the value.
#     An Authorization value keeps a known scheme word: `Authorization: Token [redacted]`.
#   * A quoted key may have its value on the next line (`"Authorization":\n  "Token ..."`).
# Not secrets (left unchanged):
#   * the literals null / None / nil / true / false / undefined, and numbers (except for password-like names);
#   * code: with `:` or a spaced `=` (`name = value`), a call (`getpass()`), a subscript (`os.environ["X"]`), and a type
#     annotation (`str | None`, `Optional[str]`, `string`): an annotation's own `= value`, if any, is checked instead;
#   * prose: `authorization:` / `cookie:` in the middle of a line with an unquoted value are redacted only when the value
#     looks like a credential: a token of 16+ characters with letters and digits, or a scheme word then a token of 8+
#     characters that mixes letters and digits or upper and lower case. "Needs authorization: ask the owner" stays.
# Values already redacted are left alone, so redact(redact(x)) == redact(x).

_TOKENS = [re.compile(p) for p in (
    r"xoxe\.[A-Za-z0-9._-]{10,}", r"xox[a-z]-[A-Za-z0-9-]{10,}", r"xapp-[A-Za-z0-9-]{10,}",           # Slack bot / user / app / rotating tokens
    r"https://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{10,}",                 # Slack webhook URLs
    r"gh[pousr]_[A-Za-z0-9]{20,}", r"github_pat_[A-Za-z0-9_]{20,}",                                  # GitHub
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}",                                                                         # OpenAI / Anthropic style keys (sk-ant-, sk-proj-)
    r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b",                                                 # AWS access key ids (bounded)
    r"AIza[0-9A-Za-z_-]{35,}",                                                                        # Google API keys, any length
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",                  # JWT (shape b: starts at a run start)
    r"(?<![0-9])[0-9]{8,12}:[A-Za-z0-9_-]{30,}",                                                     # Telegram bot token (shape b)
)]
# Bearer <token> / Basic <base64>. The run is possessive (`{16,}+`: the engine never gives characters back), then at most
# two `=` of padding. `_schemed_token` leaves a run alone when it is really a secret key name followed by its separator
# (`token_type=bearer\tproxyAuthorization="..."`), so the key/value scanner still sees that key and redacts its value.
_SCHEME_TOKENS = [re.compile(r"(?i)\bBearer[ \t]{1,16}([A-Za-z0-9._~+/-]{16,}+)(={0,2})"),
                  re.compile(r"(?i)\bBasic[ \t]{1,16}([A-Za-z0-9+/]{16,}+)(={0,2})")]
# scheme://user:password@host: starts only at the start of a scheme run (shape b); the password runs to the last `@` before
# a `/` or whitespace (it may contain `@`), so one attempt reads one URL authority and authorities do not overlap.
_URL_AUTH = re.compile(r"(?<![A-Za-z0-9+.\-])([A-Za-z][A-Za-z0-9+.\-]{1,12}://[^\s/:@]{1,64}:)([^\s/]*)@")
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----")

_KC = r"A-Za-z0-9_.\-"                                                                                # characters of a key name
_CAND = re.compile(rf"(?<![{_KC}])(?:[{_KC}]{{121,}}|[{_KC}]{{0,120}}?(?i:pass|pwd|secret|token|credential|key|cookie|session|auth)[{_KC}]*)")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")                                             # split a name on case changes too
_BS = re.compile(r"\\*")
_HWS = re.compile(r"[ \t]*")
_WS_NL = re.compile(r"[ \t\r\n]*")
_LEAD = re.compile(r"(?:[ \t>*#|<]|-(?=[ \t]))*")                                                     # indentation / list and quote markers
_EOL = re.compile(r"[\r\n]")
# An unquoted value: no whitespace, quote, `,` or `;`; a backslash only as `\\` or before a character that is not an escaped line
# break, tab or quote (`\n`, `\r`, `\t`, `\"`, `\'`), so in JSON-escaped text a value stops at its escaped line end. The three
# branches start with different characters, so the repeat cannot backtrack.
_VAL = re.compile(r"(?:[^\s\"'`,;\\]|\\\\|\\(?![nrt\"'`\\]))+")
_VAL_URL = re.compile(r"(?:[^\s\"'`,;&?#\\]|\\\\|\\(?![nrt\"'`\\]))+")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_CAPWORDS = re.compile(r"(?:[A-Z][a-z]+)+")
_NUM = re.compile(r"[+-]?[0-9][0-9_,.]*")
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9_-]{0,31})[ \t]+(?=\S)")
_DIGIT = re.compile(r"[0-9]")
_ALPHA = re.compile(r"[A-Za-z]")
_UPPER = re.compile(r"[A-Z]")
_LOWER = re.compile(r"[a-z]")
_KEYLIKE = re.compile(r"[ \t]*(?:export[ \t]+)?(?:\\*[\"'`])?[A-Za-z_][A-Za-z0-9_.\-]*(?:\\*[\"'`])?[ \t]*(?:[:=](?![:=])|%3[aAdD])")
_QSCAN = {q: re.compile("[\\\\" + q + "\r\n]") for q in "\"'`"}
_HDR_END = {q: re.compile(r"[\r\n]|(?<!\\)" + q) for q in "\"'`"}
_QUOTES = "\"'`"
_QUOTED_CAP = 4096          # most characters of one quoted value that are redacted when its quote is never closed
_PEEK = 300                 # most characters read past a value start to decide whether it is a secret

_LITERALS = frozenset({"null", "none", "nil", "true", "false", "undefined"})
_TYPES = frozenset({"str", "string", "int", "integer", "float", "number", "bool", "boolean", "bytes", "any", "optional", "union",
                    "list", "dict", "secretstr", "object", "unknown", "void", "char"})
_SCHEMES = frozenset({"bearer", "basic", "token", "hmac", "oauth", "ssws", "apikey", "api-key", "digest", "negotiate", "ntlm", "key",
                      "sharedkey", "aws4-hmac-sha256", "signature", "mac", "dpop", "jwt", "splunk"})
_BENIGN = frozenset({"primary", "foreign", "sort", "partition", "cache", "public", "row", "index", "shard", "group", "order", "lookup",
                     "hash", "join", "unique", "composite", "idempotency", "object", "map", "dict", "i18n", "translation", "storage",
                     "routing", "cursor", "page", "field", "column", "file", "item", "record", "entry", "event", "metric", "label",
                     "tag", "natural", "surrogate", "node", "hot", "short", "message", "dedup", "deduplication", "idempotent"})
_DESCRIPTOR = frozenset({"type", "count", "limit", "budget", "usage", "used", "total", "max", "min", "url", "uri", "endpoint", "path",
                         "file", "name", "expiry", "expires", "ttl", "length", "size", "len", "header", "field", "env", "var", "ref",
                         "hint", "policy", "prefix", "format", "enabled", "required", "rotation", "version", "id", "ids"})
_STRONG = ("secret", "token", "credential", "authorization", "apikey", "accesskey", "privatekey", "sessionid")
_PASSWORDISH = ("password", "passwd", "passphrase", "passcode")
NONE, GENERIC, PASSWORD, BARE, AUTH, COOKIE = range(6)
_KIND_CACHE: dict[str, int] = {}


def _classify(words: list[str]) -> int:
    if not words:
        return NONE
    last, joined = words[-1], "".join(words)
    if last.endswith("authorization"):
        return AUTH
    if last.endswith("cookie"):
        return COOKIE
    if len(words) == 1 and last in ("pass", "auth"):
        return BARE
    secret_word = last if len(words) == 1 else None
    if any(w in joined for w in _PASSWORDISH) or "pwd" in words or (last == "pass" and len(words) > 1):
        kind = PASSWORD
    elif any(w in joined for w in _STRONG) or (last == "key" and len(words) > 1 and words[-2] not in _BENIGN
                                               and not words[-2].startswith("dedup")):
        kind = GENERIC
    else:
        return NONE
    if secret_word is None and last in _DESCRIPTOR and not joined.endswith("sessionid") and not joined.endswith("sessionids"):
        return NONE                         # token_type, password_file, secret_name: about a secret, not one
    return kind


def _kind(key: str) -> int:
    short = len(key) <= 64
    if short:
        k = _KIND_CACHE.get(key)
        if k is not None:
            return k
    k = _classify([w.lower() for w in _WORD.findall(key)])
    if short:
        if len(_KIND_CACHE) > 4096:
            _KIND_CACHE.clear()
        _KIND_CACHE[key] = k
    return k


def _credlike(t: str) -> bool:
    """A bare token that reads like a credential: 16+ characters with letters and digits."""
    return len(t) >= 16 and bool(_DIGIT.search(t)) and bool(_ALPHA.search(t))


def _credish(t: str) -> bool:
    """What follows a scheme word: 8+ characters mixing letters and digits, or upper and lower case."""
    return len(t) >= 8 and ((bool(_DIGIT.search(t)) and bool(_ALPHA.search(t))) or (bool(_UPPER.search(t)) and bool(_LOWER.search(t))))


def _close(text: str, n: int, cs: int, qc: str, k: int, esc: bool) -> tuple[int, int, bool]:
    """End of a quoted value whose content starts at `cs`: (content end, value end, closed)."""
    limit = min(n, cs + _QUOTED_CAP)
    rx = _QSCAN[qc]
    p = cs
    while True:
        m = rx.search(text, p, limit)
        if m is None:
            return limit, limit, False             # never closed: to the end of the text, or cut at the cap
        j = m.start()
        ch = text[j]
        if ch == "\\":
            e = _BS.match(text, j, limit).end()
            if e < limit and text[e] == qc:
                r = e - j
                if k == 0:
                    if not esc or r % 2 == 0:
                        return e, e + 1, True
                elif r >= k and (r - k) % (2 * k + 2) == 0:
                    return e - k, e + 1, True
                p = e + 1
            else:
                p = e                              # a backslash never escapes a line break: it is handled as one below
            continue
        if ch == qc:
            if k == 0:
                return j, j + 1, True
            p = j + 1
            continue
        nl = j + 2 if text.startswith("\r\n", j) else j + 1
        if _KEYLIKE.match(text, nl, min(n, nl + _PEEK)):     # bounded look at the next line
            return j, j, False                     # the next line starts a new setting: the value stops before this line break
        p = nl


def _quoted(text: str, n: int, i: int, open_tok: str, qc: str, k: int, esc: bool, kind: int) -> tuple[int, int, str] | None:
    cs = i + len(open_tok)
    ce, ve, _closed = _close(text, n, cs, qc, k, esc)
    content = text[cs:ce]
    s = content.strip()
    if len(s) < 3 or s.lower() in _LITERALS or s == "[redacted]":
        return None
    if kind not in (PASSWORD, BARE) and _NUM.fullmatch(s):
        return None
    close_tok = open_tok[1:] if open_tok[0] == "$" else open_tok
    if kind == AUTH:
        sm = _SCHEME.match(content)
        if sm and sm.group(1).lower() in _SCHEMES:
            if content.startswith("[redacted]", sm.end()):
                return None
            return i, ve, f"{open_tok}{sm.group(1)} [redacted]{close_tok}"
    return i, ve, f"{open_tok}[redacted]{close_tok}"


def _rest(text: str, n: int, i: int, kind: int, hdr_q: str | None) -> tuple[int, int, str] | None:
    """Header shape: the value is the rest of the line (or of the quoted string the header sits in)."""
    m = (_HDR_END[hdr_q] if hdr_q else _EOL).search(text, i)
    e = m.start() if m else n
    while e > i and text[e - 1] in " \t":
        e -= 1
    if e - i < 6:
        return None
    if kind == AUTH:
        sm = _SCHEME.match(text, i, e)
        if sm and sm.group(1).lower() in _SCHEMES:
            if text.startswith("[redacted]", sm.end()):
                return None
            return sm.end(), e, "[redacted]"       # the scheme word stays
    return i, e, "[redacted]"


def _schemed(text: str, n: int, i: int, tok: str, rx: re.Pattern) -> tuple[int, int, str] | None:
    """`Token abc123...` after a key: keep the scheme word, redact the credential after it."""
    j = _HWS.match(text, i + len(tok)).end()
    if j == i + len(tok) or j >= n or text.startswith("[redacted]", j):
        return None
    m2 = rx.match(text, j)
    if m2 is None or m2.end() - j < 3:
        return None
    return j, m2.end(), "[redacted]"


def _annotated(text: str, n: int, e: int, kind: int, url: bool) -> tuple[int, int, str] | None:
    """`name: str | None = value`: a type annotation is not a secret; the value after its `=` (same line) is checked."""
    lim = min(n, e + 200)
    p = text.find("=", e, lim)
    if p < 0 or text.find("\n", e, p) >= 0 or text.find("\r", e, p) >= 0:
        return None
    if text.startswith("==", p) or text.startswith("=>", p) or text[p - 1] in "!<>=":
        return None
    j = _HWS.match(text, p + 1).end()
    return _value(text, n, j, kind, code=True, colon=False, key_quoted=False, header=False, hdr_q=None, url=url, ann=False)


def _value(text: str, n: int, i: int, kind: int, *, code: bool, colon: bool, key_quoted: bool, header: bool,
           hdr_q: str | None, url: bool, ann: bool = True) -> tuple[int, int, str] | None:
    """The value that starts at `i` (after the separator): (start, end, replacement) to redact, or None to leave it."""
    if i >= n or text.startswith("[redacted]", i):
        return None
    c = text[i]
    if c == "$" and text.startswith("$'", i):
        return _quoted(text, n, i, "$'", "'", 0, True, kind)
    if c in _QUOTES or c == "\\":
        b = _BS.match(text, i, min(n, i + 64)).end()
        if b < n and text[b] in _QUOTES:
            qc = text[b]
            return _quoted(text, n, i, text[i:b + 1], qc, b - i, qc != "'" or b > i, kind)
    rx = _VAL_URL if url else _VAL
    m = rx.match(text, i, min(n, i + _PEEK))
    if m is None:
        return None
    tok = m.group()
    low = tok.lower()
    if low in _LITERALS:
        return None
    if kind not in (PASSWORD, BARE) and _NUM.fullmatch(tok) and (len(tok) < _PEEK or _NUM.fullmatch(rx.match(text, i).group())):
        return None
    if code:
        idm = _IDENT.match(text, i, min(n, i + 200))
        if idm:
            e = idm.end()
            nxt = text[e] if e < n else ""
            if nxt == "(":
                return None                        # a call: password = getpass()
            if nxt == "[":
                return _annotated(text, n, e, kind, url) if colon and ann else None   # Optional[str] = ... / os.environ["X"]
            word = idm.group()
            if colon and ann:
                e2 = _HWS.match(text, e).end()
                nx2 = text[e2] if e2 < n else ""
                if (word.lower() in _TYPES and (nx2 == "" or nx2 in "|=,;)]}\r\n")) or (_CAPWORDS.fullmatch(word) and nx2 in ("|", "=")):
                    return _annotated(text, n, e, kind, url)                         # str | None = None, string, SecretStr = ...
    if kind in (AUTH, COOKIE):
        if header or hdr_q:
            return _rest(text, n, i, kind, hdr_q)
        if colon and not key_quoted:               # `authorization:` in the middle of a line: only a credential-looking value
            if _credlike(tok):
                return i, rx.match(text, i).end(), "[redacted]"
            if low in _SCHEMES:
                j = _HWS.match(text, i + len(tok)).end()
                m2 = rx.match(text, j, min(n, j + _PEEK)) if j > i + len(tok) else None
                if m2 and _credish(m2.group()):
                    return j, rx.match(text, j).end(), "[redacted]"
            return None
    elif header and colon and kind != BARE:
        return _rest(text, n, i, kind, None)        # YAML-ish `password: two words` at the start of a line
    if low in _SCHEMES:
        r = _schemed(text, n, i, tok, rx)
        if r is not None:
            return r
    if len(tok) < 6:
        return None
    return i, rx.match(text, i).end(), "[redacted]"


def _bs_run_start(text: str, j: int) -> int:
    """Start of the run of backslashes that ends at `j` (looks back at most 64 characters)."""
    lo = max(0, j - 64)
    while j >= lo and text[j] == "\\":
        j -= 1
    return j + 1


def _scan(text: str) -> str:
    """The key/value pass (see the notes above)."""
    n = len(text)
    out: list[str] = []
    last = pos = 0
    ls = ls_upto = 0          # start of the current line, and how far back we have looked for it
    lead_end = -1
    while pos < n:
        m = _CAND.search(text, pos)
        if m is None:
            break
        ks, ke = m.span()
        pos = ke
        if ks > 0 and text[ks] in "nrt" and text[ks - 1] == "\\" and (ks - _bs_run_start(text, ks - 1)) % 2 == 1:
            ks += 1                                 # `\tsort_key` in JSON-escaped text: the `t` belongs to the escape, not the key
            if ks >= ke:
                continue
        kind = _kind(text[ks:ke])
        if kind == NONE:
            continue
        # the closing quote of a quoted key, then the separator
        i = ke
        key_quoted = False
        c = text[i] if i < n else ""
        if c == "\\" or c in _QUOTES and c:
            j = _BS.match(text, i, min(n, i + 64)).end()
            if j < n and text[j] in _QUOTES:
                key_quoted, i = True, j + 1
                if i < n and text[i] == "]":
                    i += 1
            else:
                continue
        k0 = i
        i = _HWS.match(text, i).end()
        if i >= n:
            break
        c = text[i]
        spaced = i > k0
        url = ks > 0 and text[ks - 1] in "?&"
        if c == "=":
            nx = text[i + 1:i + 2]
            if nx == "=":
                continue
            i += 2 if nx == ">" else 1
            colon, op_code = False, nx == ">"
        elif c == ":":
            nx = text[i + 1:i + 2]
            if nx == ":":
                continue
            if nx == "=":
                i, colon, op_code = i + 2, False, True
            else:
                i, colon, op_code = i + 1, True, False
        elif c == "%" and text[i + 1:i + 2] == "3" and text[i + 2:i + 3] in ("D", "d", "A", "a"):
            colon, op_code, url = text[i + 2] in "Aa", False, True
            i += 3
        else:
            continue
        if kind == BARE and not (key_quoted or not colon):
            continue                                # `the tests pass: all green`
        after = i
        i = _HWS.match(text, i).end()
        code = colon or op_code or (spaced and i > after)
        if key_quoted and (i >= n or text[i] in "\r\n"):
            j = _WS_NL.match(text, i).end()         # `"Authorization":\n  "Token ..."`
            if j < n and (text[j] in _QUOTES or text[j] == "\\"):
                i = j
        # where the key sits on its line (only for the kinds that care)
        header, hdr_q = False, None
        if colon and not key_quoted:
            if ks > ls_upto:
                nl = text.rfind("\n", ls_upto, ks)
                if nl >= 0:
                    ls, lead_end = nl + 1, -1
                ls_upto = ks
            if lead_end < 0:
                lead_end = _LEAD.match(text, ls).end()
            header = ks == lead_end
            if not header and ks > 0 and text[ks - 1] in _QUOTES and (ks - 1 == lead_end or (ks > 1 and text[ks - 2] in " \t([{,=:")):
                hdr_q = text[ks - 1]                # `curl -H "Authorization: ..."`
        r = _value(text, n, i, kind, code=code, colon=colon, key_quoted=key_quoted, header=header, hdr_q=hdr_q, url=url)
        if r is None:
            continue
        vs, ve, rep = r
        out.append(text[last:vs])
        out.append(rep)
        last = pos = ve
    if not out:
        return text
    out.append(text[last:])
    return "".join(out)


def _pem(text: str) -> str:
    out: list[str] = []
    last = pos = 0
    while True:
        m = _PEM_BEGIN.search(text, pos)
        if m is None:
            break
        e = _PEM_END.search(text, m.end())
        end = e.end() if e else len(text)           # cut off: everything after the header is key material
        out.append(text[last:m.start()])
        out.append("[redacted]")
        last = pos = end
    if not out:
        return text
    out.append(text[last:])
    return "".join(out)


def _url_auth(m: re.Match) -> str:
    pw = m.group(2)
    if len(pw) < 3 or pw == "[redacted]":
        return m.group(0)
    return f"{m.group(1)}[redacted]@"


def _schemed_token(m: re.Match) -> str:
    run, pad = m.group(1), m.group(2)
    nxt = m.string[m.end():m.end() + 1]
    sep = (pad == "=" and nxt != "=") or (pad == "" and nxt == ":" and m.string[m.end() + 1:m.end() + 2] != ":")
    if sep and "+" not in run and "/" not in run and (not _DIGIT.search(run) or "_" in run) and _kind(run) != NONE:
        return m.group(0)                          # `bearer API_SECRET=...`: a key name, not a token
    return "[redacted]"


def redact(text: str) -> str:
    """Remove secrets from text that leaves the machine (chat, Jira, Slack). Linear time; idempotent."""
    if not text:
        return text
    text = _pem(text)
    for rx in _TOKENS:
        text = rx.sub("[redacted]", text)
    for rx in _SCHEME_TOKENS:
        text = rx.sub(_schemed_token, text)
    text = _URL_AUTH.sub(_url_auth, text)
    return _scan(text)


def clip(text: str, n: int = MAX_TEXT) -> str:
    text = redact(text or "")
    return text if len(text) <= n else text[: n - 1] + "…"


def _tool_line(name: str, inp: dict) -> str:
    if name == "Bash":
        return "$ " + str(inp.get("command", ""))
    if name in ("Read", "Edit", "Write", "MultiEdit", "NotebookEdit"):
        return f"{name} {inp.get('file_path') or inp.get('notebook_path', '')}"
    if name in ("Grep", "Glob"):
        return f"{name} {inp.get('pattern', '')} {inp.get('path', '')}".strip()
    return f"{name} {json.dumps(inp, ensure_ascii=False)[:600]}"


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")
    return str(content or "")


def events_from_entries(entries: list[dict]) -> list[dict]:
    """Normalise raw transcript lines; bookkeeping entries (costs, latches, api-request blobs, ...) are dropped."""
    out: list[dict] = []
    tools: dict[str, str] = {}
    for e in entries:
        t, ts = e.get("type"), (e.get("timestamp") or "")
        if t not in ("assistant", "user") or e.get("isSidechain"):
            continue
        content = (e.get("message") or {}).get("content")
        if isinstance(content, str):
            if t == "user" and content.strip():
                out.append({"ts": ts, "kind": "you", "text": clip(content)})
            continue
        for b in content or []:
            if not isinstance(b, dict):
                continue
            bt = b.get("type")
            if t == "assistant" and bt == "text" and (b.get("text") or "").strip():
                out.append({"ts": ts, "kind": "say", "text": clip(b["text"])})
            elif t == "assistant" and bt == "thinking" and (b.get("thinking") or "").strip():
                out.append({"ts": ts, "kind": "think", "text": clip(b["thinking"], 1500)})
            elif t == "assistant" and bt == "tool_use":
                tools[b.get("id", "")] = b.get("name", "?")
                out.append({"ts": ts, "kind": "tool", "tool": b.get("name", "?"), "text": clip(_tool_line(b.get("name", "?"), b.get("input") or {}))})
            elif t == "user" and bt == "tool_result":
                out.append({"ts": ts, "kind": "result", "tool": tools.get(b.get("tool_use_id", ""), "?"),
                            "ok": not b.get("is_error"), "text": clip(_result_text(b.get("content")), 1500)})
            elif t == "user" and bt == "text" and (b.get("text") or "").strip():
                out.append({"ts": ts, "kind": "you", "text": clip(b["text"])})
    for i, ev in enumerate(out):
        ev["n"] = i
    return out


def read_events(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    entries: list[dict] = []
    with path.open(errors="replace") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                entries.append(json.loads(line))
            except ValueError:
                continue                    # a half-written last line while Claude is mid-write
    return events_from_entries(entries)


def page(path: Path, since: int | None = None, tail: int = 60, from_ts: str | None = None) -> dict:
    """{events, next, total}: events after `since`, or the last `tail` ones when `since` is None, or (from_ts, a UTC ISO time such as
    a step's start) the first MAX_EVENTS events from then on. `next` is what to ask for next."""
    ev = read_events(path)
    total = len(ev)
    if from_ts and since is None:
        sel = [e for e in ev if (e["ts"] or "") >= from_ts][:MAX_EVENTS]
        return {"events": sel, "next": (sel[-1]["n"] if sel else total - 1), "total": total}
    sel = ev[-tail:] if since is None else [e for e in ev if e["n"] > since]
    return {"events": sel[-MAX_EVENTS:], "next": (sel[-1]["n"] if sel else (since if since is not None else -1)), "total": total}


def local_hms(ts: str) -> str:
    """Transcript times are UTC ('...Z'); show them in the machine's local time."""
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%H:%M:%S")
    except ValueError:
        return (ts or "")[11:19]


ICON = {"say": "💬", "think": "🧠", "tool": "🔧", "result": "↳", "you": "🧑"}


def render_text(events: list[dict], width: int = 300) -> str:
    """Compact plain text for Telegram: one line per event."""
    lines = []
    for e in events:
        txt = " ".join((e["text"] or "").split())
        if len(txt) > width:
            txt = txt[: width - 1] + "…"
        mark = ICON.get(e["kind"], "•") + ("" if e.get("ok", True) else "❌")
        lines.append(f"{local_hms(e['ts'])} {mark} {txt}")
    return "\n".join(lines)
