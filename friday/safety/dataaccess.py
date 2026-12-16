"""The dev databases and Redis only through deploy-scripts (owner rule, 2026-12-16: "always access [the DBs] from [deploy-scripts]
and never direct").

deploy-scripts' `db.sh <db> "SQL"` runs SQL on the dev Postgres (pgsql-dev) as the restricted `friday_agent` role, and
`redis.sh <target> <command>` runs one redis-cli command on the `redis` host's containers. Both check every command with
deploy-scripts/lib/guard.py and log it (deploy-scripts/README.md, "Hard rules for data access"). Agents use those and nothing else.

`check(tool_name, tool_input, cwd, deploy_dir)` is what `Bot.gate_hook` runs first, with no approval path: (kind, matched) for the
first data rule a tool call breaks, else None. kind is

* "delete": it deletes data (friday/safety/dataguard.py; this runs first);
* "db": a shell command (Bash, Monitor, any tool with a string `command`) that reaches the dev Postgres around db.sh: ssh / scp /
  rsync / sftp to pgsql-dev (also as a jump host, in a ProxyCommand or through a tunnel); `sudo -u postgres` / `su postgres` with
  psql or a pg_* tool on a dev host or against a host that is not local; psql / pg_dump / pg_restore / pgcli / ... with host
  pgsql-dev, or as the `dev` / `postgres` role (-U, PGUSER, a postgres://dev: URL, user=dev) on a host that is not local; psql run
  over ssh on a dev host (api-dev-jsmon, api-org-jsmon, redis), `docker exec ... psql` there included; code with a database client
  run there; an ssh tunnel to a Postgres port on a dev host;
* "redis": the same for the dev Redis around redis.sh: ssh / scp to the `redis` host, redis-cli / valkey-cli / keydb-cli against a
  host that is not local, on a dev host (over ssh, in a container there) or through a remote docker daemon, code with a Redis
  client run on a dev host, an ssh tunnel to a Redis port on a dev host;
* "guard": a change to deploy-scripts' own guard: Write / Edit / NotebookEdit of db.sh, redis.sh, lib/**, config/db.json or
  config/redis.json, or a shell command that writes onto, moves, removes or chmods them (or a directory above them).

Where the line is (what is NOT the dev store): a local test database or Redis is never blocked (owner rule). psql / createdb /
pg_* on this machine's socket or a plainly local host (-h localhost / 127.0.0.1 / ::1 / a socket directory, a localhost URL) with
any role, the postgres OS user here, psql as any role other than dev / postgres anywhere, redis-cli with no host or a local one, and
psql / redis-cli / nc inside a local `docker exec` / `docker compose exec` / `docker compose run` (no ssh, no DOCKER_HOST=ssh://,
no -H ssh://, no remote --context) are fine. PGHOST from the bot's own environment counts for a command run on this machine.

Command substitutions (`$(...)`, backticks) are commands too, and a subshell's parentheses are not part of its words; both are
checked like the rest of the line.

deploy-scripts' db.sh / redis.sh invocations themselves (absolute, ~ or relative path; by real path, so a copy elsewhere does not
count) are allowed and their content is not read; the deletion check still judges what they are given, so
`db.sh jsmon "delete ..."` is denied while `db.sh jsmon "select ..."` and `redis.sh redis-user lrange q 0 5` pass.
Scripts a command runs (`bash x.sh`, `./x.sh`, `ssh host 'bash -s' < x.sh`, `cat x.sh | bash`) are read the same way, merged or not
(the default branch is not an approval path here); Python code is read for the commands it runs (subprocess, os.system) and the
connections it opens (connect / create_engine with a dev role URL or user).

Standard library only; every check is bounded like dataguard's (MAX_TEXT, the time budget), with a coarse keyword check past them
or on an internal error.
"""
from __future__ import annotations

import ast
import glob
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__ in (None, ""):          # run as a file: make `friday` importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from friday.safety import dataguard as dg  # noqa: E402

log = logging.getLogger("workbot")

DELETE, DB, REDIS, GUARD = "delete", "db", "redis", "guard"

DB_HOSTS = frozenset({"pgsql-dev"})                       # ssh aliases of the dev Postgres host
REDIS_HOSTS = frozenset({"redis"})                        # ... and of the dev Redis host
APP_HOSTS = frozenset({"api-dev-jsmon", "api-org-jsmon"})  # dev app hosts: their containers reach both
DEV_HOSTS = DB_HOSTS | REDIS_HOSTS | APP_HOSTS
DEV_ROLES = frozenset({"dev", "postgres"})                # the app's role and the superuser on the dev Postgres
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "ip6-localhost"})
PG_PORTS = frozenset({"5432", "5433", "6432"})
REDIS_PORTS = frozenset({"6379", "6380", "6381", "26379"})
PG_TOOLS = frozenset("psql pgcli usql createdb dropdb createuser dropuser vacuumdb reindexdb clusterdb pgbench".split())
REDIS_TOOLS = frozenset({"redis-cli", "valkey-cli", "keydb-cli"})
SSH_LIKE = frozenset({"ssh", "autossh", "mosh"})
COPY_LIKE = frozenset({"scp", "sftp", "rsync"})
NET_LIKE = frozenset({"nc", "ncat", "netcat", "telnet", "socat"})
CONTAINER = frozenset({"docker", "podman", "nerdctl", "docker-compose", "podman-compose", "kubectl", "oc"})
WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
_PG_WORD = re.compile(r"(?<![\w.-])(?:psql|pgcli|pg_\w+|createdb|dropdb|createuser|dropuser|vacuumdb|reindexdb|clusterdb|pgbench)"
                      r"(?![\w.-])")
_PG_URL = re.compile(r"(?<![\w.+-])(?:postgres(?:ql)?|pgsql|pg)(?:\+\w+)?://([^:@/\s'\"]+)(?::[^@/\s'\"]*)?@"
                     r"(\[[^\]/\s'\"]+\]|[^:/\s'\",?]+)", re.I)
# commands that run the command in their arguments (beyond dataguard._unwrap's wrappers)
_RUNNERS = frozenset("""parallel flock strace ltrace setsid script tmux screen sshpass proxychains proxychains4 torsocks tsocks entr
    watchexec firejail chroot bwrap with-contenv gtimeout""".split())
_TOOLS = SSH_LIKE | COPY_LIKE | NET_LIKE | PG_TOOLS | REDIS_TOOLS | CONTAINER | dg._SHELLS | {"su", "sudo", "doas", "runuser", "eval"}


# ───────────── messages ─────────────

def _shown(deploy_dir: str | None) -> str:
    p = os.path.expanduser(deploy_dir or dg.DEFAULT_DEPLOY_DIR).rstrip("/")
    home = os.path.expanduser("~")
    return "~" + p[len(home):] if p.startswith(home + "/") else p


