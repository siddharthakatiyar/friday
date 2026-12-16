"""No data deletion, ever (owner rule, 2026-12-16).

Why: an agent's smoke test "cleaned up" its test rows on the shared dev Postgres with
`DELETE FROM jsmonitor WHERE chunk_file_id IN (SELECT ...)`. The subselect matched two million rows and there was no backup.
The owner's rule: agents never delete data from any database or data store, dev included, and leaving test data behind is fine.
There is no approval path. `Bot.gate_hook` runs this check before the plan gate, the 🔐 card and the dev allow-list, so neither a
Ship pre-approval nor a tap lets a match through. If something really must go, the agent tells the owner, who removes it by hand.

`deletes_data(tool_name, tool_input, cwd)` returns a short reason when a tool call would delete data, else None:

* Bash: a data client in the command (psql, mysql, sqlite3, clickhouse-client, cqlsh, mongosh, redis-cli, ...; a DB driver import;
  a connection URL; a DB env var; a `*redis*.sh` / `*psql*.sh` / `*db*.sh` helper) plus a destructive statement anywhere in the
  command text, heredoc bodies included. Destructive: DELETE ... FROM, TRUNCATE, DROP TABLE|DATABASE|SCHEMA|VIEW|INDEX|..., ALTER TABLE
  ... DROP COLUMN|PARTITION, ClickHouse ALTER TABLE ... DELETE, Redis DEL / UNLINK / FLUSH* / HDEL / SREM / ZREM* / LREM / LTRIM / XDEL /
  XTRIM / GETDEL and the pops (LPOP, BRPOP, LMOVE, ...), Mongo deleteOne / deleteMany / remove / drop / dropDatabase / findOneAndDelete.
* Files a command runs: `psql -f F`, `client < F`, `--queries-file F`, `\\i F`, `cat F | client`, a `*.sql` named next to a client
  (destructive content alone is enough), and `python F`, `node F`, `go run F`, `bash F`, `./F`, `uv run python F` (the client +
  destructive test on the file). Files committed in a git repository (HEAD has them) are the repo's own reviewed code and are not
  read; scratch and new files are. A missing or unreadable file is not a match.
* HTTP deletes, whatever the host: curl -X DELETE / --request DELETE, httpie or xh `DELETE`, wget --method=DELETE, `_delete_by_query`.
* Data-store CLIs and volumes: aws s3 rm|rb, s3api delete-object(s)|delete-bucket, dynamodb / sqs / rds deletes and purges, gsutil rm,
  gcloud sql|storage|firestore|... delete, docker volume rm|prune, compose down -v, system prune --volumes, kubectl delete pvc|pv|ns,
  dropdb, pg_restore --clean, prisma migrate reset, rails db:drop, manage.py flush, alembic downgrade, rm of a database data dir.
* MCP tools of a database-like server (postgres, mysql, sql, redis, mongo, clickhouse, supabase, db, neon, jsmon, ...) whose tool name
  says delete / drop / truncate / purge / flush / remove / wipe / clear, or whose string inputs carry a destructive statement.

Read-only use passes: grep / rg / git / gh / cat of text that mentions DELETE, SELECTs, redis-cli GET / LLEN / LRANGE, editing code.
Inserts and updates are not blocked. This is defense in depth, not a parser; the known gaps are listed in docs/ARCHITECTURE.md (5.1).

It is also a plain Claude Code PreToolUse hook: `python -m friday.safety.dataguard` reads the hook JSON on stdin and prints a deny
decision on a match (nothing otherwise). It always exits 0. Standard library only.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

if __package__ in (None, ""):          # run as a file (python3 .../friday/safety/dataguard.py): make `friday` importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from friday.safety.gate import _HEREDOC, split_segments  # noqa: E402

MAX_FILE = 2 * 1024 * 1024      # larger script files are not read
MAX_DEPTH = 3                   # nested heredocs / scripts / includes
MAX_TEXT = 1_000_000            # characters of one command or file that are scanned

SQL, REDIS, MONGO = "sql", "redis", "mongo"
ANY = (SQL, REDIS, MONGO)


def deny_reason(matched: str) -> str:
    return ("F.R.I.D.A.Y. never deletes data (owner rule, 2026-12-16): no DELETE/TRUNCATE/DROP, Redis key or queue-entry removal, "
            "HTTP DELETE or volume removal against any database or data store, dev included. "
            f"Matched: {matched}. Leave test data where it is and list what you created in your report; if something really must be "
            "removed, tell the owner, who will do it by hand. Do not retry this another way.")


def hook_output(matched: str) -> dict:
    """The PreToolUse deny decision for a match."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": deny_reason(matched)}}


# ───────────── what talks to a data store ─────────────

_CLIENTS = {
    **dict.fromkeys(("psql", "pgcli", "mysql", "mariadb", "mysqlsh", "mycli", "sqlite3", "sqlite", "litecli", "duckdb", "clickhouse",
                     "clickhouse-client", "clickhouse-local", "cqlsh", "usql", "sqlcmd", "bq", "cockroach", "snowsql", "trino", "presto",
                     "cypher-shell", "influx", "dropdb", "dropuser"), SQL),
    **dict.fromkeys(("mongosh", "mongo"), MONGO),
    **dict.fromkeys(("redis-cli", "valkey-cli", "keydb-cli"), REDIS),
}
_CLIENT_RE = re.compile(r"(?<![\w.-])(" + "|".join(sorted(map(re.escape, _CLIENTS), key=len, reverse=True)) + r")(?![\w.-])")

