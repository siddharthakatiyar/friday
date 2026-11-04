"""Explicit auto-ALLOW list for dev deploy / dev smoke-test commands (so they never page for a 🔐 tap).

Built from what is actually configured (deploy-scripts hosts.json / components.json / api-testing.json,
CLAUDE.md's fixed frontend ports), not from guesses. Rules:
  * GATED_* (gate.py) is checked first and always wins; this module is only consulted for non-gated calls.
  * Whitelist only. Anything not recognised returns False, which leaves the call to normal auto mode
    (it is NOT denied here). Prod is never allowed: `freetier` env, org-backend-host, anything prod-named,
    the shared `backend` service anywhere, and on org-env anything but `owner`.
  * A command is allowed only if EVERY simple command in it (incl. $(...) substitutions) is either a
    recognised dev command or a harmless utility, and at least one recognised dev command is present.

Auto-allowed dev commands (see tests for exact forms):
  deploy.sh <dev-env|org-env|services> <component> [branch] [build|up|pull|logs|clogs] [--dry-run]
      (component configured for that env; org-env: owner only; never `backend`; never `down`)
  list.sh <dev env>;  login.sh user|org [--json] [--refresh]
  ssh dev-host|org-host|services <remote cmd>   (remote cmd screened, see _SSH_DENY)
  curl/http(s) to the dev API hosts in api-testing.json and localhost:3000/3001
  next dev on port 3000/3001 only (npx next dev / next dev / npm run dev), matching backend if pinned;
      lsof/kill of whatever listens on 3000/3001
  headless Chrome / `npx playwright screenshot` of localhost:3000/3001 or the dev API hosts
"""
from __future__ import annotations

import re
import shlex
import tempfile
from pathlib import Path

import targets

CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
LOCAL_PORTS = {3000, 3001}
DEPLOY_ACTIONS = {"build", "up", "pull", "logs", "clogs"}   # not `down`
BENIGN = {"jq", "head", "tail", "grep", "wc", "sort", "uniq", "cut", "tr", "echo", "printf", "sleep",
          "true", "false", "test", "["}
SAFE_REDIRECT = re.compile(
    r"(?:\s|^)(?:\d?>>?|&>)\s*(?:/dev/null|/tmp/[\w./-]+|/private/tmp/[\w./-]+|/var/folders/[\w./-]+)(?=\s|$)")
DANGEROUS_ENV = re.compile(
    r"^(PATH|LD_\w*|DYLD_\w*|NODE_OPTIONS|BASH_ENV|ENV|IFS|SHELL|HOME|PYTHON\w*|GIT_\w*|SSH_\w*|NPM_\w*|"
    r"npm_config_\w*|\w*proxy\w*|NODE_PATH|PROMPT_COMMAND|CDPATH)$", re.I)
_PH = "__SUBST{}__"

_SSH_DENY = [
    r"\bsudo\b", r"\brm\s+-\w*[rf]", r"\bmkfs|\bdd\s+if=|\bshutdown\b|\breboot\b|:\(\)\s*\{",
    r"\bdocker\s+(system|volume|network|image|container)\s", r"--volumes|\bdown\b.*\s-v\b",
    r"\bdocker\s+(compose\s+)?(stop|kill|rm|down|pause)\b",          # lifecycle goes through deploy.sh
    r"(?<![\w/.-])backend(?![\w/.-])",                                # the shared `backend` service
    r"prod|apac|freetier|free-scans|radar",
    r"\bprintenv\b|\benv\b|/proc/\d+/environ|\.env\b|\bsecret|password",
    r"\bpsql\b|redis-cli|\bmysql\b|mongo",
    r"git\s+(push|merge|reset|clean)\b",
]
_SSH_NEEDS_OWNER = re.compile(r"\bdocker\s+(compose\s+)?(restart|up|build|rebuild)\b")
_CHROME_FLAGS = ("--headless", "--disable-gpu", "--hide-scrollbars", "--window-size=", "--virtual-time-budget=",
                 "--screenshot=", "--force-device-scale-factor=", "--default-background-color=", "--timeout=",
                 "--run-all-compositor-stages-before-draw", "--no-sandbox", "--user-data-dir=", "--lang=")
_CURL_DENY = {"-T", "--upload-file", "-K", "--config", "-x", "--proxy", "--resolve", "--connect-to", "-E", "--cert",
              "--unix-socket", "--netrc", "-n", "--next"}
