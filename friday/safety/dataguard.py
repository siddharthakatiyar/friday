r"""No data deletion, ever (owner rule, 2026-12-16).

Why: an agent's smoke test "cleaned up" its test rows on the shared dev Postgres with
`DELETE FROM jsmonitor WHERE chunk_file_id IN (SELECT ...)`. The subselect matched two million rows and there was no backup.
The owner's rule: agents never delete data from any database or data store, dev included, and leaving test data behind is fine.
There is no approval path. `Bot.gate_hook` runs this check before the plan gate, the 🔐 card and the dev allow-list, so neither a
Ship pre-approval nor a tap lets a match through. If something really must go, the agent tells the owner, who removes it by hand.

`deletes_data(tool_name, tool_input, cwd)` returns a short reason when a tool call would delete data, else None:

* Shell commands (Bash, and any tool whose input has a string `command`, such as Monitor): a data client in the command (psql,
  mysql, sqlite3, clickhouse-client, cqlsh, mongosh, redis-cli, ...; a DB driver import; a connection URL; a DB env var; a
  `*redis*.sh` / `*pg*.sh` / `*db*.sh` / `*queue*.sh` helper; `gcloud sql connect`, ...) plus a destructive SQL or Mongo statement anywhere
  in what it is fed (its arguments, piped `echo`/`printf`/`cat` text, heredocs, variables set earlier in the command). Redis verbs
  count in command position only: the first word after redis-cli's options, the first word of each line it reads on stdin, the
  verb after `redis.sh <target>` and its options, and `redis.call('del', ...)` in an EVAL script. Destructive: DELETE ... FROM,
  TRUNCATE, DROP TABLE|DATABASE|SCHEMA|VIEW|..., ALTER TABLE ... DROP COLUMN|PARTITION, ClickHouse ALTER TABLE ... DELETE, Redis
  DEL / UNLINK / FLUSH* / HDEL / HGETDEL / SREM / ZREM* / LREM / LTRIM / XDEL / XTRIM / GETDEL, the pops and moves (LPOP, BRPOP,
  LMOVE, SMOVE, MOVE, MIGRATE without COPY, ...) and the expiries and renames (EXPIRE, PEXPIRE*, HEXPIRE*, SETEX, SET / GETEX with
  EX|PX|EXAT|PXAT, RENAME*: they remove the key too), Mongo deleteOne / deleteMany / remove / drop / dropDatabase /
  findOneAndDelete. `DROP INDEX` and SQL inside the string literals of a SELECT do not (unless it runs them: \gexec, EXECUTE, ...).
  `$(...)` and backtick bodies are commands of their own (`$(cat <<'EOF' ...)` is text; `$(cat F)` / `$(< F)` given to a client
  is its input file), and a subshell `( ... )` is split into its commands, its `cd` ending with it.
* Code that is run: inline `python -c` / `node -e` / `perl -e` / ..., a heredoc fed to an interpreter, and script files
  (`python F`, `python -m pkg.mod`, `node F`, `go run F|DIR`, `bash F`, `./F`, `uv run python F`, ...): a destructive SQL statement
  alone is enough (it is going to a database somehow, often through the project's own db module), and so are ORM / client delete
  calls (`.destroy(`, `.deleteMany(`, `.del(`, `r.lpop(`, ...) when the code imports a DB driver or a local db / models / store /
  redis / queue / cache module, and HTTP DELETE calls. Python files are read through their syntax tree, so SQL in a string literal
  that is only test data (never executed, passed to a subprocess or sent to a DB call) does not count, and inline / heredoc
  Python goes through the same syntax tree check (a script that only edits text passes).
  Python / JS code whose working copy is byte-identical to the repository's DEFAULT branch copy (origin/HEAD, else origin/main or
  origin/master), and whose findings are local only (its own SQLite tests), is the repo's own reviewed code and is not judged;
  anything new, modified, or committed only on a task branch is, and so is every shell or SQL script and any finding that names
  a dev host, the dev / postgres role, ssh, a remote database or a destructive db.sh / redis.sh call: merged is not approved.
* Files a command feeds to a data client (`psql -f F`, `client < F`, `--queries-file F`, `\\i F`, `cat F | client`, a `*.sql` named
  next to a client, `redis-cli --eval F`): destructive content alone is enough, wherever the file comes from. Scripts piped into a
  shell or a remote shell (`ssh host 'bash -s' < F`, `cat F | bash`, `docker exec -i c sh < F`) are read as shell scripts, and the
  local source of `scp` / `rsync` / `docker cp` / `kubectl cp` is read too.
* HTTP deletes, whatever the host: curl -X DELETE / --request DELETE, httpie or xh `DELETE`, wget --method=DELETE, gh api -X DELETE,
  `_delete_by_query`, destructive SQL or a GraphQL delete mutation sent in an HTTP request (ClickHouse, Hasura), and
  `newman run F` / `postman collection run F` of a local collection with a DELETE request (in the `--folder` / `-i` it runs).
* Data-store CLIs, queues and volumes: aws s3 rm|rb, s3api delete-object(s)|delete-bucket, dynamodb / sqs / rds deletes and purges,
  gsutil rm, gcloud sql|storage|firestore|... delete, docker volume rm|prune, compose down -v, system prune --volumes,
  kubectl delete pvc|pv|ns, dropdb, pg_restore --clean, prisma migrate reset, rails db:drop, manage.py flush, alembic downgrade,
  rabbitmq purges, kafka topic / record deletes, celery purge, rm of a database data dir.
* MCP tools of a database-like server (postgres, mysql, sql, redis, mongo, clickhouse, supabase, db, neon, jsmon, ...) whose tool name
  says delete / drop / truncate / purge / flush / remove / wipe / clear or is a Redis delete or pop command (`del`, `hdel`, `lpop`,
  `json_del`, ...), or whose string inputs carry a destructive statement; and any tool whose input asks for HTTP method DELETE.

Read-only use passes: grep / rg / git / gh / cat of text that mentions DELETE, SELECTs, redis-cli GET / LLEN / LRANGE, editing code.
Inserts and updates are not blocked. This is defense in depth, not a parser; the known gaps are listed in docs/ARCHITECTURE.md (5.1a).
Every check is linear in its input and bounded (MAX_TEXT, a time budget); a longer input, or an internal error, gets a coarse
keyword check instead (a data client and a destructive keyword both present = deny).

It is also a plain Claude Code PreToolUse hook: `python -m friday.safety.dataguard` reads the hook JSON on stdin and prints a deny
decision on a match (nothing otherwise). It always exits 0. Standard library only.
"""
from __future__ import annotations

import ast
import json
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote_plus

if __package__ in (None, ""):          # run as a file (python3 .../friday/safety/dataguard.py): make `friday` importable
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from friday.safety.gate import find_heredocs  # noqa: E402

log = logging.getLogger("workbot")

MAX_FILE = 2 * 1024 * 1024      # larger files are not read
MAX_DEPTH = 3                   # nested heredocs / scripts / includes
MAX_TEXT = 100_000              # characters of one command or non-Python file that get the full check; past it, the coarse check
MAX_FILES = 40                  # files read for one tool call
TIME_BUDGET = 5.0               # seconds for one tool call (it runs off the event loop); past it, the coarse check
# deploy-scripts (owner rule, 2026-12-16): its db.sh / redis.sh are the only way agents reach the dev Postgres and Redis, with their
# own guard (lib/guard.py). Their content is not judged here (they ssh to pgsql-dev / redis by design); their arguments are.
DEFAULT_DEPLOY_DIR = "~/Documents/code/deploy-scripts"
SANCTIONED_SCRIPTS = ("db.sh", "redis.sh")

SQL, REDIS, MONGO = "sql", "redis", "mongo"
ANY = (SQL, REDIS, MONGO)


def deny_reason(matched: str) -> str:
    return ("F.R.I.D.A.Y. never deletes data (owner rule, 2026-12-16): no DELETE/TRUNCATE/DROP, Redis key or queue-entry removal, "
            "HTTP DELETE or volume removal against any database or data store, dev included. "
            f"Matched: {matched}. Leave test data where it is and list what you created in your report; if something really must be "
            "removed, tell the owner, who will do it by hand. Do not work around this guard. If this was a false match on a read-only "
            "command, rewrite it so it plainly doesn't delete anything (e.g. without the delete keyword in the command); otherwise "
            "leave the data and report it.")


def hook_output(matched: str) -> dict:
    """The PreToolUse deny decision for a match."""
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": deny_reason(matched)}}


class _TooSlow(Exception):
    pass


def deploy_dirs(deploy_dir: str | None = None) -> tuple[str, ...]:
    """The deploy-scripts checkouts (real paths): the one given, $WORKBOT_DEPLOY_DIR, and the owner's default."""
    out: list[str] = []
    for d in (deploy_dir, os.environ.get("WORKBOT_DEPLOY_DIR"), DEFAULT_DEPLOY_DIR):
        if d and (r := os.path.realpath(os.path.expanduser(str(d)))) not in out:
            out.append(r)
    return tuple(out)


def sanctioned_script(p: Path | str, dirs: tuple[str, ...]) -> bool:
    """Is this deploy-scripts' db.sh or redis.sh (by real path, not by name: a copy elsewhere is just a script)?"""
    try:
        r = os.path.realpath(os.path.expanduser(str(p)))
    except (OSError, ValueError):
        return False
    return any(r == os.path.join(d, n) for d in dirs for n in SANCTIONED_SCRIPTS)


@dataclass
class _Ctx:
    """One tool call's check: files written by heredocs earlier in the command, files read so far, the time budget."""
    deadline: float
    written: dict[str, str] = field(default_factory=dict)
    reads: int = 0
    branch_cache: dict[str, str | None] = field(default_factory=dict)
    dirs: tuple[str, ...] = ()                          # deploy-scripts checkouts (sanctioned_script)
    span: str = ""                                      # the source lines of the last finding in code (_code, _PyScan)

    def tick(self) -> None:
        if time.monotonic() > self.deadline:
            raise _TooSlow


# ───────────── what talks to a data store ─────────────

_CLIENTS = {
    **dict.fromkeys(("psql", "pgcli", "mysql", "mariadb", "mysqlsh", "mycli", "sqlite3", "sqlite", "litecli", "duckdb", "clickhouse",
                     "clickhouse-client", "clickhouse-local", "cqlsh", "usql", "sqlcmd", "bq", "cockroach", "snowsql", "trino", "presto",
                     "cypher-shell", "influx", "dropdb", "dropuser", "mysqladmin"), SQL),
    **dict.fromkeys(("mongosh", "mongo"), MONGO),
    **dict.fromkeys(("redis-cli", "valkey-cli", "keydb-cli"), REDIS),
}
_REDIS_CLIENTS = frozenset(k for k, v in _CLIENTS.items() if v == REDIS)
_CLIENT_RE = re.compile(r"(?<![\w.-])(" + "|".join(sorted(map(re.escape, _CLIENTS), key=len, reverse=True)) + r")(?![\w.-])")
# cloud CLIs that open a SQL session (a heredoc or stdin is then SQL)
_CLIENT_CMD_RE = re.compile(r"\b(gcloud\s+(?:beta\s+)?sql\s+connect|gcloud\s+spanner\s+databases\s+execute-sql|aws\s+rds-data\s+"
                            r"execute-statement|heroku\s+pg:psql|fly(?:ctl)?\s+(?:postgres|pg)\s+connect|az\s+(?:postgres|mysql)\s+"
                            r"(?:flexible-server\s+)?(?:connect|execute)|manage\.py\s+dbshell|rails\s+(?:dbconsole|db)(?![\w:-]))\b")

