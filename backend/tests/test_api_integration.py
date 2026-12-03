"""HTTP contracts and deterministic interleavings for H02, H03, H05 and H06."""

import json
import socket
import sqlite3
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime

import httpx
import pytest
import uvicorn
from fastapi.testclient import TestClient

from app.domain import StateStoreFailure
from app.engine.dag_analyzer import build_plan
from app.engine.executor import _initial_snapshot
from app.main import create_app


@pytest.fixture
def api(tmp_path):
    app = create_app(tmp_path / "api.db")
    with TestClient(app) as client:
        yield client


def draft(client, duration=None):
    rows = client.get("/api/tasks").json()["tasks"]
    return [
        {"task_id": t["task_id"], "dependencies": t["dependencies"],
         "estimated_ms": duration or t["estimated_ms"]} for t in rows
    ]


def binding(plan):
    return {"expected_data_version": plan["data_version"],
            "expected_config_version": plan["config_version"],
            "plan_key": plan["plan_key"], "max_workers": plan["max_workers"]}


def checked(response, code, error=None):
    assert response.status_code == code, response.text
    body = response.json()
    if error:
        assert body["code"] == error
    return body


def get_run(client, run_id):
    return checked(client.get(f"/api/dag/runs/{run_id}"), 200)["run"]


def run_list(client, **params):
    return checked(client.get("/api/dag/runs", params=params), 200)


def terminal(client, run_id):
    deadline = time.monotonic() + 12
    while time.monotonic() < deadline:
        run = get_run(client, run_id)
        if run["status"] != "RUNNING":
            return run
        time.sleep(0.02)
    pytest.fail(f"Run {run_id} did not finish")


def test_initial_workspace_and_cors(api):
    assert api.get("/api/health").json() == {
        "initialized": True, "status": "ok", "data_version": 1,
        "config_version": 1, "active_run_id": None,
    }
    assert api.get("/api/data/summary").json()["tx_count"] == 3000
    assert [t["task_id"] for t in api.get("/api/tasks").json()["tasks"]] == [
        "T1", "T2", "T3", "T4", "T5", "T6",
    ]
    for origin in ("http://localhost:5173", "http://127.0.0.1:5173"):
        r = api.options("/api/dag/execute", headers={
            "Origin": origin, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        })
        assert r.status_code == 200
        assert r.headers["access-control-allow-origin"] == origin
        assert "POST" in r.headers["access-control-allow-methods"]
        assert "content-type" in r.headers["access-control-allow-headers"].lower()


def test_strict_request_errors_and_cycle_keep_workspace(api):
    for method, path, data, field in (
        ("post", "dag/execute", {"expected_data_version": None}, "expected_data_version"),
        ("post", "dag/execute", {"expected_config_version": None}, "expected_config_version"),
        ("post", "dag/execute", {"max_workers": True}, "max_workers"),
        ("post", "dag/execute", {"max_workers": "2"}, "max_workers"),
        ("post", "dag/execute", {"fail_task_ids": None}, "fail_task_ids"),
        ("post", "dag/execute", {"fail_task_ids": "T1"}, "fail_task_ids"),
        ("post", "dag/execute", {"fail_task_ids": ["T2", 3]}, "fail_task_ids.1"),
        ("post", "dag/execute", {"fail_task_ids": ["T2", "T7"]}, "fail_task_ids"),
        ("post", "dag/execute", {"fail_task_id": "T2", "fail_task_ids": []}, "fail_task_ids"),
        ("post", "dag/execute", {"fail_task_id": "T2", "fail_task_ids": ["T2", "T3"]}, "fail_task_ids"),
        ("post", "dag/execute", {"tasks": draft(api)}, "tasks"),
        ("post", "data/init", {"reset_tasks": 1}, "reset_tasks"),
        ("post", "data/init", {"seed": False}, "seed"),
        ("post", "tasks/reset", {"reset": True}, "reset"),
        ("put", "tasks", {"tasks": [{"task_id": "T1", "dependencies": [], "extra": 2}]},
         "tasks.0.extra"),
    ):
        err = checked(api.request(method, "/api/" + path, json=data), 400, "INVALID_PARAMETER")
        assert err["details"]["field"] == field and err["details"]["reason"]
    response = api.post("/api/dag/execute", content=b"{", headers={"Content-Type": "application/json"})
    assert checked(response, 400, "INVALID_PARAMETER")["details"]["field"] == "body"
    tasks = draft(api)
    tasks[0]["dependencies"] = ["T6"]
    checked(api.post("/api/dag/dry-run", json={"tasks": tasks}), 400, "CYCLE_DETECTED")
    assert api.get("/api/tasks").json()["config_version"] == 1
    assert api.get("/api/tasks").json()["tasks"][0]["dependencies"] == []
    assert api.get("/api/dag/runs/latest").json() == {"run": None}