_CURL_FILE_FLAGS = {"-o", "--output"}


# ───────────── scanning: substitutions, redirections ─────────────

def _extract(cmd: str) -> tuple[str, dict[str, str]] | None:
    """Replace each $( ... ) (outside single quotes) with a placeholder; returns (flat command, {ph: inner}).
    None if the command uses backticks, process substitution, ${...} with complex content, or bad nesting."""
    subs: dict[str, str] = {}
    out: list[str] = []
    i, q, n = 0, None, len(cmd)
    while i < n:
        c = cmd[i]
        if q == "'":
            out.append(c)
            q = None if c == "'" else q
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            out.append(cmd[i : i + 2])
            i += 2
            continue
        if c == "`":
            return None
        if c in "<>" and cmd[i + 1 : i + 2] == "(":
            return None
        if c == "$" and cmd[i + 1 : i + 2] == "(":
            depth, j, qq = 1, i + 2, None
            while j < n and depth:
                cj = cmd[j]
                if qq == "'":
                    qq = None if cj == "'" else qq
                elif cj == "\\":
                    j += 1
                elif cj in "'\"":
                    qq = cj if qq is None else (None if qq == cj else qq)
                elif cj == "(":
                    depth += 1
                elif cj == ")":
                    depth -= 1
                j += 1
            if depth:
                return None
            ph = _PH.format(len(subs))
            subs[ph] = cmd[i + 2 : j - 1]
            out.append(ph)
            i = j
            continue
        if c == "$" and cmd[i + 1 : i + 2] == "{":
            m = re.match(r"\$\{[A-Za-z_]\w*\}", cmd[i:])
            if not m:
                return None
        if c in "'\"":
            q = c if q is None else (None if q == c else q)
            if c == "'" and q is None:
                pass
        out.append(c)
        i += 1
    return "".join(out), subs


def _strip_redirects(cmd: str) -> str:
    cmd = re.sub(r"\s2>&1", "", cmd)
    return SAFE_REDIRECT.sub(" ", cmd)


def _has_bare_redirect(seg: str) -> bool:
    """Any unquoted < or > left after whitelisted redirects were stripped."""
    q = None
    for c in seg:
        if q:
            q = None if c == q else q
        elif c in "'\"":
            q = c
        elif c in "<>":
            return True
    return False


# ───────────── helpers ─────────────

def _tmp_roots() -> list[Path]:
    return [Path(tempfile.gettempdir()).resolve(), Path("/tmp").resolve(), Path("/private/tmp").resolve(),
            Path("~/code").expanduser().resolve(), Path("~/workbot").expanduser().resolve()]


def _under_roots(p: str) -> bool:
    try:
        r = Path(p).expanduser().resolve()
    except Exception:
        return False
    return any(r == x or x in r.parents for x in _tmp_roots())


def _url_allowed(tok: str) -> bool:
    """URL (or bare host[:port]) must be a dev API host, or localhost:3000/3001."""
    m = re.match(r"^(?:https?://)?([A-Za-z0-9.-]+)(?::(\d+))?(?:[/?#].*)?$", tok)
    if not m:
        return False
    host, port = m.group(1).lower(), m.group(2)
    if host in ("localhost", "127.0.0.1"):
        return port is not None and int(port) in LOCAL_PORTS
    return host in targets.dev_api_hosts() and port in (None, "80", "443")


_URLISH = re.compile(
    r"^(https?://\S+|(localhost|127\.0\.0\.1)(:\d+)?([/?#]\S*)?|[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+(:\d+)?([/?#]\S*)?)$")


def _is_url_like(tok: str) -> bool:
    return bool(_URLISH.match(tok))


def _resolve_script(tok: str, cwd: Path, name: str) -> bool:
    """Is `tok` the deploy-scripts <name> script (absolute path, or relative to a cwd that is deploy-scripts)?"""
    p = Path(tok).expanduser()
    if not p.is_absolute():
        p = cwd / p
    try:
        return p.resolve() == (targets.DEPLOY_DIR / name).resolve()
    except Exception:
        return False


# ───────────── per-command checks (tokens already have env assignments / prefixes stripped) ─────────────

