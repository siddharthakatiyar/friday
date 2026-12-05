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
from urllib.parse import unquote

MAX_TEXT = 4000          # per event, after redaction
MAX_EVENTS = 400         # per request

# ───────────────────────────── redaction ─────────────────────────────
# `redact(text)` runs five passes, each linear in len(text):
#   1. private-key blocks (a BEGIN ... PRIVATE KEY line through its END line, or to the end of the text when it is cut off);
#   2. well-known token formats (_TOKENS), and Bearer / Basic credentials (_SCHEME_TOKENS);
#   3. the password in URL userinfo, `scheme://user:pw@host` (the user and the host are kept);
#   4. names written with percent-escapes in a query string (`api%5Fkey=...`), decoded and judged like any other name;
#   5. a hand-written key/value scanner (`_scan`) for NAME=value, "name": "value", header lines and friends.
#
# Linear time, and why. Python's `re` backtracks, so every pattern here has one of two shapes:
#   (a) a literal prefix, then ONE character class repeated, with nothing after an unbounded repeat but a bounded check
#       (the Bearer / Basic runs are possessive, `{16,}+`, then at most `={0,2}`). An attempt reads one run; it starts only
#       at the literal prefix, consecutive attempts read different runs, and `re.sub` resumes after a match;
#   (b) a pattern that may only start at the beginning of a run of its own class (a negative look-behind for that class)
#       and reads a bounded number of such runs from there. Runs do not overlap, so each run is read by O(1) attempts.
# No pattern nests quantifiers or repeats an alternation whose branches overlap. The scanner finds candidate names with
# one pattern of shape (b), then works with `str.find`, anchored `match` calls given an end bound, and short Python loops.
# Every read that decides something is bounded: an unquoted value is read for at most _PEEK (300) characters, a quoted one
# for at most _QUOTED_CAP (4096). Reading further happens only for text that is then redacted and skipped over (an unquoted
# run longer than _PEEK is redacted whole; a YAML block scalar is replaced whole), and scanning resumes after it, so the
# total work is O(n). A header line's end is first searched for within _QUOTED_CAP characters (beyond that the value is
# redacted, so reading on to its end is paid once), and an already redacted header value is recognised before any search.
# tests/test_offline.py times 1 MB pathological inputs in a subprocess.
#
# Which names hold secrets (`_kind`). A name is split into words on `_`, `.`, `-` and case changes (proxyAuthorization
# gives proxy + authorization, APIKey gives api + key). Then:
#   * an Authorization kind when the last word ends in `authorization` (Proxy-Authorization, proxy_authorization);
#   * a Cookie kind when the last word ends in `cookie` (Cookie, Set-Cookie, setCookie);
#   * password kind when the name contains password / passwd / passphrase / passcode, a word is `pwd`, or `pass` ends a
#     longer name (DB_PASS, db.pass). Numbers are secrets for this kind;
#   * the bare words `pass` and `auth`: only with `=` or as a quoted key ("the tests pass" is prose);
#   * generic when the name contains secret / token / credential / apikey / accesskey / privatekey / sessionid, ends in
#     the word `auth` (basic_auth, PROXY_AUTH; not use_auth or require_auth), or ends in the word `key` after a word that
#     is not database or bookkeeping vocabulary (sort_key, cache_key, public_key, outbox_key stay; api_key, signing_key,
#     x-api-key do not). A name ending in a descriptor (_type, _count, _url, _file, _name, _expires, ...) is not a
#     secret (token_type, password_file), and neither is a counter of `tokens` (max_tokens, input_tokens).
# The separator is `=`, `:`, `:=`, `=>` or URL-encoded %3D / %3A, with optional spaces, after an optional closing quote of
# a quoted key ("key", 'key', escaped \"key\" inside a JSON string, env["KEY"]). In escaped text a name right after
# `\n`, `\r` or `\t` does not include that letter.
#
# Values, in this order:
#   1. Header lines. Authorization, Cookie and Set-Cookie followed by a colon at the start of a line (after indentation
#      and the markers - > < * # |, as in YAML lists or `curl -v` output; also after an escaped \n in JSON-escaped text),
#      or at the start of a quoted string (curl -H "Cookie: ...", also with escaped quotes), take the whole rest of that line
#      or string as the value, before any code check: Cookie: ThemeMode=dark; PHPSESSID=... is redacted. In escaped text
#      the header ends at the quote it opened with at the same escape level (\'...\', \\\"...\\\"), at a quote of an
#      outer string, or at an escaped line break (an odd run of backslashes before n / r). An Authorization value keeps
#      a known scheme word (Token, HMAC, Negotiate, ...): it becomes `Token [redacted]`. Left alone: a lone scheme word, a shell reference ($TOKEN, ${X}, $(cmd)) or an <angle placeholder>, and, at the start of a real line or
#      in a Markdown code span, a Python annotation (`authorization: str | None = None`; then only its `= value` is judged).
#   2. Quoted values, for any secret name: "...", '...', `...`, bash $'...', escaped \"...\" inside another string,
#      Python literals with a b / r / u / f / rb / br / fr / rf prefix, and triple-quoted strings, are redacted when
#      they are 3+ characters long, except literals (null, None, true, ...), numbers and version ranges (^6.0.1) for
#      names other than password kind,
#      a lone shell reference, {placeholder} (f"Bearer {token}") or `...`, and the fetch() credentials modes omit / include /
#      same-origin. Backslash escapes the next character except in shell '...'; a value that opened with
#      k backslashes before its quote ends at the same quote with the matching escape level. A quoted value may span
#      lines, but stops at a line break when the next line starts like a new setting (NAME=, "name":); a quote that is
#      never closed runs to the end of the text, at most _QUOTED_CAP characters. In Markdown, when the name itself sits in
#      a `code span`, the backtick after it closes that span and is never read as a quote.
#   3. Unquoted values run up to whitespace, a quote, `,` or `;`, an escaped \n / \r / \t / \" (and `&`, `?`, `#` in a
#      URL query), and stop before a closing bracket that has no opening one: (max_tokens=100000) keeps its `)`. Then:
#      * code is not a secret: a call (getpass(), kw.get("id")) or subscript (os.environ["X"]), and with a colon a type
#        annotation (str | None, Optional[str], string, SecretStr = ...), whose own `= value` is judged instead. The
#        wrappers SecretStr / SecretBytes / Secret("...") are looked into: their quoted argument is the value;
#      * a scheme word (Bearer, Basic, Token, HMAC, ...) followed by a credential gives `Token [redacted]`, unless what
#        follows is itself a secret name and its separator (auth=bearer aws_secret_access_key = "...");
#      * a literal context redacts any value of 6+ characters except numbers (for names other than password kind),
#        literals and shell references. Literal contexts: a URL query or a URL-encoded separator, an unspaced `=` after an
#        UPPER_CASE name (.env, shell) or a --flag, and a line that starts with an UPPER_CASE name and a colon;
#      * anywhere else (code, prose, JSON, lower-case names) the value must look like a credential: 8+ characters (6+
#        for password kind), not a literal, type word, number (except password kind), shell reference or file path, and
#        either an identifier or attribute chain whose digits sit between letters (hunter2hunter2) or that holds 3+ digits
#        (abcdef123456; a password-kind name accepts any digit), or another value that mixes letters with digits, is 12+
#        characters long, or mixes upper and lower case. Leading unary operators are ignored (++this.reqToken is code).
#        So session_id=session_id, password=getpass(), max_tokens=max_tokens and "can hold a secret: redacted like ..."
#        are left alone;
#      * a line that starts with a secret name and a colon (YAML) redacts the rest of the line when its first word passes
#        the test above; a YAML block scalar (`password: |`) redacts its indented lines, and a value on the next, deeper
#        indented line (`password:` then `  hunter2hunter2`) is judged like an unquoted value;
#      * a secret --flag followed by a space (`--password <pw>`, `--token <tok>` with the value written out): the next argument is judged
#        like a value anywhere else (quoted: 3+ characters; unquoted: only when it looks like a credential).
#   4. Authorization / Cookie with a colon in the middle of a line (prose) are redacted only when the value looks like a
#      credential: 16+ characters with letters and digits, or a scheme word then 8+ characters mixing letters and digits or
#      upper and lower case. "Needs authorization: ask the owner" stays.
# Values already redacted are left alone, so redact(redact(x)) == redact(x).