def test_h02_saved_draft_bound_and_direct_runs(api):
    tasks = draft(api, 100)
    preview = checked(api.post("/api/dag/dry-run", json={"tasks": tasks}), 200)
    assert preview["is_draft"] and preview["plan_key"] is None
    old = checked(api.post("/api/dag/dry-run", json={}), 200)
    b = binding(old)
    for params, status, code in (
        ({"plan_key": None}, 400, "INVALID_PARAMETER"),
        ({"plan_key": old["plan_key"]}, 400, "INVALID_PARAMETER"),
        ({**b, "plan_key": "v1:1:1:x"}, 400, "INVALID_PARAMETER"),
        ({**b, "expected_config_version": 2}, 400, "INVALID_PARAMETER"),
        ({**b, "max_workers": 1}, 409, "PLAN_MISMATCH"),
    ):
        checked(api.post("/api/dag/execute", json=params), status, code)
        assert api.get("/api/dag/runs/latest").json() == {"run": None}
    checked(api.put("/api/tasks", json={"tasks": tasks}), 200)
    checked(api.post("/api/data/init", json={"count": 1000}), 200)
    error = checked(api.post("/api/dag/execute", json={**b, "max_workers": 1}), 409, "STALE_VERSION")
    assert error["details"] == {"expected_config_version": 1, "expected_data_version": 1,
                                "current_config_version": 2, "current_data_version": 2}
    assert api.get("/api/dag/runs/latest").json() == {"run": None}
    saved = checked(api.post("/api/dag/dry-run", json={}), 200)
    run = checked(api.post("/api/dag/execute", json=binding(saved)), 202)
    by_id = {n["task_id"]: n for n in run["nodes"]}
    for row in saved["schedule"]:
        assert all(by_id[row["task_id"]][key] == value for key, value in row.items())
    assert terminal(api, run["run_id"])["status"] == "SUCCESS"
    direct = checked(api.post("/api/dag/execute", json={"expected_data_version": 2}), 202)
    assert direct["run_id"] != run["run_id"]


@pytest.mark.parametrize("mutation", ["init", "save"])
@pytest.mark.parametrize("execute_first", [False, True], ids=["mutation-first", "execute-first"])
def test_h03_write_lock_covers_check_through_sql_commit(api, monkeypatch, mutation, execute_first):
    state = api.app.state
    checked(api.put("/api/tasks", json={"tasks": draft(api, 100)}), 200)
    old = checked(api.post("/api/dag/dry-run", json={}), 200)
    edited = draft(api, 200)
    if mutation == "init":
        mutate = lambda: api.post("/api/data/init", json={"count": 1000, "reset_tasks": True, "seed": 4})
        method = "init_data"
    else:
        mutate = lambda: api.put("/api/tasks", json={"tasks": edited})
        method = "save_tasks"
    execute = lambda: api.post("/api/dag/execute", json=binding(old))
    first, second = (execute, mutate) if execute_first else (mutate, execute)

    # Hold the first SQLite transaction after its writes, before COMMIT. The
    # second HTTP handler signals its arrival at the coordinator on the event loop.
    before_commit, contender, release = (threading.Event() for _ in range(3))
    transaction = state.repo.db.transaction

    @contextmanager
    def gated_transaction(*, write=False):
        with transaction(write=write) as conn:
            yield conn
            if write and not before_commit.is_set():
                before_commit.set()
                assert release.wait(5)

    competing_method = method if execute_first else "execute"
    original = getattr(state.coordinator, competing_method)

    async def competing(*args):
        contender.set()
        return await original(*args)

    monkeypatch.setattr(state.repo.db, "transaction", gated_transaction)
    monkeypatch.setattr(state.coordinator, competing_method, competing)
    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(first)
        try:
            assert before_commit.wait(5)
            b = pool.submit(second)
            assert contender.wait(5)
            assert not b.done()
            # A separate reader still sees the old, complete input.
            visible = api.get("/api/tasks").json()
            assert (visible["data_version"], visible["config_version"], visible["tx_count"]) == (1, 2, 3000)
        finally:
            release.set()
        first_response, second_response = a.result(), b.result()
    if execute_first:
        run = checked(first_response, 202)
        err = checked(second_response, 409, "RUN_IN_PROGRESS")
        assert err["details"]["active_run_id"] == run["run_id"]
        expected = (1, 2, 3000, 100)
    else:
        checked(first_response, 200)
        checked(second_response, 409, "STALE_VERSION")
        assert api.get("/api/dag/runs/latest").json() == {"run": None}
        run = checked(api.post("/api/dag/execute", json={}), 202)
        expected = (2, 3, 1000, 800) if mutation == "init" else (1, 3, 3000, 200)
    assert (run["data_version"], run["config_version"], run["tx_count"],
            run["nodes"][0]["estimated_ms"]) == expected
    assert terminal(api, run["run_id"])["risk_scan_result"]["total_scanned"] == expected[2]


