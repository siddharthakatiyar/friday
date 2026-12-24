from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import subprocess
import time
from pathlib import Path

from friday import config, execution

NAME = r"[a-z][a-z0-9_]{0,62}"
TYPE = r"(?:bigserial|serial|bigint|integer|int|smallint|text|boolean|timestamptz|timestamp|date|uuid|jsonb|bytea)"
COLUMN = re.compile(
    rf"({NAME}) ({TYPE})( primary key)?( not null)?( unique)?( default (?:now\(\)|false|true|[0-9]{{1,12}}))?"
    rf"(?: references ({NAME}) *\( *({NAME}) *\))?"
)
MAC_CONFIRMATION = '''
import LocalAuthentication
import Foundation
let gate = DispatchSemaphore(value: 0)
let context = LAContext()
context.evaluatePolicy(.deviceOwnerAuthentication, localizedReason: CommandLine.arguments[1]) { ok, _ in
    exit(ok ? 0 : 1)
}
_ = gate.wait(timeout: .now() + 55)
exit(1)
'''


def _targets():
    return config.DEV_MIGRATIONS.targets if config.DEV_MIGRATIONS else ()


def offered(repo):
    return any(t.repo == repo for t in _targets())


def _ident(name):
    if name.startswith("pg_"):
        raise ValueError
    return f'"{name}"'


def _column(text):
    m = COLUMN.fullmatch(text.strip())
    if not m:
        raise ValueError
    name, dtype, pk, required, unique, default, parent, key = m.groups()
    ref = f" REFERENCES public.{_ident(parent)} ({_ident(key)})" if parent else ""
    return f"{_ident(name)} {dtype}" + "".join(x or "" for x in (pk, required, unique, default, ref))


def _compile(source):
    if not source.isascii() or len(source) > 16000:
        raise ValueError
    tables = {}
    output = []
    for part in source.strip().removesuffix(";").split(";"):
        stmt = " ".join(part.lower().split())
        table = re.fullmatch(rf"create table (?:if not exists )?(?:public\.)?({NAME}) *\((.+)\)", stmt)
        if table:
            name, fields = table.groups()
            columns = [_column(c) for c in fields.split(",")]
            tables[name] = {c.split()[0] for c in columns}
            output.append(f"CREATE TABLE public.{_ident(name)} (\n  " + ",\n  ".join(columns) + "\n);")
            continue
        index = re.fullmatch(rf"create index (?:if not exists )?({NAME}) on (?:public\.)?({NAME}) *\((.+)\)", stmt)
        if index:
            idx, name, cols = index.groups()
            keys = [_ident(c.strip()) for c in cols.split(",")]
            if not set(keys) <= tables.get(name, set()):
                raise ValueError
            output.append(f"CREATE INDEX {_ident(idx)} ON public.{_ident(name)} ({', '.join(keys)});")
            continue
        add = re.fullmatch(rf"alter table (?:public\.)?({NAME}) add column ({NAME}) ({TYPE})", stmt)
        if not add or add[3].endswith("serial"):
            raise ValueError
        output.append(f"ALTER TABLE ONLY public.{_ident(add[1])} ADD COLUMN {_ident(add[2])} {add[3]};")
    return "\n".join(output)


def _git(root, *args):
    return subprocess.check_output(
        ["/usr/bin/git", "--no-replace-objects", "-C", root, *args], timeout=4,
        stderr=subprocess.DEVNULL, env={"PATH": "/usr/bin:/bin", "GIT_TERMINAL_PROMPT": "0"},
    ).decode().strip()


def _eligible(bot, tid):
    row = bot.store.get(tid)
    if (not row or row["context"] != "work" or row["status"] not in ("waiting", "review", "pr_open")
            or tid in bot.slots or bot.change_hold(tid) or bot.orchid_bound(tid) or bot.orchid_running(tid)
            or bot.store.kv_get(f"orchid:route:{tid}") != "local"
            or execution.detail(bot, row)["executor"] != "Local"
            or bot.store.details(tid).get("mode") in ("investigate", "diagnose_fix", "verify")
            or not offered(row["repo"]) or not row["worktree"]):
        raise ValueError("Only idle, writable Friday tasks with an explicit local route can migrate dev.")
    return row


def _scope(bot, tid):
    row = _eligible(bot, tid)
    return (row["repo"], row["branch"], row["worktree"], bot.store.turn_generation(tid),
            sorted(bot.approved_repos(tid)), bot.store.kv_json(f"orchid:head:{tid}", {}))