_TOKENS = [re.compile(p) for p in (
    r"xoxe\.[A-Za-z0-9._-]{10,}", r"xox[a-z]-[A-Za-z0-9-]{10,}", r"xapp-[A-Za-z0-9-]{10,}",           # Slack bot / user / app / rotating tokens
    r"https://hooks\.slack\.com/(?:services|workflows|triggers)/[A-Za-z0-9/_-]{10,}",                 # Slack webhook URLs
    r"gh[pousr]_[A-Za-z0-9]{20,}", r"github_pat_[A-Za-z0-9_]{20,}",                                  # GitHub
    r"(?<![A-Za-z0-9])sk-[A-Za-z0-9_-]{20,}",                                                         # OpenAI / Anthropic style keys (sk-ant-, sk-proj-)
    r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA)[0-9A-Z]{16}\b",                                                 # AWS access key ids (bounded)
    r"AIza[0-9A-Za-z_-]{35,}",                                                                        # Google API keys, any length
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}",                  # JWT (shape b: starts at a run start)
    r"(?<![0-9])[0-9]{8,12}:[A-Za-z0-9_-]{30,}",                                                     # bot token, Telegram-style (shape b; kept for legacy logs)
)]
# Bearer <token> / Basic <base64>. The run is possessive (`{16,}+`: the engine never gives characters back), then at most
# two `=` of padding. `_schemed_token` leaves a run alone when it is really a secret name followed by its separator, with or
# without spaces (token_type=bearer proxyAuthorization = "..."), so the key/value scanner still sees that name.
_SCHEME_TOKENS = [re.compile(r"(?i)\bBearer[ \t]{1,16}([A-Za-z0-9._~+/-]{16,}+)(={0,2})"),
                  re.compile(r"(?i)\bBasic[ \t]{1,16}([A-Za-z0-9+/]{16,}+)(={0,2})")]
