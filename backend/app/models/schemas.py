"""Strict JSON contracts for FinBatch's public API."""

from typing import Annotated, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


def _provided_version(value: object) -> int:
    if type(value) is not int:
        raise ValueError("显式版本必须为整数")
    return value


# An omitted precondition has no value. JSON null is not a valid version.
ExpectedVersion = Annotated[int | SkipJsonSchema[None], BeforeValidator(_provided_version)]


class InitData(Input):
    count: int = 3000
    reset_tasks: bool = False
    seed: int | None = None


class TaskInput(Input):
    task_id: str
    dependencies: list[str]
    estimated_ms: int | None = None


class SaveTasks(Input):
    tasks: list[TaskInput]
    expected_config_version: ExpectedVersion = None


class DryRun(Input):
    max_workers: int = 2
    tasks: list[TaskInput] | None = None


class Execute(Input):
    max_workers: int = 2
    fail_task_id: str | None = None
    fail_task_ids: list[str] = Field(default_factory=list)
    expected_data_version: ExpectedVersion = None
    expected_config_version: ExpectedVersion = None
    plan_key: str | None = None


class Versions(BaseModel):
    data_version: int
    config_version: int


class Health(Versions):
    status: Literal["ok"]
    initialized: bool
    active_run_id: str | None


class Dataset(Versions):
    tx_count: int


class Summary(Dataset):
    by_risk_level: dict[str, int]
    by_tx_type: dict[str, int]
    t4_estimated_ms: int
    t4_estimate_formula: str


class Task(BaseModel):
    task_id: str
    name: str
    estimated_ms: int
    dependencies: list[str]
    is_dynamic: bool


class SavedTask(Task):
    description: str


class Workspace(Dataset):
    tasks: list[SavedTask]


class ScheduledTask(Task):
    planned_start_ms: int
    planned_end_ms: int
    worker_slot: int
    is_critical: bool


class PlanMetrics(Dataset):
    max_workers: int
    serial_total_ms: int
    parallel_total_ms: int
    cpm_min_total_ms: int
    critical_paths: list[list[str]]
    critical_nodes: list[str]
    critical_edges: list[list[str]]


class Plan(PlanMetrics):
    is_draft: bool
    plan_key: str | None
    saved_ms: int
    speedup_ratio: float
    schedule: list[ScheduledTask]


class Rule(BaseModel):
    rule_code: str
    rule_name: str
    threshold_desc: str


class Anomaly(BaseModel):
    tx_id: str
    account_id: str
    tx_type: str
    amount_cents: int
    risk_level: str
    hit_rules: list[str]


class ScanResult(BaseModel):
    total_scanned: int
    flagged_count: int
    flagged_rate: float
    flagged_total_amount_cents: int
    scan_ms: int
    rule_definitions: list[Rule]
    rule_hit_counts: dict[str, int]
    by_risk_level: dict[str, int]
    by_tx_type: dict[str, int]
    top_anomalies: list[Anomaly]


class Node(ScheduledTask):
    status: Literal["PENDING", "RUNNING", "SUCCESS", "FAILED", "SKIPPED"]
    actual_start_offset_ms: int | None
    actual_end_offset_ms: int | None
    actual_ms: int | None
    scan_ms: int | None
    started_at: str | None
    finished_at: str | None
    message: str | None


class RunDetail(PlanMetrics):
    run_id: str
    status: Literal["RUNNING", "SUCCESS", "FAILED"]
    fail_task_id: str | None
    fail_task_ids: list[str]
    actual_total_ms: int | None
    error_message: str | None
    last_seq: int
    created_at: str
    started_at: str
    finished_at: str | None
    nodes: list[Node]
    risk_scan_result: ScanResult | None


class RunEnvelope(BaseModel):
    run: RunDetail | None


class HistoryRun(BaseModel):
    run_id: str
    status: Literal["SUCCESS", "FAILED"]
    created_at: str
    started_at: str | None
    actual_total_ms: int | None
    tx_count: int
    max_workers: int
    flagged_count: int | None


class RunHistoryPage(BaseModel):
    runs: list[HistoryRun]
    next_cursor: str | None
