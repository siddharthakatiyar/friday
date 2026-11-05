"""Claude Code session transcripts (~/.claude/projects/<cwd-slug>/<session>.jsonl): which entry a resume should start
from, and whether two writers have forked the conversation.

Every entry has uuid / parentUuid, so one JSONL can hold several branches. A resume loads ONE branch. When an
interactive `claude --resume <sid>` and the bot (entrypoint sdk-py) both resume the same session, each resume starts
from whatever its own loader picks, and the other writer's branch becomes invisible to it (observed live on PROJ-1557:
594 leaves, the bot's 06:29 turn on a branch the terminal never showed).

Decision (see Bot.resume_leaf): the bot resumes at the LAST TRANSCRIPT ENTRY WRITTEN, whoever wrote it. Once the
single-writer guard keeps the terminal and the bot apart, the last entry written is the newest state of the conversation
(including anything the owner did by hand), so that is the one truth to continue from. The chosen uuid is logged."""
from __future__ import annotations

import json
from pathlib import Path

CONVERSATION = ("user", "assistant", "system", "attachment")


def read_entries(path: Path) -> list[dict]:
    """Light records for the conversation entries of a transcript, in file order (sidechains and bookkeeping skipped)."""
    out: list[dict] = []
    with path.open(errors="replace") as fh:
        for n, line in enumerate(fh):
            if '"parentUuid"' not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            if o.get("type") not in CONVERSATION or not o.get("uuid") or o.get("isSidechain") or not o.get("entrypoint"):
                continue
            msg = o.get("message") or {}
            c = msg.get("content")
            text = c if isinstance(c, str) else " ".join(b.get("text", "") for b in c or [] if isinstance(b, dict) and b.get("type") == "text")
            out.append({"line": n, "uuid": o["uuid"], "parent": o.get("parentUuid"), "type": o["type"], "entrypoint": o["entrypoint"],
                        "ts": o.get("timestamp") or "", "text": " ".join(text.split())[:100]})
    return out


def latest_entry(path: Path) -> dict | None:
    """The resume point: the last conversation entry written to the file, by any entrypoint."""
    try:
        ents = read_entries(path)
    except OSError:
        return None
    return ents[-1] if ents else None


def fork_report(path: Path) -> dict:
    """Detect runs (consecutive entries of one entrypoint) that a later run skipped: it branched from before them."""
    ents = read_entries(path)
    runs: list[dict] = []
    for e in ents:
        if runs and runs[-1]["entrypoint"] == e["entrypoint"]:
            r = runs[-1]
            r["last"], r["last_ts"], r["n"] = e, e["ts"], r["n"] + 1
        else:
            runs.append({"entrypoint": e["entrypoint"], "first": e, "last": e, "first_ts": e["ts"], "last_ts": e["ts"], "n": 1})
    run_of: dict[str, int] = {}                                 # uuid -> index of the run that wrote it
    idx = -1
    last_ep = None
    for e in ents:
        if e["entrypoint"] != last_ep:
            idx += 1
            last_ep = e["entrypoint"]
        run_of[e["uuid"]] = idx
    orphaned: list[dict] = []
    for i in range(1, len(runs)):
        pr = run_of.get(runs[i]["first"]["parent"])
        if pr is not None and pr < i - 1:                       # branched from before the previous run(s): they are skipped
            for j in range(pr + 1, i):
                if runs[j] not in orphaned:
                    orphaned.append(runs[j])
    first_user = lambda r: next((e["text"] for e in ents if run_of[e["uuid"]] == runs.index(r) and e["type"] == "user" and e["text"]
                                 and not e["text"].startswith("<task-notification>")), "")  # noqa: E731
    return {
        "forked": bool(orphaned),
        "latest": ents[-1] if ents else None,
        "orphaned": [{"entrypoint": r["entrypoint"], "first_ts": r["first_ts"], "last_ts": r["last_ts"], "n": r["n"],
                      "tip": r["last"]["uuid"], "preview": first_user(r)} for r in orphaned],
        "runs": len(runs),
    }


def describe_fork(rep: dict) -> str | None:
    if not rep.get("forked"):
        return None
    lat = rep["latest"]
    lines = [f"this session has FORKED (an interactive claude and the bot both resumed it). The newest branch ends at "
             f"{lat['uuid'][:8]} ({lat['entrypoint']}, {lat['ts'][:16]}Z): that is the one `claude --resume` opens and the one the bot resumes."]
    shown = rep["orphaned"][-3:]
    if len(rep["orphaned"]) > len(shown):
        lines.append(f"  (+{len(rep['orphaned']) - len(shown)} older skipped branches)")
    for o in shown:
        lines.append(f"  not on that branch: {o['n']} entries by {o['entrypoint']} {o['first_ts'][:16]}Z..{o['last_ts'][11:16]}Z (tip {o['tip'][:8]})"
                     + (f" starting \"{o['preview'][:70]}\"" if o["preview"] else ""))
    return "\n".join(lines)
