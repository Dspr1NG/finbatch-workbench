"""A single dispatcher serializes committed node transitions for each batch."""

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from functools import wraps
from typing import Protocol
from uuid import uuid4

from app.domain import DomainError, StateStoreFailure, check_versions, invalid, unavailable, utc_now
from app.engine import dag_analyzer, risk_scanner


logger = logging.getLogger(__name__)
TERMINAL = {"SUCCESS", "FAILED", "SKIPPED"}
PLAN_KEY = re.compile(r"v1:([1-9][0-9]*):([1-9][0-9]*):([1-6])")
TIME_FIELDS = (
    "started_at", "finished_at", "actual_start_offset_ms", "actual_end_offset_ms",
    "actual_ms", "scan_ms",
)


class ExecutionStore(Protocol):
    def workspace(self) -> dict: ...
    def init_data(self, count: int, reset_tasks: bool, seed: int | None) -> dict: ...
    def save_tasks(self, tasks: list[dict], expected_config_version: int | None = None) -> dict: ...
    def reset_tasks(self) -> dict: ...
    def read_transactions(self) -> list[dict]: ...
    def create_run(self, initial: dict, tasks: list[dict], plan: dict) -> None: ...
    def commit_transition(self, run_id: str, nodes: list[dict], run_fields: dict) -> None: ...


class Notifications(Protocol):
    def publish(self, run_id: str, event_name: str, payload: dict) -> None: ...
    def close_run(self, run_id: str) -> None: ...


async def _finish_before_cancel(task):
    """A disconnected requester cannot abandon a transaction running in a thread."""
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                continue
            except Exception:
                break
        if not task.cancelled():
            task.exception()  # Consume failures even if the caller has gone away.
        raise


def _workspace_write(method):
    @wraps(method)
    async def guarded(self, *args, **kwargs):
        async with self._write_lock:
            self.check_health()
            if self.active_run_id:
                raise DomainError(409, "RUN_IN_PROGRESS", "已有批次正在运行", {
                    "active_run_id": self.active_run_id,
                })

            async def apply():
                try:
                    return await method(self, *args, **kwargs)
                except StateStoreFailure:
                    logger.exception("Workspace storage failure")
                    self._freeze()
                    self.check_health()

            # Keep the lock through commit/rollback and, for execute, through
            # background dispatch, even if the original HTTP task is cancelled.
            return await _finish_before_cancel(asyncio.create_task(apply()))
    return guarded


def _fault_targets(params: dict, workspace: dict) -> list[str]:
    valid = {task["task_id"] for task in workspace["tasks"]}
    single = params.get("fail_task_id")
    if single is not None and (not isinstance(single, str) or single not in valid):
        raise invalid("fail_task_id", "故障节点必须是 T1 至 T6")
    if "fail_task_ids" not in params:
        return [] if single is None else [single]

    requested = params["fail_task_ids"]
    if not isinstance(requested, list) or any(not isinstance(i, str) or i not in valid for i in requested):
        raise invalid("fail_task_ids", "故障节点列表只能包含 T1 至 T6")
    targets = sorted(set(requested))
    if single is not None and targets != [single]:
        raise invalid("fail_task_ids", "故障节点列表与单节点参数不一致")
    return targets


def _check_parameters(params: dict, workspace: dict) -> list[str]:
    workers = params.get("max_workers", 2)
    if not 1 <= workers <= 6:
        raise invalid("max_workers", "并发数必须在 1 到 6 之间")
    targets = _fault_targets(params, workspace)

    versions = ("data_version", "config_version")
    planned_workers = None
    if "plan_key" in params:
        key = params["plan_key"]
        parsed = PLAN_KEY.fullmatch(key) if isinstance(key, str) else None
        if not parsed:
            raise invalid("plan_key", "请使用保存态预演返回的完整标识")
        for index, field in enumerate(versions, start=1):
            expected = "expected_" + field
            if params.get(expected) is None:
                raise invalid(expected, "绑定预演需要同时声明流水及配置版本")
            if str(params[expected]) != parsed[index]:
                raise invalid("plan_key", "预演标识与请求声明的版本不一致")
        planned_workers = int(parsed[3])

    check_versions(workspace, expected_data_version=params.get("expected_data_version"),
                   expected_config_version=params.get("expected_config_version"),
                   message="数据或配置版本已变更，请重新预演")
    if planned_workers is not None and workers != planned_workers:
        raise DomainError(409, "PLAN_MISMATCH", "执行并发数与绑定预演不一致", {
            "planned_max_workers": planned_workers, "requested_max_workers": workers,
        })
    return targets