_IMPORT = r"(?:\bimport\s+(?:[\w.]+\s*(?:as\s+\w+\s*)?,\s*)*|\bfrom\s+)"
_JS_IMPORT = r"""(?:\brequire\s*\(\s*|\bfrom\s+|\bimport\s+|\bimport\s*\(\s*)['"]"""
_DRIVERS: list[tuple[re.Pattern, str]] = [
    (re.compile(_IMPORT + r"(psycopg2?|asyncpg|pg8000|sqlalchemy|sqlmodel|pymysql|MySQLdb|mysql\.connector|aiomysql|clickhouse_driver|"
                r"clickhouse_connect|cassandra|sqlite3|aiosqlite|duckdb|peewee|tortoise|django\.db)\b"), SQL),
    (re.compile(_IMPORT + r"(redis|aioredis|valkey)\b"), REDIS),
    (re.compile(_IMPORT + r"(pymongo|motor|mongoengine)\b"), MONGO),
    (re.compile(_JS_IMPORT + r"(pg|pg-promise|postgres|mysql2?(?:/promise)?|knex|@prisma/client|sequelize|typeorm|better-sqlite3|sqlite3|"
                r"@clickhouse/client|cassandra-driver|kysely|drizzle-orm(?:/[\w-]+)?|@neondatabase/serverless|@supabase/supabase-js|"
                r"@planetscale/database|@vercel/postgres)['\"]"), SQL),
    (re.compile(_JS_IMPORT + r"(ioredis|redis|@redis/client|@upstash/redis)['\"]"), REDIS),
    (re.compile(_JS_IMPORT + r"(mongodb|mongoose)['\"]"), MONGO),
    (re.compile(r'"(database/sql|github\.com/(?:jackc/pgx|lib/pq|go-sql-driver/mysql|ClickHouse/clickhouse-go|gocql/gocql)[\w/.-]*|'
                r'gorm\.io/[\w/.-]+)"'), SQL),
    (re.compile(r'"(github\.com/(?:go-redis/redis|redis/go-redis)[\w/.-]*)"'), REDIS),
    (re.compile(r'"(go\.mongodb\.org/mongo-driver[\w/.-]*)"'), MONGO),
    (re.compile(r"\b(PG\.connect|Mysql2::Client|Sequel\.connect)\b"), SQL),
    (re.compile(r"\b(Redis\.new)\b"), REDIS),
    (re.compile(r"\b(Mongo::Client)\b"), MONGO),
]
_URL_RE = re.compile(r"\b(postgres(?:ql)?|mysql|mariadb|clickhouse|cassandra|sqlite|cockroachdb|redis|rediss|valkey|mongodb(?:\+srv)?)"
                     r"(?:\+\w+)?://", re.I)
_ENV_RES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(?<![A-Za-z0-9_])([A-Z0-9_]*(?:DATABASE_URL|DATABASE_URI|DB_URL|DB_DSN|DB_HOST|PGHOST|PGDATABASE|PGUSER|PGPASSWORD|"
                r"PGPORT|PGSERVICE|POSTGRES_URL|POSTGRES_HOST|POSTGRES_DB|MYSQL_HOST|MYSQL_URL|MYSQL_DATABASE|CLICKHOUSE_URL|"
                r"CLICKHOUSE_HOST))\b"), SQL),
    (re.compile(r"(?<![A-Za-z0-9_])([A-Z0-9_]*(?:REDIS_URL|REDIS_HOST|REDIS_URI|VALKEY_URL))\b"), REDIS),
    (re.compile(r"(?<![A-Za-z0-9_])([A-Z0-9_]*(?:MONGO_URL|MONGO_URI|MONGODB_URI|MONGODB_URL))\b"), MONGO),
]
# jsmon helpers such as deploy-scripts/redis.sh, and anything named like a DB helper
_HELPER_RE = re.compile(r"(?<![\w.-])[\w.-]+\.sh(?![\w.-])")
_HELPER_KEY = re.compile(r"redis|valkey|psql|pgsql|postgres|mysql|mongo|clickhouse|sql|db", re.I)
_HELPER_FAMILY = {"redis": (REDIS,), "valkey": (REDIS,), "mongo": (MONGO,), "sql": ANY, "db": ANY}


def _families(text: str) -> dict[str, str]:
    """Data-store families this text talks to -> what showed it (a client, a driver, a URL, an env var, a helper script)."""
    found: dict[str, str] = {}

    def add(fams: tuple[str, ...] | str, label: str) -> None:
        for f in ((fams,) if isinstance(fams, str) else fams):
            found.setdefault(f, label)

    for m in _CLIENT_RE.finditer(text):
        add(_CLIENTS[m.group(1)], m.group(1))
    for m in _HELPER_RE.finditer(text):
        if k := _HELPER_KEY.search(m.group(0)):
            add(_HELPER_FAMILY.get(k.group(0).lower(), (SQL,)), m.group(0))
    for rx, fam in _DRIVERS:
        if m := rx.search(text):
            add(fam, m.group(1))
    for m in _URL_RE.finditer(text):
        s = m.group(1).lower()
        add(REDIS if s.startswith(("redis", "valkey")) else MONGO if s.startswith("mongo") else SQL, f"{s}://")
    for rx, fam in _ENV_RES:
        if m := rx.search(text):
            add(fam, m.group(1))
    return found


# ───────────── what deletes ─────────────