_IMPORT = r"(?:\bimport\s+(?:[\w.]+\s*(?:as\s+\w+\s*)?,\s*)*|\bfrom\s+)"
_JS_IMPORT = r"""(?:\brequire\s*\(\s*|\bfrom\s+|\bimport\s+|\bimport\s*\(\s*)['"]"""
_DRIVERS: list[tuple[re.Pattern, str]] = [
    (re.compile(_IMPORT + r"(psycopg2?|asyncpg|pg8000|sqlalchemy|sqlmodel|pymysql|MySQLdb|mysql\.connector|aiomysql|clickhouse_driver|"
                r"clickhouse_connect|cassandra|sqlite3|aiosqlite|duckdb|peewee|tortoise|django\.db|databases|records)\b"), SQL),
    (re.compile(_IMPORT + r"(redis|aioredis|valkey|rq)\b"), REDIS),
    (re.compile(_IMPORT + r"(pymongo|motor|mongoengine)\b"), MONGO),
    (re.compile(_JS_IMPORT + r"(pg|pg-promise|postgres|mysql2?(?:/promise)?|knex|@prisma/client|sequelize|typeorm|better-sqlite3|sqlite3|"
                r"@clickhouse/client|cassandra-driver|kysely|drizzle-orm(?:/[\w-]+)?|@neondatabase/serverless|@supabase/supabase-js|"
                r"@planetscale/database|@vercel/postgres)['\"]"), SQL),
    (re.compile(_JS_IMPORT + r"(ioredis|redis|@redis/client|@upstash/redis|bull|bullmq)['\"]"), REDIS),
    (re.compile(_JS_IMPORT + r"(mongodb|mongoose)['\"]"), MONGO),
    (re.compile(r'"(database/sql|github\.com/(?:jackc/pgx|lib/pq|go-sql-driver/mysql|ClickHouse/clickhouse-go|gocql/gocql)[\w/.-]*|'
                r'gorm\.io/[\w/.-]+)"'), SQL),
    (re.compile(r'"(github\.com/(?:go-redis/redis|redis/go-redis)[\w/.-]*)"'), REDIS),
    (re.compile(r'"(go\.mongodb\.org/mongo-driver[\w/.-]*)"'), MONGO),
    (re.compile(r"\b(PG\.connect|Mysql2::Client|Sequel\.connect|DBI->connect|new\s+PDO|mysqli_connect|pg_connect|new\s+mysqli)\b"), SQL),
    (re.compile(r"(?:\buse\s+|(?<![\w-])-M)(DBI|DBD::\w+|Mojo::Pg|DBIx::\w+)\b"), SQL),
    (re.compile(r"""(?:\brequire\s*\(?\s*['"]|(?<![\w-])-r\s*)(pg|mysql2|sqlite3|sequel|active_record)\b"""), SQL),
    (re.compile(r"\b(Redis\.new|Redis::Client)\b|(?:\buse\s+|(?<![\w-])-M)(Redis)\b|(?:\brequire\s*\(?\s*['\"]|(?<![\w-])-r\s*)(redis)\b"),
     REDIS),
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
# jsmon helpers such as deploy-scripts/redis.sh, and anything named like a DB, cache or queue helper
_HELPER_RE = re.compile(r"(?<![\w.-])[\w.-]+\.sh(?![\w.-])")
_HELPER_KEY = re.compile(r"redis|valkey|psql|pgsql|postgres|mysql|mongo|clickhouse|sql|db", re.I)
_HELPER_FAMILY = {"redis": (REDIS,), "valkey": (REDIS,), "mongo": (MONGO,), "sql": ANY, "db": ANY}
_HELPER_PARTS = {"pg": (SQL,), "cql": (SQL,), "cache": (REDIS,), "queue": (REDIS,), "queues": (REDIS,), "keydb": (REDIS,), "query": ANY}


def _helper_family(path: str) -> tuple[str, ...]:
    stem = path.rsplit("/", 1)[-1][:-3].lower()
    if k := _HELPER_KEY.search(stem):
        return _HELPER_FAMILY.get(k.group(0).lower(), (SQL,))
    for part in re.split(r"[^a-z0-9]+", stem):
        if part in _HELPER_PARTS:
            return _HELPER_PARTS[part]
    return ()


def _families(text: str) -> dict[str, str]:
    """Data-store families this text talks to -> what showed it (a client, a driver, a URL, an env var, a helper script)."""
    found: dict[str, str] = {}

    def add(fams: tuple[str, ...] | str, label: str) -> None:
        for f in ((fams,) if isinstance(fams, str) else fams):
            found.setdefault(f, label)

    for m in _CLIENT_RE.finditer(text):
        add(_CLIENTS[m.group(1)], m.group(1))
    if m := _CLIENT_CMD_RE.search(text):
        add(SQL, " ".join(m.group(1).split()))
    for m in _HELPER_RE.finditer(text):
        if fams := _helper_family(m.group(0)):
            add(fams, m.group(0))
    for rx, fam in _DRIVERS:
        if m := rx.search(text):
            add(fam, next(g for g in m.groups() if g))
    for m in _URL_RE.finditer(text):
        s = m.group(1).lower()
        add(REDIS if s.startswith(("redis", "valkey")) else MONGO if s.startswith("mongo") else SQL, f"{s}://")
    for rx, fam in _ENV_RES:
        if m := rx.search(text):
            add(fam, m.group(1))
    return found


# the project's own data layer: `require('./src/db')`, `from app.db import get_conn`, `import app.models`, "myapp/internal/store"
_DATA_WORDS = frozenset("""db dbs database databases models model store stores storage datastore datasource redis cache caches queue
    queues repo repos repository repositories dao daos orm persistence prisma sql pg postgres postgresql mysql mongo mongodb knex
    sequelize typeorm drizzle tables crud""".split())
_PY_IMPORT_LINE = re.compile(r"^[ \t]*(?:from[ \t]+(\.*[\w.]*)[ \t]+import[ \t]+([^\n#;]{0,300})|import[ \t]+([^\n#;]{0,300}))", re.M)
_CODE_IMPORT_PATH = re.compile(r"""(?:\brequire\s*\(\s*|\bfrom\s+|\bimport\s*\(\s*|\bimport\s+(?:\w+\s+)?|\brequire_relative\s*\(?\s*|"""
                               r"""\brequire\s+)['"]([^'"\n]{1,200})['"]""")


def _data_words(path: str) -> str | None:
    for part in re.split(r"[/\\.]+", path.lower()):
        if part.split("-")[0] in _DATA_WORDS or part in _DATA_WORDS:
            return path
    return None


def _data_import(code: str) -> str | None:
    """The first import of a local data module (or of anything named like one) in this code, else None."""
    for m in _PY_IMPORT_LINE.finditer(code):
        names = [m.group(1) or ""] + re.split(r"[\s,()]+", m.group(2) or m.group(3) or "")
        for n in names:
            if n and n not in ("as", "import") and (hit := _data_words(n.strip("."))):
                return hit
    for m in _CODE_IMPORT_PATH.finditer(code):
        if hit := _data_words(m.group(1)):
            return hit
    return None


# ───────────── what deletes ─────────────

# whitespace in SQL: blanks, escaped \n \t (printf, $'...'), /* comments */ and -- comments
_WS = r"(?:\s|\\[ntr]|/\*[^*]{0,500}\*/|--[^\n]{0,500}\n)++"
_SQL_RES: list[re.Pattern] = [
    re.compile(rf"\b(DELETE{_WS}FROM\b(?:{_WS}[\w.\"`\[\]]+)?)", re.I),
    re.compile(r"(?:^|[;'\"`(\n]|\*/)\s*+(DELETE\s+(?:(?:LOW_PRIORITY|QUICK|IGNORE)\s+)*+[\w.`\"]++(?:\s*+,\s*+[\w.`\"]++)*+\s+FROM)\b",
               re.I),
    re.compile(r"\b((?:THEN|DETACH)\s+DELETE)\b", re.I),
    re.compile(rf"(?:^|[;'\"`(\n{{=]|\*/|\\n|\b(?:THEN|ELSE|DO|BEGIN|EXECUTE|EXEC)\s)\s*+"
               rf"(TRUNCATE{_WS}(?:TABLE{_WS})?(?:ONLY{_WS})?(?:IF{_WS}EXISTS{_WS})?[\w.\"`{{]+)", re.I),
    re.compile(rf"\b(DROP{_WS}(?:TABLE|DATABASE|SCHEMA|VIEW|MATERIALIZED{_WS}VIEW|COLLECTION|KEYSPACE|COLUMNFAMILY|USER|ROLE|OWNED|"
               rf"DICTIONARY)\b(?:{_WS}IF{_WS}EXISTS)?(?:{_WS}[\w.\"`]+)?)", re.I),
    re.compile(r"\bALTER\s+TABLE\b[^;]{0,500}?\b(DROP\s+(?!CONSTRAINT\b|DEFAULT\b|NOT\s+NULL\b|INDEX\b|KEY\b|PRIMARY\b|FOREIGN\b|"
               r"CHECK\b|IDENTITY\b|EXPRESSION\b|STATISTICS\b|PROJECTION\b|TRIGGER\b)[\w\"`]+|DELETE\s+WHERE\b|CLEAR\s+COLUMN\b)", re.I),
    # psql's \gexec runs each value a query returns: SELECT 'TRUNCATE ' || tablename FROM pg_tables \gexec
    re.compile(r"(?:^|[;'\"(\n])\s*+(TRUNCATE)\b(?=[^;]{0,500}?\\gexec\b)", re.I),
]
# a SELECT up to the end of its statement (or of the shell's double-quoted string): its single-quoted literals are text, not SQL,
# unless something in it runs a literal as SQL (dblink, pg_cron, query_to_xml, EXECUTE)
_SELECT_SPAN = re.compile(r"\bSELECT\b(?:[^;\"']++|'(?:[^']|'')*+')*+", re.I)
_SQL_LITERAL = re.compile(r"'(?:[^']|'')*+'")
_RUNS_LITERAL = re.compile(r"\b(?:dblink\w*|cron\.\w+|query_to_\w+|exec\w*|pg_background\w*|run_command\w*)\b|\\gexec\b", re.I)


def _mask_select_literals(text: str) -> str:
    if "'" not in text:
        return text

    def sub(m: re.Match) -> str:
        s = m.group(0)
        if "'" not in s or _RUNS_LITERAL.search(s):
            return s
        return _SQL_LITERAL.sub(lambda q: "'" + " " * (len(q.group(0)) - 2) + "'", s)     # same length: offsets stay valid
    return _SELECT_SPAN.sub(sub, text)


def _label(s: str) -> str:
    s = re.sub(r"\\[ntr]", " ", s)
    return " ".join(re.sub(r"[\"'`\[\]]", "", s).split()).rstrip(";,)")[:80]


def _sql_matches(text: str):
    """Every destructive SQL statement in this text: (label, start, end)."""
    if not re.search(r"delete|truncate|drop|alter", text, re.I):
        return
    t = _mask_select_literals(text)
    for rx in _SQL_RES:
        for m in rx.finditer(t):
            yield _label(m.group(1)), m.start(1), m.end(1)


def _sql(text: str) -> str | None:
    """The first destructive SQL statement in this text."""
    return next((label for label, _, _ in _sql_matches(text)), None)


def _fresh(text: str, start: int, end: int, baseline: set[str] | None) -> bool:
    """Is text[start:end] on a line that the default branch's copy of the file does not have (None: no copy, all is new)?"""
    if baseline is None:
        return True
    ls = text.rfind("\n", 0, start) + 1
    le = text.find("\n", end)
    return any(line.strip() not in baseline for line in text[ls:len(text) if le < 0 else le].split("\n"))


_REDIS_DELETES = ("DEL UNLINK FLUSHDB FLUSHALL HDEL SREM ZREM ZREMRANGEBYSCORE ZREMRANGEBYRANK ZREMRANGEBYLEX LREM LTRIM XDEL XTRIM "
                  "GETDEL JSON.DEL JSON.FORGET JSON.ARRPOP TS.DEL CF.DEL FT.DROPINDEX FT.DROP "
                  # expiring, renaming or moving a key removes it too (deploy-scripts' rules count them as deletes)
                  "EXPIRE PEXPIRE EXPIREAT PEXPIREAT RENAME RENAMENX SETEX PSETEX HEXPIRE HPEXPIRE HEXPIREAT HPEXPIREAT HGETDEL "
                  "SMOVE").split()
# deletes only in command position (their names are common words, or only some forms delete): MOVE and MIGRATE (the key leaves
# this database), SET / GETEX with an expiry
_REDIS_TTL = frozenset({"EX", "PX", "EXAT", "PXAT"})
# removing queue entries by hand counts too (a worker popping its own queue is not run from here)
_REDIS_POPS = "LPOP RPOP SPOP ZPOPMIN ZPOPMAX BLPOP BRPOP BZPOPMIN BZPOPMAX LMPOP BLMPOP ZMPOP BZMPOP LMOVE BLMOVE RPOPLPUSH BRPOPLPUSH".split()
_REDIS_BAD = frozenset(_REDIS_DELETES + _REDIS_POPS)
# known Redis commands: the verb of `redis.sh <target> VERB` is the first argument that is one of these (else the second argument)
_REDIS_KNOWN = _REDIS_BAD | frozenset("""GET SET SETEX SETNX MGET MSET GETSET GETRANGE STRLEN APPEND INCR INCRBY DECR DECRBY HGET HSET HMSET
    HGETALL HKEYS HVALS HLEN HEXISTS HMGET HINCRBY HSCAN LRANGE LLEN LINDEX LPOS LPUSH RPUSH LPUSHX RPUSHX LSET LINSERT SADD SMEMBERS
    SCARD SISMEMBER SSCAN SRANDMEMBER ZADD ZRANGE ZREVRANGE ZRANGEBYSCORE ZCARD ZSCORE ZRANK ZCOUNT ZSCAN KEYS SCAN TYPE TTL PTTL EXPIRE
    PEXPIRE EXPIREAT PERSIST EXISTS INFO PING CONFIG CLIENT XADD XRANGE XREVRANGE XLEN XINFO XREAD XREADGROUP XACK XPENDING XCLAIM
    XAUTOCLAIM XGROUP DBSIZE MONITOR SUBSCRIBE PSUBSCRIBE PUBLISH SELECT AUTH OBJECT MEMORY DUMP RESTORE RENAME COPY MOVE WATCH MULTI
    EXEC EVAL EVALSHA EVAL_RO FCALL SCRIPT FUNCTION JSON.GET JSON.SET FT.SEARCH FT.INFO SLOWLOG LATENCY TIME ECHO GETEX MIGRATE""".split())
_LUA_DEL = re.compile(r"""redis\.p?call\s*\(\s*['"](""" + "|".join(map(re.escape, sorted(_REDIS_BAD, key=len, reverse=True)))
                      + r""")['"]""", re.I)
_REDIS_LINE = re.compile(r"^[ \t]*['\"]?(" + "|".join(map(re.escape, sorted(_REDIS_BAD, key=len, reverse=True)))
                         + r"|XGROUP[ \t]+(?:DESTROY|DELCONSUMER))(?![\w.:/*=@#%+-])", re.I | re.M)
# redis-cli options that take a value (the verb is the first word that is neither an option nor an option's value)
_REDIS_VALUE_OPTS = frozenset("""-h -p -s -a -u -r -i -n -d -D -t --user --pass --sni --cacert --cacertdir --cert --key --tls-ciphers
    --tls-ciphersuites --pattern --quoted-pattern --count --rdb --functions-rdb --pipe-timeout --memkeys-samples --lru-test
    --intrinsic-latency --cluster-replicas""".split())
_MONGO_RE = re.compile(r"\.(deleteOne|deleteMany|remove|drop|dropDatabase|dropCollection|findOneAndDelete|delete_one|delete_many|"
                       r"drop_collection|drop_database|find_one_and_delete)\s*\(|\b(deleteOne|deleteMany)\s*:|\b(DeleteOne|DeleteMany)\s*\(|"
                       r"\b(findAndModify)\s*\([^)]{0,2000}?\bremove\s*:\s*true|"
                       r"runCommand\s*\(\s*\{\s*['\"]?(drop|delete|dropDatabase)['\"]?\s*:")


def _redis_bad(verb: str, rest: list[str]) -> str | None:
    """`verb rest...` as a Redis command: what it deletes, or None."""
    v = verb.upper()
    if v in _REDIS_BAD:
        return v
    if v == "XGROUP" and rest and rest[0].upper() in ("DESTROY", "DELCONSUMER"):
        return f"XGROUP {rest[0].upper()}"
    if v in ("EVAL", "EVALSHA", "EVAL_RO", "FCALL") and rest and (m := _LUA_DEL.search(rest[0])):
        return f"{v} with redis.call('{m.group(1).lower()}')"
    if v == "MOVE" and len(rest) >= 2 or v == "MIGRATE" and "COPY" not in {r.upper() for r in rest}:
        return v
    if v in ("SET", "GETEX") and _REDIS_TTL & {r.upper() for r in rest[2 if v == "SET" else 1:]}:
        return f"{v} with an expiry"
    return None


_REDIS_LINE_HEAD = re.compile(r"^[ \t]*+(\S++)(.*+)$", re.M)


def _redis_lines(text: str) -> str | None:
    """A Redis delete or pop at the start of a line of commands fed to redis-cli (stdin, --pipe, a file) or in a Lua script."""
    text = text.replace("\\r\\n", "\n").replace("\\n", "\n")
    if m := _REDIS_LINE.search(text):
        return f"Redis {' '.join(m.group(1).split()).upper()}"
    if re.search(r"(?im)^[ \t]*['\"]?(?:MOVE|MIGRATE|SET|GETEX)\b", text):
        for m in _REDIS_LINE_HEAD.finditer(text):
            if m.group(1).strip("'\"").upper() in ("MOVE", "MIGRATE", "SET", "GETEX") and \
                    (r := _redis_bad(m.group(1).strip("'\""), [w.strip("'\"") for w in m.group(2).split()[:40]])):
                return f"Redis {r}"
    if m := _LUA_DEL.search(text):
        return f"Redis {m.group(1).upper()} in a Lua script"
    return None


def _store_text(text: str, fams: dict[str, str] | tuple[str, ...], redis_lines: bool = False) -> str | None:
    """The first destructive statement in text fed to a data store of these families (SQL statements count for any family)."""
    if not fams:
        return None
    if r := _sql(text):
        return r
    if MONGO in fams and (m := _MONGO_RE.search(text)):
        return f"Mongo {next(g for g in m.groups() if g)}"
    if REDIS in fams and redis_lines and (r := _redis_lines(text)):
        return r
    return None


# ───────────── code that is run (inline -c/-e, a heredoc fed to an interpreter, a scratch script) ─────────────

_CODE_HTTP = re.compile(
    r"(\b(?:requests|httpx|axios|got|superagent|ky|needle|undici)\s*\.\s*delete\s*\(|"
    r"\b(?:Session|Client|AsyncClient|ClientSession)\s*\([^()\n]{0,200}\)\s*\.\s*delete\s*\(|"
    r"\.(?:request|Request|build_request|fetch)\s*\(\s*(?:method\s*=\s*)?['\"]DELETE['\"]|"
    r"\b(?:method|http_method|httpMethod|verb)['\"]?\s*[:=]\s*['\"]DELETE['\"]|"
    r"NewRequest(?:WithContext)?\s*\([^)\n]{0,300}?[\"']DELETE[\"']|\bhttp\.MethodDelete\b|Net::HTTP::Delete\b|"
    r"CUSTOMREQUEST[^)\n]{0,60}DELETE)", re.I)
_HTTP_LIB = re.compile(_IMPORT + r"(requests|httpx|aiohttp|urllib3|httplib2)\b|" + _JS_IMPORT
                       + r"(axios|got|node-fetch|undici|superagent|ky|needle)['\"]")
_CODE_ORM = re.compile(r"(\.objects\b[^\n;]{0,300}?\.delete\s*\(|\.query\s*\([^\n;]{0,300}?\.delete\s*\(|\bsession\.delete\s*\(|"
                       r"\.(?:delete_all|destroy_all)\b|\bprisma\.\w+\.delete(?:Many)?\s*\()")
_CODE_DEL = re.compile(
    r"(?:(\w+)\s*)?\.\s*(destroy|destroyAll|deleteMany|deleteOne|delete_many|delete_one|deleteAll|delete_all|destroy_all|bulk_delete|"
    r"bulkDelete|bulkDestroy|delete|del|unlink|flushdb|flushall|hdel|srem|zrem|zremrangebyscore|zremrangebyrank|zremrangebylex|lrem|"
    r"ltrim|xdel|xtrim|getdel|lpop|rpop|spop|zpopmin|zpopmax|blpop|brpop|bzpopmin|bzpopmax|lmpop|blmpop|zmpop|bzmpop|lmove|blmove|"
    r"rpoplpush|brpoplpush|truncate|dropDatabase|dropCollection|drop_collection|drop_database|findOneAndDelete|find_one_and_delete|"
    r"findByIdAndDelete|findByIdAndRemove|drop_all|dropAll|delete_by_query|deleteByQuery|smove|hgetdel|hexpire|hpexpire|hexpireat|"
    r"hpexpireat|setex|psetex|obliterate)\s*\(", re.I)
_FS_RECV = frozenset("os fs fsp fse promises shutil path pathlib Path file f".split())
_CODE_REDIS_STR = re.compile(r"""['"](""" + "|".join(map(re.escape, sorted(_REDIS_BAD, key=len, reverse=True))) + r""")['"]""", re.I)
_DATA_FILE_IN_CODE = re.compile(r"""(?:\bopen|\bPath|readFileSync|readFile|read_text|ReadFile|File\.read|IO\.read)\s*\(\s*"""
                                r"""(?:[\w.]+\s*/\s*)?['"]([^'"\n]{1,300}\.(?:sql|psql|pgsql|cql))['"]""")


def _code_evidence(code: str) -> tuple[dict[str, str], str | None]:
    fams = _families(code)
    label = next(iter(fams.values()), None) or _data_import(code)
    if not label and (m := _HTTP_LIB.search(code)):
        label = next(g for g in m.groups() if g)
    return fams, label


def _code(code: str, cwd: Path, depth: int, ctx: _Ctx, baseline: set[str] | None = None) -> str | None:
    """Code that is run: a destructive SQL statement alone is enough; delete calls count with a driver or a data-module import.
    With a baseline (the lines of the default branch's copy of the file), only what the file adds counts."""
    if len(code) > MAX_TEXT:
        ctx.span = code
        return _coarse(code)
    ctx.tick()
    new = lambda m, g=0: _fresh(code, m.start(g), m.end(g), baseline)  # noqa: E731

    def at(a: int, b: int, why: str) -> str:
        ctx.span = code[code.rfind("\n", 0, a) + 1:(e if (e := code.find("\n", b)) >= 0 else len(code))]
        return why
    if m := next((m for m in _CODE_HTTP.finditer(code) if new(m)), None):
        return at(m.start(), m.end(), f"HTTP DELETE in code ({' '.join(m.group(1).split())[:40]})")
    if m := next((m for m in _CODE_ORM.finditer(code) if new(m)), None):
        return at(m.start(), m.end(), f"ORM delete ({' '.join(m.group(1).split())[:40]})")
    if hit := next(((label, a, b) for label, a, b in _sql_matches(code) if _fresh(code, a, b, baseline)), None):
        return at(hit[1], hit[2], f"{hit[0]} in code that is run")
    if m := next((m for m in _LUA_DEL.finditer(code) if new(m)), None):
        return at(m.start(), m.end(), f"Redis {m.group(1).upper()} in a Lua script")
    fams, label = _code_evidence(code)
    if MONGO in fams and (m := next((m for m in _MONGO_RE.finditer(code) if new(m)), None)):
        return at(m.start(), m.end(), f"Mongo {next(g for g in m.groups() if g)} via {label}")
    if label:
        for m in _CODE_DEL.finditer(code):
            recv, meth = m.group(1) or "", m.group(2)
            if (meth.lower() in ("unlink", "truncate") and recv in _FS_RECV) or not new(m):
                continue
            return at(m.start(), m.end(), f".{meth}() with {label}")
        if REDIS in fams and (m := next((m for m in _CODE_REDIS_STR.finditer(code) if new(m)), None)):
            return at(m.start(), m.end(), f"Redis {m.group(1).upper()} via {label}")
    ctx.span = code
    return _data_files_in_code(code, cwd, depth, ctx, baseline)


def _data_files_in_code(code: str, cwd: Path, depth: int, ctx: _Ctx, baseline: set[str] | None = None) -> str | None:
    for m in list(_DATA_FILE_IN_CODE.finditer(code))[:10]:
        f = m.group(1)
        if not _fresh(code, m.start(), m.end(), baseline):
            continue
        if (content := _read(_resolve(f, cwd), ctx, f)) is not None and (r := _client_input(f, content, {SQL: "code"}, cwd, depth, ctx)):
            return r
    return None


# Python files are read through their syntax tree: SQL in a string that is only data (a test fixture) does not count, SQL that
# reaches a DB call, a subprocess or a function that runs it does
_PY_EXEC = frozenset("""execute executemany executescript execute_many exec_driver_sql exec mogrify query raw fetch fetchrow fetchval
    fetch_all fetch_one fetch_val iterate prepare text SQL sql run_sql execute_sql copy_expert executeQuery""".split())
_PY_DEL = frozenset("""delete delete_many delete_one destroy delete_all destroy_all bulk_delete drop_all drop_collection drop_database
    find_one_and_delete flushdb flushall hdel srem zrem zremrangebyscore zremrangebyrank zremrangebylex lrem ltrim xdel xtrim getdel
    lpop rpop spop zpopmin zpopmax blpop brpop bzpopmin bzpopmax lmpop blmpop zmpop bzmpop lmove blmove rpoplpush brpoplpush unlink
    forget delete_by_query expire pexpire expireat pexpireat obliterate""".split())
# with a Redis driver only (their names are common words elsewhere); set / getex count with an expiry (ex=, px=, exat=, pxat=)
_PY_REDIS_DEL = frozenset("move smove migrate hgetdel hexpire hpexpire hexpireat hpexpireat setex psetex".split())
_PY_DRIVERS = {**dict.fromkeys("""psycopg psycopg2 asyncpg pg8000 sqlalchemy sqlmodel pymysql MySQLdb mysql aiomysql clickhouse_driver
    clickhouse_connect cassandra sqlite3 aiosqlite duckdb peewee tortoise django databases records""".split(), SQL),
               **dict.fromkeys("redis aioredis valkey rq".split(), REDIS), **dict.fromkeys("pymongo motor mongoengine".split(), MONGO)}
_PY_HTTP = frozenset("requests httpx aiohttp urllib3 httplib2".split())
_PY_SUBPROC = frozenset("run call check_call check_output Popen getoutput getstatusoutput system popen create_subprocess_exec "
                        "create_subprocess_shell".split())
_PY_SUBPROC_MODS = frozenset("subprocess os asyncio".split())
_STR_METHODS = frozenset("format format_map join replace strip lstrip rstrip upper lower encode decode dedent cleandoc".split())


class _PyScan:
    """One Python file: which strings reach a database call, a subprocess or an HTTP DELETE."""

    def __init__(self, src: str, cwd: Path, depth: int, ctx: _Ctx, baseline: set[str] | None = None) -> None:
        self.src, self.cwd, self.depth, self.ctx, self.baseline = src, cwd, depth, ctx, baseline
        self.lines = src.split("\n")
        self.sql_words = bool(re.search(r"delete|truncate|drop|alter", src, re.I))     # else no string here can be destructive SQL
        self.assigns: dict[tuple[int, str], list[ast.AST]] = {}
        self.calls: list[tuple[ast.Call, int]] = []
        self.funcs: list[ast.AST] = []
        self.imports: dict[str, str] = {}       # local name -> the module it came from (dotted)
        self.memo: dict[int, str] = {}
        self.busy: set[int] = set()

    def run(self) -> str | None:
        tree = ast.parse(self.src)
        self._collect(tree)
        fams: dict[str, str] = {}
        evidence = None
        data_roots: set[tuple[int, str]] = set()      # (scope, name) bound to a driver, the project's data layer, or a connection
        http = False
        for local, mod in self.imports.items():
            top = mod.lstrip(".").split(".")[0]
            if top in _PY_DRIVERS:
                fams.setdefault(_PY_DRIVERS[top], top)
                data_roots.add((0, local))
                evidence = evidence or mod
            elif _data_words(mod) or (local.islower() and _data_words(local) and mod != local):
                data_roots.add((0, local))
                evidence = evidence or mod
            if top in _PY_HTTP:
                http = True
                evidence = evidence or mod
        self._spread_roots(data_roots)
        sinks = self._sinks(data_roots)
        for node, scope in self.calls:
            self.ctx.tick()
            if (r := self._call(node, scope, sinks, data_roots, fams, evidence, http)) and self._fresh(node, scope):
                self.ctx.span = "\n".join(self.lines[i - 1] for i in self._lines(node, scope, receiver=True))
                return r
        self.ctx.span = self.src
        return _data_files_in_code(self.src, self.cwd, self.depth, self.ctx, self.baseline)

    def _lines(self, node: ast.Call, scope: int, receiver: bool = False) -> list[int]:
        """The source lines of a finding: the call and the strings it uses (and, with receiver, what its receiver was bound to:
        `conn = psycopg2.connect(...)` for `conn.cursor().execute(...)`)."""
        spans: list[ast.AST] = [node]
        names: set[str] = set()
        for x in [*node.args, *(k.value for k in node.keywords)]:
            self._names(x, names)
        if receiver and (root := self._root(node.func)):
            names.add(root)
        for _ in range(2):
            more: set[str] = set()
            for n in names:
                for v in self._value(n, scope)[:6]:
                    spans.append(v)
                    self._names(v, more)
                    if receiver and (r2 := self._root(v)):
                        more.add(r2)
            names = more - names
        out: set[int] = set()
        for e in spans:
            lo = getattr(e, "lineno", 1)
            out.update(i for i in range(lo, min((getattr(e, "end_lineno", None) or lo), lo + 200) + 1) if 0 < i <= len(self.lines))
        return sorted(out)

    def _fresh(self, node: ast.Call, scope: int) -> bool:
        """Does this finding touch a line the default branch's copy does not have (the call, or the strings it uses)?"""
        if self.baseline is None:
            return True
        return any(self.lines[i - 1].strip() not in self.baseline for i in self._lines(node, scope))

    # -- collection --
    def _collect(self, tree: ast.AST) -> None:
        stack: list[tuple[ast.AST, int]] = [(tree, 0)]
        while stack:
            node, scope = stack.pop()
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)):
                self.funcs.append(node)
                scope = id(node)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    self.imports[a.asname or a.name.split(".")[0]] = a.name
            elif isinstance(node, ast.ImportFrom):
                mod = "." * node.level + (node.module or "")
                for a in node.names:
                    self.imports[a.asname or a.name] = f"{mod}.{a.name}" if node.level and not node.module else mod
            elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign, ast.NamedExpr)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if node.value is not None:
                    for t in targets:
                        for n in ast.walk(t):
                            if isinstance(n, ast.Name):
                                self.assigns.setdefault((scope, n.id), []).append(node.value)
            elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
                for n in ast.walk(node.target):
                    if isinstance(n, ast.Name):
                        self.assigns.setdefault((scope, n.id), []).append(node.iter)
            elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
                self.assigns.setdefault((scope, node.optional_vars.id), []).append(node.context_expr)
            elif isinstance(node, ast.Call):
                self.calls.append((node, scope))
            for child in ast.iter_child_nodes(node):
                stack.append((child, scope))
        self.calls.reverse()

    @staticmethod
    def _root(e: ast.AST) -> str:
        while True:
            if isinstance(e, ast.Attribute):
                e = e.value
            elif isinstance(e, ast.Call):
                e = e.func
            elif isinstance(e, ast.Subscript):
                e = e.value
            elif isinstance(e, ast.Await):
                e = e.value
            else:
                return e.id if isinstance(e, ast.Name) else ""

    @staticmethod
    def _is_root(name: str, scope: int, roots: set[tuple[int, str]]) -> bool:
        return bool(name) and ((scope, name) in roots or (0, name) in roots)

    def _spread_roots(self, roots: set[tuple[int, str]]) -> None:
        """Names assigned from a data root are data roots too (`conn = psycopg2.connect()`, `with get_db() as db`)."""
        for _ in range(3):
            new = {key for key, values in self.assigns.items()
                   if key not in roots and any(self._is_root(self._root(v), key[0], roots) for v in values)}
            if not new:
                return
            roots |= new

    # -- strings --
    def _value(self, name: str, scope: int) -> list[ast.AST]:
        return self.assigns.get((scope, name)) or self.assigns.get((0, name)) or []

    def text(self, e: ast.AST | None, scope: int, d: int = 0) -> str:
        """The string this expression builds, as far as it can be followed (constants, f-strings, +, %, .format, names)."""
        if e is None or d > 8:
            return ""
        key = id(e)
        if key in self.memo:
            return self.memo[key]
        if key in self.busy:
            return ""
        self.busy.add(key)
        try:
            out = self._text(e, scope, d)[:20_000]
        finally:
            self.busy.discard(key)
        self.memo[key] = out
        return out

    def _text(self, e: ast.AST, scope: int, d: int) -> str:
        t = lambda x: self.text(x, scope, d + 1)  # noqa: E731
        if isinstance(e, ast.Constant):
            return e.value if isinstance(e.value, str) else e.value.decode("latin-1") if isinstance(e.value, bytes) else ""
        if isinstance(e, ast.JoinedStr):
            return "".join(t(v) or "x" for v in e.values)
        if isinstance(e, ast.FormattedValue):
            return t(e.value)
        if isinstance(e, ast.BinOp) and isinstance(e.op, (ast.Add, ast.Mod)):
            return t(e.left) + t(e.right)
        if isinstance(e, ast.Name):
            return " ".join(t(v) for v in self._value(e.id, scope)[:6])
        if isinstance(e, (ast.List, ast.Tuple, ast.Set)):
            return " ".join(_shell_word(t(x)) for x in e.elts)
        if isinstance(e, ast.Dict):
            return " ".join(t(v) for v in e.values)
        if isinstance(e, ast.IfExp):
            return t(e.body) + " " + t(e.orelse)
        if isinstance(e, (ast.Subscript, ast.Starred, ast.Await)):
            return t(e.value)
        if isinstance(e, ast.Call):
            f = e.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            args = " ".join(t(a) for a in [*e.args, *(k.value for k in e.keywords)])
            if isinstance(f, ast.Attribute) and name in _STR_METHODS:
                return t(f.value) + " " + args
            if name in ("str", "dedent", "cleandoc") or name in _PY_EXEC:
                return args
        return ""

    def _names(self, e: ast.AST | None, out: set[str], d: int = 0) -> set[str]:
        """The names whose value would end up in text(e)."""
        if e is None or d > 8:
            return out
        if isinstance(e, ast.Name):
            out.add(e.id)
        elif isinstance(e, ast.Call):
            f = e.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""
            if isinstance(f, ast.Attribute) and name in _STR_METHODS:
                self._names(f.value, out, d + 1)
            if (isinstance(f, ast.Attribute) and name in _STR_METHODS) or name in ("str", "dedent", "cleandoc") or name in _PY_EXEC:
                for a in [*e.args, *(k.value for k in e.keywords)]:
                    self._names(a, out, d + 1)
        elif isinstance(e, (ast.JoinedStr, ast.FormattedValue, ast.BinOp, ast.List, ast.Tuple, ast.Set, ast.Dict, ast.IfExp,
                            ast.Subscript, ast.Starred, ast.Await)):
            for c in ast.iter_child_nodes(e):
                if isinstance(c, ast.expr):
                    self._names(c, out, d + 1)
        return out

    # -- calls --
    @staticmethod
    def _name(node: ast.Call) -> str:
        f = node.func
        return f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else ""

    def _is_subprocess(self, node: ast.Call) -> bool:
        name, f = self._name(node), node.func
        if name not in _PY_SUBPROC:
            return False
        if isinstance(f, ast.Attribute):
            return isinstance(f.value, ast.Name) and self.imports.get(f.value.id, f.value.id).split(".")[0] in _PY_SUBPROC_MODS
        return self.imports.get(name, "").split(".")[0] in _PY_SUBPROC_MODS

    def _sinks(self, roots: set[tuple[int, str]]) -> set[str]:
        """Functions defined here that pass a parameter on to a DB call or a subprocess (`def q(sql): cur.execute(sql)`)."""
        sinks: set[str] = set()
        for _ in range(4):
            grew = False
            for fn in self.funcs:
                fname = getattr(fn, "name", "")
                if not fname or fname in sinks:
                    continue
                a = fn.args
                params = {x.arg for x in [*a.posonlyargs, *a.args, *a.kwonlyargs, *([a.vararg] if a.vararg else []),
                                          *([a.kwarg] if a.kwarg else [])]}
                for node in ast.walk(fn):
                    if isinstance(node, ast.Call) and (self._name(node) in _PY_EXEC or self._name(node) in sinks
                                                       or self._is_root(self._root(node.func), id(fn), roots)
                                                       or self._is_subprocess(node)):
                        names: set[str] = set()
                        for x in [*node.args, *(k.value for k in node.keywords)]:
                            self._names(x, names)
                        if names & params:
                            sinks.add(fname)
                            grew = True
                            break
            if not grew:
                break
        return sinks

    def _call(self, node: ast.Call, scope: int, sinks: set[str], roots: set[tuple[int, str]], fams: dict[str, str], evidence: str | None,
              http: bool) -> str | None:
        name = self._name(node)
        allargs = [*node.args, *(k.value for k in node.keywords)]
        # a subprocess: the command it runs, and what it is fed
        if self._is_subprocess(node):
            argv = self.text(node.args[0] if node.args else next((k.value for k in node.keywords if k.arg in ("args", "cmd")), None),
                             scope)
            if argv and (r := _command(argv, self.cwd, self.depth + 1, self.ctx)):
                return f"{r} (run from Python)"
            feed = self.text(next((k.value for k in node.keywords if k.arg == "input"), None), scope)
            if feed and (f2 := _families(argv)) and (r := _store_text(feed, f2, redis_lines=True)):
                return f"{r} fed to {next(iter(f2.values()))} (from Python)"
            return None
        # an HTTP DELETE
        for k in node.keywords:
            if k.arg in ("method", "http_method") and self.text(k.value, scope).strip().upper() == "DELETE":
                return "HTTP DELETE in code (method='DELETE')"
        if name in ("request", "Request", "build_request", "urlopen", "fetch") and node.args \
                and self.text(node.args[0], scope).strip().upper() == "DELETE":
            return f"HTTP DELETE in code ({name}('DELETE', ...))"
        # SQL that reaches a DB call, a data-layer function or a function that runs it
        root = self._root(node.func)
        if (self.sql_words or name in ("exec", "execute_command")) and (name in _PY_EXEC or name in sinks
                                                                       or self._is_root(root, scope, roots)):
            text = " ".join(self.text(a, scope) for a in allargs)
            if r := _sql(text):
                return f"{r} sent by {name or root}()"
            if name == "execute_command" and node.args and _redis_bad(self.text(node.args[0], scope).strip(), []):
                return f"Redis {self.text(node.args[0], scope).strip().upper()} via execute_command()"
            if name == "exec" and (r := _code(text, self.cwd, self.depth + 1, self.ctx)):
                return r
        # a delete / pop call on a driver, the project's data layer or an HTTP client
        f = node.func
        if evidence and isinstance(f, ast.Attribute):
            m = f.attr.lower()
            recv = f.value
            recv_name = recv.id if isinstance(recv, ast.Name) else recv.attr if isinstance(recv, ast.Attribute) else ""
            if m == "unlink" and (not node.args or recv_name in _FS_RECV or (isinstance(recv, ast.Call) and self._name(recv) in (
                    "Path", "PurePath", "PosixPath"))):
                return None
            if m == "delete" and http and not self._is_root(recv_name, scope, roots):
                return f"HTTP DELETE in code (.delete() with {evidence})"
            if m in _PY_DEL:
                return f".{f.attr}() with {evidence}"
            if REDIS in fams and recv_name not in _FS_RECV and (m in _PY_REDIS_DEL or m in ("set", "getex") and any(
                    k.arg in ("ex", "px", "exat", "pxat") for k in node.keywords)):
                return f".{f.attr}() with {evidence}"
            if MONGO in fams and ((m == "drop" and not node.args) or (m == "remove" and node.args)):
                return f"Mongo .{f.attr}() with {evidence}"
        return None


