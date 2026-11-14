"""Approval gate, deliberately narrow (the owner runs in bypass mode and does not want to be asked about routine things).

A 🔐 card is only for:
  * a NON-draft `gh pr create` outside a ship turn (a plain `gh pr create --draft` is allowed in any turn since 2026-11-12,
    and inside a 🚀 Ship turn any plain `gh pr create` is),
  * `gh pr merge` and `gh pr close`,
  * actions that post as the owner: `gh pr comment|review`, `gh issue create|comment|close|edit`, `twg` Jira write verbs,
    and Slack/Atlassian/GitHub/Linear/Notion MCP write tools.
Everything else (git push incl. force, git merge, gh api/release/repo, ...) is not gated.
"""
from __future__ import annotations

import re
import shlex

# Outward-facing actions that always need a tap on Telegram, regardless of permission mode/allow rules.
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


def split_segments(cmd: str) -> list[str]:
    """Split a shell command on unquoted control operators (&&, ||, ;, |, &, newline)."""
    segs: list[str] = []
    cur: list[str] = []
    q: str | None = None
    i = 0
    while i < len(cmd):
        c = cmd[i]
        if q:
            cur.append(c)
            if c == "\\" and q == '"' and i + 1 < len(cmd):
                cur.append(cmd[i + 1])
                i += 1
            elif c == q:
                q = None
        elif c == "\\" and i + 1 < len(cmd):
            cur.append(c)
            cur.append(cmd[i + 1])
            i += 1
        elif c in "'\"":
            q = c
            cur.append(c)
        else:
            op = next((o for o in _OPS if cmd.startswith(o, i)), None)
            if op:
                segs.append("".join(cur))
                cur = []
                i += len(op)
                continue
            cur.append(c)
        i += 1
    segs.append("".join(cur))
    return [s.strip() for s in segs if s.strip()]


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


def is_draft_pr_create(tokens: list[str]) -> bool:
    """A plain `gh pr create` (only known flags) that carries --draft/-d as a flag, not as some flag's value."""
    if not is_safe_pr_create(tokens):
        return False
    toks, i = tokens[3:], 0
    while i < len(toks):
        flag, eq, _ = toks[i].partition("=")
        if flag in _PR_CREATE_VALUE_FLAGS:
            i += 1 if eq else 2
            continue
        if flag in ("--draft", "-d"):
            return True
        i += 1
    return False


def draft_segment_allowed(seg: str) -> bool:
    if has_unsafe_expansion(seg):
        return False
    try:
        tokens = shlex.split(seg)
    except ValueError:
        return False
    return bool(tokens) and is_draft_pr_create(tokens)


_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][\w-]*)\1[^\n]*\n(.*?)\n[ \t]*\2[ \t]*(?=\n|$)", re.S)


def strip_heredocs(cmd: str) -> str:
    """Drop heredoc bodies: they are data fed to a command (a PR body, a file), not commands, so words like "push" in them
    must not page him (a draft PR's body carded PROJ-1557 on 2026-11-13). An unquoted body that expands $(...) or `...`
    does run code, so it is kept and screened like any other text."""
    def cut(m: re.Match) -> str:
        body = m.group(3)
        if not m.group(1) and ("$(" in body or "`" in body):
            return m.group(0)
        return m.group(0)[: m.start(3) - m.start(0)].rstrip("\n") + "\n" + m.group(2)
    return _HEREDOC.sub(cut, cmd)


# `"$(cat <<'EOF' ... EOF)"` with a QUOTED delimiter only prints literal text (the usual way a PR body is passed), so it is
# data, not code. Unquoted delimiters can expand $(...) inside and are left for the normal screening.
_CAT_QUOTED_HEREDOC = re.compile(r"""\$\(\s*cat\s+<<-?\s*(['"])([A-Za-z_][\w-]*)\1[ \t]*\n.*?\n[ \t]*\2[ \t]*\n?\s*\)""", re.S)


def bash_needs_gate(cmd: str, turn_kind: str, branch: str | None = None) -> bool:
    if not GATED_BASH.search(cmd):
        return False
    cmd = _CAT_QUOTED_HEREDOC.sub("HEREDOC_TEXT", cmd)   # a draft PR with such a --body carded PROJ-1581 twice (2026-11-14)
    cmd = strip_heredocs(cmd)
    if not GATED_BASH.search(cmd):
        return False
    cmd = re.sub(r"\s2>&1", "", cmd)  # harmless stderr merge; its '&' would otherwise split the command
    for seg in split_segments(cmd):
        if not GATED_BASH.search(seg):
            continue
        if turn_kind == "ship" and ship_segment_allowed(seg, branch):
            continue
        if draft_segment_allowed(seg):        # draft PRs need no tap (he reviews drafts before they go anywhere)
            continue
        return True
    return False


def needs_gate(tool_name: str, tool_input: dict, turn_kind: str = "work", branch: str | None = None) -> bool:
    """Should this tool call page the owner for a tap?"""
    if tool_name == "Bash":
        return bash_needs_gate(tool_input.get("command", "") or "", turn_kind, branch)
    return bool(GATED_TOOL.search(tool_name))
