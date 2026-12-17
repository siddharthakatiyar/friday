# Orchid contract fixtures

Copied verbatim from https://github.com/siddharthakatiyar/orchid (`contracts/`). `execution-api.v1.json` is from `20a96f7` (main, with the
`revise` contract: 409 `action_result` refusals, the action ledger, `status`); the example documents are from `6152d8e`:

- `execution-api.v1.json`: the Execution API v1 JSON Schema (draft 2020-12).
- `task-submission.json`, `task-running.json`, `event-page.json`, `action-result.json`, `error-not-implemented.json`:
  `contracts/examples/valid/`.
- `plan.v1.json`: the planner's documents (`contracts/plan.v1.json` at `ee040e4`, docs/PLANNER.md).
- `submission-missing-objective.json`, `event-sequence-zero.json`: `contracts/examples/invalid/`.

`tests/fake_orchid.py` builds its responses from these and validates every document it sends or receives against the schema.
To move to a newer Orchid contract, copy the files again and run `tests/test_offline.py`.
