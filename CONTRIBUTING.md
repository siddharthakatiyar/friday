# Contributing

Thanks for your interest. F.R.I.D.A.Y. started as one person's daily tool, so expect opinions baked in; issues and pull
requests that make it safer, clearer or usable by more people are welcome.

## Before you start

- For anything bigger than a small fix, open an issue first so we can agree on the approach.
- Security problems: do **not** open a public issue. Follow [SECURITY.md](SECURITY.md).
- Be kind: this project follows the [Code of Conduct](CODE_OF_CONDUCT.md).

## Development setup

```
git clone https://github.com/siddharthakatiyar/friday.git
cd friday
uv sync
uv run --frozen python tests/test_offline.py
```

The offline suite needs no network, no Claude login and no `.env`: it builds a temporary workspace, deploy config and dev
policy, and ignores your own `.env` (`WORKBOT_ENV_FILE=/dev/null`). It must pass at any time of day and on Linux and macOS
(CI runs both).

The live selftests (`uv run python -m friday --selftest`, `--selftest-team`, `--selftest-resume`) run real Claude sessions and cost
money (roughly $0.1 to $0.5 each). Run them when you change how sessions are driven, and say in the PR which ones you ran.

## Pull requests

- Keep changes focused; one logical change per PR, with a clear description of what and why.
- Add or update an offline test for behaviour you change. Tests are plain functions decorated with `@test` in
  `tests/test_offline.py`; use the fakes there (`FakeTG`, `QueueClient`, `FakeSlack`) rather than real services.
- Keep the code free of personal and company specifics: names, hostnames, account ids, ticket keys and paths belong in
  configuration (`WORKBOT_*` settings or the dev policy file), with neutral defaults. Use placeholders such as `ABC-123`,
  `dev1`, `example.com` in tests and docs.
- New settings: add a typed field to `friday/settings.py` (`_FIELDS` and the dataclass), expose it from `friday/config.py`, and document it in
  `friday.example.toml`, the README `friday.toml` table and `docs/ARCHITECTURE.md` section 8. Only a secret goes in `.env`.
  Add a legacy `WORKBOT_*` variable only when an existing install already reads one.
- Changes to the safety surface (`friday/safety/gate.py`, `friday/safety/devpolicy.py`, `friday/safety/targets.py`, the teammate guard in `friday/teammate.py`, chat access
  control in `friday/chat/webchat.py` / `friday/chat/slackio.py`, `check_send_path`) need a test for both the allowed and the refused case, and a note in
  the PR description.
- Commit messages: short imperative subject (conventional prefixes like `fix:`, `feat:`, `docs:`, `test:` are welcome).

## Style

- Python 3.13, standard library first; new dependencies need a good reason.
- Match the surrounding code: type hints, small functions, comments that say why.
- Never log secrets or exception text that could contain a token (see how `friday/chat/webchat.py` and `friday/handoff.py` log only exception
  type names).

By contributing you agree that your contributions are licensed under the [MIT License](LICENSE).