_FSTRING = re.compile(r"(?<![\w])[rRbB]?[fF][rR]?['\"]")


def _py_code(src: str, cwd: Path, depth: int, ctx: _Ctx, baseline: set[str] | None = None) -> str | None:
    """A Python file that is run (through its syntax tree; CPython parses thousands of f-strings in quadratic time, so a file
    with that many gets the plain text check instead)."""
    ctx.span = src
    if len(src) > MAX_FILE:
        return _coarse(src)
    if len(_FSTRING.findall(src)) > 5000:
        return _code(src, cwd, depth, ctx, baseline) if len(src) <= MAX_TEXT else _coarse(src)
    try:
        return _PyScan(src, cwd, depth, ctx, baseline).run()
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return _code(src, cwd, depth, ctx, baseline)


# ───────────── HTTP deletes and data-store CLIs, per simple command ─────────────

_CURL_DELETE = re.compile(r"""(?:(?<![^\s'"])-[A-Za-z]*X\s*=?\s*|--request\s*=?\s*)['"]?DELETE\b""", re.I)
_GRAPHQL_DELETE = re.compile(r"\bmutation\b[^}]{0,300}?\b(delete\w*)\s*\(", re.I)
_AWS = [(re.compile(p), what) for p, what in (
    (r"\bs3\s+(?:rm|rb)\b", "aws s3 rm/rb"),
    (r"\bs3\s+sync\b.*\s--delete\b", "aws s3 sync --delete"),
    (r"\bs3api\s+delete-(?:objects?|bucket)(?![\w-])", "aws s3api delete"),
    (r"\bdynamodb\s+delete-(?:item|table|backup)\b", "aws dynamodb delete"),
    (r"\bdynamodb\s+batch-write-item\b.*DeleteRequest", "aws dynamodb batch delete"),
    (r"\bsqs\s+(?:purge-queue|delete-message(?:-batch)?|delete-queue)\b", "aws sqs purge/delete"),
    (r"\b(?:rds|docdb|neptune|redshift|elasticache|memorydb|keyspaces|timestream-write|opensearch|es|kinesis)\s+delete-",
     "aws data-store delete"),
    (r"\brds-data\s+execute-statement\b", ""),
)]
_GCLOUD_STORES = frozenset("sql storage firestore redis spanner bigtable datastore memcache alloydb".split())
_DATA_DIR = re.compile(r"/var/lib/(?:postgresql|mysql|redis|mongodb|clickhouse|docker/volumes)\b|(?:^|/)(?:pgdata|dump\.rdb|appendonly\.aof)"
                       r"(?:/|$)")
