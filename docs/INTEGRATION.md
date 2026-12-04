# Integration plans (planned, not implemented)

> **Status: planned.** Nothing on this page exists in the code yet. It records the intended direction so contributors can
> see where the project is heading; details will change.

Today F.R.I.D.A.Y. does everything in one process: it talks to you, decides what to work on, runs one Claude Agent SDK
session per task, keeps state in SQLite, and remembers lessons in `state/notes`. The plan is to narrow its job to
**coordination** and hand execution and knowledge to two companion projects.

## Roles

| Layer | Project | Planned responsibility |
|---|---|---|
| Coordinator | **F.R.I.D.A.Y.** (this repo) | The conversation with you (Telegram, Slack), intake from Jira and chat, triage, planning, approvals, deploy locks, hand-off, the portal. Decides *what* should happen and *who may approve it*. |
| Execution engine | **Orchid** ([github.com/siddharthakatiyar/orchid](https://github.com/siddharthakatiyar/orchid)) | Runs the agent work itself: sessions, worktrees, builds, tests, deploys to dev, background jobs, resumable runs. Reports progress and results back. |
| Knowledge layer | **ContextOS** ([github.com/siddharthakatiyar/ContextOS](https://github.com/siddharthakatiyar/ContextOS)) | Durable engineering knowledge across repos and branches: code context retrieval, verified relationships between projects, decisions and lessons. Replaces the local `state/notes` lessons and feeds context to both the coordinator and the engine. |

## Intended flow

1. A ticket or chat request arrives; F.R.I.D.A.Y. triages it and asks ContextOS for relevant context (repos, related work,
   known pitfalls).
2. F.R.I.D.A.Y. turns it into a plan and, after the usual approval rules, submits a run to Orchid with the plan, repos,
   allowed deploy targets and the safety policy.
3. Orchid executes and streams progress, questions and results back; F.R.I.D.A.Y. relays questions and approval cards to you
   and keeps the portal up to date.
4. Verified lessons and relationships found during the run are written to ContextOS.

## Open questions

- The interface between coordinator and engine (process boundary, API, how approval cards and the deploy lock cross it).
- Where the approval gate is enforced once execution moves out of this process (it must stay enforceable, not advisory).
- Migration of existing tasks, sessions and notes.

Until this lands, the single-process design described in [ARCHITECTURE.md](ARCHITECTURE.md) is the only supported one.
