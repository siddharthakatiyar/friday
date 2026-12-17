"""Approval gate, deliberately narrow (the owner runs in bypass mode and does not want to be asked about routine things).

A 🔐 card is only for:
  * any `gh pr create` outside a 🚀 Ship turn (inside one a plain `gh pr create` is allowed). Drafts were allowed in any turn
    from 2026-11-12 to 2026-12-10; agents opened one at the end of every work turn, which duplicated the Ship button,
  * `gh pr merge` and `gh pr close`,
  * actions that post as the owner: `gh pr comment|review`, `gh issue create|comment|close|edit`, `twg` Jira write verbs,
    and Slack/Atlassian/GitHub/Linear/Notion MCP write tools.
Everything else (git push incl. force, git merge, gh api/release/repo, ...) is not gated.
"""
from __future__ import annotations

import bisect
import re
import shlex
from dataclasses import dataclass

# Outward-facing actions that always need the owner's tap, regardless of permission mode/allow rules.
GATED_BASH = re.compile(
    r"""(?:^|[\s;&|(`$])(?:
        gh\s+pr\s+(?:create|merge|close|comment|review)\b
      | gh\s+issue\s+(?:create|comment|close|edit)\b
      | twg\b[^\n;&|]*\b(?:create|transition|comment|update|edit|delete|archive|assign|link|bulk-\w+|clone|share|publish|send|upload)\b
    )""",
    re.X | re.I,
)
GATED_TOOL = re.compile(
    r"^mcp__.*(?:slack|atlassian|jira|confluence|linear|notion|github).*"
    r"(?:send|post|create|update|delete|transition|comment|edit|add|publish|merge|share|write)",
    re.I,
)

# ── quote-aware command splitting ──

_OPS = ("&&", "||", ";", "|", "&", "\n")
# one quoted string, one escaped character, one operator, or a run of anything else (linear: no backtracking between tokens)
_SEG_TOKEN = re.compile(r"""'[^']*+'?|"(?:[^"\\]|\\.)*+"?|\\.|\\\Z|&&|\|\||[;|&\n]|[^'"\\;|&\n]++""", re.S)


def split_segments_ops(cmd: str) -> list[tuple[str, str]]:
    """(segment, the control operator before it: "" for the first) for each non-empty segment of a shell command."""
    segs: list[tuple[str, str]] = []
    cur: list[str] = []
    op = ""
    for m in _SEG_TOKEN.finditer(cmd):
        t = m.group(0)
        if t in _OPS:
            seg = "".join(cur).strip()
            if seg:
                segs.append((seg, op))
            cur, op = [], t
        else:
            cur.append(t)
    seg = "".join(cur).strip()
    if seg:
        segs.append((seg, op))
    return segs


def split_segments(cmd: str) -> list[str]:
    """Split a shell command on unquoted control operators (&&, ||, ;, |, &, newline)."""
    return [s for s, _ in split_segments_ops(cmd)]


def has_unsafe_expansion(seg: str) -> bool:
    """True if the segment contains command substitution / process substitution / redirection that
    bash would act on (anything outside single quotes)."""
    q: str | None = None
    i = 0
    while i < len(seg):
        c = seg[i]
        if q == "'":
            if c == "'":
                q = None
        else:
            if c == "\\" and i + 1 < len(seg):
                i += 2
                continue
            if c == "`":
                return True
            if c == "$" and seg[i + 1 : i + 2] in ("(", "{"):
                return True
            if q is None and c in "<>":
                return True
            if c in "'\"":
                q = None if q == c else (c if q is None else q)
        i += 1
    return False


_PUSH_FLAGS_OK = {"-u", "--set-upstream", "-q", "--quiet", "-v", "--verbose", "--progress"}
_NAME_OK = re.compile(r"^[\w][\w./@-]*$")


def is_safe_push(tokens: list[str], branch: str | None) -> bool:
    """tokens start with ['git', ('-C', path)?, 'push', ...]. Plain, non-force, non-delete push only."""
    i = 1
    if len(tokens) > 2 and tokens[1] == "-C":
        i = 3
    if len(tokens) <= i or tokens[i] != "push":
        return False
    pos: list[str] = []
    for t in tokens[i + 1 :]:
        if t.startswith("-"):
            if t not in _PUSH_FLAGS_OK:
                return False  # --force*, -f, --delete, --mirror, --all, --no-verify, -o ... all gated
        elif t.startswith(("+", ":")) or not _NAME_OK.match(t):
            return False
        else:
            pos.append(t)
    if len(pos) > 2:
        return False
    if len(pos) == 2 and branch and pos[1] not in (branch, "HEAD"):
        return False
    return True


_PR_CREATE_VALUE_FLAGS = {
    "--title", "-t", "--body", "-b", "--body-file", "-F", "--base", "-B", "--head", "-H",
    "--repo", "-R", "--label", "-l",
}
_PR_CREATE_BOOL_FLAGS = {"--draft", "-d", "--fill", "--fill-first", "--no-maintainer-edit"}


