"""Dev error-log watcher: read-only `docker compose logs` on the owner's own dev containers, error lines ->
normalised signatures, deduped in the DB. Every command is screened by devpolicy before it runs."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re

import devpolicy
import targets

DEV_WORKFLOW_JSON = targets.DEPLOY_DIR / "config" / "dev-workflow.json"
SINCE = "20m"          # polled every 15 min; overlap is harmless because signatures are deduped
MAX_LINES = 4000

_ERR = re.compile(
    r'"level"\s*:\s*("error"|"fatal"|50|60)|\blevel=(error|fatal)\b|\b(ERROR|FATAL|CRITICAL|PANIC)\b|\bpanic:|'
    r"\b(Unhandled(Promise)?Rejection|UncaughtException)\b|\b(TypeError|ReferenceError|SyntaxError|RangeError)\b|"
    r"\bError:|\bException\b", re.I)
_NOISE = re.compile(r"\b(0 errors?|no errors?|error_count[\"']?\s*[:=]\s*0|errors?\s*[:=]\s*(0|\[\]|null|false))\b", re.I)
_SUBS = [
    (re.compile(r"\x1b\[[0-9;]*m"), ""),                                              # ansi colours
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    (re.compile(r"\b\d{2}:\d{2}:\d{2}(?:[.,]\d+)?\b"), "<time>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{24}\b", re.I), "<oid>"),
    (re.compile(r"\b[0-9a-f]{12,}\b", re.I), "<hex>"),
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    (re.compile(r"\beyJ[\w-]+\.[\w-]+\.[\w-]+\b"), "<jwt>"),
    (re.compile(r"(?<=[=:\"'/])[\w-]{20,}\b"), "<id>"),
    (re.compile(r"\b\d+(?:\.\d+)?\b"), "N"),
]


def owner_targets() -> list[dict]:
    """The owner's own dev containers, from deploy-scripts config: components named `owner` plus the env/component
    pins in dev-workflow.json. Only dev envs (dev-env / org-env / services); never `backend`."""
    pairs: set[tuple[str, str]] = set()
    for env in targets.DEV_ENVS:
        if "owner" in targets.components().get(env, {}):
            pairs.add((env, "owner"))
    try:
        wf = json.loads(DEV_WORKFLOW_JSON.read_text())
        for entry in wf.values():
            if isinstance(entry, dict) and entry.get("env") in targets.DEV_ENVS and entry.get("component"):
                pairs.add((entry["env"], entry["component"]))
    except Exception:
        pass
    out = []
    for env, comp in sorted(pairs):
        entry = targets.components().get(env, {}).get(comp)
        host = targets.hosts().get(env, {})
        if not isinstance(entry, dict) or comp in targets.NEVER_COMPONENTS or not host.get("ssh_alias"):
            continue
        compose = entry.get("compose_file") or host.get("compose_file")
        svcs = entry.get("compose_services") or [comp]
        if compose:
            out.append({"label": f"{env}:{comp}", "alias": host["ssh_alias"], "compose": compose, "services": svcs})
    return out


def build_command(t: dict, since: str = SINCE) -> str:
    return (f"ssh -o BatchMode=yes -o ConnectTimeout=15 {t['alias']} "
            f"'docker compose -f {t['compose']} logs --since {since} --no-color --no-log-prefix {' '.join(t['services'])}'")


def extract_errors(text: str) -> list[str]:
    out = []
    for line in text.splitlines()[-MAX_LINES:]:
        if _ERR.search(line) and not _NOISE.search(line):
            out.append(line.strip()[:500])
    return out


def signature(line: str) -> tuple[str, str]:
    """(short id, normalised text): ids, timestamps, numbers stripped."""
    s = re.sub(r"[\w.-]+-\d+\s*\|\s*", "", line)         # docker compose 'service-1  | ' prefix, wherever it sits
    for rx, rep in _SUBS:
        s = rx.sub(rep, s)
    s = re.sub(r"\s+", " ", s).strip()[:200]
    return hashlib.sha1(s.encode()).hexdigest()[:12], s


async def fetch_logs(t: dict) -> str:
    """Run the screened ssh command. Raises on refusal / failure."""
    cmd = build_command(t)
    if not devpolicy.dev_allowed("Bash", {"command": cmd}):
        raise PermissionError(f"devpolicy refused: {cmd}")
    proc = await asyncio.create_subprocess_shell(cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=90)
    if proc.returncode != 0:
        raise RuntimeError(f"ssh/docker exited {proc.returncode}: {out.decode(errors='replace')[:200]}")
    return out.decode(errors="replace")


def scan(text: str) -> dict[str, dict]:
    """signature -> {norm, count, sample}"""
    sigs: dict[str, dict] = {}
    for line in extract_errors(text):
        sid, norm = signature(line)
        e = sigs.setdefault(sid, {"norm": norm, "count": 0, "sample": line})
        e["count"] += 1
    return sigs