_SQL_RES: list[re.Pattern] = [
    re.compile(r"\b(DELETE\s+FROM\b(?:\s+[\w.\"`\[\]]+)?)", re.I),
    re.compile(r"(?:^|[;'\"(\n]|\*/)\s*(DELETE\s+(?:(?:LOW_PRIORITY|QUICK|IGNORE)\s+)*[\w.`\"]+(?:\s*,\s*[\w.`\"]+)*\s+FROM)\b", re.I),
    re.compile(r"\b((?:THEN|DETACH)\s+DELETE)\b", re.I),
    re.compile(r"(?:^|[;'\"(\n{]|\*/|\b(?:THEN|ELSE|DO|BEGIN|EXECUTE|EXEC)\s)\s*"
               r"(TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?(?:IF\s+EXISTS\s+)?[\w.\"`{]+)", re.I),
    re.compile(r"\b(DROP\s+(?:TABLE|DATABASE|SCHEMA|VIEW|MATERIALIZED\s+VIEW|INDEX|COLLECTION|KEYSPACE|COLUMNFAMILY|USER|ROLE|OWNED|"
               r"DICTIONARY)\b(?:\s+IF\s+EXISTS)?(?:\s+[\w.\"`]+)?)", re.I),
    re.compile(r"\bALTER\s+TABLE\b[^;]{0,500}?\b(DROP\s+(?!CONSTRAINT\b|DEFAULT\b|NOT\s+NULL\b|INDEX\b|KEY\b|PRIMARY\b|FOREIGN\b|"
               r"CHECK\b|IDENTITY\b|EXPRESSION\b|STATISTICS\b|PROJECTION\b|TRIGGER\b)[\w\"`]+|DELETE\s+WHERE\b|CLEAR\s+COLUMN\b)", re.I),
]
_REDIS_DELETES = ("DEL UNLINK FLUSHDB FLUSHALL HDEL SREM ZREM ZREMRANGEBYSCORE ZREMRANGEBYRANK ZREMRANGEBYLEX LREM LTRIM XDEL XTRIM "
                  "GETDEL JSON.DEL JSON.FORGET TS.DEL CF.DEL FT.DROPINDEX FT.DROP").split()
# removing queue entries by hand from a CLI counts too (a worker popping its own queue is not run from here)
_REDIS_POPS = "LPOP RPOP SPOP ZPOPMIN ZPOPMAX BLPOP BRPOP BZPOPMIN BZPOPMAX LMPOP BLMPOP ZMPOP BZMPOP LMOVE BLMOVE RPOPLPUSH BRPOPLPUSH".split()


def _alt(words: list[str]) -> str:
    return "|".join(map(re.escape, sorted(words, key=len, reverse=True)))


_REDIS_CLI_RE = re.compile(r"(?<![\w.:/*$=@#%+-])(" + _alt(_REDIS_DELETES + _REDIS_POPS) + r"|XGROUP\s+(?:DESTROY|DELCONSUMER))"
                           r"(?![\w.:/*=@#%+-])", re.I)
_REDIS_START_RE = re.compile(r"^\s*(" + _alt(_REDIS_DELETES + _REDIS_POPS) + r"|XGROUP\s+(?:DESTROY|DELCONSUMER))(?=\s|$)", re.I)
_MONGO_RE = re.compile(r"\.(deleteOne|deleteMany|remove|drop|dropDatabase|dropCollection|findOneAndDelete|delete_one|delete_many|"
                       r"drop_collection|drop_database|find_one_and_delete)\s*\(|\b(deleteOne|deleteMany)\s*:|\b(DeleteOne|DeleteMany)\s*\(|"
                       r"\b(findAndModify)\s*\([^)]*?\bremove\s*:\s*true|"
                       r"runCommand\s*\(\s*\{\s*['\"]?(drop|delete|dropDatabase)['\"]?\s*:")


def _statements(text: str, fams: dict[str, str] | tuple[str, ...]) -> str | None:
    """The first destructive statement in text sent to a data store of these families (SQL statements are checked for any)."""
    if not fams:
        return None
    for rx in _SQL_RES:
        if m := rx.search(text):
            return " ".join(m.group(1).split())[:80]
    if REDIS in fams and (m := _REDIS_CLI_RE.search(text)):
        return f"Redis {' '.join(m.group(1).split()).upper()}"
    if MONGO in fams and (m := _MONGO_RE.search(text)):
        return f"Mongo {next(g for g in m.groups() if g)}"
    return None


# code run by hand (inline -c/-e, a heredoc fed to an interpreter, a scratch script)
_CODE_SQL = re.compile(r"\.(delete|Delete|destroy|del|truncate|drop_all|deleteMany|delete_many|deleteAll|destroyAll|delete_all|"
                       r"destroy_all|bulk_delete)\s*\(|(?<![\w.])(delete)\s*\(\s*[A-Z]\w*\s*\)")
_CODE_REDIS = re.compile(r"\.(delete|del|unlink|flushdb|flushall|hdel|srem|zrem|zremrangebyscore|zremrangebyrank|zremrangebylex|lrem|"
                         r"ltrim|xdel|xtrim|getdel)\s*\(|['\"](" + _alt(_REDIS_DELETES) + r")['\"]", re.I)
_CODE_ORM = re.compile(r"(\.objects\b[^\n;]*?\.delete\s*\(|\.query\s*\([^\n;]*?\.delete\s*\(|\bsession\.delete\s*\(|"
                       r"\.(?:delete_all|destroy_all)\b|\bprisma\.\w+\.delete(?:Many)?\s*\()")