# scheme://user:pw@host (also postgresql+asyncpg://, and redis://:pw@ with no user): starts only at the start of a scheme run
# (shape b). The userinfo has a colon and stops at
# whitespace, `/ ? #`, quotes, `,` and `;`, so an e-mail address later in a query or a JSON document is never part of it;
# the password may hold `@` (it runs to the last `@` that is followed by a host character).
_URL_AUTH = re.compile(r"(?<![A-Za-z0-9+.\-])([A-Za-z][A-Za-z0-9+.\-]{1,24}://[^\s/:@?#\"'`,;]{0,64}:)([^\s/?#\"'`,;]*)@(?=[A-Za-z0-9\[])")
_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
_PEM_END = re.compile(r"-----END [A-Z ]{0,40}PRIVATE KEY(?: BLOCK)?-----")
# a query parameter whose name is written with percent-escapes (`api%5Fkey=`): shape (b), name bounded, value possessive
_PCT_KEY = re.compile(r"(?<![A-Za-z0-9%_.\-])((?:[A-Za-z0-9_.\-]|%(?!3[DdAa])[0-9A-Fa-f]{2}){1,64}+)(=|%3[Dd])([^&\s#?)\"'`;,]{6,}+)")

_KC = r"A-Za-z0-9_.\-"                                                                                # characters of a key name
_CAND = re.compile(rf"(?<![{_KC}])(?:[{_KC}]{{121,}}|[{_KC}]{{0,120}}?(?i:pass|pwd|secret|token|credential|key|cookie|session|auth)[{_KC}]*)")
_WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")                                             # split a name on case changes too
_BS = re.compile(r"\\*")
_HWS = re.compile(r"[ \t]*")
_WS_NL = re.compile(r"[ \t\r\n]*")
_LEAD = re.compile(r"(?:[ \t>*#|<]|-(?=[ \t]))*")                                                     # indentation / list and quote markers
_EOL = re.compile(r"[\r\n]")
_ESC_SCAN = re.compile(r"[\\\r\n\"'`]")                                                           # what can end a header line in escaped text
_ESC_EOL = ('"', 1, 0)      # a header line after an escaped line break (JSON-escaped text): see _esc_stop
# An unquoted value: no whitespace, quote, `,` or `;`; a backslash only as `\\` or before a character that is not an escaped line
# break, tab or quote (`\n`, `\r`, `\t`, `\"`, `\'`), so in JSON-escaped text a value stops at its escaped line end. The three
# branches start with different characters, so the repeat cannot backtrack.
_VAL = re.compile(r"(?:[^\s\"'`,;\\]|\\\\|\\(?![nrt\"'`\\]))+")
_VAL_URL = re.compile(r"(?:[^\s\"'`,;&?#\\]|\\\\|\\(?![nrt\"'`\\]))+")
_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_.]*")
_IDCHAIN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_KEYNAME = re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{0,120}")
_SEP_AHEAD = re.compile(r"(?:\\*[\"'`])?[ \t]{0,16}(?:=(?!=)|:(?!:)|%3[DdAa])")
_ENVNAME = re.compile(r"-*[A-Z][A-Z0-9_]*")
_CAPWORDS = re.compile(r"(?:[A-Z][a-z]+)+")
_NUM = re.compile(r"[+-]?[0-9][0-9_,.]*")
_VERSION = re.compile(r"[\^~<>=v]{0,3}[0-9]+(?:\.[0-9]+){1,3}(?:[-+][0-9A-Za-z.]{1,20})?")
_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9_-]{0,31})[ \t]+(?=\S)")
_DIGIT = re.compile(r"[0-9]")
_ALPHA = re.compile(r"[A-Za-z]")
_UPPER = re.compile(r"[A-Z]")
_LOWER = re.compile(r"[a-z]")
_LDL = re.compile(r"[A-Za-z][0-9]+[A-Za-z]")                                                         # digits between letters: hunter2hunter2
_PATHLIKE = re.compile(r"(?:~|\.{1,2})?(?:/[A-Za-z0-9_.@+\-]+)+/?")
_CLOSER = re.compile(r"[)\]}]")
_BRACKETED = re.compile(r"\[[^\[\]\n]*\]")
_SCHEME_SPLIT = re.compile(r"[\s|/,]+")
_REF = re.compile(r"\$(?:\{\{[^{}\n]{1,100}\}\}|\{[^{}\n]{1,100}\}|\([^()\n]{1,200}\)|[A-Za-z_][A-Za-z0-9_]{0,100})|<[^<>\n]{1,100}>"
                  r"|\{[A-Za-z_][^{}\n]{0,200}\}|\.{3}|…")
_BLOCK = re.compile(r"[|>][+-]?[ \t]*(?=[\r\n])")
_KEYLIKE = re.compile(r"[ \t]*(?:export[ \t]+)?(?:\\*[\"'`])?[A-Za-z_][A-Za-z0-9_.\-]*(?:\\*[\"'`])?[ \t]*(?:[:=](?![:=])|%3[aAdD])")
_QSCAN = {q: re.compile("[\\\\" + q + "\r\n]") for q in "\"'`"}
_HDR_END = {q: re.compile(r"[\r\n]|(?<!\\)" + q) for q in "\"'`"}
_QUOTES = "\"'`"
_PREFIX2 = frozenset({"rb", "br", "fr", "rf"})
_QUOTED_CAP = 4096          # most characters of one quoted value that are redacted when its quote is never closed
_PEEK = 300                 # most characters read past a value start to decide whether it is a secret

