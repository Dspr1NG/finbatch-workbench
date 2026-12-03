"""Exercise real dispatch and SQLite commits; gates control the critical interleavings."""

import asyncio
import math
import sqlite3
import threading
import time
from contextlib import closing

import pytest

from app.domain import DomainError, StateStoreFailure, TaskReadFailure
from app.engine import risk_scanner
from app.engine.dag_analyzer import build_plan
from app.engine.executor import Batch, Coordinator, TIME_FIELDS
from app.storage.repository import Repository


class Trace:
    def __init__(self):
        self.events = []
        self.changed = asyncio.Event()
        self.closed = asyncio.Event()

    def publish(self, run_id, name, payload):
        assert run_id == payload["run_id"]
        self.events.append((name, payload))
        self.changed.set()

    def close_run(self, run_id):
        self.closed.set()

    async def wait_for_node(self, task_id, status):
        async with asyncio.timeout(5):
            while True:
                for _, payload in self.events:
                    node = payload.get("node", {})
                    if node.get("task_id") == task_id and node.get("status") == status:
                        return node
                self.changed.clear()
                await self.changed.wait()


class ManualClock:
    def __init__(self):
        self.now = 0.0
        self.waiting = []
        self.registered = asyncio.Event()

    async def sleep(self, seconds):
        future = asyncio.get_running_loop().create_future()
        self.waiting.append((self.now + seconds, future))
        self.registered.set()
        await future

    async def wait_for_deadline(self, expected):
        # A RUNNING notification precedes the worker coroutine's first turn.
        # Advance simulated time only after the worker actually starts waiting.
        async with asyncio.timeout(5):
            while not any(math.isclose(deadline, expected) and not future.done()
                          for deadline, future in self.waiting):
                self.registered.clear()
                await self.registered.wait()

    def advance_to(self, now):
        assert now >= self.now
        self.now = now
        for deadline, future in self.waiting:
            if deadline <= now and not future.done():
                future.set_result(None)


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "batch.db"
    repo = Repository(path)
    repo.open()
    try:
        yield repo, path
    finally:
        repo.close()


def accelerated(repo, trace):
    """Keep actual work and repository I/O, accelerate only elapsed time."""
    origin = time.monotonic()
    return Coordinator(repo, trace, clock=lambda: 25 * (time.monotonic() - origin),
                       sleep=lambda seconds: asyncio.sleep(seconds / 25))


def complete(coordinator, repo, params=None):
    async def run():
        initial = await coordinator.execute(params or {})
        await asyncio.wait_for(coordinator.shutdown(), 10)
        return repo.get_run(initial["run_id"])
    return asyncio.run(run())


def states(run):
    return {node["task_id"]: node["status"] for node in run["nodes"]}


@pytest.mark.parametrize("fail_id,deadline,status", [
    (None, 1.15, "SUCCESS"), ("T1", 0.83, "FAILED"),
])
def test_ordinary_work_gets_full_interval_after_dispatch(database, fail_id, deadline, status):
    repo, _ = database

    async def scenario():
        clock = ManualClock()
        coordinator = Coordinator(repo, Trace(), clock=lambda: clock.now, sleep=clock.sleep)
        # RUNNING was timestamped at 0; committing it and starting the worker took 350 ms.
        clock.advance_to(0.35)
        node = {"task_id": "T1", "status": "RUNNING", "estimated_ms": 800, "is_dynamic": False}
        batch = Batch("timed", {"T1": node}, ["T1"], 1, frozenset([fail_id]) if fail_id else frozenset(), 0.0)
        worker = asyncio.create_task(coordinator._perform(batch, node, 0.0))
        await clock.wait_for_deadline(deadline)
        clock.advance_to(deadline - 0.001)
        await asyncio.sleep(0)
        assert not worker.done()
        clock.advance_to(deadline + 0.0001)
        final, result = await worker
        assert result is None and final["status"] == status
        assert final["actual_ms"] == round(deadline * 1000)

    asyncio.run(scenario())