def _initial_snapshot(plan: dict, fail_task_ids: list[str]) -> dict:
    fields = (
        "max_workers", "data_version", "config_version", "tx_count", "serial_total_ms",
        "parallel_total_ms", "cpm_min_total_ms", "critical_paths", "critical_nodes",
        "critical_edges",
    )
    now = utc_now()
    nodes = [
        {**item, **dict.fromkeys(TIME_FIELDS), "status": "PENDING", "message": None}
        for item in sorted(plan["schedule"], key=lambda n: n["task_id"])
    ]
    return {
        **{k: plan[k] for k in fields},
        "run_id": "run_" + uuid4().hex, "status": "RUNNING", "last_seq": 0,
        "created_at": now, "started_at": now, "finished_at": None, "actual_total_ms": None,
        "fail_task_ids": fail_task_ids, "fail_task_id": fail_task_ids[0] if len(fail_task_ids) == 1 else None,
        "error_message": None, "nodes": nodes,
        "risk_scan_result": None,
    }


@dataclass
class Batch:
    run_id: str
    nodes: dict[str, dict]
    priority: list[str]
    workers: int
    fail_ids: frozenset[str]
    origin: float
    seq: int = 0

    def skipped_after(self, failed_id: str) -> list[dict]:
        # Traverse this batch's frozen edges. A descendant of a failed node
        # cannot have started: every dependency must first commit SUCCESS.
        affected = {failed_id}
        frontier = [failed_id]
        while frontier:
            upstream = frontier.pop()
            for task_id, node in self.nodes.items():
                if task_id not in affected and upstream in node["dependencies"]:
                    affected.add(task_id)
                    frontier.append(task_id)
        return [
            {**self.nodes[i], "status": "SKIPPED",
             "message": f"上游节点 {failed_id} 执行失败，已熔断跳过"}
            for i in sorted(affected) if self.nodes[i]["status"] == "PENDING"
        ]


