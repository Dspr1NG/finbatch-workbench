"""Application errors shared by the engine, repository and HTTP adapter."""

from datetime import UTC, datetime


class DomainError(Exception):
    def __init__(self, status: int, code: str, message: str, details: dict):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details


def invalid(field: str, reason: str) -> DomainError:
    return DomainError(400, "INVALID_PARAMETER", f"参数 {field} 无效：{reason}",
                       {"field": field, "reason": reason})


def check_versions(current: dict, *, expected_data_version: int | None = None,
                   expected_config_version: int | None = None, message: str) -> None:
    if (expected_data_version not in (None, current["data_version"])
            or expected_config_version not in (None, current["config_version"])):
        raise DomainError(409, "STALE_VERSION", message, {
            "expected_data_version": expected_data_version, "current_data_version": current["data_version"],
            "expected_config_version": expected_config_version, "current_config_version": current["config_version"],
        })


def unavailable(run_id: str | None) -> DomainError:
    return DomainError(503, "STORAGE_UNAVAILABLE", "存储暂不可用", {"run_id": run_id})


class StateStoreFailure(Exception):
    """The repository cannot reliably read or persist application state."""


class TaskReadFailure(Exception):
    """T4 could not read its transaction input."""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
