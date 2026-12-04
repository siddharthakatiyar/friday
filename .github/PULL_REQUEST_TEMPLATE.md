## What and why

<!-- What does this change, and what problem does it solve? Link the issue if there is one. -->

## How it was tested

- [ ] `uv run --frozen python tests/test_offline.py` passes
- [ ] New or changed behaviour has an offline test
- [ ] Live selftests run, if the change touches agent sessions (`python -m friday --selftest`, `--selftest-team`, `--selftest-resume`; these cost money, say which you ran)

## Safety checklist

- [ ] No secrets, tokens, personal names, company names, hostnames or real account ids in code, tests or docs
- [ ] Changes to `friday/safety/gate.py`, `friday/safety/devpolicy.py`, `friday/teammate.py` guards or chat access control are called out below
- [ ] README / `.env.example` / docs updated for new settings

## Notes for the reviewer
