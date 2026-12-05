"""`friday config migrate`: build friday.toml from the legacy environment variables currently in effect.

Reads `.env` through the normal loader into a local dict (values are never printed), maps each legacy `WORKBOT_*`
variable to its dotted friday.toml key, and prints only the dotted KEY NAMES plus the source variable. `--write`
writes the merged file (mode 0600), backs up an existing friday.toml as `friday.toml.bak-<timestamp>`, and validates
the result with `load_settings` before replacing anything. Secrets (`settings.ENV_ONLY` and anything token/key/secret
-like) stay in `.env`, and so does any value that `claudetrace.redact` would change (a token pasted into a non-secret
variable). Error messages are printed redacted. Existing friday.toml keys always win over the legacy variables.
"""
from __future__ import annotations

import argparse
import datetime as dt
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from friday import settings
from friday.claudetrace import redact

# Env-var name fragments that mark a value as a secret to keep out of friday.toml (on top of settings.ENV_ONLY).
_SECRETISH = ("TOKEN", "SECRET", "KEY", "PASSWORD", "PASSWD", "CREDENTIAL", "PRIVATE")


def _is_secret(name: str) -> bool:
    up = name.upper()
    return name in settings.ENV_ONLY or any(frag in up for frag in _SECRETISH)


def env_derived(environ: dict[str, str]) -> list[tuple[str, str, Any]]:
    """(dotted key, source env var, typed value) for every legacy variable that is set, in schema order, excluding
    secrets. A malformed value raises `SettingsError` naming its variable."""
    out: list[tuple[str, str, Any]] = []
    for f in settings._FIELDS:
        if not f.env or _is_secret(f.env):
            continue
        raw = environ.get(f.env, "")
        if not raw.strip() and not (f.keep_empty and f.env in environ):
            continue
        val = settings._from_legacy(f, raw)
        if any(redact(x) != x for x in (val if isinstance(val, (list, tuple)) else [val]) if isinstance(x, str)):
            continue                                 # looks like it holds a secret: it stays in .env
        out.append((".".join(f.path), f.env, val))
    return out


def _nested(items: list[tuple[str, Any]]) -> dict:
    """dotted keys -> nested dict."""
    out: dict = {}
    for key, val in items:
        cur = out
        parts = key.split(".")
        for part in parts[:-1]:
            cur = cur.setdefault(part, {})
        cur[parts[-1]] = val
    return out


def _deep_merge(base: dict, new: dict) -> dict:
    """`new` into a copy of `base`; existing `base` keys win."""
    out = dict(base)
    for k, v in new.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _deep_merge(out[k], v)
        elif k not in out:
            out[k] = v
    return out


def _dump(v: Any) -> str:
    """One TOML scalar or inline array value."""
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, str):
        return _basic(v)
    if isinstance(v, (list, tuple)):
        return "[" + ", ".join(_dump(x) for x in v) + "]"
    raise TypeError(f"cannot serialize {type(v).__name__}")


_BARE_KEY = re.compile(r"[A-Za-z0-9_-]+")


def _basic(value: str) -> str:
    """A TOML basic string literal: quote/backslash escaped, and every control char (incl. DEL, which JSON leaves raw)
    written as an escape so the output is always valid TOML."""
    out = ['"']
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04X}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _key(k: str) -> str:
    """A TOML key: bare when it can be, otherwise a quoted string (e.g. [orchid.repos."acme.com"])."""
    return k if _BARE_KEY.fullmatch(k) else _basic(k)


def _emit(out: list[str], table: dict, prefix: str = "") -> None:
    """Emit a TOML table: scalar keys first, then sub-tables, then arrays of tables."""
    scalars: list[tuple[str, Any]] = []
    subtables: list[tuple[str, dict]] = []
    arrays: list[tuple[str, list]] = []
    for k, v in table.items():
        if isinstance(v, dict):
            subtables.append((k, v))
        elif isinstance(v, list) and v and all(isinstance(x, dict) for x in v):
            arrays.append((k, v))
        else:
            scalars.append((k, v))
    for k, v in scalars:
        out.append(f"{_key(k)} = {_dump(v)}")
    for k, v in subtables:
        out.append(f"[{prefix}{_key(k)}]")
        _emit(out, v, prefix + _key(k) + ".")
    for k, v in arrays:
        for item in v:
            out.append(f"[[{prefix}{_key(k)}]]")
            _emit(out, item, prefix + _key(k) + ".")


