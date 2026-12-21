"""GitHub feedback policy, including alerts persisted by older Friday builds."""
from __future__ import annotations

import re


def ignored_author(login: str | None) -> bool:
    # gh's GraphQL login omits the [bot] suffix present in the REST responses.
    return (login or "").strip().casefold().removesuffix("[bot]") in {"coderabbitai", "coderabbit"}


def decision(view: dict) -> str:
    """Ignore a bot-only vote, retaining an unattributed decision or a matching human vote."""
    value = (view.get("reviewDecision") or "").upper()
    if value not in {"CHANGES_REQUESTED", "APPROVED"}:
        return value
    votes = [r for r in view.get("reviews") or [] if (r.get("state") or "").upper() == value]
    if votes and all(ignored_author((r.get("author") or {}).get("login") or r.get("by")) for r in votes):
        return ""
    return value


def visible_fingerprint(fp: dict) -> dict:
    """Apply the same policy to a cached snapshot before the next successful GitHub poll."""
    if "decision" in fp:
        fp["decision"] = decision({"reviewDecision": fp["decision"], "reviews": fp.get("reviews")})
    for source in ("reviews", "comments", "inline"):
        if fp.get(source):
            fp[source] = [c for c in fp[source] if not ignored_author(c.get("by"))]
    return fp


# Old alerts contain the serialized sections produced by prs.diff. Only parse
# those headings. Mentions of a bot in the body of human feedback are ordinary text.
_SECTION = re.compile(r"^(?:Review|Inline comment|Comment) by ([\w-]+(?:\[bot\])?)(?=:| \(| on )", re.M | re.I)
_ALERT = re.compile(r"^(?:CI is failing and )?review feedback on (https://github\.com/[^/\s]+/[^/\s]+/pull/\d+)\b")


def without_ignored_sections(text: str) -> str:
    if "coderabbit" not in text.casefold():
        return text
    start: int | None = 0
    kept = []
    ignored = False
    for section in _SECTION.finditer(text):
        if start is not None:
            kept.append(text[start:section.start()])
        start = None if ignored_author(section[1]) else section.start()
        ignored |= start is None
    if start is not None:
        kept.append(text[start:])
    if not ignored:
        return text
    clean = "".join(kept).rstrip()
    if " (CHANGES_REQUESTED):" not in clean:
        clean = re.sub(r"(?m)^Review decision: CHANGES_REQUESTED(?:\n|$)", "", clean).rstrip()
    return clean


def visible_alert(text: str) -> str:
    """Project an old bot notification for display, leaving stored history untouched."""
    if "coderabbit" not in text.casefold() or not (match := _ALERT.match(text)):
        return text
    heading, _, body = text.partition("\n\n")
    clean = without_ignored_sections(body)
    if clean == body:
        return text
    if not clean:
        return ""
    if clean.startswith("CI failing on current head: ") and not _SECTION.search(clean) and "\n" not in clean:
        heading = f"CI is failing on {match[1]}"
    return heading + "\n\n" + clean
