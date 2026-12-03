import { useEffect, useRef, useState } from 'react'
import type { RiskResult, RunDetail } from './types'
import './run-panel.css'

export const statusNames = {
  PENDING: '待执行', RUNNING: '运行中', SUCCESS: '成功', FAILED: '失败', SKIPPED: '未执行',
}

function yuan(cents: number) {
  const whole = Math.floor(cents / 100).toLocaleString('zh-CN')
  return `¥${whole}.${String(cents % 100).padStart(2, '0')}`
}

const seconds = (ms: number) => `${(ms / 1000).toFixed(2)} s`
const count = (value: number) => value.toLocaleString('zh-CN')

function since(iso: string | null, now: number) {
  const start = iso ? Date.parse(iso) : NaN
  return Number.isFinite(start) ? Math.max(0, now - start) : null
}

function ExecutionProgress({ run }: { run: RunDetail }) {
  const [now, setNow] = useState(Date.now)
  const running = run.status === 'RUNNING'
  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(() => setNow(Date.now()), 100)
    return () => window.clearInterval(timer)
  }, [running])
  const elapsed = running ? since(run.started_at ?? run.created_at, now) : run.actual_total_ms
  const scheduled = [...run.nodes].sort((a, b) => a.planned_start_ms - b.planned_start_ms ||
    a.worker_slot - b.worker_slot || a.task_id.localeCompare(b.task_id))
  const active = scheduled.filter(node => node.status === 'RUNNING')
  const ended = run.nodes.filter(node => node.status !== 'PENDING' && node.status !== 'RUNNING').length
  const total = run.nodes.length
  return <section className="live-execution" aria-label="执行进度">
    <dl className="live-totals">
      <div><dt>已用时</dt><dd data-run-elapsed={elapsed ?? ''}>{elapsed == null ? '未知' : seconds(elapsed)}</dd></div>
      <div><dt>已结束节点</dt><dd>{ended} <small>/ {total}</small></dd></div>
    </dl>
    <div className="live-progress" role="progressbar" aria-label="已结束节点" aria-valuemin={0}
      aria-valuemax={total} aria-valuenow={ended} aria-valuetext={`${ended} / ${total} 个节点已结束`}>
      {scheduled.map(node => <span key={node.task_id} data-progress-node={node.task_id} data-status={node.status}
        title={`${node.task_id} · ${statusNames[node.status]}`} />)}
    </div>
    {running && <div className="live-active">
      <h3>正在执行</h3>
      {active.length ? <ul>{active.map(node => {
        const duration = since(node.started_at, now)
        return <li key={node.task_id} data-active-node={node.task_id}>
          <b>{node.task_id}</b><span>{node.name}</span><small>{duration === null ? '运行中' : seconds(duration)}</small>
        </li>
      })}</ul> : <p>等待节点调度</p>}
    </div>}
  </section>
}

function useCountUp(animate: boolean) {
  const [fraction, setFraction] = useState(() =>
    !animate || window.matchMedia('(prefers-reduced-motion: reduce)').matches ? 1 : 0)
  useEffect(() => {
    if (!animate) return
    const preference = window.matchMedia('(prefers-reduced-motion: reduce)')
    if (preference.matches) { setFraction(1); return }
    const start = performance.now()
    let frame = 0
    const step = (now: number) => {
      const progress = Math.max(0, Math.min(1, (now - start) / 480))
      setFraction(1 - (1 - progress) ** 2)
      if (progress < 1) frame = requestAnimationFrame(step)
    }
    const finish = () => {
      if (preference.matches) { cancelAnimationFrame(frame); setFraction(1) }
    }
    frame = requestAnimationFrame(step)
    preference.addEventListener('change', finish)
    return () => { cancelAnimationFrame(frame); preference.removeEventListener('change', finish) }
  }, [animate])
  return fraction
}

type ResultProps = { result: RiskResult; animate: boolean }

