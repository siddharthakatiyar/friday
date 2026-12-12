# Optional ContextOS hooks

F.R.I.D.A.Y. can talk to [ContextOS](https://github.com/siddharthakatiyar/ContextOS) in two ways (PLATFORM_ROADMAP 3.4, steps 4 and 7). Both are **off by
default** and use the ContextOS **command line only** (no MCP, no database access, nothing written to `~/.contextos` by F.R.I.D.A.Y. itself). With no
`[contextos]` section nothing here runs.

## 1. Promote on merge (implemented)

```toml
[contextos]
promote_on_merge = true         # default false
binary = "contextos"            # a name on PATH or an absolute path
timeout_seconds = 120           # 5..3600
```

When a task's PR merges (the PR watcher already sees this; for a task with several PRs, when the last one settles) F.R.I.D.A.Y. runs, in the
background:

```
contextos task promote <task-id> --merge-commit <sha> --yes --json
```

* `<sha>` is the merge commit GitHub reports (`gh pr view --json mergeCommit`). The command runs in the task's repository directory when it exists, so
  ContextOS picks that project. ContextOS needs a registered, indexed checkout whose `HEAD` is that commit (see ContextOS `docs/PROMOTE_ON_MERGE.md`); if
  there is none, the command fails and you are told.
* `<task-id>`: for a task Orchid owns, every Orchid revision (`<task>-r1` … `-rN`), the ids its workers write under; otherwise the F.R.I.D.A.Y. task id.
* The thread gets a one-line digest, *N promoted to project knowledge, M dropped*, when either is non-zero. Nothing is posted when there was nothing to
  promote.
* **Best effort.** It runs once per task, in the background, after the merge has already been handled: it can never delay or block the hand-off or the
  task being marked done. A missing binary, a timeout, a non-zero exit or output that is not a promotion report is logged and told to the thread **once**
  (*I couldn't promote this task's ContextOS knowledge (reason). The merge is not affected*). It is not retried; run the command yourself.
* ContextOS does the verifying (evidence re-checked against the merged code, project scope only, never group scope or user decisions). F.R.I.D.A.Y. does
  not interpret the records.

## 2. Lessons as proposed ContextOS facts (implemented)

```toml
[contextos]
propose_lessons = true          # default false; binary and timeout_seconds are shared with promote_on_merge
```

When `learn.py` records a new lesson (the same ones that go to `state/notes/*.md`) for a task that has a known repository checkout, F.R.I.D.A.Y. also
proposes it to ContextOS, in the background. The reflection runs after a turn that finished the work and after every turn that answered something the owner
said in the task (a short exchange is enough there), and it puts the owner's corrections first, written as general rules:

```
contextos remember --project <repo path> --category lesson --proposed --author friday --task-id <task-id> --json     (lesson text on stdin)
```

* The text goes on **stdin**, never on the command line; the process is started from an argument list, never a shell, and is bound by `timeout_seconds`.
  The text is the cleaned, secret-redacted lesson, capped at ContextOS's 16 KiB limit.
* `--project` is the task's repo path: tasks store the bare directory name, which resolves under the workspace (`contextos.repo_dir`).
  (Before this, every lesson was skipped as "no directory" because the bare name was checked against the bot's cwd.) If ContextOS doesn't know the repo as a
  project of its own (it may index the whole workspace, e.g. `~/Documents/code`, as one project), the lesson goes to the workspace project instead, prefixed
  with `[<repo>]`. ContextOS `--view` takes only an exact view id. `--task-id` is the F.R.I.D.A.Y. task id. ContextOS writes straight to
  its home; no daemon is needed. Agent facts are always **proposed**: a human accepts them with `contextos review accept`.
* **Additive.** The local notes and the first-prompt lessons are unchanged. A lesson with no known repo (or a repo directory that is gone) is skipped.
* **Best effort.** A missing binary, a timeout, a non-zero exit (ContextOS prints `{"error": ...}`) or output that is not a result is logged and told to the
  task's thread **at most once per task** (*I couldn't propose a lesson to ContextOS (reason). The local notes are unaffected*). A success posts nothing; an
  `existing` / duplicate disposition is logged as already known and is not an error. Nothing is retried and nothing blocks the turn.
* On success F.R.I.D.A.Y. records the returned fact id (kv `contextos:lesson:<id>` = the task; review uses it when ContextOS has no task id for
  the fact, and drops the key once the fact is no longer waiting). Not when the answer is an existing fact another author wrote first
  (duplicates keep their first writer): that fact stays theirs and is never listed as F.R.I.D.A.Y.'s.

### Reviewing proposed lessons in the web UI

A proposed fact is hidden from retrieval until a human accepts it. The web UI's **Lessons** screen (the rail entry under *New ticket*, with a
count when some wait; also the desk and the command palette) lists the lessons F.R.I.D.A.Y. proposed that are still waiting, with the text, the
repo, the task and the day, and offers **Accept** and **Reject** (Reject asks first). A task's own waiting lessons are shown under its header.