def reason(kind: str, matched: str, deploy_dir: str | None = None) -> str:
    """The deny text for a broken data rule."""
    if kind == DELETE:
        return dg.deny_reason(matched)
    ds = _shown(deploy_dir)
    if kind == DB:
        return ("F.R.I.D.A.Y. reaches the dev databases only through deploy-scripts, never directly (owner rule, 2026-12-16). "
                f"Matched: {matched}. Use `{ds}/db.sh <db> \"SQL\"` instead (databases jsmon, jsmon_org, jsmon_admin_portal, "
                "benchmark_db; read-only unless you pass --write; rules in deploy-scripts/README.md, \"Hard rules for data access\"). "
                "Do not work around this guard (another ssh hop, role, tunnel, client or credential). A local test database is "
                "fine: psql / createdb on this machine's socket or -h localhost (any role), or inside the repo's own local docker "
                "compose.")
    if kind == REDIS:
        return ("F.R.I.D.A.Y. reaches the dev Redis only through deploy-scripts, never directly (owner rule, 2026-12-16). "
                f"Matched: {matched}. Use `{ds}/redis.sh <target> <command>` instead (targets cache-user, redis-user, redis-org; "
                "reads and additive writes, e.g. RPUSH a copy of a DLQ entry to retry it; never a delete, pop, expiry or rename; "
                "rules in deploy-scripts/README.md, \"Hard rules for data access\"). Do not work around this guard (another ssh hop, "
                "tunnel, client or container). A local test Redis is fine: redis-cli with no host or -h localhost, or inside the "
                "repo's own local docker compose.")
    return ("deploy-scripts' data-access guard (db.sh, redis.sh, lib/, config/db.json, config/redis.json) belongs to the owner: "
            "agents never change, "
            f"move or remove it (owner rule, 2026-12-16). Matched: {matched}. If it is wrong or blocks real work, stop and tell "
            "the owner what you need.")