def _check_deploy(args: list[str]) -> bool:
    pos = []
    for a in args:
        if a == "--dry-run":
            continue
        if a.startswith("-") or "__SUBST" in a:
            return False
        pos.append(a)
    if not 2 <= len(pos) <= 4:
        return False
    env, comp = pos[0], pos[1]
    if not targets.component_allowed(env, comp):
        return False
    if len(pos) >= 3 and not re.fullmatch(r"[\w][\w./-]*", pos[2]):
        return False
    if len(pos) == 4 and pos[3] not in DEPLOY_ACTIONS:
        return False
    return True


def _check_list(args: list[str]) -> bool:
    return len(args) == 1 and args[0] in targets.DEV_ENVS


def _check_login(args: list[str]) -> bool:
    if not args or args[0] not in ("user", "org"):
        return False
    return all(a in ("--json", "--refresh") for a in args[1:])


def _check_ssh(args: list[str]) -> bool:
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        if a in ("-T", "-n", "-q", "-t", "-tt"):
            i += 1
        elif a == "-o" and i + 1 < len(args) and re.fullmatch(r"(BatchMode=yes|ConnectTimeout=\d+)", args[i + 1]):
            i += 2
        else:
            return False
    if i >= len(args) or args[i] not in targets.dev_ssh_aliases():
        return False
    remote = " ".join(args[i + 1 :])
    if not remote or "__SUBST" in remote:
        return False
    for pat in _SSH_DENY:
        if re.search(pat, remote, re.I):
            return False
    if _SSH_NEEDS_OWNER.search(remote) and not re.search(r"\bowner\b", remote):
        return False
    return True


def _check_curl(args: list[str]) -> bool:
    urls = 0
    i = 0
    while i < len(args):
        a = args[i]
        flag = a.split("=", 1)[0]
        if flag in _CURL_DENY:
            return False
        if flag in _CURL_FILE_FLAGS:
            val = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
            if val != "/dev/null" and not _under_roots(val):
                return False
            i += 1 if "=" in a else 2
            continue
        if a.startswith("-"):
            # data read from a local file (-d @file, -F x=@file) could exfiltrate files
            val = a.split("=", 1)[1] if "=" in a else (args[i + 1] if i + 1 < len(args) else "")
            if flag in ("-d", "--data", "--data-raw", "--data-binary", "--data-urlencode", "-F", "--form") \
                    and (val.startswith("@") or "=@" in val):
                return False
            i += 1
            continue
        if _is_url_like(a) and "__SUBST" not in a:
            if not _url_allowed(a):
                return False
            urls += 1
        elif "__SUBST" in a and re.match(r"^https?://", a):
            return False
        i += 1
    return urls >= 1


def _port_of(args: list[str], envs: dict[str, str]) -> int | None:
    port = envs.get("PORT")
    for i, a in enumerate(args):
        if a in ("-p", "--port") and i + 1 < len(args):
            port = args[i + 1]
        elif a.startswith("--port="):
            port = a.split("=", 1)[1]
    return int(port) if port and port.isdigit() else None


def _check_next_dev(args: list[str], envs: dict[str, str]) -> bool:
    port = _port_of(args, envs)
    if port not in LOCAL_PORTS:
        return False
    i = 0
    while i < len(args):
        a = args[i]
        if a in ("-p", "--port"):
            i += 2
        elif a.startswith("--port=") or a in ("--turbo", "--turbopack", "--webpack", "--"):
            i += 1
        elif a in ("-H", "--hostname") and i + 1 < len(args) and args[i + 1] in ("127.0.0.1", "localhost"):
            i += 2
        else:
            return False
    base = envs.get("NEXT_PUBLIC_BASE_URL")
    if base is not None:
        hosts_ = {"community": "dev-owner.example.com", "org": "org-dev-owner.example.com"}
        m = re.match(r"https?://([^/:]+)", base)
        want = hosts_[targets.PORT_EDITION[port]]
        if not m or m.group(1).lower() != want or want not in targets.dev_api_hosts():
            return False
    ent = envs.get("NEXT_PUBLIC_ENTERPRISE")
    if ent is not None and ent.lower() != ("true" if port == 3001 else "false"):
        return False
    url = envs.get("NEXTAUTH_URL")
    if url is not None and not re.fullmatch(rf"http://(localhost|127\.0\.0\.1):{port}/?", url):
        return False
    return True


def _is_lsof_port(tokens: list[str]) -> bool:
    if not tokens or tokens[0] != "lsof":
        return False
    ports = []
    for a in tokens[1:]:
        if re.fullmatch(r"-[tinP]+|-sTCP:LISTEN", a):
            continue
        m = re.fullmatch(r"(?:-[tnP]*i(?:TCP|tcp)?|tcp|TCP)?:(\d+)", a)
        if not m:
            return False
        ports.append(int(m.group(1)))
    return bool(ports) and all(p in LOCAL_PORTS for p in ports)


