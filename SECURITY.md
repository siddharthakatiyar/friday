# Security policy

## Reporting a vulnerability

Please report vulnerabilities **privately** through GitHub's private vulnerability reporting:
[Report a vulnerability](https://github.com/siddharthakatiyar/friday/security/advisories/new) (Security tab -> "Report a
vulnerability"). Do not open a public issue, discussion or pull request for a security problem.

Include what you found, how to reproduce it, and the impact you expect. You should get an acknowledgement within a week.
This is a spare-time project, so fixes are best-effort; we will agree on disclosure timing with you.

Only the latest commit on `main` is supported.

## Safety model (what the bot does and does not protect)

Please read this before running the bot; several protections are intentionally narrow.

- **Agents run with `bypassPermissions`.** Task sessions use the Claude Agent SDK with
  `permission_mode="bypassPermissions"`. Any tool call that is not explicitly gated runs without asking, including file
  edits, arbitrary shell commands, `git push` (also with `--force`), `git merge` and `gh api` writes. Treat the machine and
  every credential on it as reachable by the agent.
- **The approval gate is narrow by design.** A PreToolUse hook (`friday/safety/gate.py`) asks for your approval only for actions that act
  as you outside the machine: non-draft `gh pr create` outside a ship turn, `gh pr merge`, `gh pr close`,
  `gh pr comment|review`, `gh issue create|comment|close|edit`, Jira write commands, and write-type Slack, Atlassian, GitHub,
  Linear and Notion MCP tools. Its deny is honoured even in bypass mode. Merging is never automatic.
- **Data deletion is denied outright.** `friday/safety/dataguard.py`, the first check of the same PreToolUse hook, refuses any tool call that
  would delete data from a database, cache, queue or data store, dev included (SQL `DELETE`/`TRUNCATE`/`DROP` through a client, driver or
  script; Redis key and queue-entry removal; Mongo deletes; HTTP `DELETE`; data-store CLI deletes; volume removal; delete-type database
  MCP tools). There is no approval path. It is a pattern match, not a sandbox: a delete built at run time or hidden in a program that the
  command runs without naming a client, driver or script file is not caught (docs/ARCHITECTURE.md 5.1a lists the gaps).
- **The dev databases and Redis are reached only through deploy-scripts.** `friday/safety/dataaccess.py`, in the same deny-first check,
  refuses direct access (ssh to `pgsql-dev` / `redis`, the `postgres` OS user, the `dev` / `postgres` database roles, redis-cli run
  directly, `docker exec` on the dev hosts, tunnels) and agent changes to deploy-scripts' guard; SQL and Redis go through its guarded
  `db.sh` / `redis.sh`. Local test databases are allowed (docs/ARCHITECTURE.md 5.1b draws the line and lists the gaps).
- **The dev allow-list cannot deny.** `friday/safety/devpolicy.py` only decides which dev commands are pre-approved so they never page you.
  Commands that are not on the list are not blocked; they simply run under bypass mode. "No production access" is an
  instruction to the agent plus the absence of production from the allow-list, not a sandbox. Do not keep production
  credentials, ssh keys or VPN access on the machine that runs the bot.
- **Chat content flows through third parties.** Everything the bot tells you (task titles, summaries, questions,
  screenshots, files you ask for) and everything you tell it travels through Slack (or stays local in the web UI). Agents are instructed never
  to send code, diffs, secrets or customer data. Every outbound message, caption and Slack post passes through one redaction step
  (token formats, private keys, `password=`/`token=` assignments; `friday/chat/guard.py`, `friday/handoff.py`), and `send_file` /
  `send_photo` only read from the outbox or the bot's inbox. Redaction is pattern based, not a content classifier, and file contents
  are not scanned. See [docs/SECURITY_CONTROLS.md](docs/SECURITY_CONTROLS.md). Jira ticket text, PR comments and Slack messages from other people are treated as data, but
  prompt injection through them is possible.
- **Access control.** Only the resolved Slack owner can steer the bot; others get
  read-only `status` / `help` at most. The local portal binds to 127.0.0.1, checks the `Host` header and serves only the web UI
  (`/ui/`, `/api/web/*`). **The web UI has no login** (single-user build): any process on the Mac can reach it and act as you. What
  protects it is the loopback bind, the Host check and, for every `/api/web/*` call, a same-origin check plus a custom `X-Friday` header on POSTs and the
  event stream, so a web page in your browser cannot drive it. Sign-in returns with multi-user support. The conversational teammate is read-only (a Bash allow-list of read-only commands).
- **Secrets.** Tokens live in `.env` (mode 600, git-ignored) and in the `gh` / `twg` / Claude credential stores. The bot
  never logs tokens; HTTP client logging is silenced because request URLs can contain tokens.

Reports that show a way to bypass the approval gate, the data-deletion guard, the chat allowlist, the teammate's read-only guard, the portal's
same-origin protections or the outbound path checks are especially welcome.