_V_FLAG = re.compile(r"-[a-z]*v[a-z]*|--volumes")


def _flag_value(args: list[str], *names: str) -> str | None:
    for k, a in enumerate(args):
        if a in names and k + 1 < len(args):
            return args[k + 1]
        for n in names:
            if n.startswith("--") and a.startswith(n + "="):
                return a.split("=", 1)[1]
    return None


def _outright(lead: str, args: list[str]) -> str | None:
    """HTTP deletes and data-store CLI deletes in one simple command (the command word and its arguments)."""
    toks = args[:400]
    joined = " ".join(toks)
    lower = [a.lower() for a in toks]
    if lead in ("curl", "wget", "http", "https", "xh", "xhs"):
        if lead == "curl" and _CURL_DELETE.search(joined):
            return "HTTP DELETE with curl"
        if lead != "curl" and lead != "wget" and "delete" in lower[:40]:
            return "HTTP DELETE with httpie/xh"
        if lead == "wget" and (_flag_value(toks, "--method") or "").upper() == "DELETE":
            return "HTTP DELETE with wget"
        body = unquote_plus(joined) if "%" in joined or "+" in joined else joined
        if r := _sql(body):
            return f"{r} sent over HTTP with {lead}"
        if m := _GRAPHQL_DELETE.search(body):
            return f"GraphQL {m.group(1)} mutation sent with {lead}"
        return None
    if lead == "gh":
        if lower[:1] == ["api"] and ((_flag_value(toks, "-X", "--method") or "").upper() == "DELETE"
                                     or any(re.fullmatch(r"-X=?DELETE", a, re.I) for a in toks)):
            return "HTTP DELETE with gh api"
        return None
    if lead == "aws":
        for rx, what in _AWS:
            if rx.search(joined):
                return what or (f"{r} via aws rds-data" if (r := _sql(joined)) else None)
        return None
    if lead == "gsutil":
        return "gsutil rm" if {"rm", "rb"} & set(lower) else None
    if lead == "gcloud":
        if _GCLOUD_STORES & set(lower) and {"delete", "rm", "bulk-delete"} & set(lower):
            return "gcloud data-store delete"
        return None
    if lead == "bq":
        first = next((a for a in lower if not a.startswith("-")), "")
        return "bq rm" if first == "rm" else None
    if lead in ("docker", "podman", "docker-compose", "podman-compose"):
        compose = lead.endswith("compose") or "compose" in lower
        for k, a in enumerate(lower):
            if a == "volume" and k + 1 < len(lower) and lower[k + 1] in ("rm", "remove", "prune"):
                return "docker volume rm/prune"
        vflag = any(_V_FLAG.fullmatch(a) for a in toks)
        if compose and "down" in lower and vflag:
            return "docker compose down -v (removes volumes)"
        if compose and "rm" in lower and vflag:
            return "docker compose rm -v (removes volumes)"
        if "prune" in lower and "--volumes" in lower and ({"system", "volume"} & set(lower)):
            return "docker system prune --volumes"
        if (lower[:1] == ["rm"] or lower[:2] == ["container", "rm"]) and vflag:
            return "docker rm -v (removes volumes)"
        return None
    if lead == "kubectl":
        if "delete" in lower and any(a in ("pvc", "pv", "persistentvolumeclaim", "persistentvolumeclaims", "persistentvolume",
                                           "persistentvolumes", "namespace", "namespaces", "ns")
                                     or a.startswith(("pvc/", "pv/", "namespace/", "ns/", "persistentvolumeclaim/")) for a in lower):
            return "kubectl delete of a volume or namespace"
        return None
    if lead in ("dropdb", "dropuser"):
        return "dropdb/dropuser"
    if lead == "mysqladmin":
        return "mysqladmin drop" if "drop" in lower else None
    if lead == "pg_restore":
        return "pg_restore --clean" if ({"-c", "--clean"} & set(toks)) else None
    if lead == "mongorestore":
        return "mongorestore --drop" if "--drop" in lower else None
    if lead == "prisma":
        if "migrate" in lower and "reset" in lower:
            return "prisma migrate reset"
        if "push" in lower and ({"--force-reset", "--accept-data-loss"} & set(lower)):
            return "prisma db push --force-reset"
        return None
    if lead in ("rails", "rake") or lead == "bin/rails":
        hit = next((a for a in lower if re.fullmatch(r"db:(?:drop|reset|purge|truncate_all|schema:load|seed:replant)(?::\w+)?", a)), None)
        return "rails db:drop/reset" if hit else None
    if lead == "manage.py" or (_PY.match(lead) and toks[:1] and toks[0].endswith("manage.py")):
        rest = lower[1:] if lead != "manage.py" else lower
        return "manage.py flush" if rest[:1] in (["flush"], ["reset_db"]) else None
    if lead == "alembic":
        return "alembic downgrade" if "downgrade" in lower else None
    if lead == "rm":
        return "rm of a database data dir" if any(_DATA_DIR.search(t) for t in toks) else None
    if lead == "rabbitmqadmin":
        return "rabbitmqadmin purge/delete" if ("purge" in lower or "delete" in lower) else None
    if lead == "rabbitmqctl":
        return "rabbitmqctl purge/delete/reset" if ({"purge_queue", "delete_queue", "reset", "force_reset"} & set(lower)) else None
    if lead.startswith("kafka-"):
        if lead.startswith("kafka-delete-records"):
            return "kafka-delete-records"
        if lead.startswith(("kafka-topics", "kafka-consumer-groups")) and ({"--delete", "--delete-offsets"} & set(lower)):
            return f"{lead} --delete"
        return None
    if lead == "rpk":
        if ("topic" in lower and ({"delete", "trim-prefix"} & set(lower))) or ("group" in lower and "delete" in lower):
            return "rpk delete"
        return None
    if lead == "nats":
        if ({"stream", "kv", "object", "obj", "str"} & set(lower)) and ({"rm", "del", "delete", "purge"} & set(lower)):
            return "nats stream/kv delete or purge"
        return None
    if lead in ("celery", "rq"):
        return f"{lead} purge" if ({"purge", "empty"} & set(lower)) else None
    if lead in ("etcdctl", "consul"):
        return f"{lead} delete" if ({"del", "delete", "rm"} & set(lower)) else None
    if lead == "mc":
        return "mc rm" if lower[:1] in (["rm"], ["rb"]) else None
    if lead == "supabase":
        return "supabase db reset" if lower[:2] == ["db", "reset"] else None
    if lead == "heroku":
        return "heroku pg:reset" if "pg:reset" in lower else None
    return None


