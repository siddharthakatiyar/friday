"""Default access folders (`workspace.default_access`): shell commands that only read inside them need no approval card.

`reads_inside` accepts a command only when it understands all of it. Anything else falls back to the normal gate.
"""
from __future__ import annotations

import glob
import os
import re
from pathlib import Path

MAX = 2000
CODE = frozenset("go ts tsx js jsx mjs cjs py md sql sh css scss html proto mod rs java kt rb txt".split())
_NULL = re.compile(r"(?:(?<=\s)[12&]?>\s*/dev/null|(?<=\s)2>&1)(?=\s|$|[|;])")

# plain flag letters, flag letters that take a value
_SIMPLE = {
    "ls": ("1aAlhtrSRFdGiTpUcu", ""), "cat": ("nbsevt", ""), "head": ("qv", "nc"), "tail": ("qvr", "nc"), "wc": ("lwcm", ""),
    "sort": ("nrufhVbdgis", "kt"), "uniq": ("cdui", "fs"), "cut": ("s", "dfcb"), "nl": ("", "baw"), "stat": ("Lxnqrs", "ft"),
    "file": ("bi", ""), "du": ("shackm", "d"), "diff": ("uqwbBi", "U"), "tree": ("adfhp", "LI"), "realpath": ("", ""),
    "column": ("t", "sc"),
}
_NEEDS_CWD = {"ls", "du", "tree", "find", "rg", "git"}
_FIND_PLAIN = {"-not", "!", "-a", "-o", "-and", "-or", "-print", "-print0", "-prune", "-empty"}
_FIND_VALUE = {"-name", "-iname", "-path", "-ipath", "-type", "-maxdepth", "-mindepth", "-mtime", "-mmin", "-size", "-regex"}
_GREP_LONG = {"--color=never", "--no-messages", "--ignore-case", "--line-number", "--count", "--files-with-matches", "--no-filename"}
_RG_LONG = {"--files", "--no-heading", "--heading", "--line-number", "--no-line-number", "--count", "--ignore-case", "--smart-case",
            "--files-with-matches", "--color=never", "--sort=path", "--fixed-strings", "--word-regexp", "--stats", "--trim", "--multiline"}
_GIT = {"status", "log", "diff", "show", "rev-parse", "rev-list", "ls-files", "ls-tree", "cat-file", "blame", "shortlog", "describe",
        "merge-base", "grep", "name-rev", "diff-tree", "show-ref", "for-each-ref", "branch", "tag", "remote", "worktree", "stash", "reflog"}
_GIT_BAD_LONG = ("--output", "--open-files-in-pager", "--ext-diff", "--no-index", "--untracked", "--no-exclude-standard", "--exec-path",
                 "--file", "--stdin", "--batch", "--contents", "--pathspec-from-file")
_BRANCH = re.compile(r"-(?:a|r|v|vv|av|avv|ra|l)|--(?:all|remotes|list|show-current|no-color|verbose"
                     r"|(?:contains|no-contains|merged|no-merged|points-at|sort|format)(?:=.*)?)")


class _No(Exception):
    pass


class _Word(str):
    globbed = False


def _words(cmd: str) -> list[tuple[str, list[_Word]]]:
    """[(operator before it, words)] for a list of simple commands. Raises for any other shell syntax."""
    out: list[tuple[str, list[_Word]]] = []
    words: list[_Word] = []
    buf, has, globbed, op, i, n = "", False, False, "", 0, len(cmd)

    def end_word() -> None:
        nonlocal buf, has, globbed
        if has:
            word = _Word(buf)
            word.globbed = globbed
            words.append(word)
        buf, has, globbed = "", False, False

    while i < n:
        c = cmd[i]
        if c in " \t":
            end_word()
        elif c in "\n;|&":
            end_word()
            two = cmd[i:i + 2]
            if c == "&" and two != "&&" or two in ("|&", ";;"):
                raise _No
            token = two if two in ("&&", "||") else c
            if words:
                out.append((op, words))
                op = token
            elif c != "\n":
                raise _No
            words = []
            i += len(token)
            continue
        elif c == "'":
            j = cmd.find("'", i + 1)
            if j < 0:
                raise _No
            buf, has, i = buf + cmd[i + 1:j], True, j
        elif c == '"':
            has = True
            i += 1
            while i < n and cmd[i] != '"':
                d = cmd[i]
                if d == "\\" and i + 1 < n and cmd[i + 1] in '$`"\\':
                    i += 1
                    d = cmd[i]
                elif d in "`!" or d == "\\" and cmd[i + 1:i + 2] == "\n" or d == "$" and cmd[i + 1:i + 2] not in ('"', " ", "|", ")"):
                    raise _No
                buf += d
                i += 1
            if i >= n:
                raise _No
        elif c == "\\":
            if i + 1 >= n or cmd[i + 1] == "\n":
                raise _No
            buf, has, i = buf + cmd[i + 1], True, i + 1
        elif c in "$`<>(){}" or not has and c in "#=!":
            raise _No
        elif not has and c == "~":
            if cmd[i + 1:i + 2] not in ("/", "", " "):
                raise _No
            buf, has = str(Path.home()), True
        else:
            globbed = globbed or c in "*?["
            buf, has = buf + c, True
        i += 1
    end_word()
    if words:
        out.append((op, words))
    elif op not in ("", ";", "\n"):
        raise _No
    return out


