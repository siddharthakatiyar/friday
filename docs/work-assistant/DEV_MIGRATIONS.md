# Friday dev migration approvals

Open **Review dev migrations** on a waiting, review or open-PR task explicitly routed to local Friday. Expand one file to see its dev database, branch, pinned commit, approval fingerprint and exact SQL. Choose **Approve on jsmon** or **Approve on jsmon_org** for that file and confirm the matching fingerprint on the Mac. Closing the dialog cancels the attempt. A second file needs a separate decision.

Friday looks for newly added SQL files on the approved backend feature branch under scripts/migrations relative to origin/main. Its org counterpart uses the corresponding -org branch and migrations relative to origin/org. Each head must match a PR head saved for that task. The picker skips unsupported files. Only simple new tables, indexes on those new tables and nullable columns without defaults qualify. The preview uses explicit public schema names and omits IF NOT EXISTS so conflicts stop the transaction. Existing table changes require that the migration service already owns that table.

Approvals expire after five minutes and are consumed once. A new review replaces earlier approvals for that task. Friday checks the task, route, hold, generation, approved repositories, pinned commits and the compiled SQL again after Mac authentication. Orchid tasks, investigations and verification tasks cannot use this route. Neither text requests nor tool calls grant approval. Success records a task event. An unknown result blocks repeat submission for that fingerprint pending owner reconciliation. Applying a migration does not start deployment or testing.

## Host requirements

The local deploy-scripts/db.sh entry point loads scripts/friday-migration.bash from the installed Friday checkout only for its private Friday mode. The helper requires the direct Friday Python process under the com.workbot service. Standard db.sh commands keep the restricted friday_agent role and its existing SQL guard.

The database owner must provision separate libpq services on pgsql-dev for the account used by db.sh. No credentials belong in Friday, Orchid or the worktrees.

| Service | Database | Expected role |
| --- | --- | --- |
| friday_migrate_jsmon | jsmon | friday_migrator |
| friday_migrate_jsmon_org | jsmon_org | friday_migrator |

Restrict these services to the intended dev databases. The migration role needs schema usage and creation in public and references permission on any referenced columns, including users.user_id for the community refresh migration. Configure default privileges for new tables and sequences so the application role can use them. The migration role owns new objects. Friday never transfers ownership, changes grants, uses the application role or falls back to a more privileged connection. Keep this service unavailable to Orchid workers. The owner should verify application privileges before any rollout.
