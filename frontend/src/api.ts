import type { Plan, RunDetail, RunNode, RiskResult, Task, TaskSet, DataSummary, Versions } from './types'

export class ApiError extends Error {
  constructor(message: string, readonly code: string, readonly details: Record<string, unknown> = {}, readonly httpStatus?: number) {
    super(message)
  }
}

export async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
  const timeout = AbortSignal.timeout(15000)
  const response = await fetch('/api' + path, {
    method,
    cache: 'no-store',
    signal: signal ? AbortSignal.any([signal, timeout]) : timeout,
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
  })
  const payload = await response.json().catch(() => null)
  if (!response.ok || payload === null) {
    throw new ApiError(payload?.message || `接口服务暂不可用（HTTP ${response.status}），请检查连接后重试。`,
      payload?.code || 'HTTP_ERROR', payload?.details, response.status)
  }
  return payload as T
}

export function editableTasks(tasks: Task[]) {
  return tasks.map(task => ({
    task_id: task.task_id,
    estimated_ms: task.is_dynamic ? null : task.estimated_ms,
    dependencies: [...task.dependencies].sort(),
  }))
}

export function dryRun(workers: number, draft?: Task[], signal?: AbortSignal) {
  return request<Plan>('/dag/dry-run', 'POST', { max_workers: workers, tasks: draft ? editableTasks(draft) : null }, signal)
}

export function sameVersion(a: Versions, b: Versions) {
  return a.data_version === b.data_version && a.config_version === b.config_version && a.tx_count === b.tx_count
}

export function readRun(id: string, signal?: AbortSignal) {
  return request<{run: RunDetail}>('/dag/runs/' + encodeURIComponent(id), 'GET', undefined, signal)
}

export function runPlan(run: RunDetail): Plan {
  return {
    ...run,
    is_draft: false,
    plan_key: null,
    saved_ms: run.serial_total_ms - run.parallel_total_ms,
    speedup_ratio: run.serial_total_ms / run.parallel_total_ms,
    schedule: [...run.nodes].sort((a, b) => a.planned_start_ms - b.planned_start_ms || a.worker_slot - b.worker_slot),
  }
}

export async function readWorkspace(preferredWorkers: number, signal?: AbortSignal) {
  // The API guarantees consistent individual snapshots. Retry if a concurrent writer
  // committed between reads, so the editor and timeline always use the same inputs.
  for (let attempt = 0; attempt < 3; attempt++) {
    const [summary, taskSet, { run }] = await Promise.all([
      request<DataSummary>('/data/summary', 'GET', undefined, signal),
      request<TaskSet>('/tasks', 'GET', undefined, signal),
      request<{run: RunDetail | null}>('/dag/runs/latest', 'GET', undefined, signal),
    ])
    if (!sameVersion(summary, taskSet)) continue
    if (run?.status === 'RUNNING' && !sameVersion(run, taskSet)) continue
    const workers = run && sameVersion(run, taskSet) ? run.max_workers : preferredWorkers
    const plan = run?.status === 'RUNNING' ? runPlan(run) : await dryRun(workers, undefined, signal)
    if (sameVersion(plan, taskSet)) return { summary, tasks: taskSet.tasks, workers, run, plan }
  }
  throw new ApiError('流水或配置版本已变更，请重新载入。', 'STALE_VERSION')
}

type NodeEvent = { run_id: string; seq: number; node: RunNode; risk_scan_result?: RiskResult }
type FinishEvent = Pick<RunDetail, 'run_id' | 'status' | 'actual_total_ms' | 'finished_at' | 'error_message'> & { seq: number }

export function watchRun(id: string, publish: (run: RunDetail) => void, warn: (message: string | null) => void) {
  const lifetime = new AbortController()
  let source: EventSource
  let timer: ReturnType<typeof setTimeout>
  let current: RunDetail | null = null
  let recovering = false

  function accept(run: RunDetail) {
    if (lifetime.signal.aborted || run.run_id !== id || (current && run.last_seq < current.last_seq)) return
    current = run
    publish(run)
    if (run.status !== 'RUNNING') source.close()
  }

  async function reconnect() {
    if (lifetime.signal.aborted || recovering || (current && current.status !== 'RUNNING')) return
    recovering = true
    source.close()
    warn('实时连接中断，正在恢复运行状态…')
    try {
      const { run } = await readRun(id, lifetime.signal)
      accept(run)
    } catch {
      // A service restart can temporarily interrupt both HTTP and SSE.
    }
    if (lifetime.signal.aborted || (current && current.status !== 'RUNNING')) return
    timer = setTimeout(connect, 1200)
  }

  function connect() {
    recovering = false
    const stream = new EventSource('/api/dag/runs/' + encodeURIComponent(id) + '/events')
    source = stream
    for (const kind of ['snapshot', 'node_updated', 'run_finished']) {
      stream.addEventListener(kind, (event: MessageEvent<string>) => {
        if (recovering || lifetime.signal.aborted || stream !== source) return
        try {
          const data = JSON.parse(event.data)
          if (data.run_id !== id) return
          if (kind === 'snapshot') {
            accept(data as RunDetail)
            warn(null)
            return
          }
          if (current && data.seq <= current.last_seq) return
          if (!current || data.seq !== current.last_seq + 1) {
            void reconnect()
            return
          }
          if (kind === 'node_updated') {
            const { node, seq, risk_scan_result } = data as NodeEvent
            accept({
              ...current,
              last_seq: seq,
              nodes: current.nodes.map(existing => existing.task_id === node.task_id ? node : existing),
              risk_scan_result: risk_scan_result ?? current.risk_scan_result,
            })
          } else {
            const { seq, status, finished_at, actual_total_ms, error_message } = data as FinishEvent
            accept({ ...current, last_seq: seq, status, finished_at, actual_total_ms, error_message })
          }
        } catch {
          void reconnect()
        }
      })
    }
    stream.onerror = () => { if (stream === source) void reconnect() }
  }

  connect()
  return () => {
    lifetime.abort()
    clearTimeout(timer)
    source.close()
  }
}