# ───────────── shell structure ─────────────

_INERT = frozenset("""grep egrep fgrep rg ag ack git gh cat bat less more head tail ls wc diff echo printf jq yq sort uniq cut tr column nl
    sed awk tree stat file which type man cd pwd mkdir touch cp mv ln tee true false sleep test [ date basename dirname realpath readlink
    du df code vim vi nano open xxd od hexdump strings md5 md5sum shasum sha256sum comm join paste fold fmt rev tac export unset find
    declare local readonly typeset""".split())
_FEEDERS = frozenset({"echo", "printf", "cat", "bat", "tee"})      # their text can reach a client through a pipe
_DECLARE = frozenset({"export", "declare", "local", "readonly", "typeset"})
_WRAPPERS = frozenset({"sudo", "env", "time", "nohup", "nice", "timeout", "exec", "command", "builtin", "caffeinate", "stdbuf", "xargs",
                       "chronic", "unbuffer", "noglob", "doas", "ionice", "watch"})
_KEYWORDS = frozenset({"!", "--", "do", "then", "else", "elif", "if", "while", "until", "{", "(", "time"})
_VALUE_FLAGS = {"sudo": {"-u", "-g", "-U", "-C", "-h", "-p", "-r", "-t", "-D"}, "env": {"-u", "-C", "-S"},
                "timeout": {"-s", "-k", "--signal", "--kill-after"}, "nice": {"-n"}, "ionice": {"-c", "-n", "-p"}, "watch": {"-n", "-d"},
                "xargs": {"-n", "-I", "-P", "-L", "-d", "-E", "-s", "-a"},
                "uv": {"--with", "--project", "--python", "-p", "--directory", "--env-file", "--extra", "--group", "--package", "--index",
                       "--with-requirements", "--with-editable"}}
_RUNNERS = frozenset({"uv", "poetry", "pipenv", "pdm", "rye", "hatch"})
_ASSIGN = re.compile(r"^[A-Za-z_]\w*=")
_ASSIGN_TOK = re.compile(r"^([A-Za-z_]\w*)=(.*)$", re.S)
_PY = re.compile(r"^python(?:\d+(?:\.\d+)?)?$")
_APP_SHELL = re.compile(r"\b(?:manage\.py|django-admin)\s+(?:shell|shell_plus)\b|\bflask\s+shell\b")  # models preloaded
_FUNC_DEF = re.compile(r"^[A-Za-z_][\w.:-]*\(\)\{?$")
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
# commands worth following inside another one (ssh host CMD, docker exec CTR CMD, kubectl exec POD -- CMD, ...)
_INNER = frozenset(_CLIENTS) | _SHELLS | _INTERPRETERS | frozenset("""curl wget http https xh xhs aws gsutil gcloud bq docker podman
    docker-compose podman-compose kubectl pg_restore mongorestore prisma rails rake alembic manage.py rm rabbitmqadmin rabbitmqctl rpk
    nats celery rq etcdctl consul gh eval""".split())

# one shell word: quoted strings, escapes and plain runs, glued (linear; shlex is far slower on long input)
_WORD = re.compile(r"""(?:[^\s'"\\]++|'[^']*+'|"(?:[^"\\]|\\.)*+"|\\.|\\\Z|['"])++""", re.S)
_WORD_PART = re.compile(r"""'([^']*+)'|"((?:[^"\\]|\\.)*+)"|\\(.)|([^\s'"\\]++)|(['"\\])""", re.S)
_DQ_ESCAPE = re.compile(r"""\\([\\"$`\n])""")


def _words(seg: str) -> list[str]:
    out: list[str] = []
    for m in _WORD.finditer(seg):
        w: list[str] = []
        for p in _WORD_PART.finditer(m.group(0)):
            sq, dq, esc, plain, lone = p.groups()
            if sq is not None:
                w.append(sq)
            elif dq is not None:
                w.append(_DQ_ESCAPE.sub(r"\1", dq) if "\\" in dq else dq)
            elif esc is not None:
                w.append("" if esc == "\n" else esc)
            else:
                w.append(plain if plain is not None else lone)
        out.append("".join(w))
    return out


def _shell_word(s: str) -> str:
    return s if s and not re.search(r"[\s'\"\\$`;&|<>()]", s) else "'" + s.replace("'", "'\"'\"'") + "'"


# one quoted string, one escaped character, one control operator or parenthesis, or a run of anything else (gate._SEG_TOKEN plus
# unquoted ( and ): a subshell's parentheses are not part of its first and last words). Linear.
_SPLIT_TOKEN = re.compile(r"""'[^']*+'?|"(?:[^"\\]|\\.)*+"?|\\.|\\\Z|&&|\|\||[;|&\n()]|[^'"\\;|&\n()]++""", re.S)
_CTL_OPS = frozenset(("&&", "||", ";", "|", "&", "\n"))
_GROUP_AFTER = frozenset({"!", "if", "then", "else", "elif", "do", "while", "until", "time", "{"})


@dataclass
class _Part:
    text: str
    op: str             # the control operator before it ("" for the first)
    enter: int = 0      # subshells opened just before it
    leave: int = 0      # subshells closed just after it


def _split(cmd: str) -> list[_Part]:
    """The simple commands of a command line: split on unquoted control operators (&&, ||, ;, |, &, newline) and on a subshell's
    parentheses, so `(cd repo && python3 x.py)` is `cd repo` then `python3 x.py`, inside a subshell. Parentheses within a word
    (`arr=(a b)`, `f() {`, an uncut `$(...)`) stay in it. gate.split_segments is left as it is: the approval gate shares it."""
    parts: list[_Part] = []
    cur: list[str] = []
    op, enter, inword = "", 0, 0

    def flush() -> None:
        nonlocal cur, enter
        seg = "".join(cur).strip()
        if seg:
            parts.append(_Part(seg, op, enter))
            enter = 0
        cur = []
    for m in _SPLIT_TOKEN.finditer(cmd):
        t = m.group(0)
        if t in _CTL_OPS:
            flush()
            op = t
        elif t == "(":
            # the last word so far (plain runs never follow each other, so it ends in the last token that is not blank)
            last = next((c for c in reversed(cur) if not c.isspace()), "")
            word = last.split()[-1] if last and last[0] not in "'\"\\" else last
            if inword or (word and word not in _GROUP_AFTER) or (word and not cur[-1][-1:].isspace()):
                inword += 1
                cur.append(t)
            else:
                enter += 1
        elif t == ")":
            if inword:
                inword -= 1
                cur.append(t)
                continue
            flush()
            if parts:
                parts[-1].leave += 1
        else:
            cur.append(t)
    flush()
    return parts


# command substitutions $(...) / `...` and process substitutions <(...) / >(...): cut out of the command they sit in and checked
# as commands of their own (they run wherever they appear: in an assignment, in double quotes, as an argument)
_SUB_FMT = "__sub{}__"
_SUB_RE = re.compile(r"__sub(\d+)__")
_SUB_SPECIAL = re.compile(r"""[\\"'`#()$]""")
_SUB_TOP = re.compile(r"""[\\"'`$<>]""")
_BACKQUOTED = re.compile(r"(?:[^`\\]|\\.)*+(?:\\\Z)?", re.S)
_CAT_HEREDOC = re.compile(r"\s*+cat\s++<<-?[ \t]*+(['\"])[A-Za-z_][\w-]*+\1\s*+\Z")   # $(cat <<'EOF' ...) after its body is cut
MAX_SUBS = 300                  # substitutions in one text: more is not a command anyone writes (the coarse check decides)
PATH_MAX = 4096                 # longest directory path a `cd` is followed to (no real directory has a longer one)


def _sub_end(s: str, i: int) -> tuple[int, int]:
    """(end of the body, end of the substitution) for the $( / <( / >( whose body starts at i: the `)` that closes it, past
    quotes, backquotes, nested substitutions, parentheses and comments; (len, len) when it never closes."""
    n, start = len(s), i
    stack = ["("]                       # "(" a substitution or parenthesis, '"' a double-quoted string, "`" backquotes
    while True:
        m = _SUB_SPECIAL.search(s, i)
        if not m:
            return n, n
        i, c, top = m.start(), m.group(0), stack[-1]
        if c == "\\":
            i += 2
            continue
        if top == '"':
            if c == '"':
                stack.pop()
            elif c == "$" and s.startswith("$(", i):
                stack.append("(")
                i += 1
            elif c == "`":
                stack.append("`")
        elif top == "`":
            if c == "`":
                stack.pop()
        elif c == "'":
            j = s.find("'", i + 1)
            if j < 0:
                return n, n
            i = j
        elif c == "#" and (i == start or s[i - 1] in " \t\n;&|("):
            j = s.find("\n", i)
            if j < 0:
                return n, n
            i = j - 1
        elif c in '"`(':
            stack.append(c)
        elif c == ")":
            stack.pop()
            if not stack:
                return i, i + 1
        i += 1


def _cut_subst(text: str) -> tuple[str, list[tuple[str, bool]]]:
    """(text with each top-level substitution outside single quotes replaced by one placeholder word __subN__, [(body N, does it
    run)]). A body runs, except `$(cat <<'EOF' ...)` with its heredoc cut out (a quoted heredoc only prints text: a commit message,
    a PR body). Nested substitutions stay in their body until it is checked. Linear."""
    if "$(" not in text and "`" not in text and "<(" not in text and ">(" not in text:
        return text, []
    if text.count("$(") + text.count("`") + text.count("<(") + text.count(">(") > 2 * MAX_SUBS:
        raise _TooSlow
    out: list[str] = []
    subs: list[tuple[str, bool]] = []
    n, i, pos, dq = len(text), 0, 0, False
    while True:
        m = _SUB_TOP.search(text, i)
        if not m:
            break
        i, c = m.start(), m.group(0)
        if c == "\\":
            i += 2
            continue
        if c == "'" and not dq:
            j = text.find("'", i + 1)
            i = n if j < 0 else j + 1
            continue
        if c == '"':
            dq = not dq
            i += 1
            continue
        if c == "`":
            j = _BACKQUOTED.match(text, i + 1).end()
            body, end = re.sub(r"\\([\\`$])", r"\1", text[i + 1:j]), min(j + 1, n)
        elif text.startswith("(", i + 1) and (c == "$" or not dq):
            be, end = _sub_end(text, i + 2)
            body = text[i + 2:be]
        else:
            i += 1
            continue
        out += [text[pos:i], _SUB_FMT.format(len(subs))]
        subs.append((body, not (c == "$" and _CAT_HEREDOC.match(body))))
        pos = i = end
        if len(subs) > MAX_SUBS:
            raise _TooSlow
    out.append(text[pos:])
    return "".join(out), subs


def _restore(text: str, subs: list[tuple[str, bool]]) -> str:
    """The text with its placeholders put back as $(body): for the checks that read the command as text."""
    if not subs or "__sub" not in text:
        return text
    out = _SUB_RE.sub(lambda m: f"$({subs[int(m.group(1))][0]})" if int(m.group(1)) < len(subs) else m.group(0), text, count=500)
    return out if len(out) <= MAX_TEXT else text


def _sub_bodies(text: str, subs: list[tuple[str, bool]], done: set[int]) -> list[str]:
    """The bodies that run of the placeholders in this text not handled yet (marked handled)."""
    out = []
    for m in _SUB_RE.finditer(text):
        k = int(m.group(1))
        if k < len(subs) and k not in done:
            done.add(k)
            if subs[k][1] and subs[k][0].strip():
                out.append(subs[k][0])
    return out


class CwdTrack:
    """The directory the rest of a command line runs in: `cd DIR` / `pushd DIR` move it until the subshell they are in ends. Kept
    as a flat string beside its Path, so a long chain of `cd x` stays linear; a path no directory could have is not followed."""

    def __init__(self, cwd: Path | str) -> None:
        self.path, self.s = Path(cwd), os.fspath(cwd)
        self.stack: list[tuple[Path, str]] = []

    def enter(self, n: int) -> None:
        self.stack += [(self.path, self.s)] * n

    def leave(self, n: int) -> None:
        for _ in range(n):
            if self.stack:
                self.path, self.s = self.stack.pop()

    def cd(self, lead: str, args: list[str], must_exist: bool = False) -> bool:
        """Follow `cd DIR` / `pushd DIR` (True when this is one, followed or not)."""
        if lead not in ("cd", "pushd") or len(args) != 1:
            return False
        if "$" not in args[0]:
            s = os.path.join(self.s, os.path.expanduser(args[0]))
            if len(s) <= PATH_MAX and (not must_exist or os.path.isdir(s)):
                self.s, self.path = s, Path(s)
        return True