class _Reader:
    def __init__(self, folders: tuple[Path, ...], closed: tuple[Path, ...], secret) -> None:
        self.folders = tuple(Path(os.path.realpath(f)) for f in folders)
        self.closed = tuple(Path(os.path.realpath(c)) for c in closed)
        self.secret = secret
        self.cwds: set[str] = set()

    def inside(self, path: str) -> Path:
        real = Path(os.path.realpath(path))
        root = next((f for f in self.folders if real.is_relative_to(f)), None)
        if (root is None or any(real.is_relative_to(c) for c in self.closed) or ".git" in real.relative_to(root).parts
                or self.secret(path) or self.secret(str(real))):
            raise _No
        return real

    def path(self, word: str) -> list[Path]:
        found = []
        for cwd in self.cwds:
            full = os.path.join(cwd, word)
            names = [full]
            if getattr(word, "globbed", False):
                if "**" in word:
                    raise _No
                names = glob.glob(full) or [full]
                if len(names) > 500:
                    raise _No
            found += [self.inside(name) for name in names]
        return found

    def cwd_inside(self) -> None:
        for cwd in self.cwds:
            self.inside(cwd)

    def flags(self, args: list[_Word], plain: str, value: str, long=frozenset(), long_value: tuple[str, ...] = ()):
        """(flags seen as (name, value), positionals)."""
        seen, rest, i = [], [], 0
        while i < len(args):
            a = args[i]
            i += 1
            if a == "--":
                rest += args[i:]
                break
            if a.startswith("--"):
                name, eq, val = a.partition("=")
                if a in long:
                    seen.append((name, val))
                elif eq and name in long_value:
                    seen.append((name, val))
                else:
                    raise _No
            elif a.startswith("-") and a != "-":
                if re.fullmatch(r"-\d+", a) and "n" in value + plain:
                    continue
                for k, letter in enumerate(a[1:], 2):
                    if letter in value:
                        val = a[k:]
                        if not val:
                            if i >= len(args):
                                raise _No
                            val, i = args[i], i + 1
                        seen.append((letter, val))
                        break
                    if letter not in plain:
                        raise _No
                    seen.append((letter, ""))
            else:
                rest.append(a)
        return seen, rest

    def paths(self, words: list[_Word]) -> list[Path]:
        return [p for w in words if w != "-" for p in self.path(w)]

    def repo(self, path: Path) -> Path:
        for p in (path, *path.parents):
            if (p / ".git").exists():
                return p
            if p in self.folders:
                break
        raise _No

    def search(self, head: str, args: list[_Word]) -> None:
        if head == "rg":
            seen, rest = self.flags(args, "nilcvwxoFPSsNHIUq", "eABCmgtTM", _RG_LONG, ("--type", "--glob", "--max-count", "--context"))
        else:
            seen, rest = self.flags(args, "nilLcvwxoEFPGhHsqIrR", "ABCme", _GREP_LONG, ("--include", "--exclude", "--exclude-dir"))
        names = {k for k, _ in seen}
        if "e" not in names and "--files" not in names:
            if not rest:
                raise _No
            rest = rest[1:]
        found = self.paths(rest)
        wanted = [v for k, v in seen if k in ("g", "--glob", "--include")]
        for v in wanted:
            m = re.fullmatch(r"(?:[\w*-]+/)*[\w*-]*\.(?:(\w+)|\{(\w+(?:,\w+)*)\})", v)
            if v.startswith("!") and head == "rg":
                continue
            if not m or not set((m[1] or m[2]).split(",")) <= CODE:
                raise _No
        if head == "rg":
            if not found:
                self.cwd_inside()
                found = [Path(os.path.realpath(c)) for c in self.cwds]
            for p in found:
                self.repo(p)
        elif names & {"r", "R"}:
            if "R" in names or not wanted:
                raise _No
            if not found:
                self.cwd_inside()

    def find(self, args: list[_Word]) -> None:
        i = 0
        while i < len(args) and not args[i].startswith("-") and args[i] != "!":
            self.path(args[i])
            i += 1
        if i == 0:
            self.cwd_inside()
        while i < len(args):
            if args[i] in _FIND_VALUE and i + 1 < len(args):
                i += 2
            elif args[i] in _FIND_PLAIN:
                i += 1
            else:
                raise _No

    def git(self, args: list[_Word]) -> None:
        saved = self.cwds
        try:
            while args and args[0] in ("-C", "--no-pager"):
                if args[0] == "-C":
                    if len(args) < 2 or args[1].globbed:
                        raise _No
                    self.cwds = {str(p) for p in self.path(args[1])}
                    args = args[2:]
                else:
                    args = args[1:]
            self.cwd_inside()
            roots = [self.repo(Path(os.path.realpath(c))) for c in self.cwds]
            if not args or args[0] not in _GIT:
                raise _No
            sub, rest = args[0], args[1:]
            flags = [a for a in rest[:rest.index("--")] if a.startswith("-")] if "--" in rest else [a for a in rest if a.startswith("-")]
            pos = [a for a in rest if not a.startswith("-")]
            for f in flags:
                name, _, val = f.partition("=")
                if f.startswith("--"):
                    if any(bad.startswith(name) for bad in _GIT_BAD_LONG):
                        raise _No
                    if val.startswith(("/", "~", "../")):
                        self.path(val)
                elif sub == "grep" and set("Of") & set(name[1:]):
                    raise _No
            if sub == "branch":
                listing = any(f.split("=")[0] in ("--list", "-l", "--contains", "--no-contains", "--merged", "--no-merged", "--points-at")
                              for f in flags)
                if not all(_BRANCH.fullmatch(f) for f in flags) or pos and not listing:
                    raise _No
            elif sub == "tag" and rest and rest[0] not in ("-l", "--list"):
                raise _No
            elif sub == "tag" and any(f not in ("-l", "--list") for f in flags):
                raise _No
            elif sub == "remote" and rest and rest != ["-v"]:
                raise _No
            elif sub in ("worktree", "stash") and rest != ["list"]:
                raise _No
            elif sub == "reflog" and rest and rest[0] != "show":
                raise _No
            elif sub == "show-ref" and any(f.startswith("--ex") for f in flags):
                raise _No
            if sub == "grep" and not any(f.startswith("-e") for f in flags):
                pos = pos[1:]
            for p in pos:
                if ":" in p:
                    if self.secret(p.split(":")[-1]):
                        raise _No
                elif not all(any(found.is_relative_to(r) for r in roots) for found in self.path(p)):
                    raise _No
        finally:
            self.cwds = saved

    def command(self, words: list[_Word]) -> None:
        head, args = words[0], words[1:]
        if head.globbed:
            raise _No
        if head in ("true", "pwd"):
            if args:
                raise _No
        elif head == "echo":
            for a in args:
                if a.globbed:
                    self.path(a)
        elif head == "tr":
            self.flags(args, "dscC", "")
        elif head == "date":
            if any(not a.startswith("+") for a in args):
                raise _No
        elif head in ("basename", "dirname"):
            self.paths(args[:1])
        elif head == "sed":
            if len(args) < 2 or args[0] != "-n" or any(a.startswith("-") for a in args[2:]) or not re.fullmatch(r"\d+(?:,(?:\d+|\$))?p", args[1]):
                raise _No
            self.paths(args[2:])
        elif head == "jq":
            _, rest = self.flags(args, "rcsenSMj", "")
            if not rest or re.search(r"env|import|include|input", rest[0], re.I):
                raise _No
            self.paths(rest[1:])
        elif head in ("grep", "egrep", "rg"):
            self.search(head, args)
        elif head == "find":
            self.find(args)
        elif head == "git":
            self.git(args)
        elif head in _SIMPLE:
            _, rest = self.flags(args, *_SIMPLE[head])
            if head == "uniq" and len(rest) > 1:
                raise _No
            self.paths(rest)
            if not rest and head in _NEEDS_CWD:
                self.cwd_inside()
        else:
            raise _No

    def run(self, cmd: str, cwd: str) -> None:
        self.cwds = {cwd}
        steps = _words(cmd)
        if not steps:
            raise _No
        for k, (op, words) in enumerate(steps):
            after = steps[k + 1][0] if k + 1 < len(steps) else ""
            if words[0] == "cd":
                if len(words) != 2 or words[1].startswith("-") or words[1].globbed:
                    raise _No
                target = {str(p) for p in self.path(words[1])}
                if not all(os.path.isdir(t) for t in target):
                    raise _No
                self.cwds = target if after == "&&" and op in ("", "&&") else self.cwds | target
            else:
                self.command(words)


def reads_inside(cmd: str, cwd: str, folders: tuple[Path, ...], *, closed: tuple[Path, ...] = (), secret=lambda p: False) -> bool:
    """Whether every part of `cmd` only reads inside `folders`, outside `closed` and away from secret-like files."""
    if not folders or not cmd.strip() or len(cmd) > MAX or not all(c.isprintable() or c in "\n\t" for c in cmd):
        return False
    try:
        _Reader(folders, closed, secret).run(_NULL.sub("", cmd), cwd)
    except (_No, OSError, ValueError, re.error):
        return False
    return True