def _check_chrome(args: list[str]) -> bool:
    urls, shot = 0, False
    for a in args:
        if a.startswith("--"):
            if not a.startswith(_CHROME_FLAGS):
                return False
            if a.startswith("--screenshot="):
                if not _under_roots(a.split("=", 1)[1]):
                    return False
                shot = True
            elif a.startswith("--user-data-dir=") and not _under_roots(a.split("=", 1)[1]):
                return False
        elif a.startswith("-"):
            return False
        else:
            if not re.match(r"^https?://", a) or not _url_allowed(a):
                return False
            urls += 1
    return shot and urls >= 1


def _check_playwright(args: list[str]) -> bool:
    # npx playwright screenshot [flags] <url> <out.png>
    if args[:2] != ["playwright", "screenshot"]:
        return False
    pos = []
    for a in args[2:]:
        if a.startswith("-"):
            if not re.match(r"^--(viewport-size|wait-for-timeout|full-page|browser|color-scheme)(=|$)", a):
                return False
        else:
            pos.append(a)
    return len(pos) == 2 and re.match(r"^https?://", pos[0]) is not None and _url_allowed(pos[0]) \
        and _under_roots(pos[1])


# ───────────── command-level analysis ─────────────

def _split_segments(cmd: str) -> list[str]:
    from gate import split_segments
    return split_segments(cmd)


def _tokens(seg: str) -> list[str] | None:
    try:
        return shlex.split(seg, posix=True)
    except ValueError:
        return None


def _segment_kind(seg: str, cwd: Path, subs: dict[str, str], prev_kind: str | None,
                  prev_tokens: list[str] | None) -> tuple[str, Path]:
    """Classify a simple command: 'dev' | 'benign' | 'bad'. Returns (kind, new cwd)."""
    if _has_bare_redirect(seg):
        return "bad", cwd
    toks = _tokens(seg)
    if not toks:
        return "bad", cwd
    envs: dict[str, str] = {}
    while toks and re.match(r"^[A-Za-z_]\w*=", toks[0]):
        k, v = toks[0].split("=", 1)
        if DANGEROUS_ENV.match(k):
            return "bad", cwd
        envs[k] = v
        toks = toks[1:]
    if not toks:
        return "benign", cwd  # pure assignment(s)
    while toks and (toks[0] in ("nohup", "time", "setsid") or (
            toks[0] == "timeout" and len(toks) > 2 and toks[1].isdigit())):
        toks = toks[(2 if toks[0] == "timeout" else 1):]
    if not toks:
        return "bad", cwd
    cmd, args = toks[0], toks[1:]
    if cmd == "cd":
        if len(args) == 1 and "__SUBST" not in args[0]:
            p = Path(args[0]).expanduser()
            return "benign", (p if p.is_absolute() else cwd / p)
        return "bad", cwd
    if cmd == "export":
        ok = all(re.match(r"^[A-Za-z_]\w*=", a) and not DANGEROUS_ENV.match(a.split("=", 1)[0]) for a in args)
        return ("benign" if ok and args else "bad"), cwd
    if cmd in BENIGN:
        return "benign", cwd
    if _resolve_script(cmd, cwd, "deploy.sh"):
        return ("dev" if _check_deploy(args) else "bad"), cwd
    if _resolve_script(cmd, cwd, "list.sh"):
        return ("dev" if _check_list(args) else "bad"), cwd
    if _resolve_script(cmd, cwd, "login.sh"):
        return ("dev" if _check_login(args) else "bad"), cwd
    if cmd == "ssh":
        return ("dev" if _check_ssh(args) else "bad"), cwd
    if cmd == "curl":
        return ("dev" if _check_curl(args) else "bad"), cwd
    if cmd == "npx" and args[:2] == ["next", "dev"]:
        return ("dev" if _check_next_dev(args[2:], envs) else "bad"), cwd
    if cmd == "next" and args[:1] == ["dev"]:
        return ("dev" if _check_next_dev(args[1:], envs) else "bad"), cwd
    if cmd == "npm" and args[:2] == ["run", "dev"]:
        return ("dev" if _check_next_dev(args[2:], envs) else "bad"), cwd
    if cmd == "npx" and args[:1] == ["playwright"]:
        return ("dev" if _check_playwright(args) else "bad"), cwd
    if cmd == CHROME:
        return ("dev" if _check_chrome(args) else "bad"), cwd
    if cmd == "lsof":
        return ("dev" if _is_lsof_port(toks) else "bad"), cwd
    if cmd == "kill":
        # kill [-9|-KILL|-TERM|-15] $(lsof -ti :3000|3001)  -- only for substitutions that are port lookups
        rest = [a for a in args if not re.fullmatch(r"-(9|15|KILL|TERM)", a)]
        if len(rest) == 1 and rest[0] in subs:
            it = _tokens(_strip_redirects(subs[rest[0]]))
            return ("dev" if it and _is_lsof_port(it) else "bad"), cwd
        return "bad", cwd
    if cmd == "xargs" and args and re.fullmatch(r"(kill)( -(9|15|KILL|TERM))?", " ".join(args)):
        return ("dev" if prev_kind == "dev" and _is_lsof_port(prev_tokens or []) else "bad"), cwd
    return "bad", cwd


