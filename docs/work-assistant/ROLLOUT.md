# Work assistant release checks

[Owner guide](GUIDE.md) · [Engineering record](IMPLEMENTATION.md) · [Checklist](BACKLOG.md) · [Original workday cases](VALIDATION.md#release-scenarios-for-a-real-workday)

**20 December 2026 · Release candidates.** The original audit used Friday `6a913b0` and Orchid `2663b92`. [Friday #79](https://github.com/siddharthakatiyar/friday/pull/79) pairs with [Orchid #45](https://github.com/siddharthakatiyar/orchid/pull/45) at `1997e05a5d4fb6292dbe2a3e1aec1670709145a1`. The release unit includes Friday's browser bundle, contract pins and tested Orchid source. Capture both final revisions and repeat the pair check before releasing. No production state or service was switched.

## What has been exercised

The [replay manifest](../../tests/fixtures/workday/scenarios.json) names 147 distinct tests in nine scenarios. Each also runs in the broad suite. The workday command fails if a name is missing, a group is empty or a case fails. It uses test clocks, generated data and simulated dependencies. The full Friday run also checks the ordinary tasks, queue and browser API. The separate web suite checks the client interactions.

Run from a disposable Friday checkout with test dependencies installed, a temporary home and no production configuration. For the pair exercise, place the matching Orchid checkout alongside it and use the same Python minor version in both development environments.

```sh
.venv/bin/python -B tests/test_offline.py --isolated
.venv/bin/python -B tests/test_offline.py --workday
python3 -B scripts/check_orchid_pair.py --orchid ../orchid --proof
.venv/bin/python -IB scripts/exercise_orchid.py --orchid ../orchid
(cd web && npm run typecheck && npm test && npm run build)
```

From the corresponding disposable Orchid checkout use a fresh output directory for reports.

```sh
.venv/bin/python -B -m pytest -m "not linux_only" -ra --junitxml=pytest-report.xml
python3 -B tools/check_junit.py pytest-report.xml
```

| Check | Local evidence | Boundary |
|---|---|---|
| Friday | 709 isolated cases on macOS, including the 147 workday cases. Tests use a synthetic home, local Git metadata, fixture configuration and generated state | The isolated runner excludes one environment example test and omits environment files in its repository text check. The default CI variant was not run here. |
| Browser | Type check, 202 tests across 27 files and a production build | DOM simulation emits canvas notices. Physical microphone, real Slack client, screen reader and real phone layout need owner checks. |
| Paired run | HTTP client and loopback server, local SQLite, generated Git history, staged approval, revision, withdrawal, replay and PR evidence | Worker, provider and GitHub responses use fixtures. The [record](../../tests/fixtures/orchid/producer.json) binds selected source files and schemas. |
| Orchid during development | The full macOS suite on Python 3.13 passed 2,606 cases with 555 skips. On 3.11 and 3.14 the portable selection passed 2,606 with 22 skips and 533 deselections each. All three JUnit checks passed with identical sets of executed tests. | 533 need the qualified Linux host, 21 need pinned native fixtures and one needs a loopback alias absent here. |
| Package contents | Built both Python wheels offline. Friday matched 85 Python files and 11 static files, including both assets named by the index. Orchid matched 139 Python files. | Orchid runs from an [editable checkout](../../../orchid/pyproject.toml). Its [migrations](../../../orchid/src/state/store.py) and [JSON contracts](../../../orchid/src/orchidctl/schema.py) are external to the wheel. Keep the complete checkout together. |
| Upgrade and restore | [Friday legacy schema](../../tests/fixtures/workday/friday-6a913b0.sql) and [Orchid version 10 test](../../../orchid/tests/state/test_workday_migration.py) | Rehearsed with generated records. A restore of the owner's real state remains a separate check. |

The first development runs exposed test and code failures. The [implementation record](IMPLEMENTATION.md) separates the reruns and scope. Early Jira fixtures reached the command-line reader and returned errors. The isolated suite now supplies stand-ins for command-line integrations. This evidence does not establish live service reachability.

## Gates before changing a running installation

1. **Record the candidate.** Capture the exact two code versions, static bundle names, contract proof, schemas and selected project policy. Validate the intended executor, repository and base, required checks, planner, worker and publication mode. Keep metered execution unavailable unless the adapter enforces the required upper bound.
2. **Qualify it.** Require green portable reports for the candidate from [Orchid CI](../../../orchid/.github/workflows/ci.yml) on Ubuntu 3.11 and 3.14 and macOS 3.13, and [Friday CI](../../.github/workflows/ci.yml). Inspect named skips. For the Linux host path, obtain a trusted default-branch qualification with all selected cases executed and a linked JUnit report. The managed Codex proposal binding includes the updated file selector. Require fresh qualification for this candidate before enabling it. A skipped job means unverified. CI changes do not configure branch protection or register a host.
3. **Arrange an approved quiet window.** Confirm the correct installations and state paths. Check local slots, child sessions, terminal holds, work queues, deploy locks, running Orchid stages, provider waits, pending approvals and in-flight publication. A pause only controls new starts. Never use it as proof of quiescence. Ask the owner before a live restart, stop, deploy or external action.
4. **Preserve both stores.** At a coordinated quiet point, take consistent SQLite backups and preserve the associated attachments, outbox, worktrees, configuration references and run artifacts. Record snapshot times and schema versions. A copy of an open database file can miss WAL content. Keep the originals untouched. Restore each backup into a second location with external effects disabled and without another active dispatcher.
5. **Migrate the copies.** Friday uses [transactional startup](../../friday/db.py) and the [inbox schema](../../friday/inbox.py). Compare tasks by state and generation, pause, pending decisions, queued turns, message mappings, PR URLs, source IDs, work versions, unresolved effects and daily receipts. Historical chat stays historical. Closed tasks must have no runnable parked turns. Inspect ambiguous old Jira board closures without reopening them.
6. **Check Orchid upgrades.** Inspect [drive health](../../../orchid/migrations/0011_drive_health.sql), [budget reservations](../../../orchid/migrations/0012_budget_reservations.sql) and [revision withdrawals](../../../orchid/migrations/0013_revision_withdrawals.sql). Verify task and action IDs, event boundaries, cancellation state, reservations and publication evidence. Reopen the migrated copies twice. Verify SQLite integrity and stable counts. Exercise a lost acknowledgment against a fixture and confirm the same receipt is returned.
7. **Compare before enabling effects.** Use **Sources → Compare Desk coverage** to review old and current decision sets, linked PR coverage and missing evidence from a single local snapshot. It does not run two pollers or query GitHub. Start with one work project and private drafts. Reconcile receipts against the original service before allowing a send, revision, ticket, deployment or publication.
8. **Confirm real behavior only within the approved scope.** Verify owner identity, private delivery, voice destination, Jira pagination, a fresh PR read for every target, service loop health, work hours and the selected time zone. Validate the named executor by its actual end result. Keep any untested connector or action out of unattended operation.

## Recovery and reversal

- **Stop expansion** after any unauthorized start, missing accepted request, repeated effect, incorrect evidence claim or lost receipt. Preserve the original action key, generation, run and observed times. Keep the owner informed about a cancellation that is still pending.
- **Reconcile first.** For uncertain Slack delivery inspect the matching conversation and accepted parts. For Jira check the creation marker and fields. For Orchid check the exact task, action, revision, latest event and PR head. Record the outcome once. A retry of a confirmed failure must preserve scope. Do not infer delivery from a timeout or send a second copy to find out.
- **Separate code reversal from data restoration.** Prefer disabling the affected path or rolling back a compatible presentation layer. Keep both pre-change and current snapshots. Stage any older code pair on separate copies first. A worker that does not understand the current stop generations, pending receipts or reservations must stay disconnected.
- **Protect new records.** A snapshot taken before a send may lack its receipt. Compare all post-snapshot owner requests and external effects before a restore. Never downgrade by dropping tables or discarding newer receipts. With unresolved differences, leave dispatch held and continue inspecting the copies. Re-enable a single dispatcher only after explicit approval and reconciliation.

## Decide whether this helped

Record five comparable baseline workdays and five after adoption. Use the [measurement definitions](VALIDATION.md#how-to-decide-whether-the-assistant-improved). Keep one row per day and record zero eligible cases separately from zero successes. Use counts, durations and local receipt references, with no raw messages or credentials.

| Day and version | Durable / accepted | Missed or late / due | Wrong starts or duplicates | Supported claims / sampled | Avoidable interruptions / total | Manual status checks | Time to next action |
|---|---|---|---|---|---|---|---|
| Baseline or candidate | — | — | — | — | — | — | — |

Use the optional [comparison command](../../scripts/compare_workdays.py) with a private CSV in a fresh directory. The template is empty. Keep the file outside the checkout.

```sh
workday_dir="$(mktemp -d)"
python3 -B scripts/compare_workdays.py --template > "$workday_dir/observations.csv"
# Fill the private file after the approved observation windows.
python3 -B scripts/compare_workdays.py --input "$workday_dir/observations.csv"
```

Use the local date in YYYY-MM-DD format, a short release identifier and the observed counts. Include each day once. The baseline must precede the candidate. Choose five comparable days per version. Leave an unknown count blank. Use zero when you measured no cases. The command reads only your CSV.

| Columns | Meaning |
|---|---|
| `accepted`, `accounted` | Acknowledged requests and those with a known durable disposition |
| `control_failures`, `duplicates` | Wrong starts, disputed or unauthorized actions, and repeated actions in their own column |
| `claims`, `unsupported` | Sampled positive claims and the subset without supporting evidence |
| `due`, `missed`, `late` | Obligations, misses and late outcomes. Count late and missed separately. |
| `interruptions`, `avoidable`, `repeat_alerts` | Interruptions and the two subsets. A repeat can also be avoidable. |
| `manual_checks`, `missed_decisions` | Manual status checks and decisions that needed attention sooner |
| `resume_seconds` | One elapsed duration per observation separated by spaces. Use a dash when there were no observations. |

The JSON report sums raw counts before computing rates, pools the observed durations and lists problem dates. A zero denominator produces `null`. An incomplete or mixed-version window suppresses differences. Keep the corresponding case references in a private log. The [Orchid replay report](../../../orchid/src/bench/report.py) covers task quality and spend separately.

Exit code 0 means ready for human review. Code 1 flags an integrity incident in either window, code 2 means invalid input and code 3 means incomplete observations. No outcome changes rollout settings.

Any control failure or unsupported positive claim blocks expansion. Compare the raw case counts, the median time to resume and individual misses before adding another source. A shorter brief is useful only when it preserves the work the owner needs to see.
