"""/port: carry a finished task over to the other edition (community <-> enterprise) as a linked ad-hoc task."""
from __future__ import annotations

import subprocess
from pathlib import Path

EDITIONS = {"community": "community", "enterprise": "enterprise", "org": "enterprise"}

EDITION_RULES = """Edition rules (from the workspace CLAUDE.md; the two editions have DIFFERENT file layouts and base branches, so port the change, do not apply the diff verbatim):
- community: base origin/community, `next dev` on :3000, backend https://dev-owner.example.com/api/v2, NEXT_PUBLIC_ENTERPRISE=false.
- org / enterprise: base origin/edition/enterprise (NOT main / enterprise-main), `next dev` on :3001, backend https://org-dev-owner.example.com/api/v2, NEXT_PUBLIC_ENTERPRISE=true; its layout differs (e.g. src/api/reconnaissance/useReconCategories.ts, ReconnaissanceProvider.tsx, src/api/entitlements/defaultFeatureConfig.json).
- Work in a FRESH git worktree off the target base (new-task skill), on a new feature/<slug> branch; never touch the primary checkout.
- Other repos: use that repo's own base for the target edition (see the new-task skill); backends are usually the same code for both editions."""

BASES = ("origin/community", "origin/edition/enterprise", "origin/main", "origin/master", "main", "master")


def diff_summary(worktree: str | None, limit: int = 3000) -> str:
    """`git diff --stat` of the source branch against its base (best effort)."""
    if not worktree or not Path(worktree).is_dir():
        return "(source worktree not available; read the branch/PR yourself)"

    def git(*a: str) -> str:
        r = subprocess.run(["git", "-C", worktree, *a], capture_output=True, text=True, timeout=30)
        return r.stdout.strip() if r.returncode == 0 else ""
    for base in BASES:
        mb = git("merge-base", "HEAD", base)
        if mb:
            out = git("diff", "--stat", f"{mb}...HEAD") or "(no committed changes vs " + base + ")"
            return f"vs {base}:\n{out}"[:limit]
    return (git("log", "-5", "--stat", "--format=%h %s") or "(no history)")[:limit]


def build_prompt(src, edition: str, summary: str) -> str:
    other = "enterprise (org)" if edition == "community" else "community"
    return (
        f"Port task {src['id']} (\"{src['title']}\") from the {other} edition to the {edition} edition.\n\n"
        f"Source work (already done and reviewed on the other edition):\n"
        f"- repo: {src['repo'] or 'unknown'}\n- branch: {src['branch'] or 'unknown'}\n- worktree: {src['worktree'] or 'unknown'}\n"
        f"- PR: {src['pr_url'] or 'none'}\n- its summary:\n{(src['summary'] or '(none)')[:2500]}\n\n"
        f"Diff summary:\n{summary}\n\n{EDITION_RULES}\n\n"
        f"Read the source diff (git diff in the source worktree) to understand the change, then implement the equivalent "
        f"change for the {edition} edition: new worktree off the {edition} base, adapt to its layout, build, deploy to dev "
        f"on the edition's port/backend and verify as usual. Start with propose_plan."
    )