def test_terminal_commit_releases_active_id_before_every_notification(database, monkeypatch):
    repo, _ = database
    trace = Trace()
    coordinator = accelerated(repo, trace)
    published = trace.publish
    seen = []

    def observe(run_id, name, payload):
        published(run_id, name, payload)
        if name == "node_updated" and payload["node"]["status"] == "RUNNING":
            assert coordinator.active_run_id == run_id
            return
        # The T1 failure and all five skips are committed as one terminal transition.
        assert coordinator.active_run_id is None
        durable = repo.get_run(run_id)
        assert durable["status"] == "FAILED" and durable["last_seq"] == 8
        seen.append((name, payload["seq"]))

    monkeypatch.setattr(trace, "publish", observe)
    complete(coordinator, repo, {"fail_task_id": "T1"})
    assert seen == [("node_updated", seq) for seq in range(2, 8)] + [("run_finished", 8)]


@pytest.mark.parametrize("entry", ["create_run", "init_data"])
def test_h03_cancelled_request_holds_lock_through_commit(database, monkeypatch, entry):
    repo, _ = database
    entered, release = threading.Event(), threading.Event()
    original = getattr(repo, entry)

    def blocked_write(*args):
        entered.set()
        assert release.wait(timeout=5)
        return original(*args)

    monkeypatch.setattr(repo, entry, blocked_write)

    async def scenario():
        coordinator = accelerated(repo, Trace())
        if entry == "create_run":
            first = coordinator.execute({})
            second = coordinator.init_data({"count": 1000, "reset_tasks": True})
            expected = "RUN_IN_PROGRESS"
        else:
            first = coordinator.init_data({"count": 1000, "reset_tasks": True})
            second = coordinator.execute({"plan_key": "v1:1:1:2", "expected_data_version": 1,
                                          "expected_config_version": 1})
            expected = "STALE_VERSION"
        abandoned = asyncio.create_task(first)
        assert await asyncio.to_thread(entered.wait, 3)
        competing = asyncio.create_task(second)
        try:
            # Two cancellations exercise the drain path as well as the first shield.
            for _ in range(2):
                abandoned.cancel()
                await asyncio.sleep(0)
            assert not competing.done() and not abandoned.done()
            assert repo.workspace()["data_version"] == 1 and repo.latest() is None
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await abandoned
        with pytest.raises(DomainError) as conflict:
            await competing
        assert conflict.value.code == expected
        if entry == "create_run":
            run_id = conflict.value.details["active_run_id"]
            await asyncio.wait_for(coordinator.shutdown(), 5)
            assert repo.get_run(run_id)["status"] == "SUCCESS"
            assert repo.workspace()["data_version"] == 1
        else:
            workspace = repo.workspace()
            assert workspace["tx_count"] == 1000
            assert workspace["config_version"] == workspace["data_version"] == 2
            assert repo.latest() is None

    asyncio.run(scenario())


def test_h01_six_independent_nodes_real_double_worker_peak(database):
    repo, _ = database
    tasks = repo.workspace()["tasks"]
    for task in tasks:
        task["dependencies"] = []
    workspace = repo.save_tasks(tasks)
    plan = build_plan(workspace, 2)
    assert (plan["serial_total_ms"], plan["parallel_total_ms"], plan["cpm_min_total_ms"]) == (
        6600, 3300, 1500,
    )
    trace = Trace()
    final = complete(Coordinator(repo, trace), repo)
    assert final["status"] == "SUCCESS"
    running, started, peak = set(), [], 0
    for event, payload in trace.events:
        if event == "node_updated":
            node = payload["node"]
            if node["status"] == "RUNNING":
                running.add(node["task_id"])
                started.append(node["task_id"])
            else:
                running.remove(node["task_id"])
            peak = max(peak, len(running))
    assert not running and peak == 2
    assert started[:2] == ["T3", "T4"]
    t4 = final["nodes"][3]
    assert t4["actual_ms"] >= max(t4["estimated_ms"], t4["scan_ms"])
    assert t4["scan_ms"] == final["risk_scan_result"]["scan_ms"] >= 1