def cwd_after(cmd: str, cwd: Path | str) -> Path:
    """The working directory a persistent shell is left in after this command (`cd DIR` / `pushd DIR` outside a subshell, to a
    directory that exists). For a session whose requests do not say where they run (the T3 executor)."""
    cur = CwdTrack(cwd)
    try:
        outer, _docs = _split_heredocs(cmd)
        outer, _subs = _cut_subst(outer)
        for p in _split(outer):
            cur.enter(p.enter)
            lead, args, _raw = _unwrap(_words(p.text))
            cur.cd(lead, args, must_exist=True)
            cur.leave(p.leave)
    except (_TooSlow, OSError, ValueError, RecursionError):
        pass
    return cur.path


def _unwrap(toks: list[str]) -> tuple[str, list[str], str]:
    """(command basename, its args, the command token as written) after env assignments, shell keywords and wrappers (sudo, env,
    timeout, xargs, uv run, npx, ...). ("", [], "") for a pure assignment."""
    i, n = 0, len(toks)
    while i < n:
        t = toks[i].lstrip("({")
        base = t.rsplit("/", 1)[-1]
        if not t or _ASSIGN.match(t) or t in _KEYWORDS or toks[i] in _KEYWORDS:
            i += 1
            continue
        if _FUNC_DEF.match(t) or t == "function" or (i + 1 < n and toks[i + 1] in ("()", "(){")):
            i += 1 if _FUNC_DEF.match(t) else 2                      # f() { body; } / f () { ... } / function f { ... }: judge the body
            while i < n and toks[i] in ("()", "{", "(){"):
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
    if lead == "gh":
        return args[:1] != ["api"]
    return lead in _INERT or lead == ""


def _simple_commands(toks: list[str], depth: int = 0, out: list[tuple[str, list[str], str]] | None = None
                     ) -> list[tuple[str, list[str], str]]:
    """(command, args, command as written) for this command, the command a wrapper in it runs (ssh host CMD, docker exec C CMD,
    kubectl exec P -- CMD) and the commands in its quoted arguments (bash -c "...", ssh host "...", eval "...")."""
    out = [] if out is None else out
    lead, args, raw = _unwrap(toks)
    if not lead or len(out) >= 64:
        return out
    out.append((lead, args, raw))
    if lead in _SHELLS or lead in ("source", "."):
        if (f := (_first_file(lead, args) if lead in _SHELLS else args[:1])) and f[0].endswith(".sh"):
            k = args.index(f[0])
            out.append((f[0].rsplit("/", 1)[-1], args[k + 1:], f[0]))
    if depth >= 2:
        return out
    for k, a in enumerate(args[:200]):
        if a.rsplit("/", 1)[-1] in _INNER:
            _simple_commands(args[k:], depth + 1, out)
            break
    for a in args[:200]:
        if len(out) >= 64:
            break
        if (" " in a.strip() or "\n" in a) and len(a) <= MAX_TEXT:
            a, subs = _cut_subst(a)                 # ssh h 'docker exec $(docker ps -q) psql': the remote shell runs both
            for seg in [p.text for p in _split(a)[:16]] + [p.text for b, runs in subs[:8] if runs for p in _split(b)[:8]]:
                _simple_commands(_words(seg), depth + 1, out)
    return out


def _resolve(tok: str, cwd: Path) -> Path:
    p = Path(os.path.expanduser(tok))
    return p if p.is_absolute() else cwd / p


def _read(p: Path, ctx: _Ctx, tok: str = "") -> str | None:
    """A file's text (a heredoc written earlier in the same command counts), or None (missing, not a regular file, > 2 MB, binary,
    or too many files read already)."""
    for k in (str(p), tok):
        if k and k in ctx.written:
            return ctx.written[k]
    ctx.tick()
    if ctx.reads >= MAX_FILES:
        return None
    ctx.reads += 1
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


def _git(args: list[str], cwd: Path, strip: bool = True) -> str | None:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        r = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(cwd), *args], capture_output=True, timeout=5, env=env,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    out = r.stdout.decode("utf-8", "replace")
    return out.strip() if strip else out


def _default_copy(p: Path, ctx: _Ctx) -> tuple[bool, str | None]:
    """(is this file byte-identical to its repository's DEFAULT branch copy, that copy's text when it differs). The default branch is
    origin/HEAD, else origin/main, else origin/master; with none of them, or no copy there (a new file, or one committed only on a
    task branch), there is nothing to compare with: (False, None)."""
    try:
        if not p.is_file() or p.is_symlink():
            return False, None
    except OSError:
        return False, None
    d = p.parent
    key = str(d)
    if key not in ctx.branch_cache:
        top = _git(["rev-parse", "--show-toplevel"], d)
        ref = None
        if top is not None:
            if top in ctx.branch_cache:
                ref = ctx.branch_cache[top]
            else:
                ref = next((r for r in ("origin/HEAD", "origin/main", "origin/master")
                            if _git(["rev-parse", "--verify", "--quiet", f"{r}^{{commit}}"], d)), None)
                ctx.branch_cache[top] = ref
        ctx.branch_cache[key] = ref
    ref = ctx.branch_cache[key]
    if not ref:
        return False, None
    want = _git(["rev-parse", "--verify", "--quiet", f"{ref}:./{p.name}"], d)
    if not want:
        return False, None
    if want == _git(["hash-object", "--", p.name], d):
        return True, None
    return False, _git(["cat-file", "blob", want], d, strip=False)


def _first_file(lead: str, args: list[str]) -> list[str]:
    """The script file an interpreter runs (none for -c / -e / -m / stdin)."""
    stop = {"-c", "-m", "-", "-e", "-E", "--eval", "-p", "--print", "<"} | ({"-r"} if lead == "php" else set())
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


def _py_module(args: list[str], cwd: Path) -> list[str]:
    """`python -m pkg.mod`: the module's file under the working directory (pkg/mod.py or pkg/mod/__main__.py)."""
    if "-m" not in args:
        return []
    k = args.index("-m")
    if k + 1 >= len(args) or not re.fullmatch(r"[\w.]+", args[k + 1]):
        return []
    rel = args[k + 1].replace(".", "/")
    for base in ("", "src/"):
        for cand in (f"{base}{rel}.py", f"{base}{rel}/__main__.py"):
            if (cwd / cand).is_file():
                return [cand]
    return []


def _script_files(lead: str, args: list[str], raw: str, cwd: Path, written: dict[str, str] | None = None) -> list[tuple[str, str]]:
    """Files a simple command executes: (path as written, "code" | "shell" | "auto")."""
    if _PY.match(lead):
        return [(f, "code") for f in _first_file(lead, args) + _py_module(args, cwd)]
    if lead in _INTERPRETERS:
        a = args[1:] if lead in ("bun", "deno") and args[:1] == ["run"] else args
        return [(f, "code") for f in _first_file(lead, a)]
    if lead == "go" and args[:1] == ["run"]:
        files = [a for a in args[1:] if a.endswith(".go")]
        if not files:
            d = next((a for a in args[1:] if not a.startswith("-")), None)
            if d is not None and "$" not in d:
                dp = _resolve(d, cwd)
                try:
                    files = [str(f) for f in sorted(dp.glob("*.go"))[:20] if not f.name.endswith("_test.go")]
                except OSError:
                    files = []
                files += [k for k in (written or {}) if k.endswith(".go") and not k.endswith("_test.go") and Path(k).is_absolute()
                          and Path(k).parent == dp and k not in files]
        return [(f, "code") for f in files]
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
    for t in toks[:400]:                            # look one level into quoted remote commands (ssh host "psql -f /tmp/x.sql")
        flat.append(t)
        if " " in t.strip() and len(t) <= MAX_TEXT:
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


def _stdin_files(toks: list[str]) -> list[str]:
    out = []
    for k, t in enumerate(toks):
        if t == "<" and k + 1 < len(toks):
            out.append(toks[k + 1])
        elif t.startswith("<") and not t.startswith("<<") and len(t) > 1:
            out.append(t[1:])
    return [f for f in out if "$" not in f and "`" not in f]