def hook_output(kind: str, matched: str, deploy_dir: str | None = None) -> dict:
    """The PreToolUse deny decision."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason(kind, matched, deploy_dir)}}


# ───────────── hosts, roles, places ─────────────

def _host(tok: str) -> str:
    """The host of `user@host`, `ssh://user@host:22`, `host:path`, `[::1]:5432`, lowercased."""
    h = re.sub(r"^[a-z][\w+.-]*://", "", tok.strip().lower())
    h = h.rsplit("@", 1)[-1]
    if h.startswith("["):
        return h[1:h.index("]")] if "]" in h else h[1:]
    if h.count(":") > 1 and "/" not in h:          # a bare IPv6 address
        return h
    return h.split("/", 1)[0].split(":", 1)[0]


def _named(host: str, names: frozenset[str]) -> bool:
    return bool(host) and (host in names or any(host.startswith(n + ".") for n in names))


def _local(host: str) -> bool:
    """A socket directory, localhost, or a one-label name (a docker compose service such as `db`: the dev hosts are reached by ssh
    alias, which only ssh resolves, or by an address with dots)."""
    host = host.strip()
    if host.startswith("/"):
        return True
    h = _host(host)
    return h in LOCAL_HOSTS or (bool(h) and "." not in h and ":" not in h and not _named(h, DB_HOSTS | APP_HOSTS))


def _here_local(host: str) -> bool:
    """On this machine (not in a container): a socket directory or localhost only."""
    host = host.strip()
    return host.startswith("/") or _host(host) in LOCAL_HOSTS


@dataclass(frozen=True)
class _Where:
    """Where a command runs: on this machine, on an ssh host, in a container (and whose docker daemon / cluster)."""
    remote: str = ""
    docker: str = ""
    container: bool = False

    def dev(self) -> str:
        return next((h for h in (self.remote, self.docker) if _named(h, DEV_HOSTS)), "")

    def local_container(self) -> bool:
        return self.container and not self.remote and not self.docker


_HERE = _Where()


def _url_hit(text: str) -> str | None:
    """A Postgres URL to pgsql-dev, or as the dev / postgres role on a host that is not local."""
    for m in _PG_URL.finditer(text):
        user, host = m.group(1).lower(), _host(m.group(2))
        if _named(host, DB_HOSTS):
            return f"a Postgres URL to {host}"
        if user in DEV_ROLES and not _local(host):
            return f"a Postgres URL as the {user} role"
    return None


# ───────────── one simple command ─────────────

_SSH_VALUE = frozenset("bcDEeFIiJLlmOopQRSWwB")


def _ssh(args: list[str], lead: str) -> tuple[str, list[str], list[str], list[str], list[str]]:
    """(host, jump hosts, forwards, ProxyCommands, the remote command words) of an ssh / autossh / mosh command."""
    jumps: list[str] = []
    fwds: list[str] = []
    proxies: list[str] = []
    takes = _SSH_VALUE | ({"M"} if lead == "autossh" else set())
    i = 0
    while i < len(args):
        a = args[i]
        if a == "--":                               # ssh [options] -- host [command]
            i += 1
            return (args[i], jumps, fwds, proxies, args[i + 1:]) if i < len(args) else ("", jumps, fwds, proxies, [])
        if a.startswith("--"):
            i += 1
            continue
        if a.startswith("-") and len(a) > 1:
            i += 1
            for j in range(1, len(a)):
                if a[j] in takes:
                    flag, val = a[j], a[j + 1:]
                    if not val and i < len(args):
                        val = args[i]
                        i += 1
                    if flag == "J":
                        jumps += val.split(",")
                    elif flag in "LRD":
                        fwds.append(val)
                    elif flag == "o":
                        k, _, v = val.partition("=") if "=" in val else val.partition(" ")
                        k = k.strip().lower()
                        if k == "proxyjump":
                            jumps += v.split(",")
                        elif k == "proxycommand":
                            proxies.append(v)
                        elif k in ("localforward", "remoteforward"):
                            fwds.append(v.replace(" ", ":"))
                        elif k == "hostname":
                            jumps.append(v)
                    break
            continue
        return a, jumps, fwds, proxies, args[i + 1:]
    return "", jumps, fwds, proxies, []


def _host_hit(hosts: list[str], how: str) -> tuple[str, str] | None:
    for h in hosts:
        h = _host(h)
        if _named(h, DB_HOSTS):
            return DB, f"{how} {h}"
        if _named(h, REDIS_HOSTS):
            return REDIS, f"{how} the {h} host"
    return None


def _forward_hit(fwds: list[str], host: str) -> tuple[str, str] | None:
    """An ssh tunnel (-L / -R) to the dev Postgres or Redis: their host as the target, or their port on a dev host."""
    for f in fwds:
        parts = f.split(":")
        if len(parts) < 3:
            continue
        th, port = _host(parts[-2]), parts[-1].strip()
        if _named(th, DB_HOSTS) or (_named(host, DEV_HOSTS) and port in PG_PORTS):
            return DB, f"an ssh tunnel to {th}:{port}" + (f" via {host}" if host else "")
        if _named(th, REDIS_HOSTS) or (_named(host, DEV_HOSTS) and port in REDIS_PORTS):
            return REDIS, f"an ssh tunnel to {th}:{port}" + (f" via {host}" if host else "")
    return None


_REMOTE_PATH = re.compile(r"^(?:[a-z][\w+.-]*://)?(?:[^@/\s]+@)?(\[[^\]]+\]|[\w.-]+):")


def _copy_hosts(lead: str, args: list[str]) -> tuple[list[str], list[str]]:
    """(hosts an scp / sftp / rsync command talks to, the ssh commands it is given with -e / --rsh)."""
    hosts: list[str] = []
    shells: list[str] = []
    k, first = 0, True
    while k < len(args):
        a = args[k]
        nxt = args[k + 1] if k + 1 < len(args) else ""
        if a == "-J":
            hosts += nxt.split(",")
            k += 2
            continue
        if a == "-o":
            key, _, v = nxt.partition("=")
            if key.strip().lower() == "proxyjump":
                hosts += v.split(",")
            k += 2
            continue
        if a in ("-e", "--rsh"):
            shells.append(nxt)
            k += 2
            continue
        if a.startswith(("--rsh=", "-e=")):
            shells.append(a.split("=", 1)[1])
        elif a in ("-i", "-P", "-F", "-l", "-S", "-c", "-X", "-B", "-D") and lead != "rsync":
            k += 2
            continue
        elif not a.startswith("-"):
            if m := _REMOTE_PATH.match(a):
                hosts.append(m.group(1))
            elif lead == "sftp" and first:
                hosts.append(a)
            first = False
        k += 1
    return hosts, shells


_CONNINFO = re.compile(r"(\w+)\s*=\s*('(?:[^'\\]|\\.)*'|[^\s']+)")


def _pg(lead: str, args: list[str], env: dict[str, str], where: _Where) -> str | None:
    """psql / pg_dump / createdb / pgcli / ...: to pgsql-dev, on a dev host, or as the dev / postgres role on a host that is not
    local (over ssh, in a remote container, or with a host / PGHOST that is not local). On this machine's socket or a plainly local
    host any role is a local test database (owner rule: local test databases are never blocked)."""
    here = not where.remote and not where.docker and not where.container
    pghost = env.get("PGHOST") or (os.environ.get("PGHOST", "") if here else "")
    hosts = [pghost] if pghost else []
    users = [env["PGUSER"]] if env.get("PGUSER") else []
    conns: list[str] = []
    i = 0
    while i < len(args):
        a, nxt = args[i], (args[i + 1] if i + 1 < len(args) else "")
        if a in ("-h", "--host"):
            hosts.append(nxt)
            i += 2
            continue
        if a in ("-U", "--username", "--user"):
            users.append(nxt)
            i += 2
            continue
        if a in ("-d", "--dbname"):
            conns.append(nxt)
            i += 2
            continue
        if a.startswith("--host="):
            hosts.append(a[7:])
        elif a.startswith(("--username=", "--user=")):
            users.append(a.split("=", 1)[1])
        elif a.startswith("--dbname="):
            conns.append(a[9:])
        elif a.startswith("-h") and len(a) > 2:
            hosts.append(a[2:])
        elif a.startswith("-U") and len(a) > 2:
            users.append(a[2:])
        elif not a.startswith("-"):
            conns.append(a)
        i += 1
    for c in conns:
        if _PG_URL.match(c) or re.match(r"(?:postgres(?:ql)?|pgsql|pg)(?:\+\w+)?://", c, re.I):
            try:
                u = urlsplit(c)
                if u.hostname:
                    hosts.append(u.hostname)
                if u.username:
                    users.append(u.username)
                q = parse_qs(u.query)
                hosts += q.get("host", [])
                users += q.get("user", [])
            except ValueError:
                pass
        elif "=" in c:
            for k, v in _CONNINFO.findall(c):
                v = v.strip("'")
                if k == "host":
                    hosts += v.split(",")
                elif k == "user":
                    users.append(v)
    hosts = [h.strip() for h in hosts if h and h.strip()]
    if dev := next((h for h in hosts if _named(_host(h), DB_HOSTS)), None):
        return f"{lead} to {dev}"
    if place := where.dev():
        return f"{lead} on {place}" + (" (docker exec over ssh)" if where.container else " (over ssh)")
    role = next((u.lower() for u in users if u.strip().lower() in DEV_ROLES), None)
    if role and (where.remote or where.docker):
        return f"{lead} as the {role} role on {where.remote or where.docker}"
    if role and not all(_local(h) for h in hosts):
        return f"{lead} as the {role} role"
    return None


def _as_postgres(pre: list[str], lead: str, args: list[str]) -> bool:  # noqa: C901
    """sudo -u postgres / sudo -iu postgres / doas -u postgres / runuser -u postgres before the command, or su [-] postgres."""
    toks = pre + [lead] + args
    n = len(toks)
    for i, t in enumerate(toks):
        b = t.rsplit("/", 1)[-1]
        if b in ("sudo", "doas", "runuser"):
            j = i + 1
            while j < n and toks[j].startswith("-") and toks[j] not in ("-", "--"):
                a = toks[j]
                if a in ("-u", "--user"):
                    if j + 1 < n and toks[j + 1] == "postgres":
                        return True
                    j += 2
                    continue
                if a.startswith("--user=") and a[7:] == "postgres":
                    return True
                if not a.startswith("--") and "u" in a[1:]:
                    rest = a[a.index("u", 1) + 1:]
                    if (rest or (toks[j + 1] if j + 1 < n else "")) == "postgres":
                        return True
                    if not rest:
                        j += 1
                j += 1
            if j < n and toks[j].rsplit("/", 1)[-1] == "su":
                continue
        if b == "su":
            j = i + 1
            while j < n:
                a = toks[j]
                if a in ("-c", "--command", "-s", "--shell", "-g", "--group", "-G", "--supp-group", "-w"):
                    j += 2
                    continue
                if a.startswith("-"):
                    j += 1
                    continue
                if a == "postgres":
                    return True
                break
    return False


def _redis_hosts(args: list[str]) -> list[str]:
    """The hosts redis-cli is pointed at (-h H, -u redis://...@H)."""
    out = []
    for k, a in enumerate(args):
        nxt = args[k + 1] if k + 1 < len(args) else ""
        if a in ("-h", "--host"):
            out.append(nxt)
        elif a == "-u" and nxt:
            out.append(_host(nxt))
        elif a.startswith("-h") and len(a) > 2:
            out.append(a[2:])
    return [h for h in out if h]


def _dash_c(lead: str, args: list[str]) -> str:
    """The command string of `bash -c CMD` / `bash -lc CMD` / `su -c CMD` / `su --command=CMD`."""
    for k, a in enumerate(args):
        if a.startswith("--command="):
            return a.split("=", 1)[1]
        if (a in ("-c", "--command") or (lead in dg._SHELLS and re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", a))) and k + 1 < len(args):
            return args[k + 1]
    return ""


_DOCKER_VALUE = frozenset({"-H", "--host", "-c", "--context", "--config", "-l", "--log-level", "--tlscacert", "--tlscert", "--tlskey"})
_LOCAL_CONTEXTS = frozenset({"", "default", "desktop-linux", "docker-desktop", "colima", "orbstack", "rancher-desktop", "podman"})
_COMPOSE_VALUE = frozenset({"-f", "--file", "-p", "--project-name", "--project-directory", "--env-file", "--profile", "--ansi",
                            "--parallel", "--progress"})
_EXEC_VALUE = frozenset({"-e", "--env", "--env-file", "-u", "--user", "-w", "--workdir", "--detach-keys", "--index"})
_RUN_VALUE = _EXEC_VALUE | frozenset("""--entrypoint -v --volume -p --publish --name --network --net -l --label --mount --platform -m
    --memory --add-host --hostname -h --pull --cpus --gpus --restart --link --dns --cap-add --cap-drop --device --tmpfs --ulimit
    --security-opt --pid --ipc --log-driver --log-opt --stop-signal --shm-size --cidfile --label-file --group-add --runtime --userns
    --volumes-from""".split())


def _daemon(value: str) -> str:
    """The host of a remote docker daemon (ssh://u@h, tcp://h:2375), "" for a local one."""
    v = value.strip()
    if v.startswith(("ssh://", "tcp://", "http://", "https://")):
        h = _host(v)
        return "" if _local(h) else h
    return ""


def _container(lead: str, args: list[str], env: dict[str, str]) -> tuple[list[str], str] | None:
    """(the command a container runs, its daemon / cluster when not this machine's) for docker / podman exec | run,
    docker compose exec | run, kubectl / oc exec; None for other container commands."""
    if lead in ("kubectl", "oc"):
        if "exec" in args and "--" in args:
            return args[args.index("--") + 1:], "kubernetes"
        return None
    daemon = _daemon(env.get("DOCKER_HOST") or env.get("CONTAINER_HOST") or os.environ.get("DOCKER_HOST", ""))
    if not daemon and (cx := env.get("DOCKER_CONTEXT") or os.environ.get("DOCKER_CONTEXT", "")) not in _LOCAL_CONTEXTS:
        daemon = cx
    compose = lead.endswith("-compose")
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        val = args[i + 1] if a in _DOCKER_VALUE | (_COMPOSE_VALUE if compose else frozenset()) and i + 1 < len(args) else None
        if "=" in a:
            a, val = a.split("=", 1)
        if a in ("-H", "--host") and val:
            daemon = _daemon(val) or daemon
        elif a in ("-c", "--context") and val:
            daemon = "" if val in _LOCAL_CONTEXTS else val      # a context named after a dev host is that host
        i += 1 if "=" in args[i] or val is None else 2
    if i < len(args) and args[i] == "compose" and not compose:
        compose = True
        i += 1
        while i < len(args) and args[i].startswith("-"):
            i += 2 if args[i] in _COMPOSE_VALUE else 1
    if i < len(args) and args[i] == "container" and not compose:      # docker container exec | run
        i += 1
    if i >= len(args) or args[i] not in ("exec", "run"):
        return None
    vf = _EXEC_VALUE if args[i] == "exec" else _RUN_VALUE
    i += 1
    while i < len(args) and args[i].startswith("-"):
        a = args[i]          # -itu postgres: the last letter of a group of short flags can take the value
        i += 2 if a in vf or (not a.startswith("--") and "=" not in a and len(a) > 2 and f"-{a[-1]}" in vf) else 1
    return args[i + 1:], daemon


def _toks(toks: list[str], cwd: Path, env: dict[str, str], where: _Where, depth: int, ctx: dg._Ctx, full: str
          ) -> tuple[str, str] | None:
    """One simple command (and the commands it runs: ssh's remote command, a container's command, bash -c, ...)."""
    if depth > dg.MAX_DEPTH + 4 or not toks:
        return None
    ctx.tick()
    lead, args, raw = dg._unwrap(toks)
    if not lead:
        return None
    k = next((j for j, t in enumerate(toks) if t.lstrip("({") == raw), 0)
    pre = toks[:k]
    if asg := [m.groups() for t in pre if (m := dg._ASSIGN_TOK.match(t))]:
        env = {**env, **dict(asg)}
    if _as_postgres(pre, lead, args) and _PG_WORD.search(full):
        if where.remote or where.docker:
            return DB, f"sudo / su to the postgres user with a Postgres client on {where.remote or where.docker}"
        if lead in PG_TOOLS or lead.startswith("pg_"):        # the postgres OS user is the postgres role: fine on this machine only
            env = {**env, "PGUSER": env.get("PGUSER") or "postgres"}
    if any(c.isspace() for c in raw):                 # watch 'redis-cli llen q': the command is one quoted word
        return _toks(dg._words(raw) + args, cwd, env, where, depth + 1, ctx, full)
    if raw.endswith(".sh") and dg.sanctioned_script(dg._resolve(raw, cwd), ctx.dirs):
        return None                                   # deploy-scripts/db.sh, redis.sh: the way in
    if lead in dg._SHELLS and (f := dg._first_file(lead, args)) and dg.sanctioned_script(dg._resolve(f[0], cwd), ctx.dirs):
        return None
    if lead in SSH_LIKE:
        host, jumps, fwds, proxies, rest = _ssh(args, lead)
        h = _host(host) if host else ""
        if r := _host_hit(jumps + ([h] if h else []), f"{lead} to"):
            return r
        if r := _forward_hit(fwds, h):
            return r
        for p in proxies:
            if r := _cmd(p, cwd, env, where, depth + 1, ctx):
                return r
        return _cmd(" ".join(rest), cwd, {}, _Where(remote=h), depth + 1, ctx) if rest and h else None
    if lead in COPY_LIKE:
        hosts, shells = _copy_hosts(lead, args)
        if r := _host_hit(hosts, f"{lead} to"):
            return r
        for sh in shells:
            if r := _cmd(sh, cwd, env, where, depth + 1, ctx):
                return r
        return None
    if lead in NET_LIKE:                              # inside a local compose container, `redis` / `db` are its own services
        return None if where.local_container() else _host_hit([p for a in args if not a.startswith("-") for p in re.split(r"[:,]", a)],
                                                              f"{lead} to")
    if lead in PG_TOOLS or lead.startswith("pg_"):
        r = _pg(lead, args, env, where)
        return (DB, r) if r else None
    if where.dev() and (dg._PY.match(lead) or lead in dg._INTERPRETERS) and (fams := dg._families(dg._inline_code(lead, args))):
        kind = REDIS if dg.REDIS in fams else DB      # code run on a dev host that loads a database / Redis client
        return kind, f"{lead} code with {fams.get(dg.REDIS) or next(iter(fams.values()))} on {where.dev()}"
    if lead in REDIS_TOOLS:                           # a local test Redis is fine: this machine's, or a local container's service
        if where.remote or where.docker:
            return REDIS, f"{lead} run directly on {where.remote or where.docker}"
        bad = next((h for h in _redis_hosts(args) if not (_local(h) if where.container else _here_local(h))), None)
        return (REDIS, f"{lead} run directly against {bad}") if bad is not None else None
    if lead in CONTAINER:
        if inner := _container(lead, args, env):
            itoks, daemon = inner
            return _toks(itoks, cwd, {}, _Where(where.remote, daemon or where.docker, True), depth + 1, ctx, full)
        return None
    if lead in dg._SHELLS or lead in ("su", "runuser"):
        c = _dash_c(lead, args)
        return _cmd(c, cwd, env, where, depth + 1, ctx) if c else None
    if lead == "eval":
        return _cmd(" ".join(args), cwd, env, where, depth + 1, ctx)
    if lead in _RUNNERS:
        for j, a in enumerate(args[:100]):
            if a.rsplit("/", 1)[-1] in _TOOLS:
                return _toks(args[j:], cwd, env, where, depth + 1, ctx, full)
            if " " in a.strip() and len(a) <= dg.MAX_TEXT and (r := _cmd(a, cwd, env, where, depth + 1, ctx)):
                return r
    return None


# ───────────── commands, scripts, code ─────────────

def _stdin_runs(s: dg._Seg, env: dict[str, str], where: _Where) -> _Where | None:
    """Where segment s runs what it reads on stdin as shell commands (`bash`, `ssh h`, `ssh h bash -s`, `docker exec -i c sh`,
    `sudo -iu postgres`), else None."""
    lead, args = s.lead, s.args
    if lead in dg._SHELLS:
        return where if not _dash_c(lead, args) and not dg._first_file(lead, args) else None
    if lead in SSH_LIKE:
        host, _j, _f, _p, rest = _ssh(args, lead)
        if not host:
            return None
        rl = dg._unwrap(rest)[0] if rest else ""
        return _Where(remote=_host(host)) if not rest or rl in dg._SHELLS or rl in ("su", "runuser") else None
    if lead in CONTAINER and (inner := _container(lead, args, env)) and inner[0]:
        il = dg._unwrap(inner[0])[0]
        if il in dg._SHELLS and not _dash_c(il, inner[0][1:]):
            return _Where(where.remote, inner[1] or where.docker, True)
    if lead in ("su", "runuser") and not _dash_c(lead, args):
        return where
    return None


def _cmd(cmd: str, cwd: Path, env: dict[str, str], where: _Where, depth: int, ctx: dg._Ctx) -> tuple[str, str] | None:
    """A shell command (or script): its simple commands, what it pipes into a shell, the scripts and code it runs."""
    if depth > dg.MAX_DEPTH + 4 or not cmd.strip():
        return None
    ctx.tick()
    if len(cmd) > dg.MAX_TEXT:
        return _coarse(cmd, ctx.dirs)
    outer, docs = dg._split_heredocs(cmd)
    outer, subs = dg._cut_subst(outer)
    for d in docs:
        for t in d.targets:
            ctx.written.setdefault(str(dg._resolve(t, cwd)), d.body)
            ctx.written.setdefault(t, d.body)
    outer, _used = dg._expand(outer)
    segs = dg._segments(outer, cwd)
    env = dict(env)
    for s in segs:
        env.update(dg._assigned(s.toks))
    full = (lambda t: dg._restore(t, subs)) if subs else (lambda t: t)
    deeper = depth < dg.MAX_DEPTH + 4
    done: set[int] = set()
    for i, s in enumerate(segs):
        # command substitutions run where they appear: OUT=$(ssh pgsql-dev ...), echo `ssh pgsql-dev psql -l`
        for b in dg._sub_bodies(s.text, subs, done):
            if r := (_cmd(b, s.cwd, env, where, depth + 1, ctx) if deeper else _coarse(b, ctx.dirs)):
                return r
        if s.assigns and (h := _url_hit(full(s.text))):  # export DATABASE_URL=postgres://dev:...@<dev ip>/jsmon
            return DB, h
        if not s.active:
            continue
        if r := _toks(s.toks, s.cwd, env, where, depth, ctx, cmd):
            return r
        if h := _url_hit(full(s.text)):
            return DB, h
        if (w := _stdin_runs(s, env, where)) is not None:   # echo CMD | bash, cat x.sh | ssh h, ssh h 'bash -s' < x.sh
            text, files = dg._piped_text(segs, i, s.cwd, ctx) if s.op == "|" else ("", [])
            if text and (r := _cmd(text, s.cwd, {}, w, depth + 1, ctx)):
                return r
            for f in files + dg._stdin_files(s.toks):
                if r := _file(f, "shell", s.cwd, w, depth, ctx):
                    return r
        for lead, args, raw in s.cmds:
            for f, kind in dg._script_files(lead, args, raw, s.cwd, ctx.written):
                if r := _file(f, kind, s.cwd, where, depth, ctx):
                    return r
            if (code := dg._inline_code(lead, args)) and (r := _code(code, s.cwd, depth + 1, ctx, bool(dg._PY.match(lead)))):
                return r
    rest = [b for k, (b, runs) in enumerate(subs) if runs and k not in done and b.strip()]
    rest += [b for d in docs if not d.quoted for b, runs in dg._cut_subst(d.body)[1] if runs]
    for b in rest:
        if r := (_cmd(b, cwd, env, where, depth + 1, ctx) if deeper else _coarse(b, ctx.dirs)):
            return r
    for d in docs:
        hsegs = [s for s in dg._segments(d.header, cwd) if s.active]
        if not hsegs:
            continue                                  # cat > file <<EOF: the body is data
        hs = next((s for s in hsegs if "<<" in s.text), hsegs[-1])
        if (w := _stdin_runs(hs, env, where)) is not None:
            if r := _cmd(d.body, cwd, {}, w, depth + 1, ctx):
                return r
        elif dg._INTERP_WORD.search(hs.text) and (r := _code(d.body, cwd, depth + 1, ctx, "python" in hs.text)):
            return r
    return None


def _file(f: str, kind: str, cwd: Path, where: _Where, depth: int, ctx: dg._Ctx) -> tuple[str, str] | None:
    """A script that is run: read like a command (shell) or for its commands and connections (code). deploy-scripts' db.sh /
    redis.sh are not judged. Every other script is, committed or not: direct access to a dev store is never the repo's own
    reviewed business (a committed `ssh pgsql-dev psql` script is still direct access)."""
    if "$" in f or "`" in f:
        return None
    p = dg._resolve(f, cwd)
    if dg.sanctioned_script(p, ctx.dirs):
        return None
    mine = f in ctx.written or str(p) in ctx.written
    if not mine and dg._third_party(p):
        return None
    if (content := dg._read(p, ctx, f)) is None:
        return None
    kind, py = dg._file_kind(p, content, kind)
    if kind == "sql":
        return None

    if kind == "code":
        r = _code(content, cwd, depth + 1, ctx, py)
    else:
        r = _cmd(dg._strip_shell_comments(content), cwd, {}, where, depth + 1, ctx)
    return (r[0], f"{r[1]} (in {f})") if r else None


_CONNECT = frozenset("""connect create_engine create_async_engine create_pool Connection connection Pool SimpleConnectionPool
    ThreadedConnectionPool AsyncConnectionPool ConnectionPool from_url Client""".split())
_CODE_EXEC = re.compile(r"""\b(?:execSync|exec|spawnSync|spawn|execFileSync|execFile|execa|execaSync|system|shell_exec|passthru|popen|"""
                        r"""proc_open|capture2e?|capture3|popen3)\s*\(\s*\[?\s*(['"`])((?:(?!\1)[^\\\n]|\\.){1,4000}?)\1""")
_ZX = re.compile(r"(?<![\w$])\$`([^`]{1,4000})`")


def _code(code: str, cwd: Path, depth: int, ctx: dg._Ctx, py: bool, baseline: set[str] | None = None) -> tuple[str, str] | None:
    """Code that is run: the shell commands it runs and the dev connections it opens."""
    if py and len(code) <= dg.MAX_FILE and len(dg._FSTRING.findall(code)) <= 5000:
        try:
            return _py(code, cwd, depth, ctx, baseline)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            pass
    if len(code) > dg.MAX_FILE:
        return None
    lines = code.split("\n")

    def fresh(pos: int) -> bool:
        return baseline is None or lines[code.count("\n", 0, pos)].strip() not in baseline

    for m in [*_CODE_EXEC.finditer(code), *_ZX.finditer(code)]:
        ctx.tick()
        if fresh(m.start()) and (r := _cmd(m.group(m.lastindex or 1), cwd, {}, _HERE, depth + 1, ctx)):
            return r[0], f"{r[1]} (run from code)"
    for m in _PG_URL.finditer(code):
        if fresh(m.start()) and (h := _url_hit(m.group(0))):
            return DB, f"{h} (in code)"
    return None


def _py(src: str, cwd: Path, depth: int, ctx: dg._Ctx, baseline: set[str] | None) -> tuple[str, str] | None:
    """Python through its syntax tree: commands it runs (subprocess, os.system) and connections it opens (connect,
    create_engine, ... with a dev role URL or user, or host pgsql-dev). Strings that are only data do not count."""
    scan = dg._PyScan(src, cwd, depth, ctx, baseline)
    scan._collect(ast.parse(src))
    for node, scope in scan.calls:
        ctx.tick()
        name = scan._name(node)
        if scan._is_subprocess(node):
            first = node.args[0] if node.args else next((k.value for k in node.keywords if k.arg in ("args", "cmd")), None)
            argv = scan.text(first, scope)
            if argv and (r := _cmd(argv, cwd, {}, _HERE, depth + 1, ctx)) and scan._fresh(node, scope):
                return r[0], f"{r[1]} (run from Python)"
        elif name in _CONNECT:
            text = " ".join(scan.text(a, scope) for a in node.args)
            kw = {k.arg: scan.text(k.value, scope).strip() for k in node.keywords if k.arg}
            user = (kw.get("user") or kw.get("username") or "").lower()
            host = kw.get("host") or kw.get("hostname") or ""
            hit = _url_hit(text) or _url_hit(kw.get("dsn", "") + " " + kw.get("url", ""))
            if not hit and host and _named(_host(host), DB_HOSTS):
                hit = f"{name}(host={host!r})"
            if not hit and user in DEV_ROLES and host and not _local(host):
                hit = f"{name}(user={user!r}) on {host}"
            if hit and scan._fresh(node, scope):
                return DB, f"{hit} (from Python)"
    return None


# ───────────── the guard's own files ─────────────

_PROTECTED_FILES = ("db.sh", "redis.sh", os.path.join("config", "db.json"), os.path.join("config", "redis.json"))
_REDIR_TOK = re.compile(r"^(?:\d*>>?|&>>?|>\||\d*<>)(.*)$", re.S)
_REDIR_GLUED = re.compile(r"[^\s<>&\d](?:\d?>>?|>\|)([^\s<>&|;]+)$")
_RM_LIKE = frozenset("rm unlink shred rmdir srm trash truncate chmod chown chgrp chattr chflags xattr setfacl".split())
_CP_LIKE = frozenset({"cp", "gcp", "install", "ginstall", "ln", "gln", "rsync", "mv", "gmv", "ditto"})
_CP_VALUE = frozenset("""-S --suffix -m --mode -o --owner -g --group -e --rsh --exclude --include --filter -f --files-from
    --exclude-from --include-from --chmod --chown --rsync-path --backup-dir --temp-dir -T --partial-dir --link-dest --compare-dest
    --copy-dest --log-file --password-file --port -B --block-size --timeout --bwlimit --max-size --min-size --max-delete --out-format
    --info --debug --iconv -M --remote-option""".split())
_CODE_WRITE = re.compile(r"""open\s*\([^)]{0,300}?['"][rbt]*[wax+][rwabt+]*['"]|write_text|write_bytes|writeFile|appendFile|"""
                         r"""createWriteStream|\bunlink|rmtree|\bremove\s*\(|\brename|(?<!read\(\))(?<!read_text\(\))(?<!['"])\.replace\s*\(|\bchmod|\bchown|shutil\.\w+|"""
                         r"""copyfile|\btruncate|\bFile\.(?:write|delete|open)|\bIO\.write|\brmSync|\brm\s*\(|\bfs\.cp""")


def _protected(path: str, cwd: Path, dirs: tuple[str, ...], mode: str) -> str | None:
    """The guard file this path is (mode "write"), or holds (modes "remove" and "into": a directory above them counts)."""
    if not path or "`" in path or "$(" in path:
        return None
    p = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isabs(p):
        p = os.path.join(str(cwd), p)
    cands = (glob.glob(p)[:200] or [p]) if any(c in p for c in "*?[") else [p]
    for c in cands:
        r = os.path.realpath(c)
        for d in dirs:
            lib = os.path.join(d, "lib")
            prot = [os.path.join(d, f) for f in _PROTECTED_FILES] + [lib]
            if r in prot or r.startswith(lib + os.sep):
                return r
            if mode != "write" and any(x.startswith(r.rstrip(os.sep) + os.sep) for x in prot):
                return r
    return None


def _positional(args: list[str], values: frozenset[str] = frozenset()) -> list[str]:
    """The operands of a command: no options (nor their values), no redirections."""
    out: list[str] = []
    k = 0
    while k < len(args):
        a = args[k]
        if m := _REDIR_TOK.match(a):
            k += 1 if m.group(1) else 2
            continue
        if a in ("<", "<<", "<<<"):
            k += 2
            continue
        if a in values:
            k += 2
            continue
        if a.startswith("-") and a != "-":
            k += 1
            continue
        out.append(a)
        k += 1
    return out


def _redirects(toks: list[str]) -> list[str]:
    out = []
    for k, t in enumerate(toks):
        if m := _REDIR_TOK.match(t):
            tgt = m.group(1).strip() or (toks[k + 1] if k + 1 < len(toks) else "")
        elif ">" in t and (m := _REDIR_GLUED.search(t)):
            tgt = m.group(1)
        else:
            continue
        if tgt and not tgt.startswith("&"):
            out.append(tgt)
    return out


_DIFF_PATH = re.compile(r"^(?:\+\+\+|---)[ \t]+([^\t\n]+)", re.M)


def _patch_files(args: list[str], cwd: Path, ctx: dg._Ctx | None) -> list[str] | None:
    """The files a `patch` with no file operand writes: the paths in its diff (-i F, < F), with -pN and -d DIR applied; None when
    the diff cannot be read."""
    if ctx is None:
        return None
    src = d = None
    strip: int | None = None
    for k, a in enumerate(args):
        nxt = args[k + 1] if k + 1 < len(args) else ""
        if a in ("-i", "--input", "<"):
            src = nxt
        elif a.startswith("--input="):
            src = a.split("=", 1)[1]
        elif a.startswith("<") and len(a) > 1 and not a.startswith("<<"):
            src = a[1:]
        elif a in ("-d", "--directory"):
            d = nxt
        elif a.startswith("--directory="):
            d = a.split("=", 1)[1]
        elif re.fullmatch(r"-p\d+|--strip=\d+", a):
            strip = int(re.sub(r"\D", "", a))
        elif a in ("-p", "--strip") and nxt.isdigit():
            strip = int(nxt)
    if not src or "$" in src:
        return None                                   # read from a pipe: it may touch anything
    sp = dg._resolve(src, cwd)
    if src not in ctx.written and str(sp) not in ctx.written and not sp.exists():
        return []                                     # no such diff: patch writes nothing
    if (text := dg._read(sp, ctx, src)) is None:
        return None
    base = dg._resolve(d, cwd) if d else cwd
    out: list[str] = []
    for path in dict.fromkeys(m.group(1).strip() for m in _DIFF_PATH.finditer(text[:dg.MAX_FILE])):
        if path == "/dev/null":
            continue
        parts = path.split("/")
        for cand in ([parts[-1], path] if strip is None else ["/".join(parts[strip:])]):
            if cand:
                out.append(os.path.join(str(base), cand))
        if len(out) > 400:
            break
    return out


def _write_targets(lead: str, args: list[str], cwd: Path, ctx: dg._Ctx | None = None) -> list[tuple[str, str]]:
    """(path, mode) this simple command writes onto ("write"), copies into ("into") or moves, removes or chmods ("remove")."""
    out = [(t, "write") for t in _redirects(args)]
    if lead == "tee":
        out += [(a, "write") for a in _positional(args)]
    elif lead in _RM_LIKE:
        out += [(a, "remove") for a in _positional(args, frozenset({"-s", "--size", "-r", "--reference"}))]
    elif lead in ("sed", "gsed") and any(a.startswith("--in-place") or re.match(r"^-[a-zA-Z]*i", a) for a in args):
        out += [(a, "write") for a in _positional(args, frozenset({"-e", "--expression", "-f", "--file"}))]
    elif lead in ("perl", "ruby") and any(re.match(r"^-[a-zA-Z]*i", a) for a in args):
        out += [(a, "write") for a in _positional(args, frozenset({"-e", "-E", "-M", "-I"}))]
    elif lead == "dd":
        out += [(a[3:], "write") for a in args if a.startswith("of=")]
    elif lead == "patch":
        pos = _positional(args, frozenset({"-p", "-i", "--input", "-o", "--output", "-d", "--directory", "-B", "-z", "-r"}))
        if pos:
            out.append((pos[0], "write"))
        elif (files := _patch_files(args, cwd, ctx)) is not None:
            out += [(f, "write") for f in files]
        else:
            out.append((".", "into"))                 # a diff that cannot be read: it may touch anything below here
    elif lead == "find" and any(a in ("-delete", "-exec", "-execdir", "-ok", "-okdir") for a in args):
        k = next((j for j, a in enumerate(args) if a.startswith("-") or a in ("(", "!")), len(args))
        out += [(a, "remove") for a in args[:k]]
    elif lead in _CP_LIKE:
        tdir = next((args[j + 1] for j, a in enumerate(args[:-1]) if a in ("-t", "--target-directory")), None) or next(
            (a.split("=", 1)[1] for a in args if a.startswith("--target-directory=")), None)
        pos = [a for a in _positional(args, _CP_VALUE | {"-t", "--target-directory"}) if a != tdir]
        if tdir:
            srcs, dest = pos, tdir
        elif lead in ("ln", "gln") and len(pos) == 1:
            srcs, dest = pos, "."
        else:
            srcs, dest = pos[:-1], (pos[-1] if len(pos) >= 2 else None)
        if lead in ("mv", "gmv"):
            out += [(s, "remove") for s in srcs]
        if dest is not None and not (lead == "rsync" and _REMOTE_PATH.match(dest)):
            dp = os.path.expanduser(dest)
            if tdir or dest.endswith("/") or os.path.isdir(dp if os.path.isabs(dp) else os.path.join(str(cwd), dp)):
                for s in srcs:
                    b = os.path.basename(s.rstrip("/"))
                    out.append((dest, "into") if s.endswith("/") or b in ("", ".", "..") else (os.path.join(dest, b), "into"))
                if "--delete" in args or any(a.startswith("--delete") for a in args):
                    out.append((dest, "into"))
            else:
                out.append((dest, "into"))
    return out


def _markers(dirs: tuple[str, ...], cwd: Path) -> list[str]:
    out: list[str] = []
    for d in dirs:
        b = os.path.basename(d)
        out += [d, f"{b}/db.sh", f"{b}/redis.sh", f"{b}/lib", f"{b}/config/db.json", f"{b}/config/redis.json"]
        if str(cwd) == d or str(cwd).startswith(d + os.sep):
            out += ["db.sh", "redis.sh", "lib/", "guard.py", "db.json", "redis.json"]
    return out


def _guard_code(code: str, cwd: Path, dirs: tuple[str, ...]) -> str | None:
    if any(m in code for m in _markers(dirs, cwd)) and (w := _CODE_WRITE.search(code)):
        return f"code that writes ({' '.join(w.group(0).split())[:30]}) beside a guard path"
    return None


def _guard(cmd: str, cwd: Path, depth: int, ctx: dg._Ctx) -> tuple[str, str] | None:
    """A shell command that writes onto, moves, removes or chmods deploy-scripts' guard (redirections, tee, sed -i, cp / mv / rm /
    chmod / ..., code run inline)."""
    if depth > dg.MAX_DEPTH or not cmd.strip() or not ctx.dirs:
        return None
    ctx.tick()
    if len(cmd) > dg.MAX_TEXT:
        return _coarse(cmd, ctx.dirs)
    outer, docs = dg._split_heredocs(cmd)
    outer, subs = dg._cut_subst(outer)
    outer, _used = dg._expand(outer)
    track = dg.CwdTrack(cwd)
    done: set[int] = set()
    for p in dg._split(outer):
        track.enter(p.enter)
        cur = track.path
        seg = p.text
        for b in dg._sub_bodies(seg, subs, done):          # echo $(sed -i ... db.sh): the substitution runs too
            if r := _guard(b, cur, depth + 1, ctx):
                return r
        toks = dg._words(seg)
        lead, args, _raw = dg._unwrap(toks)
        if not track.cd(lead, args):
            targets = [(t, "write") for t in _redirects(toks)]
            for lead2, args2, _r2 in dg._simple_commands(toks):
                targets += _write_targets(lead2, args2, cur, ctx)
                if (code := dg._inline_code(lead2, args2)) and (r := _guard_code(code, cur, ctx.dirs)):
                    return GUARD, r
            for t, mode in list(dict.fromkeys(targets))[:400]:
                if hit := _protected(t, cur, ctx.dirs, mode):
                    return GUARD, f"{lead or 'a redirection'} {'onto' if mode == 'write' else 'on'} {hit}"
        track.leave(p.leave)
    for b in [b for k, (b, runs) in enumerate(subs) if runs and k not in done] + [
            b for d in docs if not d.quoted for b, runs in dg._cut_subst(d.body)[1] if runs]:
        if r := _guard(b, cwd, depth + 1, ctx):
            return r
    for d in docs:
        hsegs = [s for s in dg._segments(d.header, cwd) if s.active]
        if not hsegs:
            continue
        htext = "\n".join(s.text for s in hsegs)
        if dg._INTERP_WORD.search(htext):
            if r := _guard_code(d.body, cwd, ctx.dirs):
                return GUARD, r
        elif any(s.lead in dg._SHELLS for s in hsegs) and (r := _guard(d.body, cwd, depth + 1, ctx)):
            return r
    return None


# ───────────── the coarse check (long input, an internal error, the time budget) ─────────────

_COARSE_SSH = re.compile(r"\b(?:ssh|scp|rsync|sftp|autossh|mosh)\b[^\n;|&]{0,300}?(?<![\w.-])(?:[\w.-]+@)?(pgsql-dev|redis)(?![\w-])")
_COARSE_REDIS_CLI = re.compile(r"(?:^|[;&|(`'\"]\s*|\b(?:sudo|exec|ssh\s+\S+)\s+)(?:redis|valkey|keydb)-cli(?![\w.-])", re.M)
_COARSE_REMOTE = re.compile(r"\bssh\b|(?<![\w-])-h\s*+(?!localhost\b|127\.0\.0\.1\b|/)\S|\bhost=(?!localhost\b|127\.0\.0\.1\b)\w|"
                            r"@(?!localhost\b|127\.0\.0\.1\b)[\w-]|\bPGHOST=")
_COARSE_ROLE = re.compile(r"(?:-U\s*|--username[=\s]\s*|PGUSER=['\"]?|\buser=)(?:dev|postgres)\b|"
                          r"postgres(?:ql)?://(?:dev|postgres)[:@]", re.I)
_COARSE_LOCAL_CONTAINER = re.compile(r"\b(?:docker|podman)(?:-compose|\s+compose)?\s+(?:exec|run)\b")
_COARSE_WRITE = re.compile(r">|\btee\b|\bsed\s+-i|\b(?:cp|mv|rm|ln|install|rsync|chmod|chown|truncate)\b")


def _coarse(text: str, dirs: tuple[str, ...]) -> tuple[str, str] | None:
    if m := _COARSE_SSH.search(text):
        return (DB if m.group(1) == "pgsql-dev" else REDIS), f"ssh to {m.group(1)} (coarse check)"
    remote = _COARSE_REMOTE.search(text)
    if _COARSE_REDIS_CLI.search(text) and remote and not (_COARSE_LOCAL_CONTAINER.search(text) and "ssh" not in text):
        return REDIS, "redis-cli (coarse check)"
    if _PG_WORD.search(text) and (m := _COARSE_ROLE.search(text)) and remote and not re.search(r"localhost|127\.0\.0\.1", text):
        return DB, f"{m.group(0)} (coarse check)"
    if dirs and any(m in text for m in _markers(dirs, Path("/"))) and _COARSE_WRITE.search(text):
        return GUARD, "a write beside a guard path (coarse check)"
    return None


# ───────────── entry points ─────────────

def direct_access(tool_name: str, tool_input: dict, cwd: str | None = None, deploy_dir: str | None = None
                  ) -> tuple[str, str] | None:
    """(kind, matched) when this tool call reaches the dev Postgres / Redis around deploy-scripts ("db" / "redis") or changes
    deploy-scripts' guard ("guard"), else None."""
    if not isinstance(tool_input, dict):
        return None
    name = tool_name if isinstance(tool_name, str) else ""
    dirs = dg.deploy_dirs(deploy_dir)
    cmd = tool_input.get("command")
    try:
        base = Path(os.path.expanduser(cwd)) if cwd else Path.cwd()
        if name in WRITE_TOOLS:
            for k in ("file_path", "notebook_path", "path"):
                v = tool_input.get(k)
                if isinstance(v, str) and (hit := _protected(v, base, dirs, "write")):
                    return GUARD, f"{name} of {hit}"
            return None
        if not isinstance(cmd, str) or name.startswith(dg._MCP_SKIP):
            return None
        ctx = dg._Ctx(time.monotonic() + dg.TIME_BUDGET, dirs=dirs)
        if r := _cmd(cmd, base, {}, _HERE, 0, ctx):
            return r
        return _guard(cmd, base, 0, dg._Ctx(ctx.deadline, dirs=dirs))
    except Exception as e:  # noqa: BLE001  never fail open blindly: fall back to the coarse keyword check
        if not isinstance(e, dg._TooSlow):
            log.exception("dataaccess: check of %s failed; using the coarse keyword check", name)
        try:
            return _coarse(cmd if isinstance(cmd, str) else json.dumps(tool_input, default=str)[:dg.MAX_FILE], dirs)
        except Exception:  # noqa: BLE001
            log.exception("dataaccess: coarse check failed too")
            return None


def check(tool_name: str, tool_input: dict, cwd: str | None = None, deploy_dir: str | None = None) -> tuple[str, str] | None:
    """(kind, matched) for the first data rule this tool call breaks: "delete" (dataguard), then "db" / "redis" / "guard"."""
    if why := dg.deletes_data(tool_name, tool_input, cwd, deploy_dir):
        return DELETE, why
    return direct_access(tool_name, tool_input, cwd, deploy_dir)
