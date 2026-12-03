"""Validate six task definitions and simulate their precedence/resource constraints."""

from functools import cache

from app.config import default_tasks
from app.domain import DomainError, invalid
from app.engine.risk_scanner import estimate_t4_ms


class CycleDetectedError(DomainError):
    def __init__(self, chain: list[str]):
        pairs = list(zip(chain, chain[1:]))
        description = " → ".join(f"{task} 依赖 {dep}" for task, dep in pairs)
        super().__init__(
            400, "CYCLE_DETECTED", f"检测到循环依赖：{description}",
            {
                "dependency_chain": chain,
                "cycle_nodes": chain[:-1],
                "cycle_edges": [[dep, task] for task, dep in pairs],
            },
        )


def _check_cycles(tasks: list[dict]) -> None:
    dependencies = {t["task_id"]: t["dependencies"] for t in tasks}
    stack = []
    checked = set()

    def visit(task_id: str):
        if task_id in checked:
            return
        if task_id in stack:
            raise CycleDetectedError(stack[stack.index(task_id):] + [task_id])
        stack.append(task_id)
        for dependency in dependencies[task_id]:
            visit(dependency)
        stack.pop()
        checked.add(task_id)

    for task_id in dependencies:
        visit(task_id)


def normalize_tasks(tasks: list[dict], tx_count: int) -> list[dict]:
    defaults = default_tasks()
    ids = {t["task_id"] for t in defaults}
    by_id = {t["task_id"]: t for t in tasks}
    if len(tasks) != len(defaults) or by_id.keys() != ids:
        raise invalid("tasks", "必须完整提供 T1 至 T6，每个任务恰好出现一次")

    for task in defaults:
        task_id = task["task_id"]
        edited = by_id[task_id]
        dependencies = list(dict.fromkeys(edited["dependencies"]))
        unknown = [dep for dep in dependencies if dep not in ids]
        if unknown:
            raise DomainError(
                400, "INVALID_DEPENDENCY", f"{task_id} 引用了未知依赖",
                {"task_id": task_id, "invalid_dependencies": unknown},
            )
        task["dependencies"] = dependencies
        duration = edited.get("estimated_ms")
        if task["is_dynamic"]:
            if duration is not None and type(duration) is not int:
                raise invalid("estimated_ms", "T4 的预计耗时只接受整数或空值")
            duration = estimate_t4_ms(tx_count)
        elif type(duration) is not int or not 100 <= duration <= 10_000:
            raise DomainError(
                400, "INVALID_DURATION", f"{task_id} 的预计耗时必须为 100 至 10000 毫秒",
                {"task_id": task_id, "estimated_ms": duration},
            )
        task["estimated_ms"] = duration

    _check_cycles(defaults)
    return defaults


def _successors(tasks: list[dict]) -> dict[str, list[str]]:
    children = {t["task_id"]: [] for t in tasks}
    for task in tasks:
        for dep in task["dependencies"]:
            children[dep].append(task["task_id"])
    return children


def ready_order(tasks: list[dict]) -> list[str]:
    """Shared dispatch priority for validated tasks. Filter this order by readiness."""
    children = _successors(tasks)
    durations = {t["task_id"]: t["estimated_ms"] for t in tasks}

    @cache
    def remaining(task_id: str) -> int:
        return durations[task_id] + max((remaining(c) for c in children[task_id]), default=0)

    return sorted(durations, key=lambda task_id: (-remaining(task_id), task_id))


def _critical_paths(tasks: list[dict], order: list[str]) -> dict:
    by_id = {t["task_id"]: t for t in tasks}
    children = _successors(tasks)
    earliest, finish, latest = {}, {}, {}
    # Positive durations give every predecessor a strictly higher remaining time.
    # The dispatch priority order is therefore also a valid topological order.
    for task_id in order:
        task = by_id[task_id]
        earliest[task_id] = max((finish[dep] for dep in task["dependencies"]), default=0)
        finish[task_id] = earliest[task_id] + task["estimated_ms"]

    cpm = max(finish.values())
    for task_id in reversed(order):
        latest_finish = min((latest[c] for c in children[task_id]), default=cpm)
        latest[task_id] = latest_finish - by_id[task_id]["estimated_ms"]

    critical = {task_id for task_id in order if earliest[task_id] == latest[task_id]}
    edges = sorted([u, v] for u in critical for v in children[u]
                   if v in critical and finish[u] == earliest[v])
    paths = []

    def visit(path: list[str]):
        tail = path[-1]
        if finish[tail] == cpm:
            paths.append(path)
        else:
            for parent, child in edges:
                if parent == tail:
                    visit(path + [child])

    for source in sorted(critical):
        if earliest[source] == 0:
            visit([source])

    return {
        "cpm_min_total_ms": cpm,
        "critical_paths": paths,
        "critical_nodes": sorted(critical),
        "critical_edges": edges,
    }


def _schedule(tasks: list[dict], order: list[str], critical: set[str], workers: int) -> list[dict]:
    pending = {t["task_id"]: t for t in tasks}
    completed = set()
    running = {}
    slots = set(range(1, workers + 1))
    schedule = []
    now = 0
    while pending:
        for task_id in order:
            if not slots:
                break
            if task_id not in pending:
                continue
            task = pending[task_id]
            if not completed.issuperset(task["dependencies"]):
                continue
            slot = min(slots)
            slots.remove(slot)
            end = now + task["estimated_ms"]
            running[slot] = (task_id, end)
            schedule.append({
                "task_id": task_id, "name": task["name"], "dependencies": task["dependencies"],
                "is_dynamic": task["is_dynamic"], "estimated_ms": task["estimated_ms"],
                "planned_start_ms": now, "planned_end_ms": end,
                "worker_slot": slot, "is_critical": task_id in critical,
            })
            del pending[task_id]
        now = min(end for task_id, end in running.values())
        for slot, (task_id, end) in list(running.items()):
            if end == now:
                completed.add(task_id)
                slots.add(slot)
                del running[slot]
    return schedule


def build_plan(workspace: dict, max_workers: int, is_draft: bool = False) -> dict:
    if type(max_workers) is not int or not 1 <= max_workers <= 6:
        raise invalid("max_workers", "必须为 1 至 6 的整数")
    count = workspace["tx_count"]
    tasks = normalize_tasks(workspace["tasks"], count)
    order = ready_order(tasks)
    critical = _critical_paths(tasks, order)
    schedule = _schedule(tasks, order, set(critical["critical_nodes"]), max_workers)
    serial = sum(task["estimated_ms"] for task in tasks)
    parallel = max(row["planned_end_ms"] for row in schedule)
    data_version = workspace["data_version"]
    config_version = workspace["config_version"]
    return {
        "tx_count": count, "data_version": data_version, "config_version": config_version,
        "is_draft": is_draft,
        "plan_key": None if is_draft else f"v1:{data_version}:{config_version}:{max_workers}",
        "max_workers": max_workers, "serial_total_ms": serial, "parallel_total_ms": parallel,
        "saved_ms": serial - parallel, "speedup_ratio": round(serial / parallel, 2),
        **critical, "schedule": schedule,
    }