def to_toml(data: dict) -> str:
    out: list[str] = []
    _emit(out, data, "")
    return "\n".join(out) + ("\n" if out else "")


def _load_existing(path: Path) -> dict:
    if path.is_file():
        try:
            return settings._read_toml(path)
        except settings.SettingsError:
            raise settings.SettingsError(f"{path} is not valid TOML") from None
    return {}


def _target_path(arg: str | None) -> Path:
    home = Path(__file__).resolve().parent.parent
    return Path(arg).expanduser() if arg else home / settings.DEFAULT_FILENAME


def run(args: argparse.Namespace) -> int:
    environ = dict(os.environ)
    settings.load_env(environ)                       # .env into a local dict; values are never printed
    path = _target_path(args.path)

    try:
        items = env_derived(environ)
    except settings.SettingsError as e:
        print(redact(f"friday config migrate: {e}"), file=sys.stderr)
        return 1
    try:
        existing = _load_existing(path)
    except settings.SettingsError as e:
        print(f"friday config migrate: {e}", file=sys.stderr)
        return 1
    to_write = [(k, src, v) for k, src, v in items if not _has(existing, k)]
    if not to_write:
        print("friday config migrate: nothing to migrate (every legacy variable is already in friday.toml or unset)")
        return 0

    if not args.write:
        for key, src, _ in to_write:
            print(f"{key} <- {src}")
        print(f"({len(to_write)} key(s) would be written; re-run with --write to write {path})")
        if path.is_file():
            print(f"(note: --write re-dumps {path}, dropping comments and formatting; the original is kept as a .bak- backup)")
        return 0

    if not path.parent.is_dir():
        print(f"friday config migrate: {path.parent} does not exist (create it before --write)", file=sys.stderr)
        return 1

    merged = _deep_merge(existing, _nested([(k, v) for k, _, v in to_write]))
    content = to_toml(merged)

    # Validate with the real loader before touching the existing file.
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
        settings.load_settings({**environ, "FRIDAY_CONFIG": tmp_name}, path.parent)
    except settings.SettingsError as e:
        # load_settings names the temp file it was handed; report the real target instead.
        print(redact(f"friday config migrate: refusing to write: {str(e).replace(tmp_name, str(path))}"), file=sys.stderr)
        return 1
    finally:
        os.unlink(tmp_name)

    backup = ""
    if path.is_file():
        backup = f"{path.name}.bak-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}"
        shutil.copy2(path, path.parent / backup)

    with tempfile.NamedTemporaryFile("w", dir=str(path.parent), prefix=path.name + ".", delete=False) as fh:
        fh.write(content)
        tmp = Path(fh.name)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    print(f"wrote {path} ({len(to_write)} key(s))" + (f"; backup: {backup}" if backup else ""))
    return 0


def _has(data: dict, dotted: str) -> bool:
    cur: Any = data
    for part in dotted.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return False
        cur = cur[part]
    return True


def main(argv: list[str]) -> int:
    if not argv or argv[0] != "migrate":
        print("usage: python -m friday config migrate [--write] [--path friday.toml]", file=sys.stderr)
        return 2
    ap = argparse.ArgumentParser(prog="friday config migrate",
                                 description="Build friday.toml from the legacy environment variables (dry-run by default).")
    ap.add_argument("--write", action="store_true", help="write friday.toml (default: dry-run)")
    ap.add_argument("--path", metavar="PATH", help="path of friday.toml (default: <checkout>/friday.toml)")
    return run(ap.parse_args(argv[1:]))


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
