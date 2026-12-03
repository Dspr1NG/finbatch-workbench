"""H07 compares the public run result with an independent read-only SQL calculation."""

from contextlib import closing
import sqlite3

from fastapi.testclient import TestClient
import pytest

from app.main import create_app


CODES = ("HIGH_RISK_LARGE_TX", "SUPER_LARGE_TRANSFER", "MEDIUM_RISK_ABNORMAL")

MARKS = """
    WITH marks AS (
        SELECT *,
               risk_level='高' AND amount_cents>=10000000 AS r1,
               tx_type='转账' AND amount_cents>=50000000 AS r2,
               risk_level='中' AND amount_cents>=30000000 AS r3
        FROM transactions
    )
"""


def install_cutoff_fixture(db_path):
    # Forty-nine strictly larger amounts, followed by three hits tied for 50th.
    # Insert the cutoff rows out of ID order to catch truncation before sorting.
    categories = [("高", "转账"), ("中", "转账"), ("低", "转账"), ("中", "卖出"), ("高", "买入")]
    rows = []
    for i in range(49):
        risk, kind = categories[i % len(categories)]
        rows.append((f"TOP-{i:02}", f"A-{i}", kind, 60_000_001 + i, risk))
    rows.extend([
        ("TAIL-C", "AC", "买入", 30_000_001, "中"),
        ("TAIL-A", "AA", "卖出", 30_000_001, "中"),
        ("TAIL-B", "AB", "买入", 30_000_001, "中"),
        ("MISS", "AM", "转账", 49_999_999, "低"),
    ])
    with closing(sqlite3.connect(db_path)) as conn, conn:
        conn.execute("DELETE FROM transactions")
        conn.executemany(
            "INSERT INTO transactions(tx_id,account_id,tx_type,amount_cents,risk_level) "
            "VALUES(?,?,?,?,?)", rows,
        )


def expected_from_sql(db_path):
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as conn:
        total, flagged, cents, *rule_counts = conn.execute(MARKS + """
            SELECT count(*), sum(r1 OR r2 OR r3),
                   sum(CASE WHEN r1 OR r2 OR r3 THEN amount_cents ELSE 0 END),
                   sum(r1), sum(r2), sum(r3) FROM marks
        """).fetchone()
        by_level = dict(conn.execute(MARKS + """
            SELECT risk_level, sum(r1 OR r2 OR r3) FROM marks GROUP BY risk_level
        """))
        by_type = dict(conn.execute(MARKS + """
            SELECT tx_type, sum(r1 OR r2 OR r3) FROM marks GROUP BY tx_type
        """))
        top = []
        for tx_id, account, kind, amount, risk, *bits in conn.execute(MARKS + """
            SELECT tx_id, account_id, tx_type, amount_cents, risk_level, r1, r2, r3
            FROM marks WHERE r1 OR r2 OR r3 ORDER BY amount_cents DESC, tx_id ASC LIMIT 50
        """):
            top.append({
                "tx_id": tx_id, "account_id": account, "tx_type": kind,
                "amount_cents": amount, "risk_level": risk,
                "hit_rules": [code for code, hit in zip(CODES, bits) if hit],
            })
    return {
        "total_scanned": total, "flagged_count": flagged,
        "flagged_rate": round(flagged / total, 4), "flagged_total_amount_cents": cents,
        "by_tx_type": by_type, "by_risk_level": by_level,
        "rule_hit_counts": dict(zip(CODES, rule_counts)), "top_anomalies": top,
    }


@pytest.mark.parametrize("dataset", ["default", "tie_at_50_51"])
def test_h07_sql_reconciliation_and_history_after_data_change(tmp_path, dataset):
    db_path = tmp_path / "audit.db"
    with TestClient(create_app(db_path)) as client:
        if dataset == "tie_at_50_51":
            install_cutoff_fixture(db_path)
        expected = expected_from_sql(db_path)
        response = client.post("/api/dag/execute", json={})
        assert response.status_code == 202, response.text
        run_id = response.json()["run_id"]
        url = f"/api/dag/runs/{run_id}"
        events = client.get(url + "/events")
        assert events.status_code == 200
        run = client.get(url).json()["run"]
        assert run["status"] == "SUCCESS"
        result = run["risk_scan_result"]
        assert type(result["flagged_total_amount_cents"]) is int
        assert {key: result[key] for key in expected} == expected
        assert len(result["top_anomalies"]) == 50
        if dataset == "tie_at_50_51":
            assert result["flagged_count"] == 52
            assert result["top_anomalies"][-1]["tx_id"] == "TAIL-A"
        else:
            assert result["total_scanned"] == 3000
            assert 0.05 <= result["flagged_rate"] <= 0.08

        changed = client.post("/api/data/init", json={"count": 1000, "seed": 43})
        assert changed.status_code == 200
        assert changed.json()["data_version"] == run["data_version"] + 1
        assert client.get(url).json()["run"] == run
