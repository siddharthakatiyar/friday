[[ "${BASH_SOURCE[1]:-}" == "$HOME/Documents/code/deploy-scripts/db.sh" ]] || exit 77
[[ "$DB" == "${FRIDAY_MIGRATION_DB:-}" ]] || exit 77
[[ "${FRIDAY_MIGRATION_SERVICE:-}" =~ ^[a-z][a-z0-9_]*$ && "${FRIDAY_MIGRATION_ROLE:-}" =~ ^[a-z][a-z0-9_]*$ ]] || exit 77
[[ "$#" == 1 && "$SSH_ALIAS" == pgsql-dev ]] || exit 77
job=$(/bin/launchctl list com.workbot | /usr/bin/awk '/"PID" =/ {gsub(/;/, "", $3); print $3}')
[[ "$job" =~ ^[0-9]+$ ]] || exit 77
[[ $(/bin/ps -p "$PPID" -o ppid= | /usr/bin/tr -d ' ') == "$job" ]] || exit 77
[[ $(/bin/ps -p "$PPID" -o comm=) == "$HOME/apps/friday/.venv/bin/python3" ]] || exit 77
MODE=friday-approved
MAX_ROWS=0
DRY_RUN=0
SQL=$(cat)
[[ -n "$SQL" && ${#SQL} -le 32000 && "$SQL" != *'\'* && "$SQL" != *"'"* ]] || exit 77
SERVICE="$FRIDAY_MIGRATION_SERVICE"
REMOTE="PGCONNECT_TIMEOUT=8 psql -X -w -q -v ON_ERROR_STOP=1 'service=$SERVICE application_name=friday-approved' -f -"
if reply=$(printf '%s\n' '\echo FRIDAY_CONNECTED' 'BEGIN;' "SET LOCAL statement_timeout = '15s';" "SET LOCAL lock_timeout = '3s';" \
    'SET LOCAL search_path = pg_catalog, public;' \
    "SELECT 1 / ((current_database() = '$DB' AND current_user = '$FRIDAY_MIGRATION_ROLE')::int);" \
    "$SQL" 'COMMIT;' | /usr/bin/ssh -o BatchMode=yes -o ConnectTimeout=8 -T "$SSH_ALIAS" "$REMOTE"); then
  log ok "$SQL"
  exit 0
else
  rc=$?
  log "error:$rc" "$SQL"
  [[ "$rc" == 3 || ( "$rc" == 2 && -z "$reply" ) ]] && exit 77
  exit 1
fi