_LITERALS = frozenset({"null", "none", "nil", "true", "false", "undefined"})
_FETCH_MODES = frozenset({"omit", "include", "same-origin"})                                          # fetch(..., {credentials: "omit"})
_TYPES = frozenset({"str", "string", "int", "integer", "float", "number", "bool", "boolean", "bytes", "any", "optional", "union",
                    "list", "dict", "secretstr", "object", "unknown", "void", "char"})
_WRAPPERS = frozenset({"secretstr", "secretbytes", "secret"})
_SCHEMES = frozenset({"bearer", "basic", "token", "hmac", "oauth", "ssws", "apikey", "api-key", "digest", "negotiate", "ntlm", "key",
                      "sharedkey", "aws4-hmac-sha256", "signature", "mac", "dpop", "jwt", "splunk"})
_BENIGN = frozenset({"primary", "foreign", "sort", "partition", "cache", "public", "row", "index", "shard", "group", "order", "lookup",
                     "hash", "join", "unique", "composite", "idempotency", "object", "map", "dict", "i18n", "translation", "storage",
                     "routing", "cursor", "page", "field", "column", "file", "item", "record", "entry", "event", "metric", "label",
                     "tag", "natural", "surrogate", "node", "hot", "short", "message", "dedup", "deduplication", "idempotent",
                     "ledger", "outbox", "inbox", "kv", "state", "queue", "lock", "bucket", "dedupe", "registry", "config", "setting",
                     "settings", "env", "pref", "preference", "react", "list", "table", "menu", "nav", "tab", "route", "sidebar",
                     "focus", "query", "data", "render", "local", "printable", "keyboard", "shortcut", "modifier", "ticket", "issue",
                     "jira", "project", "board", "epic", "sprint"})
_AUTH_FLAGS = frozenset({"require", "requires", "required", "use", "uses", "no", "skip", "enable", "enabled", "disable", "disabled",
                         "need", "needs", "with", "without", "has", "is", "allow", "allowed", "o", "pre", "re", "un", "mfa", "two", "factor"})
_DESCRIPTOR = frozenset({"type", "count", "limit", "budget", "usage", "used", "total", "max", "min", "url", "uri", "endpoint", "path",
                         "file", "name", "expiry", "expires", "ttl", "length", "size", "len", "header", "field", "env", "var", "ref",
                         "hint", "policy", "prefix", "format", "enabled", "required", "rotation", "version", "id", "ids"})
_STRONG = ("secret", "token", "credential", "authorization", "apikey", "accesskey", "privatekey", "sessionid")
_PASSWORDISH = ("password", "passwd", "passphrase", "passcode")
_NOT_TOKEN = frozenset({"tokens", "tokenizer", "tokenizers", "tokenize", "tokenized", "tokenizing", "tokenization"})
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
    strong = "".join(w for w in words if w not in _NOT_TOKEN)          # max_tokens (a counter), css-tokenizer: not tokens
    if any(w in joined for w in _PASSWORDISH) or "pwd" in words or (last == "pass" and len(words) > 1):
        kind = PASSWORD
    elif (any(w in strong for w in _STRONG)
          or (last == "key" and len(words) > 1 and words[-2] not in _BENIGN and not words[-2].startswith("dedup"))
          or (last == "auth" and len(words) > 1 and words[-2] not in _AUTH_FLAGS)):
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


def _is_ref(v: str) -> bool:
    """A shell reference or a placeholder, not a value: $TOKEN, ${X}, ${{ secrets.X }}, $(cat f), <your token>."""
    return len(v) <= 210 and _REF.fullmatch(v) is not None


def _lone_schemes(v: str) -> bool:
    """Only scheme words: `Bearer`, `Bearer|Basic`, `Token / HMAC`."""
    parts = [p for p in _SCHEME_SPLIT.split(v.lower()) if p]
    return bool(parts) and all(p in _SCHEMES for p in parts)


def _looks_cred(t: str, kind: int) -> bool:
    """An unquoted value outside a literal context: does it read like a credential rather than code or prose?"""
    pw = kind in (PASSWORD, BARE)
    if len(t) < (6 if pw else 8):
        return False
    low = t.lower()
    if low in _LITERALS or low in _TYPES or _is_ref(t):
        return False
    if _NUM.fullmatch(t):
        return pw
    t = t.lstrip("+-!~*&") or t                                     # ++this.reqToken, !ready: an expression
    has_digit = bool(_DIGIT.search(t))
    if _IDCHAIN.fullmatch(t):                                       # a name or attribute chain: code unless its digits say otherwise
        if not has_digit:
            return False
        if _LDL.search(t):
            return True
        return pw or sum(c.isdigit() for c in t) >= 3
    if _PATHLIKE.fullmatch(t) and not _LDL.search(t):
        return False                                                # /usr/bin/pmset, ~/.config/x
    if not _ALPHA.search(t):
        return pw
    return has_digit or len(t) >= 12 or (bool(_UPPER.search(t)) and bool(_LOWER.search(t)))


def _unbalanced_cut(tok: str) -> str:
    """Cut an unquoted value before a closing bracket that has no opening bracket before it: `(max_tokens=100000)`."""
    m = _CLOSER.search(tok)
    while m is not None:
        j = m.start()
        opener = {")": "(", "]": "[", "}": "{"}[tok[j]]
        if tok.count(opener, 0, j) <= tok.count(tok[j], 0, j):
            return tok[:j]
        m = _CLOSER.search(tok, j + 1)
    return tok


