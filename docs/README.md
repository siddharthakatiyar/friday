# F.R.I.D.A.Y. docs

| File | What it is |
|---|---|
| [../README.md](../README.md) | Overview, features, setup, configuration, safety model, tests. Start here. |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Code-level reference: every module, database tables, task lifecycle, safety rules, chat layer, portal API, every setting. Section 11 lists known gotchas. |
| [slack-app-manifest.yml](slack-app-manifest.yml) | The Slack app as code: paste into App Manifest, Save, Reinstall. |

Names kept from the project's earlier name ("workbot") on purpose: launchd labels `com.workbot*`, `WORKBOT_*` env vars, `state/workbot.db`, the `/workbot` Slack command, the `workbot` MCP server name and the `WORKBOT:` trailer line.