def test_simultaneous_http_starts_persist_exactly_one_run(api):
    barrier = threading.Barrier(2)

    def start():
        barrier.wait(timeout=5)
        return api.post("/api/dag/execute", json={"fail_task_id": "T1"})

    with ThreadPoolExecutor(max_workers=2) as pool:
        replies = sorted(pool.map(lambda _: start(), range(2)), key=lambda r: r.status_code)
    run = checked(replies[0], 202)
    assert checked(replies[1], 409, "RUN_IN_PROGRESS")["details"]["active_run_id"] == run["run_id"]
    with sqlite3.connect(api.app.state.repo.db.path) as db:
        assert db.execute("select run_id from execution_runs").fetchall() == [(run["run_id"],)]


@contextmanager
def live_server(db_path):
    """A real TCP stream with an injectable in-process app and its own event loop."""
    app = create_app(db_path)
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 6
            while not server.started:
                assert worker.is_alive() and time.monotonic() < deadline
                time.sleep(0.01)
            with httpx.Client(base_url=f"http://127.0.0.1:{sock.getsockname()[1]}",
                              trust_env=False, timeout=8) as client:
                yield app.state, client
        finally:
            server.should_exit = True
            worker.join(timeout=15)
            assert not worker.is_alive()


def frames(response, raw=None):
    assert response.status_code == 200
    fields = {}
    for line in response.iter_lines():
        if raw is not None:
            raw.append(line)
        if line and not line.startswith(":"):
            key, value = line.split(": ", 1)
            fields[key] = value
        elif not line and fields:
            yield fields["event"], int(fields["id"]), json.loads(fields["data"])
            fields = {}


def test_two_tabs_save_only_one_draft_then_rebase_and_retry(tmp_path):
    with live_server(tmp_path / "two_tabs.db") as (_, first):
        with httpx.Client(base_url=first.base_url, trust_env=False, timeout=8) as second:
            tabs = [first, second]
            drafts = []
            for index, tab in enumerate(tabs):
                snapshot = checked(tab.get("/api/tasks"), 200)
                rows = [{k: task[k] for k in ("task_id", "dependencies", "estimated_ms")}
                        for task in snapshot["tasks"]]
                rows[index]["estimated_ms"] = 200 + index
                drafts.append({"tasks": rows, "expected_config_version": snapshot["config_version"]})
            # Replacing only the data must leave both task drafts valid.
            checked(first.post("/api/data/init", json={"count": 1000}), 200)
            barrier = threading.Barrier(2)

            def save(index):
                barrier.wait(timeout=5)
                return tabs[index].put("/api/tasks", json=drafts[index])

            with ThreadPoolExecutor(max_workers=2) as pool:
                replies = list(pool.map(save, range(2)))
            assert sorted(r.status_code for r in replies) == [200, 409]
            winner = next(index for index, r in enumerate(replies) if r.status_code == 200)
            loser = 1 - winner
            saved = checked(replies[winner], 200)
            stale = checked(replies[loser], 409, "STALE_VERSION")
            assert stale["details"] == {"expected_data_version": None, "current_data_version": 2,
                                        "expected_config_version": 1, "current_config_version": 2}
            current = checked(tabs[loser].get("/api/tasks"), 200)
            assert current == saved and current["config_version"] == 2
            assert current["tasks"][winner]["estimated_ms"] == 200 + winner
            assert current["tasks"][loser]["estimated_ms"] == (800, 1200)[loser]
            # Preserve the other tab's saved change and reapply only our own edit.
            rebased = [{k: task[k] for k in ("task_id", "dependencies", "estimated_ms")}
                       for task in current["tasks"]]
            rebased[loser]["estimated_ms"] = 200 + loser
            retry = checked(tabs[loser].put("/api/tasks", json={
                "tasks": rebased, "expected_config_version": current["config_version"],
            }), 200)
            assert retry["config_version"] == 3
            assert [row["estimated_ms"] for row in retry["tasks"][:2]] == [200, 201]
            legacy = checked(first.put("/api/tasks", json={"tasks": rebased}), 200)
            assert legacy["config_version"] == 4 and legacy["tasks"] == retry["tasks"]