def _keysep_at(text: str, n: int, j: int) -> bool:
    """Does a secret name followed by its separator start at `j`? (`aws_secret_access_key = `, `proxyAuthorization=`)"""
    km = _KEYNAME.match(text, j, min(n, j + 121))
    if km is None or _kind(km.group()) == NONE:
        return False
    return _SEP_AHEAD.match(text, km.end(), min(n, km.end() + 80)) is not None


def _run_end(rx: re.Pattern, text: str, n: int, j: int, m: re.Match) -> int:
    """End of a value run whose first _PEEK characters matched as `m`: read on only when it was cut there (and is then consumed)."""
    if m.end() == j + _PEEK and m.end() < n:
        return rx.match(text, j).end()
    return m.end()


def _opener(text: str, n: int, i: int) -> tuple[str, str, str, int, bool, bool] | None:
    """A quote that opens a value at `i`: (open token, close token, quote char, backslash level, backslash escapes, triple)."""
    c = text[i]
    if c == "$":
        return ("$'", "'", "'", 0, True, False) if text.startswith("$'", i) else None
    j = i
    if c in "bBrRuUfF":                                 # Python string prefixes: b"", r'', rb"", f"", u''
        j = i + 1
        if j < n and (c + text[j]).lower() in _PREFIX2:
            j += 1
        if j < n and text[j] == "\\":                 # b\"...\" inside JSON-escaped text
            b = _BS.match(text, j, min(n, j + 64)).end()
            if b < n and text[b] in "\"'":
                return text[i:b + 1], text[j:b + 1], text[b], b - j, True, False
            return None
        if j >= n or text[j] not in "\"'":
            return None
    if text.startswith('"""', j) or text.startswith("'''", j):
        return text[i:j + 3], text[j] * 3, text[j], 0, True, True
    if j > i:
        return text[i:j + 1], text[j], text[j], 0, True, False
    if c in _QUOTES or c == "\\":
        b = _BS.match(text, i, min(n, i + 64)).end()
        if b < n and text[b] in _QUOTES:
            qc = text[b]
            tok = text[i:b + 1]
            if b > i and qc != "`" and text.startswith(tok * 2, b + 1):
                return tok * 3, tok * 3, qc, 0, True, True       # \"\"\"...\"\"\" inside JSON-escaped text
            return tok, tok, qc, b - i, qc != "'" or b > i, False
    return None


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


def _quoted(text: str, n: int, i: int, q: tuple[str, str, str, int, bool, bool], kind: int) -> tuple[int, int, str] | None:
    open_tok, close_tok, qc, k, esc, triple = q
    cs = i + len(open_tok)
    if triple:
        limit = min(n, cs + _QUOTED_CAP)
        p = text.find(close_tok, cs, limit)
        ce, ve = (p, p + 3) if p >= 0 else (limit, limit)
    else:
        ce, ve, _closed = _close(text, n, cs, qc, k, esc)
    content = text[cs:ce]
    s = content.strip()
    if len(s) < 3 or s.lower() in _LITERALS or s == "[redacted]" or _is_ref(s) or s in _FETCH_MODES:
        return None
    if kind not in (PASSWORD, BARE) and (_NUM.fullmatch(s) or _VERSION.fullmatch(s)):
        return None                                # a number, or a version range ("tough-cookie": "^6.0.1")
    if kind == AUTH:
        if _lone_schemes(s):
            return None                            # "Bearer " + tok
        sm = _SCHEME.match(content)
        if sm and sm.group(1).lower() in _SCHEMES:
            if content.startswith("[redacted]", sm.end()) or _is_ref(content[sm.end():].strip()):
                return None                        # f"Bearer {config.SLACK_BOT_TOKEN}", `Bearer ${tok}`
            return i, ve, f"{open_tok}{sm.group(1)} [redacted]{close_tok}"
    return i, ve, f"{open_tok}[redacted]{close_tok}"


def _depth(r: int) -> int:
    """Nesting depth a run of `r` backslashes escapes the next character to: 0 none (r even), 1 `\\"`, 2 `\\\\\\"`, 3 seven."""
    return (r ^ (r + 1)).bit_length() - 1


def _esc_stop(text: str, i: int, limit: int, quotes: str, qdepth: int, nldepth: int, k: int = -1) -> int:
    """End of a header line inside escaped text, searched only up to `limit`. The line ends at a raw line break, at a quote in
    `quotes` escaped to `qdepth` or less (the string the header sits in, or one around it, closes), or at an escaped line break
    (`\\n`, `\\\\\\n`: an odd run of backslashes is one escaped backslash pair short of `\\n`) whose backslash run has at most `nldepth`
    trailing zero bits. A quote after exactly `k` backslashes (the run the header opened with) closes it, run and all.
    Every backslash run is measured once and skipped, so the scan is linear in limit - i."""
    p = i
    while True:
        m = _ESC_SCAN.search(text, p, limit)
        if m is None:
            return limit
        j = m.start()
        ch = text[j]
        if ch in "\r\n":
            return j
        if ch != "\\":
            if ch in quotes and qdepth >= 0:
                return j
            p = j + 1
            continue
        e = _BS.match(text, j, limit).end()
        if e >= limit:
            return limit
        r, c = e - j, text[e]
        if c in "nr" and ((r & -r).bit_length() - 1) <= nldepth:
            return e - 1 - ((1 << ((r & -r).bit_length() - 1)) - 1)
        if c in quotes and r == k:
            return j
        if c in quotes and _depth(r) <= qdepth:
            return e - ((1 << _depth(r)) - 1)
        p = e if c in "\r\n" else e + 1


