#!/usr/bin/env python3
"""Deploy-lock guard for the project Stop hook (stop-build-deploy.sh) when it runs under workbot.

Usage: python -m friday.safety.deploy_guard <env> <component>      exit 0 = hook may deploy, 1 = target locked by another task,
                                                                   or the owner turned testing off for this task (no dev deploy)
Reads WORKBOT_TASK (task id) and WORKBOT_DB (sqlite path) from the environment, both set by the bot via
ClaudeAgentOptions.env. If the target is free it CLAIMS it for the task (the hook's deploy is then a deploy
like any other). stdlib only; fails closed (exit 1) on unexpected errors.
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

try:
    from friday.db import Store
    from friday.safety import targets

    env, comp = sys.argv[1], sys.argv[2]
    target = targets.canonical_target(env, comp)
    if target is None:
        sys.exit(0)  # not a configured dev target: the hook wouldn't deploy it anyway
    task = os.environ["WORKBOT_TASK"]
    store = Store(os.environ["WORKBOT_DB"])
    if store.testing_off(task):
        print(f"testing is off for {task}: no dev deploy until the owner taps Test", file=sys.stderr)
        sys.exit(1)
    ok, holder, since = store.claim_lock(target, task)
    if not ok:
        print(f"deploy slot {target} is held by {holder} since {since}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)
except SystemExit:
    raise
except Exception as e:  # noqa: BLE001
    print(f"deploy_guard error: {type(e).__name__}: {e}", file=sys.stderr)
    sys.exit(1)