function ScanSummary({ result, animate }: ResultProps) {
  const fraction = useCountUp(animate)
  const value = (n: number) => fraction === 1 ? n : Math.round(n * fraction)
  return <div className="risk-summary" data-counting={fraction < 1}>
      <h3 aria-label={`已扫描、命中 ${count(result.flagged_count)} 笔`}>已扫描、命中 <span data-risk-metric="flagged_count">{count(value(result.flagged_count))}</span> 笔</h3>
      <dl>
        <div><dt>扫描流水</dt><dd data-risk-metric="total_scanned">{count(value(result.total_scanned))} 笔</dd></div>
        <div><dt>命中率</dt><dd data-risk-metric="flagged_rate">{(result.flagged_rate * 100 * fraction).toFixed(2)}%</dd></div>
        <div><dt>命中金额</dt><dd data-risk-metric="flagged_total_amount_cents">{yuan(value(result.flagged_total_amount_cents))}</dd></div>
        <div><dt>扫描耗时</dt><dd data-risk-metric="scan_ms">{count(value(result.scan_ms))} ms</dd></div>
      </dl>
  </div>
}

function ScanResult({ result, animate }: ResultProps) {
  const ruleNames = new Map(result.rule_definitions.map(rule => [rule.rule_code, rule.rule_name]))
  return <>
    <ScanSummary result={result} animate={animate} />
    <h3>规则命中</h3>
    <dl className="rule-counts">{result.rule_definitions.map(rule => <div key={rule.rule_code} title={rule.threshold_desc}>
      <dt>{rule.rule_name}</dt><dd>{result.rule_hit_counts[rule.rule_code] ?? 0} 笔</dd>
    </div>)}</dl>
    <details><summary>命中分布</summary>
      {Object.entries({ 风险等级: result.by_risk_level, 交易类型: result.by_tx_type }).map(([label, counts]) =>
        <div className="distribution" key={label}><strong>{label}</strong>
          {Object.entries(counts).map(([name, n]) => <span key={name}>{name} {n}</span>)}
        </div>)}
    </details>
    <details><summary>异常明细（{result.top_anomalies.length}）</summary>
      {result.top_anomalies.map(tx => <div key={tx.tx_id} className="anomaly">
        <div><b>{tx.tx_id}</b><strong>{yuan(tx.amount_cents)}</strong></div>
        <p>{tx.account_id} · {tx.tx_type} · {tx.risk_level}风险</p>
        <p>{tx.hit_rules.map(code => ruleNames.get(code) ?? code).join('、')}</p>
      </div>)}
      {result.top_anomalies.length === 0 && <p className="muted">无异常交易</p>}
    </details>
  </>
}

function ScanStage({ run, animate }: { run: RunDetail; animate: boolean }) {
  const node = run.nodes.find(task => task.task_id === 'T4')
  const result = run.risk_scan_result
  const stage = result ? 'ready' : node?.status === 'RUNNING' ? 'running' : node?.status === 'FAILED' ? 'failed'
    : node?.status === 'SKIPPED' ? 'skipped' : 'pending'
  const unavailable = stage === 'skipped' || stage === 'failed' || run.status !== 'RUNNING'
  return <section className="live-scan" data-scan-stage={stage} aria-label="T4 风控扫描">
    <h3 className="live-scan-title"><b>T4</b>风控扫描</h3>
    {result ? <ScanResult result={result} animate={animate} /> :
      <div className="live-scan-state" role="status">
        <strong>{unavailable ? '本轮未扫描' : stage === 'running' ? '正在扫描' : '等待扫描'}</strong>
        {unavailable ? <p>{node?.message || (stage === 'failed' ? 'T4 执行失败' : 'T4 未执行')}</p>
          : stage === 'running' && <p>本轮流水 {count(run.tx_count)} 笔</p>}
      </div>}
  </section>
}

function LiveRun({ run }: { run: RunDetail }) {
  // Restored results are already final. Animate only a result that arrives in this view.
  const sawUnscanned = useRef(run.risk_scan_result === null)
  return (
    <div className="risk-content live-console" data-run-id={run.run_id}>
      <ExecutionProgress run={run} />
      {run.error_message && <p className="failure-message">{run.error_message}</p>}
      <ScanStage run={run} animate={sawUnscanned.current} />
      <details><summary>节点执行明细</summary>
        <ul className="execution-list">{run.nodes.map(node =>
          <li key={node.task_id} title={node.message || undefined}>
            <b>{node.task_id}</b><span>{node.name}</span><span className={`status status-${node.status}`}>{statusNames[node.status]}</span>
            {node.actual_ms !== null && <small>{node.actual_ms} ms</small>}
          </li>)}</ul>
      </details>
      <div className="run-reference"><span>运行编号</span><code>{run.run_id}</code></div>
    </div>
  )
}

export function RiskPanel({ run }: { run: RunDetail | null }) {
  return run ? <LiveRun key={run.run_id} run={run} /> : <p className="empty-state">暂无运行记录</p>
}
