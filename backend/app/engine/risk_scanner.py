"""Pure scan and estimate functions. The executor measures I/O and scan time."""

from collections.abc import Iterable, Mapping

from app.config import RISK_RULES


def estimate_t4_ms(tx_count: int) -> int:
    return max(400, round(300 + tx_count * 0.4))


def scan_transactions(rows: Iterable[Mapping]) -> dict:
    rule_counts = {rule.code: 0 for rule in RISK_RULES}
    by_risk_level = {"低": 0, "中": 0, "高": 0}
    by_tx_type = {"买入": 0, "卖出": 0, "转账": 0}
    anomalies = []
    total_scanned = 0
    flagged_cents = 0

    for row in rows:
        total_scanned += 1
        amount = row["amount_cents"]
        hits = [
            rule.code for rule in RISK_RULES
            if row[rule.field] == rule.value and amount >= rule.minimum_cents
        ]
        if hits:
            for code in hits:
                rule_counts[code] += 1
            flagged_cents += amount
            by_risk_level[row["risk_level"]] += 1
            by_tx_type[row["tx_type"]] += 1
            anomalies.append({**row, "hit_rules": hits})

    anomalies.sort(key=lambda row: (-row["amount_cents"], row["tx_id"]))
    return {
        "total_scanned": total_scanned,
        "flagged_count": len(anomalies),
        "flagged_rate": round(len(anomalies) / total_scanned, 4) if total_scanned else 0.0,
        "flagged_total_amount_cents": flagged_cents,
        "rule_definitions": [
            {"rule_code": r.code, "rule_name": r.name, "threshold_desc": r.description}
            for r in RISK_RULES
        ],
        "rule_hit_counts": rule_counts,
        "by_risk_level": by_risk_level,
        "by_tx_type": by_tx_type,
        "top_anomalies": anomalies[:50],
    }
