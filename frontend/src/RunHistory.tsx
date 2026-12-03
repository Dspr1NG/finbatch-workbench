import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, request } from './api'
import './run-history.css'

type HistoryRun = {
  run_id: string
  status: 'SUCCESS' | 'FAILED'
  created_at: string
  started_at: string | null
  actual_total_ms: number | null
  tx_count: number
  max_workers: number
  flagged_count: number | null
}

type HistoryPage = { runs: HistoryRun[]; next_cursor: string | null }
type Props = { onSelect: (id: string) => void; selectedId: string | null }

const dateFormat = new Intl.DateTimeFormat('zh-CN', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
})

export function RunTime({ run }: { run: Pick<HistoryRun, 'started_at' | 'created_at'> }) {
  const timestamp = run.started_at ?? run.created_at
  const date = new Date(timestamp)
  return <time dateTime={timestamp} title={run.started_at ? '开始时间（北京时间）' : '创建时间（北京时间）'}>
    {Number.isFinite(date.valueOf()) ? dateFormat.format(date) : '时间未知'}
  </time>
}

function HistoryRow({ run, selected, onSelect }: { run: HistoryRun; selected: boolean; onSelect: Props['onSelect'] }) {
  return <li><button type="button" className="history-row" data-history-run={run.run_id}
    aria-current={selected ? 'true' : undefined} title={run.run_id} onClick={() => onSelect(run.run_id)}>
    <span className="history-row-top">
      <RunTime run={run} />
      <span className={`history-status status-${run.status}`}>{run.status === 'SUCCESS' ? '成功' : '失败'}</span>
    </span>
    <span className="history-row-result">
      <span>流水 {run.tx_count.toLocaleString('zh-CN')} 笔</span>
      <strong>{run.flagged_count === null ? '本轮未扫描' : `命中 ${run.flagged_count.toLocaleString('zh-CN')} 笔`}</strong>
    </span>
    <span className="history-row-meta"><span>{run.max_workers} 通道</span>
      <span>{run.actual_total_ms === null ? '耗时未知' : `耗时 ${(run.actual_total_ms / 1000).toFixed(2)} s`}</span>
      <svg aria-hidden="true" width="13" height="13" viewBox="0 0 14 14"><path d="m5 3 4 4-4 4" /></svg>
    </span>
  </button></li>
}

export function RunHistory({ onSelect, selectedId }: Props) {
  const [runs, setRuns] = useState<HistoryRun[]>([])
  const [nextCursor, setNextCursor] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const pending = useRef<AbortController | null>(null)

  const load = useCallback(async (before: string | null) => {
    if (pending.current) return
    const controller = new AbortController()
    pending.current = controller
    setLoading(true)
    setError(null)
    const query = new URLSearchParams({ limit: '20' })
    if (before !== null) query.set('before', before)
    try {
      const page = await request<HistoryPage>(`/dag/runs?${query}`, 'GET', undefined, controller.signal)
      if (controller.signal.aborted) return
      setRuns(current => {
        if (before === null) return page.runs
        const seen = new Set(current.map(run => run.run_id))
        return [...current, ...page.runs.filter(run => !seen.has(run.run_id))]
      })
      setNextCursor(page.next_cursor === before ? null : page.next_cursor)
    } catch (cause) {
      if (!controller.signal.aborted) {
        const message = cause instanceof ApiError ? cause.message : '无法读取历史运行，请重试。'
        setError(cause instanceof ApiError && cause.httpStatus === 404 ? '历史列表接口尚未接入。' : message)
      }
    } finally {
      if (pending.current === controller) {
        pending.current = null
        setLoading(false)
      }
    }
  }, [])

  useEffect(() => {
    void load(null)
    return () => {
      pending.current?.abort()
      pending.current = null
    }
  }, [load])

  return <section className="run-history" data-history-list aria-label="历史运行" aria-busy={loading}>
    {runs.length > 0 && <ul>{runs.map(run => <HistoryRow key={run.run_id}
      run={run} selected={run.run_id === selectedId} onSelect={onSelect} />)}</ul>}
    {loading && runs.length === 0 && <p className="history-note" role="status">正在读取历史记录…</p>}
    {!loading && runs.length === 0 && !error && <p className="history-note" data-history-empty>暂无已结束的运行</p>}
    {error && <div className="history-error" data-history-error role="alert"><p>{error}</p>
      <button type="button" data-history-retry onClick={() => void load(nextCursor)}>重试</button></div>}
    {nextCursor !== null && !error && <button type="button" className="history-more" data-history-more
      disabled={loading} onClick={() => void load(nextCursor)}>{loading ? '正在加载…' : '加载更多'}</button>}
  </section>
}
