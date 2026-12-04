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

## 2. Lessons as proposed ContextOS facts (not implemented: ContextOS has no CLI for it)

The plan was: when `learn.py` records a lesson, also write it to ContextOS as a **proposed** fact with `category: lesson` and provenance `agent`, keeping the
local `state/notes/*.md` as they are.

Checked against ContextOS `main`: its CLI (`task`, `review`, `import`, `export`, `group`, `repo`, `verify`, `pack`, …) has **no command that adds a fact**.
Writing facts is MCP-only (`ctx_remember`, plus the deprecated `learn_fact`), and it needs evidence references and view generations obtained from
`ctx_scope`. `contextos import --by-identity` accepts only evidence-free `user` provenance decisions, not agent proposals. A lesson has no source evidence and
is not a user decision, so none of the existing paths fits, and inventing a CLI shape here would be a guess.

So `learn.py` is unchanged: lessons stay in `state/notes/` and in the first prompt of a new task. This is the one piece of the plan that waits on ContextOS.
What ContextOS would need: a CLI (or HTTP) write such as `contextos remember --category lesson --status proposed --provenance agent --task-id <id>
--text …` that accepts evidence-free, project-scope **proposed** facts (reviewable with `contextos review`). When it exists, the hook is a few lines in
`Learner.reflect` after `add_note` returns true, behind a new `[contextos]` key.