def is_safe_pr_create(tokens: list[str]) -> bool:
    if tokens[:3] != ["gh", "pr", "create"]:
        return False
    toks = tokens[3:]
    i = 0
    while i < len(toks):
        t = toks[i]
        flag, eq, _ = t.partition("=")
        if flag in _PR_CREATE_VALUE_FLAGS:
            i += 1 if eq else 2
            if not eq and i > len(toks):
                return False
        elif flag in _PR_CREATE_BOOL_FLAGS and not eq:
            i += 1
        else:
            return False
    return True


def ship_segment_allowed(seg: str, branch: str | None) -> bool:
    if has_unsafe_expansion(seg):
        return False
    try:
        tokens = shlex.split(seg)
    except ValueError:
        return False
    if not tokens:
        return False
    if tokens[0] == "git":
        return is_safe_push(tokens, branch)
    if tokens[0] == "gh":
        return is_safe_pr_create(tokens)
    return False


_HEREDOC_OPEN = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_][\w-]*)\1")


@dataclass(frozen=True)
class Heredoc:
    start: int          # the `<<`
    open_end: int       # just after the delimiter word (and its closing quote)
    body_start: int     # the line after the opener's line
    body_end: int       # the newline before the closing delimiter line
    end: int            # the end of the closing delimiter line (its newline not included)
    delim: str
    quoted: bool        # <<'EOF' / <<"EOF": the body is literal text


def find_heredocs(cmd: str) -> list[Heredoc]:
    """The heredocs of a command, in order. Linear in the command's length: an opener counts only when its delimiter appears
    later as a whole line (looked up in an index of short lines), so `a << b << c ...` with no terminators is not rescanned."""
    if "<<" not in cmd or "\n" not in cmd:
        return []
    nls = [m.start() for m in re.finditer("\n", cmd)]
    lines: dict[str, list[int]] = {}
    start = 0
    for e in [*nls, len(cmd)]:
        if e - start <= 256:
            key = cmd[start:e].strip(" \t")
            if key[:1].isalpha() or key[:1] == "_":
                lines.setdefault(key, []).append(start)
        start = e + 1
    out: list[Heredoc] = []
    pos = 0
    for m in _HEREDOC_OPEN.finditer(cmd):
        if m.start() < pos or not (starts := lines.get(m.group(2))):
            continue
        k = bisect.bisect_left(nls, m.end())
        if k == len(nls):
            break
        body_start = nls[k] + 1
        j = bisect.bisect_left(starts, body_start)
        if j == len(starts):
            continue
        ls = starts[j]
        le = cmd.find("\n", ls)
        le = len(cmd) if le < 0 else le
        out.append(Heredoc(m.start(), m.end(), body_start, max(body_start, ls - 1), le, m.group(2), bool(m.group(1))))
        pos = le
    return out


def strip_heredocs(cmd: str) -> str:
    """Drop heredoc bodies: they are data fed to a command (a PR body, a file), not commands, so words like "push" in them
    must not page the owner (a PR body once raised a card). An unquoted body that expands $(...) or `...`
    does run code, so it is kept and screened like any other text."""
    out: list[str] = []
    pos = 0
    for h in find_heredocs(cmd):
        body = cmd[h.body_start:h.body_end]
        if not h.quoted and ("$(" in body or "`" in body):
            continue
        out += [cmd[pos:h.body_start - 1], "\n", h.delim]
        pos = h.end
    out.append(cmd[pos:])
    return "".join(out)


# `"$(cat <<'EOF' ... EOF)"` with a QUOTED delimiter only prints literal text (the usual way a PR body is passed), so it is
# data, not code. Unquoted delimiters can expand $(...) inside and are left for the normal screening.
_CAT_PREFIX = re.compile(r"\$\(\s*cat\s+\Z")
_CAT_SUFFIX = re.compile(r"[ \t]*\n?\s*\)")


def _cut_cat_quoted_heredocs(cmd: str) -> str:
    out: list[str] = []
    pos = 0
    for h in find_heredocs(cmd):
        w = max(pos, h.start - 200)
        if not h.quoted or not (pre := _CAT_PREFIX.search(cmd, w, h.start)) or cmd[h.open_end:h.body_start - 1].strip(" \t"):
            continue
        if not (post := _CAT_SUFFIX.match(cmd[h.end:h.end + 1000])):
            continue
        out += [cmd[pos:pre.start()], "HEREDOC_TEXT"]
        pos = h.end + post.end()
    out.append(cmd[pos:])
    return "".join(out)


def bash_needs_gate(cmd: str, turn_kind: str, branch: str | None = None) -> bool:
    if not GATED_BASH.search(cmd):
        return False
    cmd = _cut_cat_quoted_heredocs(cmd)   # a PR with such a --body once raised a card twice
    cmd = strip_heredocs(cmd)
    if not GATED_BASH.search(cmd):
        return False
    cmd = re.sub(r"\s2>&1", "", cmd)  # harmless stderr merge; its '&' would otherwise split the command
    for seg in split_segments(cmd):
        if not GATED_BASH.search(seg):
            continue
        if turn_kind == "ship" and ship_segment_allowed(seg, branch):
            continue
        return True
    return False


def needs_gate(tool_name: str, tool_input: dict, turn_kind: str = "work", branch: str | None = None) -> bool:
    """Should this tool call page the owner for a tap?"""
    if tool_name == "Bash":
        return bash_needs_gate(tool_input.get("command", "") or "", turn_kind, branch)
    return bool(GATED_TOOL.search(tool_name))
