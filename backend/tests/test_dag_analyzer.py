from copy import deepcopy

import pytest

from app.domain import DomainError
from app.engine.dag_analyzer import CycleDetectedError, build_plan, normalize_tasks


def draft():
    inputs = [
        ("T1", 800, []),
        ("T2", 1200, ["T1"]),
        ("T3", 1500, ["T1"]),
        ("T4", None, ["T2", "T3"]),
        ("T5", 1000, ["T3"]),
        ("T6", 600, ["T4", "T5"]),
    ]
    return [
        {"task_id": task_id, "estimated_ms": ms, "dependencies": deps}
        for task_id, ms, deps in inputs
    ]


def plan(count=3000, workers=2, tasks=None):
    return build_plan({
        "data_version": 2, "config_version": 3,
        "tx_count": count, "tasks": tasks if tasks is not None else draft(),
    }, workers)


def windows(plan):
    return [(t["task_id"], t["planned_start_ms"], t["planned_end_ms"], t["worker_slot"])
            for t in plan["schedule"]]


def test_default_two_slots_and_one_slot_share_cpm():
    two = plan()
    assert two["critical_paths"] == [["T1", "T3", "T4", "T6"]]
    assert two["critical_edges"] == [["T1", "T3"], ["T3", "T4"], ["T4", "T6"]]
    assert two["plan_key"] == "v1:2:3:2"
    assert (two["serial_total_ms"], two["parallel_total_ms"], two["cpm_min_total_ms"]) == (
        6600, 4400, 4400,
    )
    assert windows(two) == [
        ("T1", 0, 800, 1), ("T3", 800, 2300, 1), ("T2", 800, 2000, 2),
        ("T4", 2300, 3800, 1), ("T5", 2300, 3300, 2), ("T6", 3800, 4400, 1),
    ]
    one = plan(workers=1)
    assert (one["serial_total_ms"], one["parallel_total_ms"], one["cpm_min_total_ms"]) == (
        6600, 6600, 4400,
    )
    assert [row[0] for row in windows(one)] == ["T1", "T3", "T2", "T4", "T5", "T6"]
    assert all(row[3] == 1 for row in windows(one))


def test_tied_critical_paths_and_noncritical_shortcut():
    tasks = draft()
    tasks[-1]["dependencies"].append("T1")  # Both ends critical, but the shortcut has slack.
    tied = plan(count=1750, tasks=tasks)
    assert tied["critical_paths"] == [["T1", "T3", "T4", "T6"], ["T1", "T3", "T5", "T6"]]
    assert tied["critical_nodes"] == ["T1", "T3", "T4", "T5", "T6"]
    assert tied["critical_edges"] == [
        ["T1", "T3"], ["T3", "T4"], ["T3", "T5"], ["T4", "T6"], ["T5", "T6"],
    ]
    assert tied["serial_total_ms"] == 6100
    assert tied["parallel_total_ms"] == tied["cpm_min_total_ms"] == 3900
    serial_order = [row[0] for row in windows(plan(1750, 1, tasks))]
    assert serial_order.index("T4") < serial_order.index("T5")
    assert plan(count=1000)["critical_paths"] == [["T1", "T3", "T5", "T6"]]


def test_h01_independent_tasks_exact_resource_windows():
    tasks = draft()
    for task in tasks:
        task["dependencies"] = []
    result = plan(tasks=list(reversed(tasks)))
    assert result["critical_paths"] == [["T3"], ["T4"]]
    assert result["critical_edges"] == []
    assert result["serial_total_ms"] == 6600
    assert result["cpm_min_total_ms"] == 1500
    assert result["parallel_total_ms"] == 3300
    assert windows(result) == [
        ("T3", 0, 1500, 1), ("T4", 0, 1500, 2),
        ("T2", 1500, 2700, 1), ("T5", 1500, 2500, 2),
        ("T1", 2500, 3300, 2), ("T6", 2700, 3300, 1),
    ]


def test_h01_early_release_after_shortened_t3():
    tasks = draft()
    tasks[2]["estimated_ms"] = 300
    result = plan(tasks=tasks)
    assert result["serial_total_ms"] == 5400
    assert result["parallel_total_ms"] == result["cpm_min_total_ms"] == 4100
    assert result["critical_paths"] == [["T1", "T2", "T4", "T6"]]
    times = {t["task_id"]: t for t in result["schedule"]}
    assert times["T3"]["planned_end_ms"] == times["T5"]["planned_start_ms"] == 1100
    assert times["T2"]["planned_end_ms"] == 2000


@pytest.mark.parametrize(("changes", "expected"), [
    ({"T1": ["T1"]}, ["T1", "T1"]),
    ({"T2": ["T3"], "T3": ["T2"]}, ["T2", "T3", "T2"]),
    ({"T1": ["T6"]}, ["T1", "T6", "T4", "T2", "T1"]),
])
def test_cycle_in_dependency_direction_and_execution_edges(changes, expected):
    tasks = draft()
    for task in tasks:
        if task["task_id"] in changes:
            task["dependencies"] = changes[task["task_id"]]
    with pytest.raises(CycleDetectedError) as err:
        plan(tasks=tasks)
    assert err.value.details == {
        "dependency_chain": expected,
        "cycle_nodes": expected[:-1],
        "cycle_edges": [[b, a] for a, b in zip(expected, expected[1:])],
    }
    for a, b in zip(expected, expected[1:]):
        assert f"{a} 依赖 {b}" in str(err.value)


@pytest.mark.parametrize(("field", "value", "code"), [
    ("estimated_ms", 99, "INVALID_DURATION"),
    ("estimated_ms", 10001, "INVALID_DURATION"),
    ("dependencies", ["T8", "T8"], "INVALID_DEPENDENCY"),
    ("task_id", "T2", "INVALID_PARAMETER"),
])
def test_rejects_invalid_task_definition(field, value, code):
    tasks = draft()
    tasks[0][field] = value
    with pytest.raises(DomainError) as err:
        normalize_tasks(tasks, 3000)
    assert err.value.code == code


def test_normalization_is_pure_and_t4_duration_is_resolved():
    tasks = draft()
    tasks[3].update(estimated_ms=99, dependencies=["T3", "T3"])
    before = deepcopy(tasks)
    normalized = normalize_tasks(tasks, 1750)
    assert tasks == before
    assert normalized[3]["dependencies"] == ["T3"]
    assert normalized[3]["estimated_ms"] == 1000