_CODE_HTTP = re.compile(r"(\b(?:requests|httpx|axios|got|superagent|ky)\.delete\s*\(|\bmethod\s*[:=]\s*['\"]DELETE['\"]|"
                        r"NewRequest(?:WithContext)?\s*\([^)]*?[\"']DELETE[\"']|\bhttp\.MethodDelete\b)", re.I)


def _code(code: str) -> str | None:
    if m := _CODE_HTTP.search(code):
        return f"HTTP DELETE in code ({' '.join(m.group(1).split())[:40]})"
    if m := _CODE_ORM.search(code):
        return f"ORM delete ({' '.join(m.group(1).split())[:40]})"
    fams = _families(code)
    if not fams:
        return None
    label = next(iter(fams.values()))
    if r := _statements(code, fams):
        return f"{r} via {label}"
    if SQL in fams and (m := _CODE_SQL.search(code)):
        return f"{label} .{next(g for g in m.groups() if g)}()"
    if REDIS in fams and (m := _CODE_REDIS.search(code)):
        return f"{label} {next(g for g in m.groups() if g).upper()}"
    return None


# HTTP deletes and data-store CLIs, per shell segment
_CURL = re.compile(r"(?<![\w.-])curl(?![\w.-])")
_CURL_DELETE = re.compile(r"""(?:(?<![^\s'"])-[A-Za-z]*X\s*=?\s*|--request\s*=?\s*)['"]?DELETE\b""", re.I)
_HTTPIE = re.compile(r"(?<![\w.-])(?:http|https|xh|xhs)\s+(?:-{1,2}[\w-]+(?:=\S*)?\s+(?:(?!DELETE\b)[^\s-]\S*\s+)?)*DELETE\s+\S", re.I)
_WGET = re.compile(r"(?<![\w.-])wget(?![\w.-])[^;&|\n]*--method\s*=?\s*['\"]?DELETE\b", re.I)
_L = r"[^;&|\n]*?"     # lookahead span within one simple command: each rule is an anchor word plus lookaheads, linear per anchor
_STORE_CLI: list[tuple[re.Pattern, str]] = [(re.compile(p, re.I), what) for p, what in (
    (rf"\baws\b(?={_L}\bs3\s+(?:rm|rb)\b)", "aws s3 rm/rb"),
    (rf"\baws\b(?={_L}\bs3\s+sync\b)(?={_L}\s--delete\b)", "aws s3 sync --delete"),
    (rf"\baws\b(?={_L}\bs3api\s+delete-(?:objects?|bucket)(?![\w-]))", "aws s3api delete"),
    (rf"\baws\b(?={_L}\bdynamodb\s+delete-(?:item|table|backup)\b)", "aws dynamodb delete"),
    (rf"\baws\b(?={_L}\bdynamodb\s+batch-write-item\b)(?={_L}DeleteRequest)", "aws dynamodb batch delete"),
    (rf"\baws\b(?={_L}\bsqs\s+(?:purge-queue|delete-message(?:-batch)?|delete-queue)\b)", "aws sqs purge/delete"),
    (rf"\baws\b(?={_L}\b(?:rds|docdb|neptune|redshift|elasticache|memorydb|keyspaces|timestream-write|opensearch|es|kinesis)\s+delete-)",
     "aws data-store delete"),
    (rf"\bgsutil\b(?={_L}\s(?:rm|rb)\b)", "gsutil rm"),
    (rf"\bgcloud\b(?={_L}\b(?:sql|storage|firestore|redis|spanner|bigtable|datastore|memcache|alloydb)\b)"
     rf"(?={_L}\b(?:delete|rm|bulk-delete)\b)", "gcloud data-store delete"),
    (r"(?<![\w.-])bq\s+(?:-\S+\s+)*rm\b", "bq rm"),
    (r"\b(?:docker|podman)\s+volume\s+(?:rm|remove|prune)\b", "docker volume rm/prune"),
    (rf"\b(?:(?:docker|podman)[\s-]+compose|docker-compose|podman-compose)\b(?={_L}\bdown\b)(?={_L}(?<!\S)(?:-v|--volumes)(?![\w-]))",
     "docker compose down -v (removes volumes)"),
    (rf"\b(?:(?:docker|podman)[\s-]+compose|docker-compose)\b(?={_L}\brm\b)(?={_L}(?<!\S)(?:-[a-z]*v[a-z]*|--volumes)(?![\w-]))",
     "docker compose rm -v (removes volumes)"),
    (rf"\b(?:docker|podman)\s+(?:system|volume)\s+prune\b(?={_L}--volumes\b)", "docker system prune --volumes"),
    (rf"\b(?:docker|podman)\s+(?:container\s+)?rm\b(?={_L}(?<!\S)(?:-[a-z]*v[a-z]*|--volumes)(?![\w-]))", "docker rm -v (removes volumes)"),
    (rf"\bkubectl\b(?={_L}\bdelete\b)(?={_L}(?<![\w-])(?:pvc|pv|persistentvolumeclaims?|persistentvolumes?|namespaces?|ns)(?![\w-]))",
     "kubectl delete of a volume or namespace"),
    (r"(?<![\w.-])(?:dropdb|dropuser)(?![\w.-])", "dropdb/dropuser"),
    (rf"\bpg_restore\b(?={_L}(?<!\S)(?:-c|--clean)\b)", "pg_restore --clean"),
    (rf"\bmongorestore\b(?={_L}--drop\b)", "mongorestore --drop"),
    (r"\bprisma\s+migrate\s+reset\b", "prisma migrate reset"),
    (rf"\bprisma\s+db\s+push\b(?={_L}--(?:force-reset|accept-data-loss))", "prisma db push --force-reset"),
    (r"\b(?:rails|rake)\s+db:(?:drop|reset|purge|truncate_all|schema:load|seed:replant)\b", "rails db:drop/reset"),
    (r"\bmanage\.py\s+(?:flush|reset_db)\b", "manage.py flush"),
    (rf"\balembic\b(?={_L}\bdowngrade\b)", "alembic downgrade"),
)]
_DATA_DIR = re.compile(r"/var/lib/(?:postgresql|mysql|redis|mongodb|clickhouse|docker/volumes)\b|(?:^|/)(?:pgdata|dump\.rdb|appendonly\.aof)"
                       r"(?:/|$)")