def _analyse(cmd: str, cwd: Path, depth: int = 0) -> bool | None:
    """Every simple command (incl. $(...) contents) must be dev-or-benign. Returns None if anything is
    not allowed, else whether at least one recognised dev command was present."""
    ex = _extract(cmd)
    if ex is None or depth > 3:
        return None
    flat, subs = ex
    flat = _strip_redirects(flat)
    any_dev = False
    prev_kind, prev_toks = None, None
    for seg in _split_segments(flat):
        kind, cwd = _segment_kind(seg, cwd, subs, prev_kind, prev_toks)
        if kind == "bad":
            return None
        any_dev = any_dev or kind == "dev"
        prev_kind = kind
        prev_toks = _tokens(seg) or []
        while prev_toks and re.match(r"^[A-Za-z_]\w*=", prev_toks[0]):
            prev_toks = prev_toks[1:]
    for inner in subs.values():
        r = _analyse(inner, cwd, depth + 1)
        if r is None:
            return None
        any_dev = any_dev or r
    return any_dev


def dev_allowed(tool_name: str, tool_input: dict, cwd: str | None = None) -> bool:
    """Should this (non-gated) tool call be explicitly auto-allowed as a dev deploy/test action?"""
    if tool_name != "Bash":
        return False
    cmd = (tool_input or {}).get("command") or ""
    if not cmd.strip() or len(cmd) > 4000:
        return False
    try:
        return bool(_analyse(cmd, Path(cwd or "~/code").expanduser()))
    except Exception:
        return False


# ───────────── bypass mode: what the auto-mode classifier used to catch ─────────────
# Task sessions run with permission_mode="bypassPermissions", so nothing screens tool calls except the PreToolUse
# gate. Anything prod-like that is NOT on the dev allow-list above gets an approval card instead of passing silently.

PROD_PATH = re.compile(r"(?i)(?:^|[/._-])(?:prod|production|prd|apac)(?:[/._-]|$)")
_REMOTE_DB = {"psql", "redis-cli", "mysql", "mongo", "mongosh", "pg_dump", "pg_restore", "pg_dumpall", "mysqldump",
              "redis.sh", "cqlsh", "clickhouse-client"}
_DOCKER_DESTRUCTIVE = re.compile(r"\b(stop|rm|kill|rmi|prune|down|pause)\b")
_BUILD_DIRS = {"node_modules", ".next", "dist", "build", "coverage", ".turbo", "__pycache__", ".cache", ".pytest_cache", "out", "target"}
_ACME_HOST = re.compile(r"(?i)acme|apac|prod")
_CONFIG_EXT = {".yaml", ".yml", ".json", ".toml", ".ini", ".conf", ".cfg", ".properties", ".env", ".tfvars", ".xml"}


def prod_config_path(path: str) -> bool:
    """A prod-named CONFIG file: config/prod.yaml, org-ap-south-1-prod.yaml, .env.production, production.env ..."""
    p = Path(path)
    return bool(PROD_PATH.search(str(p))) and (p.suffix.lower() in _CONFIG_EXT or p.name.startswith(".env")
                                                or any(PROD_PATH.search(x) for x in p.parts[:-1]) and "config" in str(p).lower())