def test_h01_t5_dispatched_while_t2_still_running(database):
    repo, _ = database
    tasks = repo.workspace()["tasks"]
    tasks[2]["estimated_ms"] = 300
    workspace = repo.save_tasks(tasks)
    plan = {n["task_id"]: n for n in build_plan(workspace, 2)["schedule"]}
    assert plan["T5"]["planned_start_ms"] == 1100
    assert plan["T2"]["planned_end_ms"] == 2000

    async def scenario():
        clock, trace = ManualClock(), Trace()
        coordinator = Coordinator(repo, trace, clock=lambda: clock.now, sleep=clock.sleep)
        initial = await coordinator.execute({})
        await trace.wait_for_node("T1", "RUNNING")
        await clock.wait_for_deadline(0.8)
        clock.advance_to(0.8)
        await trace.wait_for_node("T2", "RUNNING")
        await trace.wait_for_node("T3", "RUNNING")
        await clock.wait_for_deadline(2.0)
        await clock.wait_for_deadline(1.1)
        clock.advance_to(1.1001)
        node = await trace.wait_for_node("T5", "RUNNING")
        assert node["actual_start_offset_ms"] == 1100
        assert states(repo.get_run(initial["run_id"]))["T2"] == "RUNNING"
        await clock.wait_for_deadline(2.1001)
        clock.advance_to(2.001)
        await trace.wait_for_node("T4", "RUNNING")
        clock.advance_to(2.101)
        await trace.wait_for_node("T5", "SUCCESS")
        clock.advance_to(3.502)
        await trace.wait_for_node("T6", "RUNNING")
        await clock.wait_for_deadline(4.102)
        clock.advance_to(4.103)
        await asyncio.wait_for(coordinator.shutdown(), 5)
        assert repo.latest()["status"] == "SUCCESS"

    asyncio.run(scenario())


@pytest.mark.parametrize("where", ["read", "scan"])
def test_h04_real_task_error_then_next_batch_succeeds(database, monkeypatch, where):
    repo, _ = database
    coordinator = accelerated(repo, Trace())
    with monkeypatch.context() as patch:
        if where == "read":
            def unreadable():
                raise TaskReadFailure("test read failure")
            patch.setattr(repo, "read_transactions", unreadable)
        else:
            def broken_scanner(rows):
                assert len(rows) == 3000
                raise ArithmeticError("test scan failure")
            patch.setattr(risk_scanner, "scan_transactions", broken_scanner)
        result = complete(coordinator, repo)
    assert result["status"] == "FAILED" and result["fail_task_id"] is None
    assert states(result) == dict(T1="SUCCESS", T2="SUCCESS", T3="SUCCESS", T4="FAILED",
                                  T5="SUCCESS", T6="SKIPPED")
    assert f"test {where} failure" in result["nodes"][3]["message"]
    assert result["risk_scan_result"] is None
    next_run = complete(coordinator, repo)
    assert next_run["status"] == "SUCCESS"
    assert next_run["risk_scan_result"]["total_scanned"] == 3000