def _outright(seg: str) -> str | None:
    """HTTP deletes and data-store CLI deletes in one simple command."""
    if _CURL.search(seg) and _CURL_DELETE.search(seg):
        return "HTTP DELETE with curl"
    if _HTTPIE.search(seg):
        return "HTTP DELETE with httpie/xh"
    if _WGET.search(seg):
        return "HTTP DELETE with wget"
    if "_delete_by_query" in seg:
        return "Elasticsearch _delete_by_query"
    for rx, what in _STORE_CLI:
        if rx.search(seg):
            return what
    toks = seg.replace("'", " ").replace('"', " ").split()
    if "rm" in toks and any(_DATA_DIR.search(t) for t in toks):
        return "rm of a database data dir"
    return None


# ───────────── shell structure ─────────────

_INERT = frozenset("""grep egrep fgrep rg ag ack git gh cat bat less more head tail ls wc diff echo printf jq yq sort uniq cut tr column nl
    sed awk tree stat file which type man cd pwd mkdir touch cp mv ln tee true false sleep test [ date basename dirname realpath readlink
    du df code vim vi nano open xxd od hexdump strings md5 md5sum shasum sha256sum comm join paste fold fmt rev tac export unset find""".split())
_FEEDERS = frozenset({"echo", "printf", "cat", "bat", "tee", ""})      # their text can reach a client through a pipe ("" = assignments)
_WRAPPERS = frozenset({"sudo", "env", "time", "nohup", "nice", "timeout", "exec", "command", "builtin", "caffeinate", "stdbuf", "xargs",
                       "chronic", "unbuffer", "noglob"})
_VALUE_FLAGS = {"sudo": {"-u", "-g", "-U", "-C", "-h", "-p", "-r", "-t", "-D"}, "env": {"-u", "-C", "-S"},
                "timeout": {"-s", "-k", "--signal", "--kill-after"}, "nice": {"-n"},
                "xargs": {"-n", "-I", "-P", "-L", "-d", "-E", "-s", "-a"},
                "uv": {"--with", "--project", "--python", "-p", "--directory", "--env-file", "--extra", "--group", "--package", "--index",
                       "--with-requirements", "--with-editable"}}
_RUNNERS = frozenset({"uv", "poetry", "pipenv", "pdm", "rye", "hatch"})
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_PY = re.compile(r"^python(?:\d+(?:\.\d+)?)?$")
_INTERPRETERS = frozenset({"node", "nodejs", "ruby", "perl", "php", "tsx", "ts-node", "bun", "deno"})
_SHELLS = frozenset({"bash", "sh", "zsh", "dash", "ksh"})
_INTERP_WORD = re.compile(r"(?<![\w.-])(?:python[\d.]*|node|nodejs|bun|deno|ruby|perl|php|tsx|ts-node|irb|rails\s+(?:runner|r|console|c)|"
                          r"manage\.py\s+shell)(?![\w.-])")
_CODE_EXT = (".py", ".js", ".mjs", ".cjs", ".ts", ".mts", ".rb", ".pl", ".php", ".go")
_SCRIPT_EXT = _CODE_EXT + (".sh", ".bash", ".zsh")
_DATA_EXT = (".sql", ".psql", ".pgsql", ".cql", ".redis", ".mongo", ".ch", ".hql")
_PSQL_INCLUDE = re.compile(r"(?:^|[\s'\";])\\(?:i|ir|include|include_relative)\s+([^\s'\";]+)")
_INCLUDE_RE = re.compile(r"(?:^|[\s'\";])(?:\\i|\\ir|\\include|\\include_relative|source|\.read)\s+([^\s'\";]+)", re.I | re.M)
_REDIRECT_TARGET = re.compile(r"(?:^|[\s;&|])(?:\d?>>?|>\|)\s*([^\s;&|<>]+)")
_TEE_TARGET = re.compile(r"(?<![\w.-])tee\s+(?:-a\s+)?([^\s;&|<>]+)")


def _words(seg: str) -> list[str]:
    try:
        return shlex.split(seg)
    except ValueError:
        return seg.split()


