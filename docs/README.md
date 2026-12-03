# F.R.I.D.A.Y. docs (formerly workbot)

Repo: github.com/siddharthakatiyar/friday, folder `~/temp/friday`. Read in this order:

| File | What it is |
|---|---|
| [HANDOVER.md](HANDOVER.md) | State as of 2026-12-03/04: what changed recently, what is half-done, what to decide next, plans for hosting it for other developers. Start here in a new chat. |
| [OPERATIONS.md](OPERATIONS.md) | Day-to-day runbook: restart checklist, commands, Slack app administration, troubleshooting, backup, SOC2 notes. |
| [AUTOMATIONS.md](AUTOMATIONS.md) | Everything that runs on the laptop for the bot: launchd jobs, power settings, wrappers and hooks, internal schedulers, files, accounts, network hosts, kill switch. |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Code-level reference: every module, database tables, task lifecycle, safety rules, chat layer, portal API, every setting. Section 11 lists known code-versus-docs gaps. |
| [slack-app-manifest.yml](slack-app-manifest.yml) | The Slack app as code: paste into App Manifest, Save, Reinstall. |
| [../README.md](../README.md) | Original overview, setup and Telegram-era description. |

Names kept from the old name on purpose: launchd labels `com.workbot*`, `WORKBOT_*` env vars, `state/workbot.db`, the `/workbot` Slack command, the `workbot` MCP server name.