def test_task_version_is_checked_inside_the_sqlite_write_transaction(api, monkeypatch):
    payload = {"tasks": draft(api, 300), "expected_config_version": 1}
    repo = api.app.state.repo
    transaction = repo.db.transaction
    ready, resume = threading.Event(), threading.Event()

    @contextmanager
    def before_write(*, write=False):
        if write:
            ready.set()
            assert resume.wait(5)
        with transaction(write=write) as conn:
            yield conn

    monkeypatch.setattr(repo.db, "transaction", before_write)
    with ThreadPoolExecutor(max_workers=1) as pool:
        saving = pool.submit(api.put, "/api/tasks", json=payload)
        try:
            assert ready.wait(5)
            # Commit after the coordinator's workspace read and before its BEGIN IMMEDIATE.
            with closing(sqlite3.connect(repo.db.path)) as other:
                other.execute("UPDATE task_configs SET estimated_ms=901 WHERE task_id='T1'")
                other.execute("UPDATE meta_state SET value='2' WHERE key='config_version'")
                other.commit()
        finally:
            resume.set()
        assert checked(saving.result(), 409, "STALE_VERSION")["details"]["current_config_version"] == 2
    saved = checked(api.get("/api/tasks"), 200)
    assert saved["config_version"] == 2 and saved["tasks"][0]["estimated_ms"] == 901
    assert saved["tasks"][1]["estimated_ms"] == 1200


def test_task_save_validates_version_type_before_active_run_and_staleness(api):
    payload = {"tasks": draft(api)}
    running = checked(api.post("/api/dag/execute", json={}), 202)
    for invalid in (None, True, "1", 1.0):
        error = checked(api.put("/api/tasks", json={**payload, "expected_config_version": invalid}),
                        400, "INVALID_PARAMETER")
        assert error["details"]["field"] == "expected_config_version"
    busy = checked(api.put("/api/tasks", json={**payload, "expected_config_version": 0}),
                   409, "RUN_IN_PROGRESS")
    assert busy["details"]["active_run_id"] == running["run_id"]
    assert api.get("/api/tasks").json()["config_version"] == 1


