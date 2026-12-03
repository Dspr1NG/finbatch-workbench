"""Immutable task templates and fixed risk rules for the workbench."""

from typing import NamedTuple


_TASKS = (
    ("T1", "行情数据同步", "模拟拉取收盘行情基准数据", 800, ()),
    ("T2", "交易流水清洗", "模拟对日终原始流水进行格式校验与去重", 1200, ("T1",)),
    ("T3", "账户持仓核算", "模拟计算各账户最新资产与持仓分布", 1500, ("T1",)),
    ("T4", "高风险交易规则扫描", "真实读取模拟流水数据，筛选高风险异常交易并生成统计摘要", None, ("T2", "T3")),
    ("T5", "资金流动性评估", "模拟评估整体资金敞口与流动性指标", 1000, ("T3",)),
    ("T6", "日终风控报表归档", "模拟汇总风控扫描与流动性评估结果并归档", 600, ("T4", "T5")),
)


def default_tasks() -> list[dict]:
    """Return fresh records so a draft cannot modify the defaults."""
    return [
        {
            "task_id": task_id,
            "name": name,
            "description": description,
            "estimated_ms": duration,
            "dependencies": list(dependencies),
            "is_dynamic": duration is None,
        }
        for task_id, name, description, duration, dependencies in _TASKS
    ]


class RiskRule(NamedTuple):
    code: str
    name: str
    description: str
    field: str
    value: str
    minimum_cents: int


RISK_RULES = (
    RiskRule("HIGH_RISK_LARGE_TX", "高危账户大额交易", "高风险账户且金额 ≥ ¥100,000",
             "risk_level", "高", 10_000_000),
    RiskRule("SUPER_LARGE_TRANSFER", "单笔超大额转账", "转账类型且金额 ≥ ¥500,000",
             "tx_type", "转账", 50_000_000),
    RiskRule("MEDIUM_RISK_ABNORMAL", "中危账户异常大额", "中风险账户且金额 ≥ ¥300,000",
             "risk_level", "中", 30_000_000),
)
