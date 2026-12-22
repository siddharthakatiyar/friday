"""Exercise the real producer from an adjacent checkout. Everything runs against disposable repositories."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import threading
from contextlib import contextmanager

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/orchid/producer.json"


def source_hash(root, paths):
    content = hashlib.sha256()
    for name in sorted(paths):
        content.update(name.encode() + b"\0" + hashlib.sha256((root / name).read_bytes()).digest())
    return content.hexdigest()


def client_source():
    inputs = ["friday/" + name + ".py" for name in ("cli_process", "db", "inbox", "prfeedback", "prs", "prwatch", "execution", "settings")]
    inputs += [str(p.relative_to(ROOT)) for p in (ROOT / "friday/executors").glob("orchid*.py")]
    inputs += ["scripts/exercise_orchid.py", "scripts/check_orchid_pair.py", "pyproject.toml", "uv.lock"]
    return source_hash(ROOT, inputs)


def producer_source(root):
    inputs = [str(p.relative_to(root)) for group in ("src/**/*.py", "migrations/*.sql", "contracts/*.v1.json")
              for p in root.glob(group) if p.is_file()]
    inputs += [f"tests/orchidctl/{name}.py" for name in
               ("conftest", "test_loop", "test_planner", "test_pull_request_mode", "test_scope_amendment", "test_server")]
    return source_hash(root, inputs + ["tests/git/remote_fixture.py", "pyproject.toml", "uv.lock"])


@contextmanager
def client_for(root, runner, settings=None):
    from friday.executors.orchid import OrchidClient, OrchidConfig
    from orchidctl import server

    token = secrets.token_hex(32)
    key = root / "fixture-key"
    key.write_text(token)
    key.chmod(0o600)
    httpd = server.make_server(runner.ctx, port=0, token=token, on_intake=runner.wake)
    httpd.loop = runner
    httpd.worker_settings = settings
    httpd.on_intake = runner.wake
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        runner.start()
        yield OrchidClient(OrchidConfig(f"http://127.0.0.1:{httpd.server_port}", str(key)))
    finally:
        runner.stop()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


async def until(client, task_id, state):
    async with asyncio.timeout(45):
        while True:
            task = await client.task(task_id, history=True)
            if task["state"] == state:
                return task
            if task["state"] in ("BLOCKED", "ESCALATED", "CANCELLED", "FAILED"):
                raise AssertionError(f"Unexpected state {task['state']}: {task.get('state_reason')}")
            await asyncio.sleep(0.1)


async def exercise(root, checkout):
    import pytest
    from tests.orchidctl.test_loop import TASK, Rig, _loop
    from tests.orchidctl import test_pull_request_mode as publication
    from tests.orchidctl import test_planner as planning
    from tests.orchidctl import test_scope_amendment as scope
    from tests.orchidctl.conftest import assert_valid
    from friday.executors.orchid import OrchidAPIError, OrchidRepo, map_event, validate_event, CONTRACTS
    from friday.executors.orchid_compile import compile_ticket
    from friday.executors.orchid_plans import build_plan_submission

    proof = {"producer": producer_source(checkout), "consumer": client_source(), "contracts": CONTRACTS}
    with pytest.MonkeyPatch.context() as patch:
        from orchidctl.t3_engine import T3Engine
        from orchidctl.worker_settings import WorkerSettings
        from providers.t3_client import Secret
        from providers.t3_config import parse_t3_config
        from tests.orchidctl.test_t3_engine import table

        base = root / "review-switch"
        base.mkdir()
        rig = Rig(base, patch)
        engine = T3Engine(parse_t3_config(table()), Secret("offline-fixture"))
        settings = WorkerSettings(engine, base)

        async def choices():
            return [dict(instance=i.instance_id, model=m, family=i.provider_family, controls=[])
                    for i in engine.config.instances for m in i.models], []

        patch.setattr(settings, "discover", choices)
        with client_for(base, _loop(rig, review_enabled=settings.review_enabled), settings) as client:
            before = (await client.worker_settings())["settings"]
            assert before["review_enabled"] is True
            off = dict(before, review_enabled=False)
            assert (await client.worker_settings({"previous": before, "settings": off}))["settings"] == off
            assert (await client.submit(rig.submission()))[1]
            held = await until(client, TASK, "REVIEW")
            assert_valid(held, "task")
            assert held["candidate"] == held["last_verified"] and not rig.ctx.store.list_reviews(TASK)
            page = await client.events(None, task_id=TASK)
            assert_valid(page, "event_page")
            event, = [e for e in page["events"] if e["payload"].get("reason") == "automatic_review_disabled"]
            update = map_event(validate_event(event))
            assert update.status == "waiting" and update.automatic_wait
            proof["paused_review"] = event
            assert (await client.worker_settings({"previous": off, "settings": before}))["settings"] == before
            assert (await until(client, TASK, "DONE"))["candidate"] == held["candidate"]
            print("Verified the review switch, unpublished wait, Friday event and same-commit resumption")

    with pytest.MonkeyPatch.context() as patch:
        base = root / "publication"
        base.mkdir()
        rig = publication.pr_rig.__wrapped__(base, patch)
        with client_for(base, _loop(rig)) as client:
            assert (await client.capabilities("task", "publication"))["dispatch"]
            doc = rig.submission()
            contract = doc["task"]
            repo = OrchidRepo("demo", publication.GITHUB_URL, tuple(contract["owned_files"]), tuple(contract["required_tests"]),
                              prohibited_files=tuple(contract["prohibited_files"]), frozen_interfaces=tuple(contract["frozen_interfaces"]))
            compiled = compile_ticket("DEMO-2", "Review greetings", {"description":"Review the existing greeting."}, repo, client.cfg)
            assert compiled.startable
            proposed = compiled.submission
            assert (await client.preflight(proposed, preview=True))["integration_mode"] == "pull_request"
            wrong = dict(proposed, repo=dict(proposed["repo"], base_ref="bad ref"))
            with pytest.raises(OrchidAPIError):
                await client.submit(wrong)
            doc["publication"], doc["repo"]["url"] = "pull_request", publication.GITHUB_URL
            doc["budget"]["wall_clock_seconds"] = 3600
            assert await client.receipt(proposed) is None
            existing, created = await client.submit(doc)
            assert not created and existing["task_id"] == TASK and (await client.receipt(doc))["task_id"] == TASK
            different = dict(doc, budget=dict(doc["budget"], wall_clock_seconds=1800))
            with pytest.raises(OrchidAPIError) as collision:
                await client.receipt(different)
            assert collision.value.code == "idempotency_conflict"
            result = await until(client, TASK, "DONE")
            assert_valid(result, "task")
            assert result["candidate"] and result["history"][-1]["gates"] == result["gates"]
            page = await client.events(None, limit=2, task_id=TASK)
            assert_valid(page, "event_page")
            events = list(page["events"])
            for _ in range(50):
                later = await client.events(page["next_cursor"], limit=2, task_id=TASK)
                # The page limit counts internal rows. Hidden rows still advance the cursor.
                if later["next_cursor"] == page["next_cursor"]:
                    assert not later["events"]
                    break
                events.extend(later["events"])
                page = later
            assert [e["sequence"] for e in events] == sorted(set(e["sequence"] for e in events))
            pr, = [e for e in events if e["type"] == "pr_opened"]
            assert map_event(validate_event(pr)).prs == [publication.PR_URL]
            assert pr["payload"]["head_sha"] == result["candidate"]["sha"] and events[-1]["type"] == "done"
            proof["publication"] = [pr, events[-1]]
            proof["publication_feed"] = events
            await client.capabilities("revision_withdrawal")
            rev = "delayed-revision"
            withdrawn = await client.action(TASK, "cancel", "stop-before-revision", revision_key=rev)
            assert withdrawn["state"] == "DONE" and withdrawn["status"] == "applied"
            late = await client.action(TASK, "revise", rev, feedback="A delayed request")
            assert not late["accepted"] and late["status"] == "refused"
            assert (await client.task(TASK))["state"] == "DONE"
            assert_valid(withdrawn, "action_result")
            assert_valid(late, "action_result")
            proof["withdrawal"] = [withdrawn, late]
            plan = build_plan_submission("DEMO-PLAN", repo, client.cfg, "Keep the greeting consistent.")
            plan["draft"] = planning.draft(planning.node("one"))
            made, created = await client.create_plan(plan)
            assert created and made["status"] == "DRAFT"
            planning.assert_plan_valid(made)
            assert not (await client.create_plan(plan))[1]
            assert (await client.plan(made["plan_id"]))["revision"] == made["revision"]
            action = planning.action("reject", made["revision"], key="decline-1")
            assert (await client.plan_action(made["plan_id"], action))["accepted"]
            assert (await client.plan_action(made["plan_id"], action))["accepted"]
            planning.assert_plan_page_valid(await client.events(None, include_plans=True))
            with pytest.raises(OrchidAPIError) as mismatch:
                plan["draft"] = planning.DIAMOND
                await client.create_plan(plan)
            assert mismatch.value.code == "preflight_refused"
            before = len(rig.ctx.store.list_tasks())
            patch.setitem(CONTRACTS, "execution", "0"*64)
            with pytest.raises(OrchidAPIError) as old:
                await client.submit(proposed)
            assert old.value.code == "incompatible_contract" and len(rig.ctx.store.list_tasks()) == before
            print("Verified task, publication, paged replay, Stop before revision, draft plan, refusal and mismatched contracts")

    with pytest.MonkeyPatch.context() as patch:
        base = root / "scope"
        base.mkdir()
        rig = Rig(base, patch)
        scope.policy(rig, auto_approve=["@docs"])
        scope.worker(rig, {scope.LIB: "X = 1\n"}, amendment={"paths":[scope.LIB], "reason":"the helper moved"})
        with client_for(base, scope.loop(rig)) as client:
            doc = rig.submission()
            task, created = await client.submit(doc)
            assert created and task["task_id"] == TASK
            async with asyncio.timeout(45):
                while not (await client.task(TASK)).get("scope_amendment"):
                    await asyncio.sleep(0.1)
            snapshot = await client.task(TASK)
            assert_valid(snapshot, "task")
            live = snapshot["scope_amendment"]
            assert live["paths"] == [scope.LIB] and live["status"] == "pending"
            events = (await client.events(None, task_id=TASK))["events"]
            ask, = [e for e in events if e["type"] == "approval_required"]
            assert ask["payload"]["gate"] == live["gate"]
            proof["amendment"] = [e for e in events if e["type"] in ("scope_amendment_requested", "approval_required")]
            from types import SimpleNamespace
            from friday.db import Store
            from friday.executors.orchid import OrchidBridge, OrchidExecutor, save_binding
            from friday.executors.orchid_scope import current

            store = Store(base / "friday.db")
            store.create_task("DEMO-1", "adhoc", "demo", status="working")
            store.kv_set(f"orchid:tid:{TASK}", "DEMO-1")
            save_binding(store, "DEMO-1", {"task_id":TASK, "revision":1, "state":"SELF_TEST", "ended":False})
            deliveries = []

            async def receive(tid, text, buttons=None, **_):
                deliveries.append((tid, text, buttons))
                return len(deliveries)

            bot = SimpleNamespace(store=store, paused=False, say=receive, closed_status=lambda tid: None,
                                  task_buttons=lambda *args: None)
            bridge = OrchidBridge(bot, OrchidExecutor(client.cfg, client=client))
            await bridge.poll_once()
            item = current(store, "DEMO-1")
            assert item["status"] == "waiting" and scope.LIB in deliveries[-1][1]
            button = deliveries[-1][2][0][0][1]
            replies = await asyncio.gather(bridge.scope.answer(button), bridge.scope.answer(button))
            assert "queued" in replies[0][0] and "queued" in replies[1][0]
            assert (await until(client, TASK, "DONE"))["scope_amendment"]["status"] == "approved"
            await bridge.poll_once()
            assert current(store, "DEMO-1")["status"] == "approved"
            store.db.close()
            replay = await client.action(TASK, "approve", f"friday-scope-{item['digest'][:40]}", gate=live["gate"], decision="approve")
            assert replay["status"] == "applied"
            assert not (await client.action(TASK, "approve", "scope-2", gate=live["gate"], decision="reject"))["accepted"]
            print("Verified new task, approval gate, applied receipt and stale answer")
    return proof


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--orchid", type=Path, required=True)
    parser.add_argument("--record", action="store_true")
    args = parser.parse_args()
    checkout = args.orchid.resolve()
    if not __debug__:
        raise SystemExit("Run without -O, the contract checks use assertions.")
    subprocess.run([sys.executable, str(ROOT / "scripts/check_orchid_pair.py"), "--orchid", str(checkout)], check=True)
    libs = checkout / ".venv/lib" / f"python{sys.version_info.major}.{sys.version_info.minor}" / "site-packages"
    if not libs.is_dir():
        raise SystemExit("Use matching Python versions in both local development environments.")
    sys.path[:0] = [str(checkout), str(checkout / "src"), str(ROOT)]
    sys.path.append(str(libs))
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        keep = {k: os.environ[k] for k in ("PATH", "LANG", "LC_ALL", "TMPDIR", "SYSTEMROOT") if k in os.environ}
        os.environ.clear()
        os.environ.update(keep, HOME=folder, NO_PROXY="*", FRIDAY_CONFIG="off", WORKBOT_ENV_FILE=os.devnull,
                          GIT_ALLOW_PROTOCOL="file", PYTHONDONTWRITEBYTECODE="1")
        os.chdir(root)
        proof = asyncio.run(exercise(root, checkout))
        if (proof["consumer"], proof["producer"]) != (client_source(), producer_source(checkout)):
            raise SystemExit("A source file changed during the exercise. Re-run against stable checkouts.")
        if args.record:
            FIXTURE.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n")
        elif FIXTURE.exists():
            saved = json.loads(FIXTURE.read_text())
            assert all(saved[key] == proof[key] for key in ("contracts", "consumer", "producer")), "Re-record this tested pair"


if __name__ == "__main__":
    main()
