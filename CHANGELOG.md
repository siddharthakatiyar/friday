# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- Usage-limit waits now follow the availability polling policy: a reset time gets 1 to 3 minutes of jitter before work resumes, and a
  limit with no reset hint waits 30 s, doubling to 15 min, instead of a fixed 15 min.

### Added

- Provider-neutral availability tracker (`friday/availability.py`): a durable record per provider/account (available, limited
  until `retry_at`, credits exhausted, unknown, with source and `observed_at`), a per-provider signal parser interface (Claude
  is the only one implemented) and the polling policy: no probe before `retry_at`, a 1 to 3 minute jittered wake after the
  reset, 30 s to 15 min backoff when there is no hint. The usage-limit pause now survives a restart, and a task pinned to a
  limited provider waits instead of failing. Claude behaviour is otherwise unchanged.
- `friday.toml`: a typed, strict schema for policy (owner, workspace with allowed repos and paths, dev policy inline or as a
  file, provider pinning defaults, chat adapter and its settings, Jira, GitHub), with `friday.example.toml`. `.env` is for
  secrets only. Without a `friday.toml` the `WORKBOT_*` variables work exactly as before and each one that is set logs a
  deprecation note once. An invalid file stops the bot at startup.
- Chat adapters: a `ChatAdapter` interface and a registry (`friday/chat/base.py`, `friday/chat/registry.py`); Telegram and Slack
  are selected by `chat.adapter` and another surface can be registered.

- Configuration for everything that used to be hard-coded to one person or company: owner name, role and company
  (`WORKBOT_OWNER_NAME`, `WORKBOT_OWNER_ROLE`, `WORKBOT_COMPANY`), Jira project, board query, site and column
  (`WORKBOT_JIRA_PROJECT`, `WORKBOT_JIRA_BOARD_JQL`, `WORKBOT_JIRA_SITE`, `WORKBOT_JIRA_BOARD_COLUMN`), Slack names
  (`WORKBOT_SLACK_OWNER_NAME`, `WORKBOT_SLACK_REVIEWER_NAME`, `WORKBOT_SLACK_BOT_NAME`), GitHub accounts
  (`WORKBOT_GH_ACCOUNTS`, `WORKBOT_GH_ALT_USER`, `WORKBOT_GH_ORG`), the deploy-scripts location (`WORKBOT_DEPLOY_DIR`) and an
  env-file override (`WORKBOT_ENV_FILE`).
- Optional dev policy file (`WORKBOT_DEV_POLICY`): dev environments, allowed and forbidden components, your own component,
  ssh deny patterns, login profiles and local frontends.
- Open-source project files: license, contributing guide, code of conduct, security policy, support, changelog, issue and
  PR templates, Dependabot and CI on Linux and macOS.
- docs/INTEGRATION.md describing planned integrations.

### Changed

- Defaults are neutral: workspace `~/code`, triage query "my open tickets", no dev environments (nothing auto-allowed) until
  a policy file is configured.
- Prompts and messages name the owner from configuration and use neutral pronouns.
- launchd plists use a `__FRIDAY_DIR__` placeholder; `run.sh` and `wakeup.sh` run from their own directory.
- The offline test suite is hermetic: temporary workspace and config, never the checkout's `.env`, independent of the
  checkout location and of the time of day.
- README rewritten for a general audience with an explicit safety model.

### Removed

- The office Wi-Fi captive-portal login script and its launchd job.
- Machine-specific runbooks (handover, operations, automations notes).