def test_h05_state_store_failure_blocks_even_late_completion(database, monkeypatch):
    repo, path = database
    with closing(sqlite3.connect(path)) as independent:
        independent.execute("""CREATE TRIGGER fail_t2 BEFORE UPDATE ON execution_nodes
            WHEN NEW.task_id='T2' AND NEW.status='SUCCESS'
            BEGIN SELECT RAISE(ABORT, 'test T2 commit failure'); END""")
    attempts = []
    write = repo.commit_transition

    def record_attempts(run_id, nodes, fields):
        attempts.append([(n["task_id"], n["status"]) for n in nodes])
        write(run_id, nodes, fields)

    monkeypatch.setattr(repo, "commit_transition", record_attempts)

    async def scenario():
        clock, trace = ManualClock(), Trace()
        coordinator = Coordinator(repo, trace, clock=lambda: clock.now, sleep=clock.sleep)
        initial = await coordinator.execute({})
        await trace.wait_for_node("T1", "RUNNING")
        await clock.wait_for_deadline(0.8)
        clock.advance_to(0.8)
        await trace.wait_for_node("T3", "RUNNING")
        await trace.wait_for_node("T2", "RUNNING")
        await clock.wait_for_deadline(2.0)
        await clock.wait_for_deadline(2.3)
        committed = repo.latest()
        assert committed["last_seq"] == 4
        clock.advance_to(2.001)
        await asyncio.wait_for(trace.closed.wait(), 3)
        assert attempts[-1] == [("T2", "SUCCESS")]
        assert len(attempts) == 5
        assert not coordinator._runner.done()  # T3's worker is still sleeping.
        clock.advance_to(2.301)
        await asyncio.wait_for(coordinator.shutdown(), 3)
        assert len(attempts) == 5
        assert repo.get_run(initial["run_id"]) == committed
        assert [payload["seq"] for _, payload in trace.events] == [1, 2, 3, 4]
        assert all(name == "node_updated" for name, _ in trace.events)
        assert coordinator.active_run_id == initial["run_id"]
        for write_op in (coordinator.execute({}), coordinator.init_data({"count": 999}),
                         coordinator.save_tasks([]), coordinator.reset_tasks()):
            with pytest.raises(DomainError) as failure:
                await write_op
            assert failure.value.status == 503
            assert failure.value.details == {"run_id": initial["run_id"]}
        with pytest.raises(DomainError, match="存储"):
            coordinator.check_health()
        with pytest.raises(DomainError, match="存储"):
            coordinator.check_subscription(initial["run_id"])

    asyncio.run(scenario())


@pytest.mark.parametrize("on_result", [False, True], ids=["last_node_and_run", "t4_and_result"])
def test_h05_sqlite_rollback_leaves_no_event(database, on_result):
    repo, path = database
    predicate = "NEW.risk_scan_result_json IS NOT NULL" if on_result else "NEW.status='SUCCESS'"
    with closing(sqlite3.connect(path)) as independent:
        independent.execute(f"""CREATE TRIGGER cut_commit BEFORE UPDATE ON execution_runs
            WHEN {predicate} BEGIN SELECT RAISE(ABORT, 'injected commit failure'); END""")
    trace = Trace()
    original = complete(accelerated(repo, trace), repo)
    assert trace.closed.is_set()
    assert original["status"] == "RUNNING"
    expected_running = "T4" if on_result else "T6"
    assert states(original)[expected_running] == "RUNNING"
    assert (original["risk_scan_result"] is None) == on_result
    assert [payload["seq"] for _, payload in trace.events] == list(range(1, original["last_seq"] + 1))
    assert all(name != "run_finished" and
               (payload["node"]["task_id"], payload["node"]["status"]) != (expected_running, "SUCCESS")
               for name, payload in trace.events)


@pytest.mark.parametrize("fail_id,skipped", [("T5", {"T6"}), ("T6", set())])
def test_default_graph_and_retained_t4_result(database, fail_id, skipped):
    repo, _ = database
    result = complete(accelerated(repo, Trace()), repo, {"fail_task_id": fail_id})
    assert result["status"] == "FAILED"
    for task, status in states(result).items():
        expected = "FAILED" if task == fail_id else "SKIPPED" if task in skipped else "SUCCESS"
        assert status == expected
    assert result["risk_scan_result"]["total_scanned"] == 3000
    assert result["risk_scan_result"]["flagged_count"] > 0
    assert result["risk_scan_result"]["top_anomalies"]


