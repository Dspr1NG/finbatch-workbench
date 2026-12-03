const ledgerCases = [
  ['高', '转账', 60_000_000],
  ['高', '买入', 10_000_000],
  ['中', '买入', 30_000_000],
  ['低', '转账', 50_000_000],
];
const rules = [
  { rule_code: 'HIGH_RISK_LARGE_TX', rule_name: '高危账户大额交易', threshold_desc: '高风险账户且金额 ≥ ¥100,000' },
  { rule_code: 'SUPER_LARGE_TRANSFER', rule_name: '单笔超大额转账', threshold_desc: '转账类型且金额 ≥ ¥500,000' },
  { rule_code: 'MEDIUM_RISK_ABNORMAL', rule_name: '中危账户异常大额', threshold_desc: '中风险账户且金额 ≥ ¥300,000' },
];
const riskBuckets = () => ({ '低': 0, '中': 0, '高': 0 });
const typeBuckets = () => ({ '买入': 0, '卖出': 0, '转账': 0 });

export function ledger(count, seed = 1) {
  const offset = Math.abs(seed ?? 1) % count;
  const zeroHits = seed === 0 || process.env.FINBATCH_FIXTURE_ZERO_HITS === '1';
  return Array.from({ length: count }, (_, i) => {
    const sample = (i + offset) % count;
    const account = sample % 200;
    const usualRisk = account < 130 ? '低' : account < 180 ? '中' : '高';
    const usualType = sample % 20 < 8 ? '买入' : sample % 20 < 15 ? '卖出' : '转账';
    const risk_level = ledgerCases[account]?.[0] ?? usualRisk;
    const special = zeroHits ? null : ledgerCases[sample];
    return {
      tx_id: 'TX' + String(i + 1).padStart(8, '0'),
      account_id: 'ACC-' + (1001 + account),
      risk_level,
      tx_type: special?.[1] ?? usualType,
      amount_cents: special?.[2] ?? (1000 + sample * 37),
    };
  });
}

export function distributions(rows) {
  const by_risk_level = riskBuckets();
  const by_tx_type = typeBuckets();
  for (const row of rows) {
    by_risk_level[row.risk_level]++;
    by_tx_type[row.tx_type]++;
  }
  return { by_risk_level, by_tx_type };
}

export function scan(rows) {
  const start = performance.now();
  const hits = [];
  const rule_hit_counts = Object.fromEntries(rules.map(rule => [rule.rule_code, 0]));
  for (const row of rows) {
    const hit_rules = [];
    if (row.risk_level === '高' && row.amount_cents >= 10_000_000) hit_rules.push(rules[0].rule_code);
    if (row.tx_type === '转账' && row.amount_cents >= 50_000_000) hit_rules.push(rules[1].rule_code);
    if (row.risk_level === '中' && row.amount_cents >= 30_000_000) hit_rules.push(rules[2].rule_code);
    if (!hit_rules.length) continue;
    for (const rule of hit_rules) rule_hit_counts[rule]++;
    hits.push({ ...row, hit_rules });
  }
  hits.sort((a, b) => b.amount_cents - a.amount_cents || a.tx_id.localeCompare(b.tx_id));
  return {
    total_scanned: rows.length, flagged_count: hits.length, flagged_rate: Number((hits.length / rows.length).toFixed(4)),
    flagged_total_amount_cents: hits.reduce((sum, row) => sum + row.amount_cents, 0),
    rule_hit_counts, rule_definitions: rules, ...distributions(hits), top_anomalies: hits.slice(0, 50),
    scan_ms: Math.max(1, Math.round(performance.now() - start)),
  };
}
