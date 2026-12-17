"""Machine-readable WORKBOT trailer the agent appends to its end-of-turn summary."""
from __future__ import annotations

import re

STATES = ("review", "waiting", "blocked", "done", "deploy_wait", "job_wait")
_LINE = re.compile(r"^[`*\s>]*WORKBOT:\s*(.*?)[`*\s]*$", re.M)
_KV = re.compile(r'(\w+)=("[^"]*"|\S+)')
_ACTIONS = re.compile(r"\bactions=([\w-]+(?:\s*,\s*[\w-]+)*)")
_PR_URL = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


def parse_trailer(text: str) -> tuple[dict[str, str], str]:
    """Return (fields, text_without_trailer). Tolerates absence, backticks, and junk values.
    The last WORKBOT: line wins; all trailer lines are stripped from the text."""
    fields: dict[str, str] = {}
    matches = list(_LINE.finditer(text or ""))
    if not matches:
        return {}, (text or "").strip()
    line = _ACTIONS.sub(lambda m: "actions=" + re.sub(r"\s+", "", m.group(1)), matches[-1].group(1))   # "ship, tested" -> "ship,tested"
    for k, v in _KV.findall(line):
        v = v.strip("`'\"<>,")
        if v and v not in ("-", "none", "None", "n/a", "unknown"):
            fields[k.lower()] = v
    if fields.get("state") and fields["state"].lower() not in STATES:
        fields.pop("state")
    elif fields.get("state"):
        fields["state"] = fields["state"].lower()
    cleaned = _LINE.sub("", text).strip()
    return fields, re.sub(r"\n{3,}", "\n\n", cleaned)


def find_pr_url(text: str) -> str | None:
    m = _PR_URL.findall(text or "")
    return m[-1] if m else None