def _strip_shell_comments(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


@dataclass
class _Doc:
    header: str                    # the command line that opened the heredoc
    body: str
    targets: list[str] = field(default_factory=list)   # files the body is written to (cat > F <<EOF, tee F <<EOF)
    quoted: bool = True            # <<'EOF': the body is literal text (unquoted, its $(...) and `...` run)


def _split_heredocs(cmd: str) -> tuple[str, list[_Doc]]:
    """(the command with heredoc bodies cut out, the heredocs)."""
    docs: list[_Doc] = []
    out: list[str] = []
    pos = 0
    for h in find_heredocs(cmd):
        ls = cmd.rfind("\n", 0, h.start) + 1
        header = cmd[ls:h.body_start - 1]
        tg = [t for t in _REDIRECT_TARGET.findall(header) + _TEE_TARGET.findall(header) if t not in ("/dev/null", "&1", "&2")]
        docs.append(_Doc(header, cmd[h.body_start:h.body_end], tg, h.quoted))
        out.append(cmd[pos:h.body_start])
        pos = h.end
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
    op: str                        # the control operator before it ("|" = it reads the previous segment's output)
    assigns: tuple[str, ...] = ()  # names a pure assignment / export / declare segment sets
    cmds: list[tuple[str, list[str], str]] = field(default_factory=list)


_SUBST = re.compile(r"\$\((?!\s*cat\s+<<)|`")      # runs code even inside a reader or an assignment ($(cat <<'EOF' is only text)
_VAR_REF = re.compile(r"\$\{?([A-Za-z_]\w*)")


def _after_funcdef(toks: list[str]) -> list[str]:
    """The tokens after a leading function definition head (`f() {`, `f () {`, `function f {`) and group braces."""
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        if t in ("{", "()", "(){") or _FUNC_DEF.match(t):
            i += 1
        elif t == "function" and i + 1 < n or i + 1 < n and toks[i + 1] in ("()", "(){"):
            i += 2
        else:
            break
    return toks[i:]


def _assigned(toks: list[str]) -> list[tuple[str, str]]:
    """NAME=VALUE pairs of a segment that only sets variables (`A=1 B=2`, `export Q='...'`, `local x=...`, also as the first
    command of a function body: `f() { local Q='...'`)."""
    toks = _after_funcdef(toks)
    if toks and toks[0] in _DECLARE:
        toks = [t for t in toks[1:] if not t.startswith("-")]
    if not toks or not all(_ASSIGN.match(t) for t in toks):
        return []
    return [tuple(_ASSIGN_TOK.match(t).groups()) for t in toks]  # type: ignore[misc]


def _segments(text: str, cwd: Path) -> list[_Seg]:
    """The simple commands of a command line (_split), each with the directory it runs in: `cd DIR` / `pushd DIR` move the rest of
    the line, until the subshell they are in ends."""
    out: list[_Seg] = []
    cur = CwdTrack(cwd)
    for p in _split(re.sub(r"\d?>&\d|&>", " ", text)):
        cur.enter(p.enter)
        s = p.text
        toks = _words(s)
        lead, args, raw = _unwrap(toks)
        cur.cd(lead, args)
        names = tuple(n for n, _ in _assigned(toks))
        active = not _inert(lead, args) or bool(_SUBST.search(s))
        seg = _Seg(s, toks, lead, args, raw, cur.path, active, p.op, names)
        if active:
            seg.cmds = _simple_commands(toks)
        out.append(seg)
        cur.leave(p.leave)
    return out


def _expand(text: str) -> tuple[str, set[str]]:
    """Substitute variables set earlier in the same command (`PSQL="docker exec -i pg psql"; $PSQL -c "..."`,
    `export Q='DELETE ...'; psql -c "$Q"`), and the names that active commands use."""
    vals: dict[str, str] = {}
    used: set[str] = set()
    for s in (p.text for p in _split(text)):
        toks = _words(s)
        pairs = _assigned(toks)
        for n, v in pairs:
            vals[n] = v
        if not pairs:
            lead, args, _ = _unwrap(toks)
            if not _inert(lead, args) or _SUBST.search(s):
                used.update(_VAR_REF.findall(s))
    if not vals or not (used & set(vals)):
        return text, used
    names = "|".join(map(re.escape, sorted(vals, key=len, reverse=True)))
    rx = re.compile(r"\$(?:\{(" + names + r")\}|(" + names + r")(?!\w))")
    out = rx.sub(lambda m: vals[m.group(1) or m.group(2)], text, count=500)
    return (out if len(out) <= MAX_TEXT else text), used


# ───────────── the checks ─────────────

def _client_input(path: str, content: str, fams: dict[str, str], cwd: Path, depth: int, ctx: _Ctx) -> str | None:
    """A file fed to a data client: destructive content alone is enough (psql \\i includes are followed)."""
    label = next(iter(fams.values()))
    if len(content) > MAX_TEXT:
        r = _coarse(content, assume_store=True)
        return f"{r} in {path} (fed to {label})" if r else None
    if r := _store_text(content, fams, redis_lines=True):
        return f"{r} in {path} (fed to {label})"
    if depth < MAX_DEPTH:
        for inc in _INCLUDE_RE.findall(content)[:20]:
            p = _resolve(inc, cwd)
            if (sub := _read(p, ctx)) is not None and (r := _client_input(inc, sub, fams, cwd, depth + 1, ctx)):
                return r
    return None


def _file_kind(p: Path, content: str, kind: str) -> tuple[str, bool]:
    """("sql" | "code" | "shell", is it Python) for a file that is run; kind "auto" is decided from its suffix and #! line."""
    first = content.split("\n", 1)[0]
    if kind == "auto":
        if p.suffix.lower() in _DATA_EXT:
            kind = "sql"
        elif p.suffix in _CODE_EXT or (first.startswith("#!") and re.search(r"python|node|ruby|perl|php|deno|bun|tsx|ts-node", first)):
            kind = "code"
        else:
            kind = "shell"
    return kind, kind == "code" and (p.suffix == ".py" or (not p.suffix and first.startswith("#!") and "python" in first))


# what makes a finding in code more than local: a dev host, deploy-scripts' way in, the dev / postgres roles, ssh, a client or URL
# pointed at a host that is not local (such code is judged even when it is the default branch's own)
_NONLOCAL = re.compile(
    r"(?<![\w.-])(?:pgsql-dev|api-dev-jsmon|api-org-jsmon)(?![\w-])|(?<![\w.-])(?:db|redis)\.sh(?![\w.-])|"
    r"(?:\bssh\s++(?:-\S++\s++)*+|@|\bhost(?:name)?\s*+[=:]\s*+['\"]?|(?<![\w-])-h\s*+)redis(?![\w.-])|"
    r"postgres(?:ql)?(?:\+\w+)?://(?:dev|postgres)[:@]|\buser(?:name)?\s*+[=:]\s*+['\"](?:dev|postgres)['\"]|"
    r"(?<![\w-])-U\s*+['\"]?(?:dev|postgres)\b|\bPGUSER\s*+=\s*+['\"]?(?:dev|postgres)\b|\bssh\s", re.I)
_SPAN_URL = re.compile(r"\b(?:postgres(?:ql)?|pgsql|mysql|mariadb|redis|rediss|valkey|mongodb(?:\+srv)?|clickhouse|https?)(?:\+\w+)?://"
                       r"(?:[^@/\s'\"]*+@)?(\[[^\]]*+\]|[^:/\s'\"?#,]*+)", re.I)
_SPAN_HOST = re.compile(r"\bhost(?:name)?\s*+[=:]\s*+['\"]([^'\"\s]{1,200})['\"]|(?<![\w-])(?:-h|--host)[=\s]\s*+['\"]?([\w.:\[\]-]{1,200})",
                        re.I)
_LOCAL_NAMES = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0", "ip6-localhost", "", ":memory:"})
_DEV_ALIASES = frozenset({"pgsql-dev", "redis", "api-dev-jsmon", "api-org-jsmon"})


def _local_host(h: str) -> bool:
    """localhost, a socket or file path, or a one-label name (a docker compose service) that is not a dev host's ssh alias."""
    h = h.strip().strip("[]").lower()
    return h in _LOCAL_NAMES or h.startswith(("/", ".")) or ("." not in h and ":" not in h and h not in _DEV_ALIASES)


def _not_local(content: str, span: str, py: bool, cwd: Path, depth: int, ctx: _Ctx) -> str | None:
    """What makes a finding in code more than local (None: local only, such as an SQLite test's DELETE): its own lines name a dev
    host, deploy-scripts' db.sh / redis.sh, the dev / postgres role, ssh, or a URL / host that is not local; or the file runs a
    command or opens a connection that reaches the dev stores (dataaccess). Without a syntax tree the whole file counts."""
    for text in (span,) if py else (span, content):
        if m := _NONLOCAL.search(text):
            return m.group(0)
        for m in _SPAN_URL.finditer(text):
            if not _local_host(m.group(1)):
                return m.group(0)
        for m in _SPAN_HOST.finditer(text):
            if not _local_host(m.group(1) or m.group(2)):
                return m.group(0)
    from friday.safety import dataaccess          # it builds on this module
    hit = dataaccess._code(content, cwd, depth + 1, ctx, py)
    return hit[1] if hit else None


def _run_file(f: str, kind: str, cwd: Path, depth: int, ctx: _Ctx, how: str) -> str | None:
    """A file that is executed (or copied somewhere to be executed). Shell scripts and SQL files are always judged whole. A code file
    (Python, JS, ...) byte-identical to its repo's default branch copy is the repo's own reviewed code and is not judged when its
    finding is local only (friday's own SQLite tests); in one that differs from it, only what the file adds counts. A finding that
    names a dev host, the dev / postgres role, a remote client or deploy-scripts' db.sh / redis.sh is judged anyway (the incident
    was a committed smoke test). deploy-scripts' db.sh / redis.sh are not judged at all (what they are given is)."""
    if "$" in f or "`" in f:
        return None
    p = _resolve(f, cwd)
    if sanctioned_script(p, ctx.dirs):
        return None
    mine = f in ctx.written or str(p) in ctx.written
    if not mine and _third_party(p):
        return None
    if (content := _read(p, ctx, f)) is None:
        return None
    kind, py = _file_kind(p, content, kind)

    def judge(baseline: set[str] | None) -> str | None:
        if kind == "sql":
            return _store_text(content[:MAX_TEXT], ANY, redis_lines=True)
        if kind == "code":
            return _py_code(content, cwd, depth + 1, ctx, baseline) if py else _code(content, cwd, depth + 1, ctx, baseline)
        return _command(_strip_shell_comments(content), cwd, depth + 1, ctx)

    r = judge(None)
    if r and not mine and kind == "code":
        span = ctx.span
        same, base = _default_copy(p, ctx)
        if (same or base is not None) and _not_local(content, span, py, cwd, depth, ctx) is None:
            if same:
                return None
            r = judge({ln.strip() for ln in base.split("\n")})   # type: ignore[union-attr]
    return f"{r} (in {f}, {how})" if r else None


_CODE_OPTS = {   # interpreter -> (options whose value is code, options that take a value, letter ending combined flags such as -Bc / -ne)
    "py": (frozenset({"-c"}), frozenset({"-W", "-X"}), "c"),
    "node": (frozenset({"-e", "--eval", "-p", "--print"}), frozenset({"-r", "--require", "--import", "--loader", "--experimental-loader",
                                                                        "--env-file", "--input-type", "-C", "--conditions"}), "e"),
    "ruby": (frozenset({"-e"}), frozenset({"-I", "-r", "-C", "-E", "-F"}), "e"),
    "perl": (frozenset({"-e", "-E"}), frozenset(), "eE"),
    "php": (frozenset({"-r"}), frozenset({"-c", "-d", "-z"}), ""),
}


def _inline_code(lead: str, args: list[str]) -> str:
    """The code of `python -c CODE`, `node -e CODE`, `ruby -e CODE`, `perl -e CODE`, `php -r CODE`, `rails runner CODE`: options
    before the script only (`python manage.py dbshell -- -c ...` passes -c to the script)."""
    key = "py" if _PY.match(lead) else "node" if lead in ("node", "nodejs", "bun", "deno") else lead
    out: list[str] = []
    if key in _CODE_OPTS:
        flags, takes, combo = _CODE_OPTS[key]
        k = 0
        while k < len(args):
            a = args[k]
            if a in flags or (combo and not a.startswith("--") and a not in takes and re.fullmatch(rf"-[A-Za-z]*[{combo}]", a)):
                if k + 1 < len(args):
                    out.append(args[k + 1])
                if key == "py":
                    break                                    # python: -c ends its options
                k += 2
                continue
            if a in ("--", "-", "-m") or not a.startswith("-"):
                break
            k += 2 if a in takes else 1
    if lead == "deno" and args[:1] == ["eval"] and len(args) > 1:
        out.append(args[1])
    if lead in ("rails",) and args[:1] in (["runner"], ["r"]) and len(args) > 1:
        out.append(args[1])
    if lead == "manage.py" and args[:1] == ["shell"]:
        out += [args[k + 1] for k, a in enumerate(args[:-1]) if a in ("-c", "--command")]
    return "\n".join(out)


# inline code that can reach nothing but its own output (perl -pi -e 's/DELETE FROM a/DELETE FROM b/' x.sql, node -e "console.log(...)")
_REACHES_OUT = re.compile(r"\b(?:require|import|exec\w*|spawn\w*|system|popen|fetch|https?|net|socket|child_process|process|eval|"
                          r"Function|Deno|Bun|qx|DBI|PG|Mysql2|Sequel|Redis|Mongo\w*|connect|open|IO|File|Net|URI|curl\w*)\b|`|\$\(")


def _inline_check(lead: str, args: list[str], code: str, cwd: Path, depth: int, ctx: _Ctx) -> str | None:
    """Inline code: Python through its syntax tree (a script that edits SQL text in a file is not a data operation); perl / ruby /
    node code that loads nothing, runs nothing and opens nothing only prints or edits text; anything else gets the text check."""
    if _PY.match(lead):
        return _py_code(code, cwd, depth + 1, ctx)
    if lead in ("perl", "ruby", "node", "nodejs", "bun", "deno") and not _REACHES_OUT.search(code) and not any(
            a.startswith(("-M", "-m", "-r", "--require", "--import")) for a in args):
        return None
    return _code(code, cwd, depth + 1, ctx)


def _piped_text(segs: list[_Seg], i: int, cwd: Path, ctx: _Ctx) -> tuple[str, list[str]]:
    """What segment i reads on stdin from the segments piped into it: (echo/printf text, files cat'ed)."""
    text: list[str] = []
    files: list[str] = []
    j = i
    while j > 0 and segs[j].op == "|":
        j -= 1
        s = segs[j]
        if s.lead in ("echo", "printf"):
            text.append(" ".join(a for a in s.args if not (s.lead == "echo" and a in ("-e", "-n", "-ne", "-en"))))
        elif s.lead in ("cat", "bat"):
            files += [a for a in s.args if not a.startswith("-") and "$" not in a]
    return "\n".join(text), files


def _redis_commands(segs: list[_Seg], cwd: Path, ctx: _Ctx) -> str | None:
    """Redis deletes and pops in command position: redis-cli's verb, the lines it reads on stdin, `redis.sh <target> VERB`."""
    for i, s in enumerate(segs):
        if not s.active:
            continue
        for lead, args, _raw in s.cmds:
            if lead in _REDIS_CLIENTS:
                k, verb = 0, None
                while k < len(args):
                    a = args[k]
                    if a == "--eval":
                        if k + 1 < len(args) and (c := _read(_resolve(args[k + 1], s.cwd), ctx, args[k + 1])) is not None \
                                and (r := _redis_lines(c)):
                            return f"{r} in {args[k + 1]} (redis-cli --eval)"
                        break
                    if a.startswith("-") and len(a) > 1:
                        k += 2 if a in _REDIS_VALUE_OPTS else 1
                        continue
                    verb = a
                    break
                if verb is not None:
                    if r := _redis_bad(verb, args[k + 1:]):
                        return f"Redis {r} via {lead}"
                    continue
                text, files = _piped_text(segs, i, cwd, ctx)     # no verb: commands come on stdin (--pipe, a pipe, < F)
                if r := _redis_lines(text):
                    return f"{r} piped into {lead}"
                for f in files + _stdin_files(s.toks):
                    if (c := _read(_resolve(f, s.cwd), ctx, f)) is not None and (r := _redis_lines(c)):
                        return f"{r} in {f} (fed to {lead})"
            elif lead.endswith(".sh") and REDIS in _helper_family(lead):
                k = 0 if args[:1] and args[0].upper() in _REDIS_KNOWN else 1
                while k < len(args) and args[k].startswith("-") and len(args[k]) > 1:   # redis.sh T --raw -n 2 del k: redis-cli's options
                    k += 2 if args[k] in _REDIS_VALUE_OPTS else 1
                if len(args) > k and (r := _redis_bad(args[k], args[k + 1:])):
                    return f"Redis {r} via {lead}"
    return None


_COLLECTION_OPTS = frozenset({"--folder", "-i"})


def _collection(lead: str, args: list[str], cwd: Path, ctx: _Ctx) -> str | None:
    """`newman run F` / `postman collection run F`: a local Postman collection (JSON) with a DELETE request in what is run (the
    --folder / -i items when given). A collection named by id is fetched from Postman's cloud and cannot be read here."""
    if lead == "newman" and args[:1] == ["run"]:
        rest = args[1:]
    elif lead == "postman" and args[:2] == ["collection", "run"]:
        rest = args[2:]
    else:
        return None
    pick = {rest[k + 1] for k, a in enumerate(rest[:-1]) if a in _COLLECTION_OPTS} | {
        a.split("=", 1)[1] for a in rest if a.startswith("--folder=")}
    for f in rest[:40]:
        if f.startswith("-") or "$" in f or "`" in f or not f.lower().endswith(".json"):
            continue
        if (text := _read(_resolve(f, cwd), ctx, f)) is None:
            continue
        try:
            doc = json.loads(text)
        except ValueError:
            doc = None
        if doc is None and re.search(r'"method"\s*:\s*"DELETE"', text, re.I) or doc is not None and _requests_delete(doc, pick):
            return f"HTTP DELETE request in {f} (run with {lead})"
    return None


def _requests_delete(doc: object, pick: set[str]) -> bool:
    """Does this collection (or its items named / with ids in pick) hold a request with method DELETE?"""
    stack: list[tuple[object, bool]] = [(doc, not pick)]
    seen = 0
    while stack and seen < 200_000:
        v, on = stack.pop()
        seen += 1
        if isinstance(v, dict):
            on = on or (isinstance(v.get("name"), str) and v["name"] in pick) or (isinstance(v.get("id"), str) and v["id"] in pick)
            for k, x in v.items():
                if on and isinstance(k, str) and k.lower() == "method" and isinstance(x, str) and x.strip().upper() == "DELETE":
                    return True
                if isinstance(x, (dict, list)):
                    stack.append((x, on))
        elif isinstance(v, list):
            stack += [(x, on) for x in v[:10_000] if isinstance(x, (dict, list))]
    return False


def _cat_files(body: str) -> list[str]:
    """The files of `$(cat F)` / `$(< F)`: what such a substitution hands to the command it sits in."""
    b = body.strip()
    if b.startswith("<") and not b.startswith("<<"):
        return _words(b[1:])[:1]
    w = _words(b)
    return [a for a in w[1:6] if not a.startswith("-")] if w[:1] in (["cat"], ["bat"]) else []


def _command(cmd: str, cwd: Path, depth: int, ctx: _Ctx) -> str | None:
    if depth > MAX_DEPTH or not cmd.strip():
        return None
    ctx.tick()
    if len(cmd) > MAX_TEXT:
        return _coarse(cmd)
    outer, docs = _split_heredocs(cmd)
    outer, subs = _cut_subst(outer)
    for d in docs:                                   # `cat > F <<EOF ... EOF; python3 F` in one command: F does not exist yet
        for t in d.targets:
            ctx.written.setdefault(str(_resolve(t, cwd)), d.body)
            ctx.written.setdefault(t, d.body)
    outer, used = _expand(outer)
    segs = _segments(outer, cwd)
    active = [s for s in segs if s.active]
    # 0. command substitutions run where they appear (`X=$(curl -X DELETE ...)`, `echo "$(psql -f x.sql)"`, `$(python3 x.py)`),
    #    and so do those in an unquoted heredoc's body
    if subs or any(not d.quoted for d in docs):
        done: set[int] = set()
        bodies = [(b, s.cwd) for s in segs for b in _sub_bodies(s.text, subs, done)]
        bodies += [(b, cwd) for k, (b, runs) in enumerate(subs) if runs and k not in done and b.strip()]
        bodies += [(b, cwd) for d in docs if not d.quoted for b, runs in _cut_subst(d.body)[1] if runs]
        for b, where in bodies:
            if r := (_command(b, where, depth + 1, ctx) if depth < MAX_DEPTH else _coarse(b)):
                return r
    full = (lambda t: _restore(t, subs)) if subs else (lambda t: t)    # the text checks read substitutions in place
    # 1. HTTP deletes, data-store CLI deletes, Postman collections
    for s in active:
        ctx.tick()
        if "_delete_by_query" in full(s.text):
            return "Elasticsearch _delete_by_query"
        for lead, args, _raw in s.cmds:
            if r := _outright(lead, args):
                return r
            if lead in ("newman", "postman") and (r := _collection(lead, args, s.cwd, ctx)):
                return r
    # 2. heredoc bodies the command runs: statements for a client, code for an interpreter, commands for a shell or ssh
    for d in docs:
        hsegs = [s for s in _segments(d.header, cwd) if s.active]
        if not hsegs:
            continue                                 # cat > file / git commit -F - / gh ... --body-file -: the body is data
        htext = "\n".join(s.text for s in hsegs)
        hf = _families(htext)
        if hf and (r := _store_text(d.body, hf, redis_lines=REDIS in hf)):
            return f"{r} fed to {next(iter(hf.values()))} (heredoc)"
        if _INTERP_WORD.search(htext):
            hs = next((s for s in hsegs if "<<" in s.text), hsegs[-1])
            py = any(_PY.match(lead) for lead, _a, _r in hs.cmds) and not any(lead in _INTERPRETERS for lead, _a, _r in hs.cmds)
            if r := (_py_code if py else _code)(d.body, cwd, depth + 1, ctx):
                return f"{r} (heredoc code)"
            if py and _APP_SHELL.search(htext) and (r := _code(d.body, cwd, depth + 1, ctx)):
                return f"{r} (heredoc code)"
        elif not hf and (r := _command(d.body, cwd, depth + 1, ctx)):
            return r
    # 3. a data client anywhere in the command: a destructive SQL / Mongo statement anywhere in what it is fed is enough
    setters = [s for s in segs if set(s.assigns) & used]
    fams = _families("\n".join(full(s.text) for s in active + setters))
    if fams:
        fed = [full(s.text) for s in segs if s.active or s.lead in _FEEDERS] + [full(s.text) for s in setters]
        fed += [d.body for d in docs if any(s.active or s.lead in _FEEDERS for s in _segments(d.header, cwd))]
        if r := _store_text("\n".join(fed), fams):
            return f"{r} via {next(iter(fams.values()))}"
    # Redis verbs count in command position only
    if r := _redis_commands(segs, cwd, ctx):
        return r
    # 4. inline code (python -c, node -e, ssh host "python3 -c ...")
    for s in active:
        for lead, args, _raw in s.cmds:
            if (code := _inline_code(lead, args)) and (r := _inline_check(lead, args, code, s.cwd, depth, ctx)):
                return r
    # 5. files: fed to a client, piped into a shell, copied to a host, or run as a script
    seen: set[tuple[str, str]] = set()
    for i, s in enumerate(segs):
        ctx.tick()
        sf = _families(s.text) if s.active else {}
        cands = _client_files(s.toks, sf) if sf else []
        if sf and subs:                                  # psql -c "$(cat x.sql)", psql -c "$(< x.sql)", Q=$(cat x.sql); psql -c "$Q"
            cands += [f for m in _SUB_RE.finditer(s.text) if int(m.group(1)) < len(subs) for f in _cat_files(subs[int(m.group(1))][0])]
        if fams and not s.active and s.lead in ("cat", "bat"):
            cands += [a for a in s.args if not a.startswith("-")]
        elif fams:
            cands += [t for t in s.toks if t.lower().endswith(_DATA_EXT) and "$" not in t]
        if fams:
            cands += _PSQL_INCLUDE.findall(s.text)          # psql -c '\i /tmp/x/clean.sql'
        if s.active:
            for lead, args, _raw in s.cmds:
                if lead == "curl":                           # curl --data-binary @q.sql http://clickhouse:8123/
                    cands += [a[1:] for a in args if a.startswith("@") and len(a) > 1]
        for f in dict.fromkeys(cands):
            if ("client", f) in seen:
                continue
            seen.add(("client", f))
            p = _resolve(f, s.cwd)
            if (content := _read(p, ctx, f)) is not None and (r := _client_input(f, content, sf or fams or {SQL: "curl"}, s.cwd, depth, ctx)):
                return r
        if not s.active:
            continue
        runs: list[tuple[str, str, str]] = []
        for lead, args, raw in s.cmds:
            # a script read on stdin by a shell, ssh, docker/podman exec or kubectl exec (`ssh h 'bash -s' < x.sh`, `cat x.sh | bash`)
            if lead in _SHELLS or lead == "ssh" or (lead in ("docker", "podman") and "exec" in args[:3]) or (
                    lead == "kubectl" and "exec" in args):
                kind = "code" if any(_INTERP_WORD.search(a) for a in args[:40]) else "shell"
                piped = _piped_text(segs, i, cwd, ctx)[1] if s.op == "|" else []
                runs += [(f, kind, f"fed to {lead}") for f in _stdin_files(args) + piped]
            # a file copied to a host or a container (it is about to be run there)
            if lead in ("scp", "rsync") or (lead in ("docker", "podman", "kubectl") and args[:1] == ["cp"]):
                pos, k, rest = [], 0, args[1:] if args[:1] == ["cp"] else args
                while k < len(rest):
                    if rest[k].startswith("-"):
                        k += 2 if rest[k] in ("-i", "-P", "-o", "-F", "-J", "-l", "-S", "-c", "-e", "-n", "--namespace", "--rsh") else 1
                        continue
                    pos.append(rest[k])
                    k += 1
                runs += [(f, "auto", f"copied with {lead}") for f in pos[:-1] if ":" not in f]
            runs += [(f, kind, f"run with {lead or raw}") for f, kind in _script_files(lead, args, raw, s.cwd, ctx.written)]
        for f, kind, how in runs:
            if ("run", f) in seen:
                continue
            seen.add(("run", f))
            if r := _run_file(f, kind, s.cwd, depth, ctx, how):
                return r
    return None


# ───────────── the coarse check (long input, an internal error, the time budget) ─────────────

_COARSE_KW = re.compile(
    r"\bdelete\b[\s\S]{0,40}?\bfrom\b|\btruncate\b|\bdrop\s+(?:table|database|schema|collection|keyspace)\b|\bflush(?:all|db)\b|"
    r"(?<![\w.:-])(?:del|unlink|lrem|ltrim|hdel|srem|zrem\w*|xdel|xtrim|getdel|lpop|rpop|spop|blpop|brpop|zpopmin|zpopmax|lmove|"
    r"rpoplpush)(?![\w.:-])|deletemany|deleteone|dropdatabase|\.destroy\s*\(", re.I)
_COARSE_HTTP = re.compile(r"(?:(?<![^\s'\"])-X\s*+|--request[=\s]\s*+|--method[=\s]\s*+|method['\"]?\s*+[:=]\s*+)['\"]?DELETE\b|"
                          r"\b(?:requests|httpx|axios)\.delete\s*\(", re.I)


def _coarse(text: str, assume_store: bool = False) -> str | None:
    """Linear keyword check: a data client (or driver, URL, env var, data-module import) and a destructive keyword both present,
    or an HTTP DELETE."""
    if _COARSE_HTTP.search(text):
        return "HTTP DELETE (coarse check)"
    fams = _families(text)
    label = next(iter(fams.values()), None) or _data_import(text) or ("a data client" if assume_store else None)
    if label and (m := _COARSE_KW.search(text)):
        return f"{' '.join(m.group(0).split())[:40]} with {label} (coarse check)"
    return None


# ───────────── MCP tools ─────────────

# MCP servers that look like a database / data store, and tool names that delete
_STORE_WORDS = frozenset({"pg", "db", "sql", "neon", "supabase", "planetscale", "jsmon", "turso", "upstash", "valkey", "keydb"})
_STORE_PREFIX = ("postgres", "mysql", "mariadb", "sqlite", "redis", "valkey", "mongo", "clickhouse", "database", "dynamo", "jsmon",
                 "supabase", "planetscale", "cockroach", "cassandra", "bigquery", "snowflake", "elastic", "opensearch", "firestore",
                 "upstash", "turso", "duckdb", "influx", "timescale", "neon")
_MCP_SKIP = ("mcp__contextos__", "mcp__workbot__")
_MCP_VERB = re.compile(r"delete|drop|truncate|purge|flush|remove|wipe|clear|erase|destroy|evict|unlink", re.I)
_REDIS_TOOL_WORDS = frozenset(v.lower() for v in _REDIS_BAD if "." not in v) | {"del", "pop", "rem", "trim"}
_METHOD_KEYS = frozenset({"method", "http_method", "httpmethod", "request_method", "requestmethod"})
# inputs of a Redis MCP tool that hold a command (not a key, field or value): {"command": "DEL k"}, {"args": ["DEL", "k"]}
_COMMAND_KEYS = frozenset({"command", "cmd", "commands", "query", "args", "argv", "raw", "script", "statement", "redis_command"})


def _commands_in(v: object, out: list[str], depth: int = 0) -> None:
    """The command-like inputs of a tool call, a list of words joined into one command."""
    if depth > 6 or len(out) > 200:
        return
    if isinstance(v, list):
        for e in v[:100]:
            _commands_in(e, out, depth + 1)
        return
    if not isinstance(v, dict):
        return
    for k, x in v.items():
        if not (isinstance(k, str) and k.lower() in _COMMAND_KEYS):
            _commands_in(x, out, depth + 1)
        elif isinstance(x, str):
            out.append(x)
        elif isinstance(x, list):
            if x and all(isinstance(e, str) for e in x):
                out.append(" ".join(x))
            for e in x[:100]:
                if isinstance(e, list) and e and all(isinstance(y, str) for y in e):
                    out.append(" ".join(e))
                elif isinstance(e, (dict, list)):
                    _commands_in(e, out, depth + 1)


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


def _http_delete(v: object, depth: int = 0) -> bool:
    """Does this tool input ask for HTTP method DELETE (`{"method": "DELETE"}`, `{"request": {"method": "delete"}}`)?"""
    if depth > 4:
        return False
    if isinstance(v, dict):
        for k, x in v.items():
            if isinstance(k, str) and k.lower() in _METHOD_KEYS and isinstance(x, str) and x.strip().upper() == "DELETE":
                return True
            if isinstance(x, (dict, list)) and _http_delete(x, depth + 1):
                return True
    elif isinstance(v, list):
        return any(_http_delete(x, depth + 1) for x in v[:50])
    return False


def _mcp_name(name: str) -> str | None:
    """mcp__server__tool (server.tool / server/tool from other agents become that too), or None for a non-MCP tool."""
    if name.startswith("mcp__"):
        return name
    m = re.fullmatch(r"([A-Za-z0-9_-]+)[./:]([\w.-]+)", name)
    return f"mcp__{m.group(1)}__{m.group(2)}" if m else None


def _store_server(name: str) -> list[str]:
    """The words of an MCP tool name that say it is a database / data store server."""
    toks = [t.lower() for t in re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", name[5:]) if t]
    return [t for t in toks if t in _STORE_WORDS or t.startswith(_STORE_PREFIX) or t.endswith(("db", "sql"))]


def _mcp(name: str, tin: dict) -> str | None:
    name = _mcp_name(name) or ""
    if not name or name.startswith(_MCP_SKIP):
        return None
    store = _store_server(name)
    if not store:
        return None
    tool = name.split("__")[-1] if name.count("__") >= 2 else name
    if m := _MCP_VERB.search(tool):
        return f"MCP tool {name} ({m.group(0).lower()} on a data store)"
    tool_toks = [t.lower() for t in re.split(r"[^A-Za-z0-9]+|(?<=[a-z0-9])(?=[A-Z])", tool) if t]
    if hit := next((t for t in tool_toks if t in _REDIS_TOOL_WORDS), None):
        return f"MCP tool {name} (Redis {hit.upper()} on a data store)"
    fams = [SQL] + ([REDIS] if any(t.startswith(("redis", "valkey", "upstash", "keydb")) for t in store) else []) + (
        [MONGO] if any(t.startswith("mongo") for t in store) else [])
    vals: list[str] = []
    _strings(tin, vals)
    for v in vals:
        if r := _store_text(v, tuple(f for f in fams if f != REDIS)):
            return f"{r} in the input of MCP tool {name}"
    if REDIS in fams:                                # Redis verbs only in command position of a command input ({"command": "DEL k"})
        cmds: list[str] = []
        _commands_in(tin, cmds)
        for v in cmds:
            if r := _redis_lines(v):
                return f"{r} in the input of MCP tool {name}"
    return None


def deletes_data(tool_name: str, tool_input: dict, cwd: str | None = None, deploy_dir: str | None = None) -> str | None:
    """A short reason when this tool call would delete data from a database or data store (any environment), else None.
    deploy_dir: the deploy-scripts checkout (its db.sh / redis.sh are not read; see deploy_dirs)."""
    if not isinstance(tool_input, dict):
        return None
    name = tool_name if isinstance(tool_name, str) else ""
    cmd = tool_input.get("command")
    try:
        if _http_delete(tool_input):
            return f"HTTP DELETE request through {name or 'a tool'}"
        if isinstance(cmd, str):                     # Bash, Monitor, any tool that runs a shell command
            base = Path(os.path.expanduser(cwd)) if cwd else Path.cwd()
            if r := _command(cmd, base, 0, _Ctx(time.monotonic() + TIME_BUDGET, dirs=deploy_dirs(deploy_dir))):
                return r
        return _mcp(name, tool_input)
    except Exception as e:  # noqa: BLE001  never fail open blindly: fall back to the coarse keyword check
        if not isinstance(e, _TooSlow):
            log.exception("dataguard: check of %s failed; using the coarse keyword check", name)
        try:
            text = cmd if isinstance(cmd, str) else json.dumps(tool_input, default=str)[:MAX_FILE]
            mcp = _mcp_name(name)
            return _coarse(text, assume_store=bool(mcp and not mcp.startswith(_MCP_SKIP) and _store_server(mcp)))
        except Exception:  # noqa: BLE001
            log.exception("dataguard: coarse check failed too")
            return None


def main(stdin=None, stdout=None) -> int:
    """Claude Code PreToolUse hook: hook JSON on stdin -> a deny decision on stdout when the call breaks a data rule (this one, or
    friday/safety/dataaccess.py: dev data stores only through deploy-scripts). Always exit 0."""
    from friday.safety import dataaccess          # it builds on this module
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    try:
        payload = json.loads(stdin.read() or "null")
        name, tin, cwd = payload.get("tool_name"), payload.get("tool_input"), payload.get("cwd")
        if not isinstance(name, str) or not isinstance(tin, dict):
            return 0
    except Exception:  # noqa: BLE001  a malformed payload never blocks
        return 0
    hit = dataaccess.check(name, tin, cwd if isinstance(cwd, str) else None)
    if hit:
        stdout.write(json.dumps(dataaccess.hook_output(*hit)) + "\n")
        stdout.flush()
    return 0


if __name__ == "__main__":
    sys.exit(main())
