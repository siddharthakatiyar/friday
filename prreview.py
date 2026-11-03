"""Find PRs where the owner is a requested reviewer (both gh accounts). Reads only; per-call GH_TOKEN, never
`gh auth switch`, tokens never logged."""
from __future__ import annotations

import json

from prs import _gh

ACCOUNTS = ("example-user-work", "example-user")
PRIO_REVIEW = -10      # below everything else
PRIO_RESEARCH = 20     # spec drafts / error investigations the owner asked for with a tap


async def token_for(user: str) -> str | None:
    rc, out, _ = await _gh(["auth", "token", "--user", user])
    return out.strip() if rc == 0 and out.strip() else None


async def list_review_requests(user: str, token_fn=token_for, gh=_gh) -> list[dict]:
    """Open, non-draft PRs where `user` is a requested reviewer: [{url, repo, number, title, author, head_sha}]."""
    tok = await token_fn(user)
    if not tok:
        raise RuntimeError(f"no gh token for account {user}")
    env = {"GH_TOKEN": tok}
    rc, out, err = await gh(["search", "prs", "--review-requested=@me", "--state=open", "--limit", "30",
                             "--json", "url,number,title,repository,author,isDraft"], env)
    if rc != 0:
        raise RuntimeError(f"gh search failed for {user}: {err[:150]}")
    prs = []
    for p in json.loads(out or "[]"):
        if p.get("isDraft"):
            continue
        rc, vout, _ = await gh(["pr", "view", p["url"], "--json", "headRefOid"], env)
        if rc != 0:
            continue
        prs.append({
            "url": p["url"], "number": p["number"], "title": p.get("title", ""),
            "repo": (p.get("repository") or {}).get("nameWithOwner") or (p.get("repository") or {}).get("name", "?"),
            "author": (p.get("author") or {}).get("login", "?"), "head_sha": json.loads(vout).get("headRefOid", ""),
            "account": user,
        })
    return prs