def _rest(text: str, n: int, i: int, kind: int, end: re.Pattern | tuple) -> tuple[int, int, str] | None:
    """Header shape: the value is the rest of the line (or of the quoted string the header sits in). An already redacted value
    (after an optional scheme word) is recognised before anything is searched. The end is looked for within _QUOTED_CAP
    characters first; only a value that is certainly redacted (no end there) is read on to its end, and all of it is then
    skipped, so no text is searched twice."""
    s = i
    sm = _SCHEME.match(text, i, min(n, i + 48)) if kind == AUTH else None
    if sm and sm.group(1).lower() in _SCHEMES:
        s = sm.end()                               # the scheme word stays
    else:
        sm = None
    if text.startswith("[redacted]", s):
        return None
    def stop(lo: int, hi: int) -> int:
        if isinstance(end, re.Pattern):
            m = end.search(text, lo, hi)
            return m.start() if m else hi
        return _esc_stop(text, lo, hi, *end)
    limit = min(n, i + _QUOTED_CAP)
    e = stop(i, limit)
    if e == limit < n:
        e = stop(limit, n)      # no end within the cap: the value is redacted below, so reading on to its end is paid once
    while e > i and text[e - 1] in " \t":
        e -= 1
    if e - i < 6:
        return None
    if sm is not None and s >= e:
        s = i
    if kind == AUTH and s == i and e - i <= 64 and _lone_schemes(text[i:e]):
        return None                                # scheme words alone: `Authorization: Bearer|Basic` in prose
    if e - s <= _PEEK and _is_ref(text[s:e]):
        return None
    return s, e, "[redacted]"


def _schemed(text: str, n: int, i: int, tok: str, rx: re.Pattern) -> tuple[int, int, str] | None:
    """`Token abc123...` after a key: keep the scheme word, redact the credential after it."""
    j = _HWS.match(text, i + len(tok), min(n, i + len(tok) + 16)).end()
    if j == i + len(tok) or j >= n or text.startswith("[redacted]", j) or _keysep_at(text, n, j):
        return None
    m2 = rx.match(text, j, min(n, j + _PEEK))
    if m2 is None or m2.end() - j < 3 or _is_ref(m2.group()):
        return None
    return j, _run_end(rx, text, n, j, m2), "[redacted]"


def _annotation(text: str, n: int, i: int) -> int | None:
    """End of a type annotation that starts at `i` (`str | None`, `Optional[str]`, `SecretStr = ...`), or None."""
    idm = _IDENT.match(text, i, min(n, i + 200))
    if idm is None:
        return None
    e, word = idm.end(), idm.group()
    e2 = _HWS.match(text, e, min(n, e + 16)).end()
    nx2 = text[e2] if e2 < n else ""
    spaced_eq = nx2 == "=" and e2 > e and not text.startswith("==", e2)     # `str = ...`; `String=dark` is a cookie, not code
    if word.lower() in _TYPES and (nx2 == "" or nx2 in "|,)][\r\n" or spaced_eq):
        return e
    if _CAPWORDS.fullmatch(word) and (nx2 == "|" or spaced_eq):
        return e
    return None


def _annotated(text: str, n: int, e: int, kind: int, url: bool) -> tuple[int, int, str] | None:
    """`name: str | None = value`: a type annotation is not a secret; the value after its `=` (same line) is checked."""
    lim = min(n, e + 200)
    p = text.find("=", e, lim)
    if p < 0 or text.find("\n", e, p) >= 0 or text.find("\r", e, p) >= 0:
        return None
    if text.startswith("==", p) or text.startswith("=>", p) or text[p - 1] in "!<>=":
        return None
    seg = _BRACKETED.sub("", _BRACKETED.sub("", text[e:p]))
    if "," in seg or ";" in seg or "(" in seg:
        return None                                 # `token: str, retries=3`: that `=` belongs to the next parameter
    j = _HWS.match(text, p + 1, min(n, p + 17)).end()
    return _value(text, n, j, kind, colon=False, key_quoted=False, header=False, hdr_end=None, url=url, literal=False,
                  in_span=False, ann=False)


def _block(text: str, n: int, i: int, col: int) -> tuple[int, int, str] | None:
    """A YAML block scalar (`password: |`): the following lines indented deeper than the key are the value. The block is walked
    line by line to its end and replaced whole (no character cap), so a second pass finds nothing left: redact stays idempotent."""
    m = _EOL.search(text, i, min(n, i + 64))
    if m is None:
        return None
    start = p = m.end() + (1 if text.startswith("\r\n", m.start()) else 0)
    limit = n                                       # the whole indented block, however long: all of it is redacted and skipped
    end = start
    while p < limit:
        q = text.find("\n", p, limit)
        q = limit if q < 0 else q
        line = text[p:q].rstrip("\r")
        if line.strip():
            if len(line) - len(line.lstrip(" \t")) <= col:
                break
            end = p + len(line)
        p = q + 1
    if end <= start:
        return None
    ind = text[start:end]
    ind = ind[:len(ind) - len(ind.lstrip(" \t"))]
    return start, end, f"{ind}[redacted]"