def _unwrap(toks: list[str]) -> tuple[str, list[str], str]:
    """(command basename, its args, the command token as written) after env assignments and wrappers (sudo, env, timeout, xargs,
    uv run, npx, ...). ("", [], "") for a pure assignment."""
    i, n = 0, len(toks)
    while i < n:
        t = toks[i].lstrip("({")
        base = t.rsplit("/", 1)[-1]
        if not t or _ASSIGN.match(t) or t in ("!", "--"):
            i += 1
            continue
        if base in _WRAPPERS:
            i += 1
            vf = _VALUE_FLAGS.get(base, set())
            while i < n and (toks[i].startswith("-") and toks[i] != "-" or base == "env" and _ASSIGN.match(toks[i])):
                i += 2 if toks[i] in vf else 1
            if base == "timeout" and i < n and toks[i][:1].isdigit():
                i += 1
            continue
        if base in _RUNNERS and i + 1 < n and toks[i + 1] == "run":
            i += 2
            while i < n and toks[i].startswith("-"):
                i += 2 if toks[i] in _VALUE_FLAGS["uv"] else 1
            continue
        if base in ("npx", "bunx", "pnpx") or base == "pnpm" and i + 1 < n and toks[i + 1] in ("exec", "dlx"):
            i += 2 if base == "pnpm" else 1
            while i < n and toks[i].startswith("-"):
                i += 1
            continue
        if base in ("doppler", "op", "infisical", "dotenv") and "--" in toks[i:]:
            i = toks.index("--", i) + 1
            continue
        return base, toks[i + 1:], t
    return "", [], ""


def _inert(lead: str, args: list[str]) -> bool:
    """A command that only reads or prints text (its arguments are data, not something sent to a store)."""
    if lead == "find":
        return not {"-exec", "-execdir", "-ok", "-okdir"} & set(args)
    return lead in _INERT or lead == ""


def _resolve(tok: str, cwd: Path) -> Path:
    p = Path(os.path.expanduser(tok))
    return p if p.is_absolute() else cwd / p


def _read(p: Path, written: dict[str, str], tok: str = "") -> str | None:
    """A file's text (a heredoc written earlier in the same command counts), or None (missing, not a regular file, > 2 MB, binary)."""
    for k in (str(p), tok):
        if k and k in written:
            return written[k]
    try:
        if not p.is_file() or p.stat().st_size > MAX_FILE:
            return None
        data = p.read_bytes()
    except (OSError, ValueError):
        return None
    if b"\0" in data[:4096]:
        return None
    return data.decode("utf-8", "replace")


_THIRD_PARTY = re.compile(r"(?:^|/)(?:node_modules|site-packages|dist-packages|\.venv|venv|vendor|\.cargo|\.rustup|\.nvm|\.pyenv|"
                          r"Cellar)(?:/|$)|^/(?:usr|opt|bin|sbin|System|Library)/")


def _third_party(p: Path) -> bool:
    """Installed tools (node_modules/.bin/x, .venv/bin/x, /usr/bin/x): not scripts an agent wrote."""
    try:
        return bool(_THIRD_PARTY.search(str(p.resolve())))
    except (OSError, RuntimeError):
        return False