def test_h06_first_frame_races_commit_then_apply_deltas(tmp_path, monkeypatch):
    db_path = tmp_path / "stream.db"
    with live_server(db_path) as (state, client):
        tasks = draft(client, 100)
        tasks[5]["estimated_ms"] = 1000
        checked(client.put("/api/tasks", json={"tasks": tasks}), 200)
        read_parent, committed = threading.Event(), threading.Event()
        commit = state.repo.commit_transition
        read_nodes = state.repo._read_nodes
        publish = state.broker.publish

        def wait_to_start(run_id, nodes, fields):
            if fields["last_seq"] == 1:
                assert read_parent.wait(5)
            commit(run_id, nodes, fields)

        def pause_before_children(conn, run_id):
            if not read_parent.is_set():
                read_parent.set()
                assert committed.wait(5)
            return read_nodes(conn, run_id)

        def notify(run_id, name, payload):
            publish(run_id, name, payload)
            if payload["seq"] == 1:
                committed.set()

        monkeypatch.setattr(state.repo, "commit_transition", wait_to_start)
        monkeypatch.setattr(state.repo, "_read_nodes", pause_before_children)
        monkeypatch.setattr(state.broker, "publish", notify)
        initial = checked(client.post("/api/dag/execute", json={"fail_task_id": "T6"}), 202)
        run_id = initial["run_id"]
        raw = []
        seen_scan = False
        with client.stream("GET", f"/api/dag/runs/{run_id}/events") as resp:
            assert resp.headers["x-accel-buffering"] == "no"
            events = frames(resp, raw)
            name, cursor, merged = next(events)
            assert (name, cursor, merged) == ("snapshot", 0, initial)
            for name, seq, payload in events:
                assert seq == cursor + 1 == payload["seq"]
                cursor = merged["last_seq"] = seq
                assert payload["run_id"] == run_id
                if name == "run_finished":
                    for key in ("status", "actual_total_ms", "finished_at", "error_message"):
                        merged[key] = payload[key]
                    continue
                assert name == "node_updated"
                node = payload["node"]
                i = next(i for i, n in enumerate(merged["nodes"]) if n["task_id"] == node["task_id"])
                merged["nodes"][i] = node
                if node["task_id"] == "T4" and node["status"] == "SUCCESS":
                    seen_scan = True
                    merged["risk_scan_result"] = payload["risk_scan_result"]
                    with sqlite3.connect(db_path) as db:
                        stored = db.execute("""
                            SELECT n.status, r.risk_scan_result_json FROM execution_runs r
                            JOIN execution_nodes n USING (run_id) WHERE r.run_id=? AND n.task_id='T4'
                        """, (run_id,)).fetchone()
                    sql_result = {"run_id": run_id, "status": stored[0], "risk_scan_result": json.loads(stored[1])}
                    (tmp_path / "H06-sql.json").write_text(json.dumps(sql_result, ensure_ascii=False), encoding="utf-8")
                    assert stored[0] == "SUCCESS" and sql_result["risk_scan_result"] == payload["risk_scan_result"]
                else:
                    assert "risk_scan_result" not in payload
        final = get_run(client, run_id)
        assert seen_scan and merged == final and final["status"] == "FAILED"
        assert final["nodes"][-1]["status"] == "FAILED"
        assert state.broker._queues == {}
        (tmp_path / "H06-stream.sse").write_text("\n".join(raw) + "\n", encoding="utf-8")
        (tmp_path / "H06-final.json").write_text(json.dumps(final, ensure_ascii=False), encoding="utf-8")


def test_h05_h06_storage_fault_closes_stream_and_original_id_recovers(tmp_path, monkeypatch):
    db_path = tmp_path / "fault.db"
    with live_server(db_path) as (state, client):
        registered = threading.Event()
        real_read = state.repo._read_nodes
        real_commit = state.repo.commit_transition

        def mark_reader(conn, run_id):
            registered.set()
            return real_read(conn, run_id)

        def fail_terminal(run_id, nodes, fields):
            if any(n["task_id"] == "T2" and n["status"] == "SUCCESS" for n in nodes):
                assert registered.wait(5)
                raise StateStoreFailure("test: terminal write unavailable")
            real_commit(run_id, nodes, fields)

        monkeypatch.setattr(state.repo, "commit_transition", fail_terminal)
        monkeypatch.setattr(state.repo, "_read_nodes", mark_reader)
        run = checked(client.post("/api/dag/execute", json={}), 202)
        run_id = run["run_id"]
        path = f"/api/dag/runs/{run_id}/events"
        with client.stream("GET", path) as resp:
            observed = list(frames(resp))
        assert observed[0][0] == "snapshot" and all(e[0] != "run_finished" for e in observed)
        assert state.broker._queues == {}
        frozen = get_run(client, run_id)
        assert frozen["status"] == "RUNNING" and frozen["last_seq"] == observed[-1][1]
        for reply in (client.get("/api/health"), client.get(path),
                      client.post("/api/dag/execute", json={"max_workers": 9}),
                      client.post("/api/data/init", json={"count": 9}),
                      client.put("/api/tasks", json={"tasks": []}), client.post("/api/tasks/reset")):
            err = checked(reply, 503, "STORAGE_UNAVAILABLE")
            assert err["details"]["run_id"] == run_id
        checked(client.post("/api/dag/execute", json={"max_workers": "2"}), 400, "INVALID_PARAMETER")
        assert state.broker._queues == {}
    with live_server(db_path) as (state, client):
        with client.stream("GET", path) as resp:
            recovered = list(frames(resp))
        final = get_run(client, run_id)
        assert recovered == [("snapshot", final["last_seq"], final)]
        assert final["status"] == "FAILED" and final["actual_total_ms"] is None
        assert state.broker._queues == {}


