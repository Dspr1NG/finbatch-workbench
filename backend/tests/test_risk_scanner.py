import pytest

from app.engine.risk_scanner import estimate_t4_ms, scan_transactions


R1 = "HIGH_RISK_LARGE_TX"
R2 = "SUPER_LARGE_TRANSFER"
R3 = "MEDIUM_RISK_ABNORMAL"


def transaction(tx_id, tx_type, amount, risk):
    return {"tx_id": tx_id, "account_id": "ACC-" + tx_id, "tx_type": tx_type,
            "amount_cents": amount, "risk_level": risk}


@pytest.mark.parametrize(("count", "ms"), [(0, 400), (1000, 700), (1750, 1000),
                                          (3000, 1500), (5000, 2300)])
def test_dynamic_estimate(count, ms):
    assert estimate_t4_ms(count) == ms


def test_seven_transactions_reconcile_all_rules_and_integer_cents():
    rows = [
        transaction("TX-01", "转账", 60_000_000, "高"),
        transaction("TX-02", "买入", 10_000_000, "高"),
        transaction("TX-03", "卖出", 9_999_999, "高"),
        transaction("TX-04", "买入", 30_000_000, "中"),
        transaction("TX-05", "卖出", 29_999_999, "中"),
        transaction("TX-06", "转账", 50_000_000, "低"),
        transaction("TX-07", "买入", 80_000_000, "低"),
    ]
    result = scan_transactions(rows)
    assert result["total_scanned"] == 7
    assert result["flagged_count"] == 4
    assert result["flagged_total_amount_cents"] == 150_000_000
    assert result["flagged_rate"] == 0.5714
    assert result["rule_hit_counts"] == {R1: 2, R2: 2, R3: 1}
    assert result["by_risk_level"] == {"高": 2, "中": 1, "低": 1}
    assert result["by_tx_type"] == {"转账": 2, "买入": 2, "卖出": 0}
    assert [(row["tx_id"], row["hit_rules"]) for row in result["top_anomalies"]] == [
        ("TX-01", [R1, R2]), ("TX-06", [R2]), ("TX-04", [R3]), ("TX-02", [R1]),
    ]
    assert all("hit_rules" not in row for row in rows)


def test_transfer_one_cent_below_and_medium_transfer_at_threshold():
    result = scan_transactions([
        transaction("below", "转账", 49_999_999, "低"),
        transaction("exact", "转账", 50_000_000, "中"),
    ])
    assert result["flagged_count"] == 1
    assert result["flagged_total_amount_cents"] == 50_000_000
    assert result["flagged_rate"] == 0.5
    assert result["rule_hit_counts"] == {R1: 0, R2: 1, R3: 1}
    assert result["top_anomalies"][0]["hit_rules"] == [R2, R3]


@pytest.mark.parametrize("rows", [[], [transaction("small", "买入", 100, "低")]])
def test_scanned_zero_has_complete_empty_result(rows):
    result = scan_transactions(rows)
    assert result["total_scanned"] == len(rows)
    assert result["flagged_rate"] == 0.0
    assert result["flagged_count"] == result["flagged_total_amount_cents"] == 0
    assert result["rule_hit_counts"] == {R1: 0, R2: 0, R3: 0}
    assert result["top_anomalies"] == []