def test_http_t2_failure_propagates_on_the_frozen_edited_graph(tmp_path):
    from fastapi.testclient import TestClient
    from app.main import create_app

    with TestClient(create_app(tmp_path / "edited.db")) as client:
        initial = client.get("/api/tasks").json()
        tasks = [{k: task[k] for k in ("task_id", "estimated_ms", "dependencies")}
                 for task in initial["tasks"]]
        tasks[3]["dependencies"] = ["T3"]
        saved = client.put("/api/tasks", json={"tasks": tasks})
        assert saved.status_code == 200
        plan = client.post("/api/dag/dry-run", json={"max_workers": 2}).json()
        assert plan["config_version"] == initial["config_version"] + 1
        accepted = client.post("/api/dag/execute", json={
            "max_workers": 2, "fail_task_id": "T2", "plan_key": plan["plan_key"],
            "expected_data_version": plan["data_version"],
            "expected_config_version": plan["config_version"],
        })
        assert accepted.status_code == 202
        run_id = accepted.json()["run_id"]
        events = client.get(f"/api/dag/runs/{run_id}/events")
        assert events.status_code == 200 and "event: run_finished" in events.text
        result = client.get(f"/api/dag/runs/{run_id}").json()["run"]
        assert result["status"] == "FAILED" and "T2" in result["error_message"]
        assert states(result) == dict(T1="SUCCESS", T2="FAILED", T3="SUCCESS", T4="SUCCESS",
                                      T5="SUCCESS", T6="SUCCESS")
        assert result["nodes"][3]["dependencies"] == ["T3"]
        assert result["last_seq"] == 13
        assert result["risk_scan_result"]["total_scanned"] == 3000
        assert result["risk_scan_result"]["flagged_count"] > 0
        assert result["risk_scan_result"]["top_anomalies"]


def test_background_schedule_failure_preserves_http_acceptance(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app

    def unavailable(self, batch):
        raise RuntimeError("schedule failure")

    with TestClient(create_app(tmp_path / "accepted.db")) as client:
        with monkeypatch.context() as patch:
            patch.setattr(Coordinator, "_schedule", unavailable)
            response = client.post("/api/dag/execute", json={})
        assert response.status_code == 202
        initial = response.json()
        assert initial["status"] == "RUNNING" and initial["last_seq"] == 0
        assert set(states(initial).values()) == {"PENDING"}
        run_id = initial["run_id"]
        terminal = client.get(f"/api/dag/runs/{run_id}").json()["run"]
        assert terminal["status"] == "FAILED" and terminal["last_seq"] == 7
        assert terminal["actual_total_ms"] >= 0 and terminal["finished_at"]
        assert "后台调度" in terminal["error_message"] and terminal["risk_scan_result"] is None
        for node in terminal["nodes"]:
            assert node["status"] == "SKIPPED" and "后台调度" in node["message"]
            assert all(node[field] is None for field in TIME_FIELDS)
        assert client.get("/api/health").json()["active_run_id"] is None
        response = client.post("/api/dag/execute", json={})
        assert response.status_code == 202
        next_id = response.json()["run_id"]
        assert next_id != run_id
        # Read the entire event stream: a healthy subscription ends on terminal.
        stream = client.get(f"/api/dag/runs/{next_id}/events")
        assert stream.status_code == 200
        assert client.get(f"/api/dag/runs/{next_id}").json()["run"]["status"] == "SUCCESS"


def test_h05_accepted_run_survives_failed_schedule_and_failed_cleanup(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import create_app

    def no_dispatch(self, batch):
        raise RuntimeError("dispatcher unavailable")

    def no_commit(run_id, nodes, run_fields):
        raise StateStoreFailure("storage unavailable")

    path = tmp_path / "recover_accepted.db"
    app = create_app(path)
    with TestClient(app) as client:
        monkeypatch.setattr(Coordinator, "_schedule", no_dispatch)
        monkeypatch.setattr(app.state.repo, "commit_transition", no_commit)
        accepted = client.post("/api/dag/execute", json={})
        assert accepted.status_code == 202
        initial = accepted.json()
        run_id = initial["run_id"]
        assert initial == client.get(f"/api/dag/runs/{run_id}").json()["run"]
        assert initial["last_seq"] == 0 and set(states(initial).values()) == {"PENDING"}
        for response in (client.get("/api/health"), client.post("/api/tasks/reset"),
                         client.get(f"/api/dag/runs/{run_id}/events")):
            assert response.status_code == 503
            assert response.json()["details"]["run_id"] == run_id
    with TestClient(create_app(path)) as recovered:
        result = recovered.get(f"/api/dag/runs/{run_id}").json()["run"]
        assert result["status"] == "FAILED" and result["last_seq"] == 7
        assert result["actual_total_ms"] is None and result["finished_at"]
        assert set(states(result).values()) == {"SKIPPED"}
        assert recovered.get("/api/health").json()["active_run_id"] is None

