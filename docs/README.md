# F.R.I.D.A.Y. docs

| File | What it is |
|---|---|
| [../README.md](../README.md) | Overview, features, setup, configuration, safety model, tests. Start here. |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Code-level reference: every module, database tables, task lifecycle, safety rules, chat layer, portal API, every setting. Section 11 lists known gotchas. |
| [INTEGRATION.md](INTEGRATION.md) | Planned (not implemented) roles: F.R.I.D.A.Y. as coordinator, Orchid as execution engine, ContextOS as knowledge layer. |
| [CONTEXTOS.md](CONTEXTOS.md) | The optional ContextOS hooks: promote-on-merge (implemented), lessons as proposed facts (blocked: no ContextOS CLI for it). |
| [ORCHID.md](ORCHID.md) | The optional Orchid executor: Execution API v1 hand-off, routing allowlist, event bridge, outage behaviour, deferred items. |
| [T3.md](T3.md) | The optional T3 Code executor: behaviour, setup with a scoped session, cautions, live-verification checklist. |
| [slack-app-manifest.yml](slack-app-manifest.yml) | The Slack app as code: paste into App Manifest, Save, Reinstall. |

## Repository layout

- `friday/` — bot package (`bot.py`, `config.py`, `db.py`, `teammate.py`, `prompts.py`, `handoff.py`, `jira.py`, `prs.py`, …), with subpackages `friday/chat/` (Telegram/Slack I/O), `friday/safety/` (approval gate, dev policy, deploy targets, guards) and `friday/web/` (local portal and its HTML templates).
- `scripts/` — shell entry points (`run.sh`, `wakeup.sh`, `deploy_guard.sh`), with compatibility shims at the repo root.
- `launchd/` — macOS launchd plist templates (`__FRIDAY_DIR__` placeholder).
- `tests/` — offline test suite (`tests/test_offline.py`).

Names kept from the project's earlier name ("workbot") on purpose: launchd labels `com.workbot*`, `WORKBOT_*` env vars, `state/workbot.db`, the `/workbot` Slack command, the `workbot` MCP server name and the `WORKBOT:` trailer line.