def _value(text: str, n: int, i: int, kind: int, *, colon: bool, key_quoted: bool, header: bool, hdr_end: re.Pattern | tuple | None,
           url: bool, literal: bool, in_span: bool, ann: bool = True, col: int = 0) -> tuple[int, int, str] | None:
    """The value that starts at `i` (after the separator): (start, end, replacement) to redact, or None to leave it."""
    if i >= n or text.startswith("[redacted]", i):
        return None
    # 1. a header line: before any code heuristic
    if kind in (AUTH, COOKIE) and hdr_end is not None:
        if ann and (hdr_end is _EOL or hdr_end is _HDR_END["`"]):          # a real line or a `code span`, not a "string"
            e = _annotation(text, n, i)
            if e is not None:
                return _annotated(text, n, e, kind, url)
        return _rest(text, n, i, kind, hdr_end)
    # 2. quoted
    q = _opener(text, n, i)
    if q is not None:
        if q[2] == "`" and q[3] == 0 and in_span:
            return None                             # Markdown: the name is in a code span and this backtick closes it
        return _quoted(text, n, i, q, kind)
    # 3. unquoted
    rx = _VAL_URL if url else _VAL
    lim = min(n, i + _PEEK)
    m = rx.match(text, i, lim)
    if m is None:
        return None
    if m.end() == lim and lim < n:
        return i, rx.match(text, i).end(), "[redacted]"     # 300+ characters without a break: neither code nor prose
    tok = _unbalanced_cut(m.group())
    if not tok:
        return None
    low = tok.lower()
    if low in _LITERALS:
        return None
    if header and colon and _BLOCK.match(text, i, min(n, i + 32)):
        return _block(text, n, i, col)
    if not url:
        idm = _IDENT.match(text, i, min(n, i + 200))
        if idm:
            e = idm.end()
            nxt = text[e] if e < n else ""
            if nxt == "(":
                if idm.group().rsplit(".", 1)[-1].lower() in _WRAPPERS and e + 1 < n:
                    q = _opener(text, n, e + 1)             # SecretStr("..."): the argument is the value
                    if q is not None:
                        return _quoted(text, n, e + 1, q, kind)
                return None                                 # a call: password = getpass()
            if nxt == "[":
                return _annotated(text, n, e, kind, url) if colon and ann else None   # Optional[str] = ... / os.environ["X"]
            if colon and ann and _annotation(text, n, i) is not None:
                return _annotated(text, n, e, kind, url)    # str | None = None, string, SecretStr = ...
    if kind in (AUTH, COOKIE) and colon and not key_quoted:     # in the middle of a line: only a credential-looking value
        if _credlike(tok):
            return i, i + len(tok), "[redacted]"
        if low in _SCHEMES:
            j = _HWS.match(text, i + len(tok), min(n, i + len(tok) + 16)).end()
            m2 = rx.match(text, j, min(n, j + _PEEK)) if j > i + len(tok) else None
            if m2 and _credish(m2.group()) and not _keysep_at(text, n, j):
                return j, _run_end(rx, text, n, j, m2), "[redacted]"
        return None
    if low in _SCHEMES:
        r = _schemed(text, n, i, tok, rx)
        if r is not None:
            return r
    if header and colon and kind != BARE:           # `name: value` at the start of a line (YAML): the rest of the line
        if literal or _looks_cred(tok, kind):
            return _rest(text, n, i, kind, hdr_end if hdr_end is not None else _EOL)
        return None
    if literal:
        if len(tok) < 6 or _is_ref(tok) or (kind not in (PASSWORD, BARE) and _NUM.fullmatch(tok)):
            return None
        return i, i + len(tok), "[redacted]"
    if _looks_cred(tok, kind):
        return i, i + len(tok), "[redacted]"
    return None


def _bs_run_start(text: str, j: int) -> int:
    """Start of the run of backslashes that ends at `j` (looks back at most 64 characters)."""
    lo = max(0, j - 64)
    while j >= lo and text[j] == "\\":
        j -= 1
    return j + 1


def _escaped_eol_before(text: str, p: int) -> bool:
    """Is `p` right after an escaped line break (`\\n` / `\\r` in JSON-escaped text), give or take indentation?"""
    lo = max(0, p - 64)
    while p > lo and text[p - 1] in " \t":
        p -= 1
    return p >= 2 and text[p - 1] in "nr" and text[p - 2] == "\\" and (p - 1 - _bs_run_start(text, p - 2)) % 2 == 1