def _files(workdir, scope):
    primary, branch, location, generation, approved, pins = scope
    root = (workdir / ".worktrees").resolve()
    main = Path(location)
    if main.parent != root or not main.name.startswith(primary + "-") or not branch.startswith("feature/"):
        raise ValueError("No matching feature worktree.")
    items = []
    targets = _targets()
    for target in targets:
        repo, database, base, folder = target.repo, target.database, target.base, target.folder
        if repo not in approved or (repo != primary and primary != targets[0].repo):
            continue
        suffix = main.name[len(primary):]
        tree = root / (repo + suffix)
        expected = branch if repo == primary else branch + target.branch_suffix
        if tree.is_symlink() or not tree.is_dir() or _git(tree, "branch", "--show-current") != expected:
            continue
        head = _git(tree, "rev-parse", "HEAD")
        if not any(url.startswith(f"https://github.com/{config.DEV_MIGRATIONS.pull_requests}/pull/") and sha == head
                   for url, sha in pins.items()):
            continue
        paths = _git(tree, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "--diff-filter=A",
                     f"origin/{base}...{head}", "--", folder)
        for path in paths.splitlines():
            if not re.fullmatch(folder + r"/[a-zA-Z0-9_-]+\.sql", path):
                continue
            obj = head + ":" + path
            if int(_git(tree, "cat-file", "-s", obj)) > 16000:
                continue
            source = _git(tree, "show", obj)
            try:
                sql = _compile(source)
            except ValueError:
                continue
            digest = hashlib.sha256(json.dumps([database, repo, expected, head, path, source, sql]).encode()).hexdigest()
            items.append(dict(database=database, repo=repo, branch=expected, head=head, path=path, sql=sql, digest=digest))
    return items


async def _run(args, payload=None, timeout=65, env=None):
    proc = await asyncio.create_subprocess_exec(
        *args, stdin=subprocess.PIPE if payload else subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin:/usr/local/bin", "HOME": str(Path.home()), **(env or {})},
    )
    try:
        await asyncio.wait_for(proc.communicate(payload), timeout)
        return proc.returncode
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


class Approvals:
    def __init__(self):
        self.pending = {}
        self.lock = asyncio.Lock()

    async def handle(self, bot, data):
        tid = data.get("task")
        if not isinstance(tid, str) or not tid:
            raise ValueError("Select a task.")
        if self.lock.locked():
            raise ValueError("Another migration is under review.")
        async with self.lock:
            scope = _scope(bot, tid)
            if set(data) == {"task"}:
                files = await asyncio.to_thread(_files, bot.work_dir, scope)
                now = time.monotonic()
                self.pending = {k: v for k, v in self.pending.items() if v[0] > now and v[1] != tid}
                result = []
                for item in files:
                    key = secrets.token_hex(16)
                    state = bot.store.kv_get("migration-receipt:" + item["digest"])
                    if not state:
                        self.pending[key] = (now + 300, tid, scope, item)
                    result.append(dict(item, approval=key, state=state))
                return {"items": result}
            if set(data) != {"task", "approval", "confirm"} or data["confirm"] is not True or not isinstance(data["approval"], str):
                raise ValueError("Explicit approval required.")
            record = self.pending.pop(data["approval"], None)
            if not record or record[0] <= time.monotonic() or record[1:3] != (tid, scope):
                raise ValueError("Review this migration again.")
            item = record[3]
            key = "migration-receipt:" + item["digest"]
            reason = f"Approve {tid} on dev {item['database']} · {item['path']} · {item['digest'][:12]}"
            if await _run(["/usr/bin/swift", "-e", MAC_CONFIRMATION, reason]):
                raise ValueError("Mac approval cancelled or unavailable. Nothing was sent.")
            files = await asyncio.to_thread(_files, bot.work_dir, scope)
            if (record[0] <= time.monotonic() or _scope(bot, tid) != scope or item not in files
                    or bot.store.kv_get(key)):
                raise ValueError("Task, migration or approval changed. Review again.")
            bot.store.kv_set(key, "unknown")
            bot.store.add_event(tid, "note", reason + " · approved, awaiting result")
            code = await _run([str(config.DEPLOY_DIR / "db.sh"), item["database"], "--friday-approved"],
                              item["sql"].encode(), 35, {
                                  "FRIDAY_MIGRATION_DB": item["database"],
                                  "FRIDAY_MIGRATION_SERVICE": config.DEV_MIGRATIONS.service_prefix + item["database"],
                                  "FRIDAY_MIGRATION_ROLE": config.DEV_MIGRATIONS.role})
            if code == 0:
                bot.store.kv_set(key, "applied")
                message = "Applied to dev " + item["database"]
            elif code in (64, 77):
                bot.store.kv_set(key, None)
                message = "Migration service unavailable or refused. Nothing applied."
            else:
                message = "Result unknown. Check the dev schema before another attempt."
            bot.store.add_event(tid, "note", message + " · " + item["digest"][:12])
            return {"message": message}