def _committed(p: Path) -> bool:
    """Is this file in its git repository's HEAD? Then it is the repo's own reviewed code, not a scratch script."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(p.parent), "cat-file", "-e", f"HEAD:./{p.name}"],
                           capture_output=True, timeout=5, env=env, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return False
    return r.returncode == 0


def _first_file(lead: str, args: list[str]) -> list[str]:
    """The script file an interpreter runs (none for -c / -e / -m / stdin)."""
    stop = {"-c", "-m", "-", "-e", "-E", "--eval", "-p", "--print"} | ({"-r"} if lead == "php" else set())
    takes = {"-X", "-W", "-I", "--require", "--import", "--loader", "--experimental-loader", "--env-file", "--config"} | (
        {"-r"} if lead in ("node", "nodejs", "ruby", "bun") else set()) | ({"-o", "-O"} if lead in _SHELLS else set())
    i = 0
    while i < len(args):
        a = args[i]
        if a in stop or (lead in _SHELLS and a.startswith("-") and "c" in a[1:] and not a.startswith("--")):
            return []
        if a.startswith("-"):
            i += 2 if a in takes else 1
            continue
        return [a]
    return []


def _script_files(lead: str, args: list[str], raw: str) -> list[tuple[str, str]]:
    """Files a simple command executes: (path as written, "code" | "shell" | "auto")."""
    if _PY.match(lead) or lead in _INTERPRETERS:
        a = args[1:] if lead in ("bun", "deno") and args[:1] == ["run"] else args
        return [(f, "code") for f in _first_file(lead, a)]
    if lead == "go" and args[:1] == ["run"]:
        return [(a, "code") for a in args[1:] if a.endswith(".go")]
    if lead in _SHELLS:
        return [(f, "shell") for f in _first_file(lead, args)]
    if lead in ("source", ".") and args:
        return [(args[0], "shell")]
    if ("/" in raw or raw.endswith(_SCRIPT_EXT)) and lead not in _CLIENTS and not _inert(lead, args):
        return [(raw, "auto")]
    return []


def _client_files(toks: list[str], fams: dict[str, str]) -> list[str]:
    """Files fed to a data client in this simple command: -f / --file / --queries-file F, < F, a *.sql (or a mongo .js, a redis .lua)."""
    flat: list[str] = []
    for t in toks:                                  # look one level into quoted remote commands (ssh host "psql -f /tmp/x.sql")
        flat.append(t)
        if " " in t.strip():
            flat.extend(_words(t))
    exts = _DATA_EXT + ((".js",) if MONGO in fams else ()) + ((".lua",) if REDIS in fams else ())
    out: list[str] = []
    for k, t in enumerate(flat):
        nxt = flat[k + 1] if k + 1 < len(flat) else ""
        if t in ("-f", "--file", "--queries-file", "--eval", "<") and nxt:
            out.append(nxt)
        elif t.startswith(("--file=", "--queries-file=")):
            out.append(t.split("=", 1)[1])
        elif t.startswith("<") and not t.startswith("<<") and len(t) > 1:
            out.append(t[1:])
        elif t.lower().endswith(exts) and " " not in t:
            out.append(t)
    return [f for f in out if "$" not in f and "`" not in f]


def _strip_shell_comments(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


@dataclass
class _Doc:
    header: str                    # the command line that opened the heredoc
    body: str
    targets: list[str] = field(default_factory=list)   # files the body is written to (cat > F <<EOF, tee F <<EOF)


def _split_heredocs(cmd: str) -> tuple[str, list[_Doc]]:
    """(the command with heredoc bodies cut out, the heredocs)."""
    docs: list[_Doc] = []
    out: list[str] = []
    pos = 0
    for m in _HEREDOC.finditer(cmd):
        if m.start() < pos:
            continue
        ls = cmd.rfind("\n", 0, m.start()) + 1
        header = cmd[ls:m.start(3) - 1]
        tg = [t for t in _REDIRECT_TARGET.findall(header) + _TEE_TARGET.findall(header) if t not in ("/dev/null", "&1", "&2")]
        docs.append(_Doc(header, m.group(3), tg))
        out.append(cmd[pos:m.start(3)])
        pos = m.end(0)
    out.append(cmd[pos:])
    return "".join(out), docs


@dataclass
class _Seg:
    text: str
    toks: list[str]
    lead: str
    args: list[str]
    raw: str
    cwd: Path
    active: bool


_SUBST = re.compile(r"\$\((?!\s*cat\s+<<)|`")      # runs code even inside a reader or an assignment ($(cat <<'EOF' is only text)


def _segments(text: str, cwd: Path) -> list[_Seg]:
    out: list[_Seg] = []
    for s in split_segments(re.sub(r"\d?>&\d|&>", " ", text)):
        toks = _words(s)
        lead, args, raw = _unwrap(toks)
        if lead == "cd" and len(args) == 1 and "$" not in args[0]:
            cwd = _resolve(args[0], cwd)
        out.append(_Seg(s, toks, lead, args, raw, cwd, not _inert(lead, args) or bool(_SUBST.search(s))))
    return out


# ───────────── the checks ─────────────

def _client_input(path: str, content: str, fams: dict[str, str], cwd: Path, depth: int, written: dict[str, str]) -> str | None:
    """A file fed to a data client: destructive content alone is enough (psql \\i includes are followed)."""
    label = next(iter(fams.values()))
    if r := _statements(content[:MAX_TEXT], fams):
        return f"{r} in {path} (fed to {label})"
    if depth < MAX_DEPTH:
        for inc in _INCLUDE_RE.findall(content)[:20]:
            p = _resolve(inc, cwd)
            if (sub := _read(p, written)) is not None and (r := _client_input(inc, sub, fams, cwd, depth + 1, written)):
                return r
    return None


def _command(cmd: str, cwd: Path, depth: int, written: dict[str, str]) -> str | None:
    if depth > MAX_DEPTH or not cmd.strip():
        return None
    outer, docs = _split_heredocs(cmd[:MAX_TEXT])
    for d in docs:                                   # `cat > F <<EOF ... EOF; python3 F` in one command: F does not exist yet
        for t in d.targets:
            written.setdefault(str(_resolve(t, cwd)), d.body)
            written.setdefault(t, d.body)
    segs = _segments(outer, cwd)
    active = [s for s in segs if s.active]
    # 1. HTTP deletes and data-store CLI deletes
    for s in active:
        if r := _outright(s.text):
            return r
    # 2. heredoc bodies the command runs: statements for a client, code for an interpreter, commands for a shell or ssh
    for d in docs:
        hsegs = [s for s in _segments(d.header, cwd) if s.active]
        if not hsegs:
            continue                                 # cat > file / git commit -F - / gh ... --body-file -: the body is data
        htext = "\n".join(s.text for s in hsegs)
        hf = _families(htext)
        if hf and (r := _statements(d.body, hf)):
            return f"{r} fed to {next(iter(hf.values()))} (heredoc)"
        if _INTERP_WORD.search(htext):
            if r := _code(d.body):
                return f"{r} (heredoc code)"
        elif not hf and (r := _command(d.body, cwd, depth + 1, written)):
            return r
    # 3. a data client anywhere in the command: a destructive statement anywhere in its text (what feeds it, heredocs) is enough
    fams = _families("\n".join(s.text for s in active))
    if fams:
        fed = [s.text for s in segs if s.active or s.lead in _FEEDERS]
        fed += [d.body for d in docs if any(s.active or s.lead in _FEEDERS for s in _segments(d.header, cwd))]
        if r := _statements("\n".join(fed), fams):
            return f"{r} via {next(iter(fams.values()))}"
    # 4. inline code (python -c, node -e, ssh host "python3 -c ...")
    for s in active:
        if _INTERP_WORD.search(s.text) and (r := _code(s.text)):
            return r
    # 5. files: fed to a client, or run as a script
    for s in segs:
        sf = _families(s.text) if s.active else {}
        cands = _client_files(s.toks, sf) if sf else []
        if fams and not s.active and s.lead in ("cat", "bat"):
            cands += [a for a in s.args if not a.startswith("-")]
        elif fams:
            cands += [t for t in s.toks if t.lower().endswith(_DATA_EXT) and "$" not in t]
        if fams:
            cands += _PSQL_INCLUDE.findall(s.text)          # psql -c '\i /tmp/x/clean.sql'
        for f in dict.fromkeys(cands):
            p = _resolve(f, s.cwd)
            if (content := _read(p, written, f)) is not None and (r := _client_input(f, content, sf or fams, s.cwd, depth, written)):
                return r
        if not s.active:
            continue
        for f, kind in _script_files(s.lead, s.args, s.raw):
            if "$" in f or "`" in f:
                continue
            p = _resolve(f, s.cwd)
            if f not in written and str(p) not in written and _third_party(p):
                continue
            if (content := _read(p, written, f)) is None:
                continue
            if kind == "auto":
                first = content.split("\n", 1)[0]
                kind = "code" if (p.suffix in _CODE_EXT or (first.startswith("#!") and re.search(
                    r"python|node|ruby|perl|php|deno|bun|tsx|ts-node", first))) else "shell"
            r = _code(content[:MAX_TEXT]) if kind == "code" else _command(_strip_shell_comments(content), s.cwd, depth + 1, written)
            if r and f not in written and str(p) not in written and _committed(p):
                continue                              # the repo's own committed code (its test suite, deploy scripts)
            if r:
                return f"{r} (in {f}, run with {s.lead or s.raw})"
    return None


# MCP servers that look like a database / data store, and tool names that delete
_STORE_WORDS = frozenset({"pg", "db", "sql", "neon", "supabase", "planetscale", "jsmon", "turso", "upstash", "valkey", "keydb"})
_STORE_PREFIX = ("postgres", "mysql", "mariadb", "sqlite", "redis", "valkey", "mongo", "clickhouse", "database", "dynamo", "jsmon",
                 "supabase", "planetscale", "cockroach", "cassandra", "bigquery", "snowflake", "elastic", "opensearch", "firestore",
                 "upstash", "turso", "duckdb", "influx", "timescale", "neon")
_MCP_SKIP = ("mcp__contextos__", "mcp__workbot__")
_MCP_VERB = re.compile(r"delete|drop|truncate|purge|flush|remove|wipe|clear|erase|destroy|evict|unlink", re.I)


def _strings(v: object, out: list[str], depth: int = 0) -> None:
    if depth > 8 or sum(map(len, out)) > MAX_TEXT:
        return
    if isinstance(v, str):
        out.append(v)
    elif isinstance(v, dict):
        for x in v.values():
            _strings(x, out, depth + 1)
    elif isinstance(v, (list, tuple)):
        for x in v:
            _strings(x, out, depth + 1)


def _mcp(name: str, tin: dict) -> str | None:
    if not name.startswith("mcp__") or name.startswith(_MCP_SKIP):
        return None
    toks = [t.lower() for t in re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", name[5:]) if t]
    store = [t for t in toks if t in _STORE_WORDS or t.startswith(_STORE_PREFIX) or t.endswith(("db", "sql"))]
    if not store:
        return None
    tool = name.split("__")[-1] if name.count("__") >= 2 else name
    if m := _MCP_VERB.search(tool):
        return f"MCP tool {name} ({m.group(0).lower()} on a data store)"
    fams = [SQL] + ([REDIS] if any(t.startswith(("redis", "valkey", "upstash", "keydb")) for t in store) else []) + (
        [MONGO] if any(t.startswith("mongo") for t in store) else [])
    vals: list[str] = []
    _strings(tin, vals)
    for v in vals:                                   # Redis verbs only as a command at the start of a value ({"command": "DEL k"})
        if r := _statements(v, tuple(f for f in fams if f != REDIS)):
            return f"{r} in the input of MCP tool {name}"
        if REDIS in fams and (m := _REDIS_START_RE.match(v)):
            return f"Redis {m.group(1).upper()} in the input of MCP tool {name}"
    return None


def deletes_data(tool_name: str, tool_input: dict, cwd: str | None = None) -> str | None:
    """A short reason when this tool call would delete data from a database or data store (any environment), else None."""
    try:
        if not isinstance(tool_input, dict):
            return None
        if tool_name == "Bash":
            cmd = tool_input.get("command")
            if not isinstance(cmd, str):
                return None
            base = Path(os.path.expanduser(cwd)) if cwd else Path.cwd()
            return _command(cmd, base, 0, {})
        return _mcp(tool_name or "", tool_input)
    except Exception as e:  # noqa: BLE001  never break the hook on an odd input; the prompt rule still applies
        print(f"dataguard: check failed: {type(e).__name__}: {e}", file=sys.stderr)
        return None


def main(stdin=None, stdout=None) -> int:
    """Claude Code PreToolUse hook: hook JSON on stdin -> a deny decision on stdout on a match. Always exit 0."""
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    try:
        payload = json.loads(stdin.read() or "null")
        name, tin, cwd = payload.get("tool_name"), payload.get("tool_input"), payload.get("cwd")
        if not isinstance(name, str) or not isinstance(tin, dict):
            return 0
    except Exception:  # noqa: BLE001  a malformed payload never blocks
        return 0
    why = deletes_data(name, tin, cwd if isinstance(cwd, str) else None)
    if why:
        stdout.write(json.dumps(hook_output(why)) + "\n")
        stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