def test_sse_preflight_errors_unregister_before_headers(api, monkeypatch):
    state = api.app.state
    path = "/api/dag/runs/missing/events"
    checked(api.get(path), 404, "RUN_NOT_FOUND")
    assert state.broker._queues == {}

    def broken(run_id):
        raise StateStoreFailure("test: snapshot read unavailable")

    monkeypatch.setattr(state.repo, "get_run", broken)
    response = api.get(path)
    assert response.headers["content-type"].startswith("application/json")
    assert checked(response, 503, "STORAGE_UNAVAILABLE")["details"]["run_id"] == "missing"
    assert state.broker._queues == {}


def test_h06_disconnect_and_gap_use_durable_snapshot(tmp_path, monkeypatch):
    with live_server(tmp_path / "gap.db") as (state, client):
        real_publish = state.broker.publish

        def drop_second(run_id, name, payload):
            if payload["seq"] != 2:
                real_publish(run_id, name, payload)

        monkeypatch.setattr(state.broker, "publish", drop_second)
        run = checked(client.post("/api/dag/execute", json={"fail_task_id": "T2"}), 202)
        path = f"/api/dag/runs/{run['run_id']}/events"
        with client.stream("GET", path) as resp:
            events = frames(resp)
            assert next(events)[0] == "snapshot"
            next_snapshot = next(e for e in events if e[0] == "snapshot")
            assert next_snapshot[1] >= 3
        deadline = time.monotonic() + 3
        while state.broker._queues and time.monotonic() < deadline:
            time.sleep(0.01)
        assert state.broker._queues == {}
        with client.stream("GET", path) as resp:
            rest = list(frames(resp))
        assert rest[0][0] == "snapshot" and rest[0][1] >= next_snapshot[1]
        assert rest[-1][0] == "run_finished"
        assert get_run(client, run["run_id"])["last_seq"] == rest[-1][1]

def golden_sequence(client, on_first_terminal=lambda: None):
    """Verify the two default batches over HTTP; return their evidence for handoff."""
    health = checked(client.get("/api/health"), 200)
    summary = checked(client.get("/api/data/summary"), 200)
    assert health["active_run_id"] is None and summary["tx_count"] == 3000
    assert client.get("/api/dag/runs/latest").json() == {"run": None}
    plan = checked(client.post("/api/dag/dry-run", json={"max_workers": 2}), 200)
    assert (plan["serial_total_ms"], plan["parallel_total_ms"], plan["cpm_min_total_ms"]) == (6600, 4400, 4400)
    assert plan["critical_paths"] == [["T1", "T3", "T4", "T6"]]
    first = checked(client.post("/api/dag/execute", json=binding(plan)), 202)
    first_id = first["run_id"]
    with client.stream("GET", f"/api/dag/runs/{first_id}/events") as r:
        first_events = list(frames(r))
    assert first_events[0][0] == "snapshot" and first_events[-1][0] == "run_finished"
    r1 = get_run(client, first_id)
    assert r1["status"] == "SUCCESS" and r1["last_seq"] == 13
    assert all(n["status"] == "SUCCESS" for n in r1["nodes"])
    assert r1["risk_scan_result"]["total_scanned"] == 3000
    assert client.get("/api/dag/runs/latest").json()["run"] == r1
    on_first_terminal()

    second = checked(client.post("/api/dag/execute", json={**binding(plan), "fail_task_id": "T2"}), 202)
    second_id = second["run_id"]
    assert first_id != second_id
    for initial in (first, second):
        assert initial["status"] == "RUNNING" and initial["last_seq"] == 0
        assert all(n["status"] == "PENDING" for n in initial["nodes"])
    path = f"/api/dag/runs/{second_id}/events"
    with client.stream("GET", path) as r:
        prefix = []
        for event in frames(r):
            prefix.append(event)
            if event[0] == "snapshot":
                if any(n["task_id"] == "T2" and n["status"] == "FAILED" for n in event[2]["nodes"]):
                    break
            elif event[0] == "node_updated":
                if (event[2]["node"]["task_id"], event[2]["node"]["status"]) == ("T2", "FAILED"):
                    break
    refreshed = checked(client.get("/api/dag/runs/latest"), 200)["run"]
    assert refreshed["run_id"] == second_id and refreshed["status"] == "RUNNING"
    assert refreshed["risk_scan_result"] is None
    with client.stream("GET", path) as r:
        suffix = list(frames(r))
    assert suffix[0][0] == "snapshot" and suffix[0][1] >= prefix[-1][1]
    assert suffix[-1][0] == "run_finished"
    assert [seq for _, seq, _ in suffix] == list(range(suffix[0][1], 12))
    r2 = get_run(client, second_id)
    assert r2["status"] == "FAILED" and r2["last_seq"] == 11 and r2["risk_scan_result"] is None
    assert {n["task_id"]: n["status"] for n in r2["nodes"]} == {
        "T1": "SUCCESS", "T2": "FAILED", "T3": "SUCCESS", "T4": "SKIPPED",
        "T5": "SUCCESS", "T6": "SKIPPED",
    }
    for node in (r2["nodes"][3], r2["nodes"][5]):
        assert "T2" in node["message"]
        assert all(node[k] is None for k in ("actual_start_offset_ms", "actual_end_offset_ms",
                                             "actual_ms", "scan_ms", "started_at", "finished_at"))
    assert get_run(client, first_id) == r1
    return {"health": health, "summary": summary, "plan": plan, "first_202": first,
            "first_final": r1, "second_202": second, "second_refresh": refreshed,
            "second_final": r2, "second_first_connection": prefix,
            "second_reconnected": suffix, "first_result_unchanged": True}