def _rm_target_ok(tok: str, cwd: Path) -> bool:
    if re.search(r"[$*?`{}~]", tok) and not tok.startswith("~/code/.worktrees/"):
        return False                      # unknown expansion / glob: can't prove it is safe
    p = Path(tok).expanduser()
    p = p if p.is_absolute() else cwd / p
    try:
        r = p.resolve()
    except Exception:
        return False
    if r.name in _BUILD_DIRS:
        return True
    wt = (Path("~/code").expanduser() / ".worktrees").resolve()
    return any(r == x or x in r.parents for x in [*_tmp_roots()[:3], wt]) and r != wt and r not in _tmp_roots()[:3]


def _segment_reason(seg: str, cwd: Path) -> tuple[str | None, Path]:
    toks = _tokens(seg)
    if not toks:
        return None, cwd
    while toks and re.match(r"^[A-Za-z_]\w*=", toks[0]):
        toks = toks[1:]
    while toks and toks[0] in ("nohup", "time", "setsid", "sudo", "command", "exec"):
        toks = toks[1:]
    if not toks:
        return None, cwd
    cmd, args = toks[0], toks[1:]
    base = cmd.rsplit("/", 1)[-1]
    if cmd == "cd" and args:
        p = Path(args[0]).expanduser()
        return None, (p if p.is_absolute() else cwd / p)
    try:
        dev_ok = bool(_analyse(seg, cwd))
    except Exception:
        dev_ok = False
    if base in ("deploy.sh", "redis.sh") and not dev_ok:
        return f"{base} {' '.join(args[:3])} is not a dev deploy (prod env / freetier / shared backend / down)", cwd
    if base in _REMOTE_DB or any(t.rsplit("/", 1)[-1] in _REMOTE_DB for t in toks):
        return f"{[t for t in toks if t.rsplit('/', 1)[-1] in _REMOTE_DB][0]} (database client)", cwd
    if cmd in ("ssh", "scp", "rsync", "sftp") and not dev_ok:
        return f"{cmd} to a non-dev host or with a refused remote command", cwd
    if base in ("curl", "wget", "http", "https", "xh") and not dev_ok:
        for t in args:
            if _is_url_like(t) and _ACME_HOST.search(re.sub(r"^https?://", "", t).split("/")[0]):
                return f"{base} to a non-dev acme/prod host ({t[:60]})", cwd
    if cmd == "rm" and any(a in ("-r", "-R", "--recursive") or (re.fullmatch(r"-[a-zA-Z]+", a) and set(a) & set("rR")) for a in args):
        bad = [a for a in args if not a.startswith("-") and not _rm_target_ok(a, cwd)]
        if bad:
            return f"rm -r outside temp/worktrees: {bad[0][:60]}", cwd
    if base in ("docker", "docker-compose") or (base == "podman"):
        rest = " ".join(args)
        if _DOCKER_DESTRUCTIVE.search(rest):
            return f"docker {_DOCKER_DESTRUCTIVE.search(rest).group(1)}", cwd
    import repoguard
    if repoguard.bash_is_write(toks, seg):
        paths = [t for t in args if "/" in t or t.startswith(".")] + re.findall(r"(?<![0-9&])>>?\s*([^\s&|;<>]+)", seg)
        hit = next((p for p in paths if prod_config_path(p)), None)
        if hit:
            return f"write to a prod-named path ({hit[:60]})", cwd
    return None, cwd


def prod_catch(tool_name: str, tool_input: dict, cwd: str | None = None) -> str | None:
    """A reason string if this (non-gated, non-dev-allowed) call looks prod-like and needs an approval card."""
    if tool_name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        path = tool_input.get("file_path") or tool_input.get("notebook_path") or ""
        return f"edit of a prod-named config file ({path[:80]})" if prod_config_path(path) else None
    if tool_name != "Bash":
        return None
    cmd = (tool_input or {}).get("command") or ""
    cur = Path(cwd or "~/code").expanduser()
    ex = _extract(cmd)
    parts = [cmd] if ex is None else [ex[0], *ex[1].values()]      # top level + $(...) bodies
    if ex is None:
        # backticks / process substitution: can't analyse, but only flag if it names a prod-ish thing
        return "unanalysable shell construct next to a prod-like word" if re.search(r"(?i)\b(prod|apac|freetier)\b", cmd) else None
    for part in parts:
        c = cur
        for seg in _split_segments(part):
            reason, c = _segment_reason(seg, c)
            if reason:
                return reason
    return None