```
contextos review list --status proposed --scope all --json        (the list, cached 30 s; Refresh skips the cache)
contextos review accept <id> --scope all --json                    (Accept)
contextos review reject <id> --scope all --json                    (Reject: ContextOS deletes the proposal)
```

* Only F.R.I.D.A.Y.'s own lessons are listed: author `friday`, category `lesson`. A human's proposal,
  another agent's fact (also one whose text F.R.I.D.A.Y. proposed again later) or anything already verified is never shown and can never be accepted or rejected from here: the endpoint re-reads the list
  and acts only on an id that is in it.
* The id must be a ContextOS fact id (a UUID, checked before anything runs); the commands are started from an argument list, never a shell, run
  one at a time and are bound by `min(timeout_seconds, 60)`. `--scope all` because the bot's own working directory says nothing about which
  project a lesson went to.
* A lesson in a workspace-wide project starts with `[<repo>] `; the list strips that tag (and shows it as the repo) only when it is the task's
  repo or a checkout in the workspace.
* API: `GET /api/web/lessons[?refresh=1]` → `{available, message, error, lessons: [{id, text, task, task_title, task_known, repo, author, created}]}`;
  `POST /api/web/lesson {id, verdict: "accept" | "reject", confirm: true}` (the usual web guard: same origin, `X-Friday: 1`, JSON). Review runs
  only when `propose_lessons` is on, or when lessons proposed before it was turned off are still recorded as waiting (so they can still be
  reviewed); with the hooks off and nothing recorded it never runs ContextOS. It also needs the `contextos` binary. Otherwise
  the list says so (`available: false`) and runs nothing; an action is a 503. A timeout, a failing or unreadable answer is a quiet line in the
  list (`error`, redacted) and a short error on an action (504 / 502; 404 when the lesson is no longer waiting). After a timed-out accept or
  reject the list is read again: if the lesson is gone the action is reported as applied (audited `ok: true, confirmed: "after_timeout"`),
  otherwise the timeout is the error.
* Audited: `contextos_lesson_accept` / `contextos_lesson_reject`, actor `owner`, `source` web-ui, the task, the fact id, the repo and `ok` (with
  the error when it failed); never the lesson text. The task gets a note event. The local notes in `state/notes` are not changed.

## 3. Daily chat archive (implemented)

```toml
[chat]
archive = true                          # default true
archive_dir = "~/.friday/chat-archive"  # default; absolute or ~, outside this checkout and outside any git work tree
```

The main chat (the owner's messages and F.R.I.D.A.Y.'s replies in the web UI or a Slack DM; no tool calls, no state blocks, no channel threads) is
appended to one Markdown file per day, `<archive_dir>/YYYY-MM-DD.md` (`friday/chat/archive.py`). The main-chat Claude session is compacted above
`[sessions] chat_compact_tokens` (128k by default), so the archive is where earlier days live on in full.

* **Private.** The directory is created 0700 and each file 0600 (re-applied on every write). Every message goes through the outbound redaction
  (`claudetrace.redact`) before it is written. A directory inside the F.R.I.D.A.Y. checkout or inside any git work tree is refused (`friday.toml` is
  rejected at load for the checkout case; at write time nothing is written and one warning is logged).
* **Searchable with ContextOS.** F.R.I.D.A.Y. never registers anything with ContextOS itself. Run

  ```
  python -m friday chat-archive setup
  ```

  which creates the directory, shows how many days it holds and prints the one command to run yourself:

  ```
  contextos project add ~/.friday/chat-archive --name friday-chat-archive --no-integrations
  ```

  `--no-integrations` keeps ContextOS from writing AGENTS.md / CLAUDE.md or MCP config into the archive. Add `--group <name>` to put it in the group
  of your code repositories so one `get_context` call searches both. ContextOS registers plain (non-git) directories. To make the newest days
  searchable at once, `contextos reindex --project friday-chat-archive`.
* **The teammate knows.** Its system prompt carries one static line naming the directory and the `friday-chat-archive` project (no date, so the
  prompt prefix stays byte-identical turn to turn): for something from an earlier day it uses ContextOS `get_context` or reads the day's file.
* **Best effort.** A failed write is logged and the chat goes on.