def test_golden_http_normal_then_t2_fault_with_refresh(tmp_path):
    with live_server(tmp_path / "golden.db") as (_, client):
        golden_sequence(client)


def test_multi_fault_snapshot_and_independent_failures(tmp_path):
    with live_server(tmp_path / "many.db") as (_, client):
        checked(client.put("/api/tasks", json={"tasks": draft(client, 300)}), 200)
        plan = checked(client.post("/api/dag/dry-run", json={"max_workers": 2}), 200)
        started = checked(client.post("/api/dag/execute", json={
            **binding(plan), "fail_task_id": None, "fail_task_ids": ["T5", "T2", "T4", "T2"],
        }), 202)
        path = "/api/dag/runs/" + started["run_id"]
        with client.stream("GET", path + "/events") as response:
            updates = list(frames(response))
        assert updates[0][0] == "snapshot" and updates[-1][0] == "run_finished"
        for snapshot in (started, updates[0][2]):
            assert snapshot["fail_task_ids"] == ["T2", "T4", "T5"]
            assert snapshot["fail_task_id"] is None
        result = checked(client.get(path), 200)["run"]
        assert checked(client.get("/api/dag/runs/latest"), 200)["run"] == result
        with client.stream("GET", path + "/events") as response:
            assert list(frames(response)) == [("snapshot", result["last_seq"], result)]
        assert result["status"] == "FAILED" and result["risk_scan_result"] is None
        assert result["fail_task_ids"] == ["T2", "T4", "T5"] and result["fail_task_id"] is None
        nodes = {node["task_id"]: node for node in result["nodes"]}
        assert {i: n["status"] for i, n in nodes.items()} == {
            "T1": "SUCCESS", "T2": "FAILED", "T3": "SUCCESS",
            "T4": "SKIPPED", "T5": "FAILED", "T6": "SKIPPED",
        }
        for i in ("T2", "T5"):
            assert nodes[i]["started_at"] and nodes[i]["finished_at"] and nodes[i]["actual_ms"] > 0
        for i in ("T4", "T6"):
            assert all(nodes[i][field] is None for field in ("started_at", "finished_at", "actual_ms"))
        assert "节点 T2, T5 执行失败" in result["error_message"]
        assert "2 个节点（T4, T6）" in result["error_message"]
        assert updates[-1][2]["error_message"] == result["error_message"]