def _scan(text: str) -> str:
    """The key/value pass (see the notes above)."""
    n = len(text)
    out: list[str] = []
    last = pos = 0
    ls = ls_upto = 0          # start of the current line, and how far back we have looked for it
    lead_end = -1
    bt_pos, bt_odd = 0, False  # backticks seen on the current line up to bt_pos: odd = inside a Markdown code span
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
        name = text[ks:ke]
        kind = _kind(name)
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
        i = _HWS.match(text, i, min(n, i + 64)).end()
        if i >= n:
            break
        c = text[i]
        spaced = i > k0
        url = ks > 0 and text[ks - 1] in "?&"
        eq = False
        if c == "=":
            nx = text[i + 1:i + 2]
            if nx == "=":
                continue
            i += 2 if nx == ">" else 1
            colon, eq = False, nx != ">"
        elif c == ":":
            nx = text[i + 1:i + 2]
            if nx == ":":
                continue
            if nx == "=":
                i, colon = i + 2, False
            else:
                i, colon = i + 1, True
        elif c == "%" and text[i + 1:i + 2] == "3" and text[i + 2:i + 3] in ("D", "d", "A", "a"):
            colon, url = text[i + 2] in "Aa", True
            i += 3
        elif spaced and name.startswith("--") and kind != BARE and not key_quoted and c not in "\r\n-|&;<>":
            # `mysql --password <pw>`, `cli --token <tok>`: the next argument, only when it reads like a credential
            r = _value(text, n, i, kind, colon=False, key_quoted=False, header=False, hdr_end=None, url=False, literal=False,
                       in_span=False, ann=False)
            if r is not None:
                vs, ve, rep = r
                out.append(text[last:vs])
                out.append(rep)
                last = pos = ve
            continue
        else:
            continue
        if kind == BARE and not (key_quoted or not colon):
            continue                                # `the tests pass: all green`
        after = i
        i = _HWS.match(text, i, min(n, i + 64)).end()
        spaced = spaced or i > after
        # where the key sits on its line
        header, hdr_end = False, None
        if colon and not key_quoted:
            if ks > ls_upto:
                nl = text.rfind("\n", ls_upto, ks)
                if nl >= 0:
                    ls, lead_end = nl + 1, -1
                ls_upto = ks
            if lead_end < 0:
                lead_end = _LEAD.match(text, ls).end()
            if ks == lead_end:
                header, hdr_end = True, _EOL
            elif _escaped_eol_before(text, ks):
                header, hdr_end = True, _ESC_EOL        # a header line inside JSON-escaped text
            elif ks > 0 and text[ks - 1] in _QUOTES and (ks - 1 == lead_end or (ks > 1 and text[ks - 2] in " \t([{,=:")):
                hdr_end = _HDR_END[text[ks - 1]]        # `curl -H "Authorization: ..."`
            elif ks > 1 and text[ks - 1] in "\"'" and text[ks - 2] == "\\":
                b = _bs_run_start(text, ks - 2)
                if b == lead_end or (b > 0 and text[b - 1] in " \t([{,=:"):
                    d = _depth(ks - 1 - b)              # the same inside escaped text: curl -H \"Cookie: ...\", \'Cookie: ...\'
                    hdr_end = (text[ks - 1], d, d, ks - 1 - b)      # ends at that quote (or an outer one), or a line break of that string
        if (key_quoted or header) and (i >= n or text[i] in "\r\n"):
            j = _WS_NL.match(text, i).end()         # `"Authorization":\n  "Token ..."`, YAML `password:\n  "..."`
            if j < n and (text[j] in _QUOTES or text[j] == "\\" or (header and j - (text.rfind("\n", 0, j) + 1) > ks - ls)):
                i, header, hdr_end, colon = j, False, None, key_quoted
        # Markdown code spans: count backticks on this line up to the value
        if ks > bt_pos:
            nl = text.rfind("\n", bt_pos, ks)
            if nl >= 0:
                bt_odd = text.count("`", nl + 1, ks) % 2 == 1
            else:
                bt_odd ^= text.count("`", bt_pos, ks) % 2 == 1
            bt_pos = ks
        in_span = bt_odd ^ (text.count("`", ks, i) % 2 == 1)
        envname = _ENVNAME.fullmatch(name) is not None
        cli = name.startswith("-")
        literal = url or (eq and not spaced and (envname or cli)) or (header and colon and envname)
        r = _value(text, n, i, kind, colon=colon, key_quoted=key_quoted, header=header, hdr_end=hdr_end, url=url, literal=literal,
                   in_span=in_span, col=ks - ls)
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
    run = m.group(1)
    if "+" not in run and "/" not in run and (not _DIGIT.search(run) or "_" in run) and _keysep_at(m.string, len(m.string), m.start(1)):
        return m.group(0)                          # `bearer API_SECRET=...`, `bearer aws_secret_access_key = ...`: a name, not a token
    return "[redacted]"


def _pct_key(m: re.Match) -> str:
    name, val = m.group(1), m.group(3)
    if "%" not in name or val.startswith("[redacted]") or _kind(unquote(name)) == NONE:
        return m.group(0)
    return f"{name}{m.group(2)}[redacted]"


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
    if "%" in text:
        text = _PCT_KEY.sub(_pct_key, text)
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
    """Compact plain text for chat: one line per event."""
    lines = []
    for e in events:
        txt = " ".join((e["text"] or "").split())
        if len(txt) > width:
            txt = txt[: width - 1] + "…"
        mark = ICON.get(e["kind"], "•") + ("" if e.get("ok", True) else "❌")
        lines.append(f"{local_hms(e['ts'])} {mark} {txt}")
    return "\n".join(lines)