class Coordinator:
    def __init__(
        self, repo: ExecutionStore, broker: Notifications, *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        self.repo = repo
        self.broker = broker
        self.clock = clock
        self.sleep = sleep
        self._write_lock = asyncio.Lock()
        self.active_run_id = None
        self._store_failed = False
        self._runner = None

    def _freeze(self) -> None:
        self._store_failed = True
        if self.active_run_id is not None:
            self.broker.close_run(self.active_run_id)

    def check_health(self) -> None:
        if self._store_failed:
            raise unavailable(self.active_run_id)

    def check_subscription(self, run_id: str) -> None:
        if self.active_run_id == run_id:
            self.check_health()

    @_workspace_write
    async def init_data(self, params: dict) -> dict:
        count = params.get("count", 3000)
        if not 1000 <= count <= 5000:
            raise invalid("count", "流水条数必须在 1000 到 5000 之间")
        return await asyncio.to_thread(
            self.repo.init_data, count, params.get("reset_tasks", False), params.get("seed")
        )

    @_workspace_write
    async def save_tasks(self, tasks: list[dict], expected_config_version: int | None = None) -> dict:
        workspace = await asyncio.to_thread(self.repo.workspace)
        normalized = dag_analyzer.normalize_tasks(tasks, workspace["tx_count"])
        return await asyncio.to_thread(self.repo.save_tasks, normalized, expected_config_version)

    @_workspace_write
    async def reset_tasks(self) -> dict:
        return await asyncio.to_thread(self.repo.reset_tasks)

    @_workspace_write
    async def execute(self, params: dict) -> dict:
        workspace = await asyncio.to_thread(self.repo.workspace)
        targets = _check_parameters(params, workspace)
        plan = dag_analyzer.build_plan(workspace, params.get("max_workers", 2))
        initial = _initial_snapshot(plan, targets)
        batch = Batch(
            initial["run_id"], {n["task_id"]: n for n in initial["nodes"]},
            dag_analyzer.ready_order(workspace["tasks"]), initial["max_workers"],
            frozenset(targets), self.clock(),
        )
        await asyncio.to_thread(self.repo.create_run, initial, workspace["tasks"], plan)
        self.active_run_id = batch.run_id
        try:
            self._schedule(batch)
        except Exception:
            logger.exception("Could not start dispatcher for %s", batch.run_id)
            reason = "后台调度未能启动"
            skipped = [{**n, "status": "SKIPPED", "message": reason}
                       for n in batch.nodes.values()]
            try:
                await self._commit(batch, skipped, system_error=reason)
            except StateStoreFailure:
                self._freeze()
        # All transitions stage replacement dictionaries, so the accepted
        # snapshot remains the six original PENDING nodes, even on failure.
        return initial

    def _schedule(self, batch: Batch) -> None:
        coroutine = self._dispatch(batch)
        try:
            self._runner = asyncio.create_task(coroutine)
        except BaseException:
            coroutine.close()
            raise

    def _scan(self) -> dict:
        begin = self.clock()
        result = risk_scanner.scan_transactions(self.repo.read_transactions())
        result["scan_ms"] = max(1, round((self.clock() - begin) * 1000))
        return result

    async def _wait_until(self, deadline: float) -> None:
        while (remaining := deadline - self.clock()) > 0:
            await self.sleep(remaining)

    async def _perform(self, batch: Batch, node: dict, start: float) -> tuple[dict, dict | None]:
        task_id = node["task_id"]
        duration = node["estimated_ms"]
        result = None
        message = None
        try:
            if task_id in batch.fail_ids:
                await self._wait_until(self.clock() + round(duration * 0.6) / 1000)
                message = f"模拟执行失败：节点 {task_id} 触发故障熔断演练"
            elif node["is_dynamic"]:
                result = await asyncio.to_thread(self._scan)
                await self._wait_until(start + duration / 1000)
            else:
                # Persisting RUNNING can take time. Simulated work starts only
                # after dispatch, and gets its entire requested interval.
                await self._wait_until(self.clock() + duration / 1000)
        except Exception as exc:
            # Read/compute errors are local to the node. State writes are done
            # only by the dispatcher and have a separate storage fault path.
            logger.exception("Task %s failed in %s", task_id, batch.run_id)
            result = None
            message = f"节点 {task_id} 执行失败：{exc}"
        finish = self.clock()
        scan_ms = result["scan_ms"] if result is not None else None
        return {
            **node, "status": "FAILED" if message else "SUCCESS", "message": message,
            "finished_at": utc_now(), "actual_end_offset_ms": round((finish - batch.origin) * 1000),
            "actual_ms": max(scan_ms or 0, round((finish - start) * 1000)), "scan_ms": scan_ms,
        }, result

    async def _dispatch(self, batch: Batch) -> None:
        running = {}
        try:
            while self.active_run_id == batch.run_id and not self._store_failed:
                for task_id in batch.priority:
                    if len(running) >= batch.workers:
                        break
                    node = batch.nodes[task_id]
                    if node["status"] != "PENDING" or any(
                        batch.nodes[p]["status"] != "SUCCESS" for p in node["dependencies"]
                    ):
                        continue
                    start = self.clock()
                    node = {**node, "status": "RUNNING", "started_at": utc_now(),
                            "actual_start_offset_ms": round((start - batch.origin) * 1000)}
                    await self._commit(batch, [node])
                    running[task_id] = asyncio.create_task(self._perform(batch, node, start))

                await asyncio.wait(running.values(), return_when=asyncio.FIRST_COMPLETED)
                for task_id, worker in list(running.items()):
                    if worker.done():
                        node, scan_result = worker.result()
                        del running[task_id]
                        updates = [node]
                        if node["status"] == "FAILED":
                            updates.extend(batch.skipped_after(task_id))
                        await self._commit(batch, updates, scan_result)
        except StateStoreFailure:
            logger.exception("State commit failed in %s; leaving last durable state", batch.run_id)
            self._freeze()
        finally:
            # Workers only return values. Even a concurrent completion after a
            # failed commit cannot write state, advance seq, or announce events.
            if running:
                await asyncio.gather(*running.values(), return_exceptions=True)

    async def _commit(
        self, batch: Batch, changes: list[dict], scan_result: dict | None = None,
        system_error: str | None = None,
    ) -> None:
        nodes = {**batch.nodes, **{n["task_id"]: n for n in changes}}
        finished = all(n["status"] in TERMINAL for n in nodes.values())
        fields = {"last_seq": batch.seq + len(changes) + int(finished)}
        if scan_result is not None:
            fields["risk_scan_result"] = scan_result
        if finished:
            failed = [n["task_id"] for n in nodes.values() if n["status"] == "FAILED"]
            skipped = [n["task_id"] for n in nodes.values() if n["status"] == "SKIPPED"]
            reason = system_error
            if failed:
                reason = f"节点 {', '.join(failed)} 执行失败，已熔断跳过下游 {len(skipped)} 个节点"
                if skipped:
                    reason += f"（{', '.join(skipped)}）"
            fields.update(status="FAILED" if reason else "SUCCESS", error_message=reason,
                          actual_total_ms=round((self.clock() - batch.origin) * 1000),
                          finished_at=utc_now())
        await asyncio.to_thread(self.repo.commit_transition, batch.run_id, changes, fields)
        first_seq = batch.seq + 1
        batch.nodes = nodes
        batch.seq = fields["last_seq"]
        if finished:
            self.active_run_id = None
        for seq, node in enumerate(changes, first_seq):
            event = {"run_id": batch.run_id, "seq": seq, "node": node}
            if node["task_id"] == "T4" and scan_result is not None:
                event["risk_scan_result"] = scan_result
            self.broker.publish(batch.run_id, "node_updated", event)
        if finished:
            final = {k: fields[k] for k in ("status", "finished_at", "actual_total_ms", "error_message")}
            self.broker.publish(batch.run_id, "run_finished", {
                "run_id": batch.run_id, "seq": batch.seq, **final,
            })

    async def shutdown(self) -> None:
        if self._runner is not None:
            await _finish_before_cancel(self._runner)