def test_single_fault_history_migrates_and_new_runs_survive_restart(tmp_path):
    path = tmp_path / "history.db"
    with TestClient(create_app(path)) as client:
        checked(client.post("/api/data/init", json={"count": 1000}), 200)
        checked(client.put("/api/tasks", json={"tasks": draft(client, 100)}), 200)
        history = []
        for targets in (["T6"], ["T1"], []):
            if not targets:
                # A successful scan over these transactions has exactly zero hits.
                with client.app.state.repo.db.transaction(write=True) as conn:
                    conn.execute("UPDATE transactions SET amount_cents=1")
            body = {"fail_task_id": targets[0]} if targets else {"fail_task_ids": []}
            accepted = checked(client.post("/api/dag/execute", json=body), 202)
            result = terminal(client, accepted["run_id"])
            assert result["fail_task_ids"] == targets
            history.append(result)

    # Recreate the previous on-disk schema, keeping the original scalar and completed runs.
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("ALTER TABLE execution_runs DROP COLUMN fail_task_ids_json")
        conn.commit()
    with TestClient(create_app(path)) as client:
        checked(client.post("/api/data/init", json={"count": 2000, "reset_tasks": True}), 200)
        configuration = checked(client.get("/api/tasks"), 200)
        listing = run_list(client)
        assert listing["next_cursor"] is None
        downstream, unscanned, zero = history
        hits = downstream["risk_scan_result"]["flagged_count"]
        assert downstream["status"] == unscanned["status"] == "FAILED" and hits > 0
        assert zero["status"] == "SUCCESS"
        summary_fields = ("run_id", "status", "created_at", "started_at",
                          "actual_total_ms", "tx_count", "max_workers")
        for row, old, count in zip(listing["runs"], reversed(history), [0, None, hits], strict=True):
            assert row == {**{key: old[key] for key in summary_fields}, "flagged_count": count}
            assert all(datetime.fromisoformat(row[key]).utcoffset() is not None
                       for key in ("created_at", "started_at"))
        for old in history:
            assert get_run(client, old["run_id"]) == old
        assert checked(client.get("/api/tasks"), 200) == configuration
        compatible = checked(client.post("/api/dag/execute", json={
            "fail_task_id": "T1", "fail_task_ids": ["T1", "T1"],
        }), 202)
        assert compatible["fail_task_ids"] == ["T1"] and compatible["fail_task_id"] == "T1"
        terminal(client, compatible["run_id"])
        multi = checked(client.post("/api/dag/execute", json={"fail_task_ids": ["T3", "T2"]}), 202)
        latest = terminal(client, multi["run_id"])
        assert [n["task_id"] for n in latest["nodes"] if n["status"] == "FAILED"] == ["T2", "T3"]
    with TestClient(create_app(path)) as client:
        assert checked(client.get("/api/dag/runs/latest"), 200)["run"] == latest
        assert latest["fail_task_ids"] == ["T2", "T3"] and latest["fail_task_id"] is None


def test_run_list_empty_and_invalid_parameters(api):
    assert run_list(api) == {"runs": [], "next_cursor": None}
    for field, values in (("limit", ["0", "101", "-1", "1.0", "2.5", "abc", ""]),
                          ("before", ["missing", ""])):
        for value in values:
            response = api.get("/api/dag/runs", params={field: value})
            error = checked(response, 400, "INVALID_PARAMETER")
            assert error["details"]["field"] == field


def test_run_list_cursor_follows_creation_order_across_inserts(api):
    repo = api.app.state.repo
    workspace = repo.workspace()
    plan = build_plan(workspace, 2)
    template = _initial_snapshot(plan, [])

    def insert(run_id, status):
        # Reuse one timestamp for every row, including the batch inserted between pages.
        repo.create_run({**template, "run_id": run_id, "status": status}, workspace["tasks"], plan)

    # Ascending IDs are newest first, the opposite of a descending ID tiebreaker.
    ids = [f"run_{number:02}" for number in range(1, 22)]
    for run_id in reversed(ids):
        insert(run_id, "FAILED")
    insert("in_progress", "RUNNING")
    first = run_list(api)
    assert [row["run_id"] for row in first["runs"]] == ids[:20]
    assert first["next_cursor"] == ids[19]
    insert("just_finished", "FAILED")
    assert run_list(api, before="in_progress") == first
    single = run_list(api, limit=1)
    assert [row["run_id"] for row in single["runs"]] == ["just_finished"]
    assert single["next_cursor"] == "just_finished"
    last = run_list(api, before=first["next_cursor"], limit=1)
    assert [row["run_id"] for row in last["runs"]] == ids[20:]
    assert last["runs"][0]["actual_total_ms"] is None and last["next_cursor"] is None
    assert run_list(api, before=ids[-1]) == {"runs": [], "next_cursor": None}
    full = run_list(api, limit=100)
    assert [row["run_id"] for row in full["runs"]] == ["just_finished", *ids]
    assert full["next_cursor"] is None

