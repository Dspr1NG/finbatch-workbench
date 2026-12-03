import { useEffect, useRef, useState } from 'react'
import { ApiError, dryRun, editableTasks, readWorkspace, request, sameVersion, watchRun } from './api'
import type { CycleDetails, DataSummary, Plan, RunDetail, Task, TaskSet } from './types'

type TaskEdit = Partial<Pick<Task, 'estimated_ms' | 'dependencies'>>
type EditableField = keyof TaskEdit
type Conflict = { taskId: string; field: EditableField }
type Config = { summary: DataSummary; saved: Task[]; draft: Task[]; conflicts: Conflict[] }
type Workspace = Awaited<ReturnType<typeof readWorkspace>>

export function faultsForRun(run: RunDetail) {
  return run.fail_task_ids ?? (run.fail_task_id ? [run.fail_task_id] : [])
}

function sameDependencies(a: string[], b: string[]) {
  return a.length === b.length && a.every(id => b.includes(id))
}

function changed(config: Config) {
  return config.draft.some((draft, index) => {
    const saved = config.saved[index]
    return draft.estimated_ms !== saved.estimated_ms || !sameDependencies(draft.dependencies, saved.dependencies)
  })
}

function sameField(a: Task, b: Task, field: EditableField) {
  return field === 'dependencies' ? sameDependencies(a.dependencies, b.dependencies) : a.estimated_ms === b.estimated_ms
}

// Merge local edits onto the latest snapshot. Preserve overlapping edits for explicit review.
function rebase(summary: DataSummary, tasks: Task[], previous?: Config | null): Config {
  const conflicts: Conflict[] = []
  if (!previous || !changed(previous)) return { summary, saved: tasks, draft: tasks, conflicts }
  const draft = tasks.map(task => {
    const saved = previous.saved.find(item => item.task_id === task.task_id)
    const local = previous.draft.find(item => item.task_id === task.task_id)
    if (!saved || !local) return task
    const merged = { ...task }
    for (const field of ['dependencies', 'estimated_ms'] as const) {
      if (field === 'estimated_ms' && task.is_dynamic) continue
      if (sameField(local, saved, field) || sameField(local, task, field)) continue
      if (!sameField(task, saved, field) || previous.conflicts.some(c => c.taskId === task.task_id && c.field === field)) {
        conflicts.push({ taskId: task.task_id, field })
      }
      if (field === 'dependencies') merged.dependencies = local.dependencies
      else merged.estimated_ms = local.estimated_ms
    }
    return merged
  })
  return { summary, saved: tasks, draft, conflicts }
}

function describeConflict(config: Config, { taskId, field }: Conflict) {
  const index = config.saved.findIndex(task => task.task_id === taskId)
  const format = (task: Task) => field === 'dependencies'
    ? task.dependencies.join('、') || '无'
    : `${task.estimated_ms} ms`
  const label = field === 'dependencies' ? '前置依赖' : '预估耗时'
  return `${taskId} ${label}：另一页已保存 ${format(config.saved[index])}，本页草稿为 ${format(config.draft[index])}。`
}

function readableError(cause: unknown) {
  return cause instanceof ApiError ? cause.message : '无法连接接口服务，请检查服务后重试。'
}

async function requestPlan(inputs: Config, workers: number, signal?: AbortSignal) {
  const plan = await dryRun(workers, changed(inputs) ? inputs.draft : undefined, signal)
  if (!sameVersion(plan, inputs.summary)) throw new ApiError('流水或配置版本已变更，请重新载入以同步最新状态。', 'STALE_VERSION')
  return plan
}

function isConflict(cause: unknown) {
  return cause instanceof ApiError && ['STALE_VERSION', 'PLAN_MISMATCH', 'RUN_IN_PROGRESS'].includes(cause.code)
}

export function useWorkbench() {
  const [config, setConfig] = useState<Config | null>(null)
  const [workers, setWorkerValue] = useState(2)
  const [faultTaskIds, setFaultTaskIds] = useState<string[]>([])
  const [plan, setPlan] = useState<Plan | null>(null)
  const [run, setRun] = useState<RunDetail | null>(null)
  const [cycle, setCycle] = useState<CycleDetails | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [streamWarning, setStreamWarning] = useState<string | null>(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [needsPreview, setNeedsPreview] = useState(false)
  const autoRequest = useRef<AbortController | null>(null)
  const inFlight = useRef(false)
  const lifetime = useRef<AbortController | null>(null)
  const running = run?.status === 'RUNNING'
  const activeId = running ? run.run_id : undefined
  const dirty = config !== null && changed(config)
  const locked = loading || busy || running || !config

  function restore(workspace: Workspace, previous?: Config | null) {
    const next = rebase(workspace.summary, workspace.tasks, previous)
    autoRequest.current?.abort()
    setNeedsPreview(changed(next))
    setConfig(next)
    setPlan(changed(next) ? null : workspace.plan)
    setRun(workspace.run)
    setWorkerValue(workspace.workers)
    if (workspace.run?.status === 'RUNNING') setFaultTaskIds(faultsForRun(workspace.run))
    setCycle(null)
    return next
  }

  function reconcile(workspace: Workspace, previous: Config | null, cause: unknown) {
    const next = restore(workspace, previous)
    if (cause instanceof ApiError && cause.code === 'STALE_VERSION' && previous && changed(previous)
        && previous.summary.config_version !== next.summary.config_version) {
      setError(null)
      setNotice(changed(next)
        ? '其他页面已更新配置。本页改动已保留，请核对后保存。'
        : '其他页面已保存相同改动，当前已同步。')
    } else {
      setError(readableError(cause))
    }
  }

  useEffect(() => {
    const controller = new AbortController()
    lifetime.current = controller
    readWorkspace(2, controller.signal)
      .then(workspace => { if (!controller.signal.aborted) restore(workspace) })
      .catch(cause => { if (!controller.signal.aborted) setError(readableError(cause)) })
      .finally(() => { if (!controller.signal.aborted) setLoading(false) })
    return () => controller.abort()
  }, [])

  useEffect(() => {
    setStreamWarning(null)
    if (!activeId) return
    return watchRun(activeId, snapshot => {
      setRun(existing => existing?.run_id === activeId && snapshot.last_seq >= existing.last_seq ? snapshot : existing)
    }, setStreamWarning)
  }, [activeId])

  useEffect(() => {
    if (!needsPreview || !config || locked) return
    const controller = new AbortController()
    autoRequest.current = controller
    const timer = setTimeout(async () => {
      if (controller.signal.aborted) return
      try {
        const invalid = config.draft.find(task => !task.is_dynamic &&
          (!Number.isInteger(task.estimated_ms) || task.estimated_ms < 100 || task.estimated_ms > 10000))
        if (invalid) throw new ApiError(`${invalid.task_id} 的预估耗时须为 100 至 10,000 毫秒的整数。`, 'INVALID_DURATION')
        const result = await requestPlan(config, workers, controller.signal)
        if (!controller.signal.aborted) setPlan(result)
      } catch (cause) {
        if (controller.signal.aborted) return
        if (cause instanceof ApiError && cause.code === 'CYCLE_DETECTED') {
          setCycle(cause.details as unknown as CycleDetails)
        }
        if (isConflict(cause)) {
          try {
            const workspace = await readWorkspace(workers, controller.signal)
            if (controller.signal.aborted) return
            reconcile(workspace, config, cause)
            return
          } catch {
            if (controller.signal.aborted) return
            setError(readableError(cause) + ' 请重新载入以同步最新状态。')
            return
          }
        }
        setError(readableError(cause))
      } finally {
        if (!controller.signal.aborted) setNeedsPreview(false)
      }
    }, 200)
    return () => {
      clearTimeout(timer)
      controller.abort()
    }
  }, [needsPreview, config, workers, locked])

  function clearFeedback() {
    setCycle(null)
    setError(null)
    setNotice(null)
  }

  async function perform(action: (markDraftSaved: () => void) => Promise<void>, reconcileOnNetworkError = false) {
    if (loading || running || inFlight.current) return
    inFlight.current = true
    // Cancel synchronously, before a queued preview can publish into this operation.
    autoRequest.current?.abort()
    setNeedsPreview(false)
    setBusy(true)
    clearFeedback()
    let pendingDraft = config
    try {
      await action(() => { pendingDraft = null })
    } catch (cause) {
      if (lifetime.current?.signal.aborted) return
      const apiError = cause instanceof ApiError ? cause : null
      if (apiError?.code === 'CYCLE_DETECTED') {
        setCycle(apiError.details as unknown as CycleDetails)
        setPlan(null)
      }
      if (isConflict(cause) || (reconcileOnNetworkError && (!apiError || apiError.code === 'HTTP_ERROR'))) {
        // A rejected write can identify an active run in another tab. A lost response
        // can also follow a successful commit. Read authoritative state before retrying.
        setPlan(null)
        try {
          reconcile(await readWorkspace(workers, lifetime.current?.signal), pendingDraft, cause)
          return
        } catch {
          setError(readableError(cause) + ' 请重新载入以同步最新状态。')
          return
        }
      }
      setError(readableError(cause))
    } finally {
      inFlight.current = false
      setBusy(false)
    }
  }

  function preview(inputs: Config, count: number) {
    return requestPlan(inputs, count, lifetime.current?.signal).then(result => {
      setPlan(result)
      return result
    })
  }

  function editTask(id: string, patch: TaskEdit) {
    if (locked || inFlight.current) return
    autoRequest.current?.abort()
    setNeedsPreview(true)
    clearFeedback()
    setPlan(null)
    setConfig(current => {
      if (!current) return current
      const draft = current.draft.map(task => task.task_id !== id ? task : {
        ...task,
        dependencies: patch.dependencies ?? task.dependencies,
        estimated_ms: task.is_dynamic ? task.estimated_ms : patch.estimated_ms ?? task.estimated_ms,
      })
      const index = draft.findIndex(task => task.task_id === id)
      const conflicts = current.conflicts.filter(c => c.taskId !== id || !sameField(draft[index], current.saved[index], c.field))
      return { ...current, draft, conflicts }
    })
  }

  function setWorkers(value: number) {
    if (!config || value === workers) return
    return perform(async () => {
      setWorkerValue(value)
      setPlan(null)
      await preview(config, value)
    })
  }

  function setCount(count: number) {
    if (!config || count === config.summary.tx_count) return
    return perform(async () => {
      const summary = await request<DataSummary>('/data/init', 'POST', { count, reset_tasks: false }, lifetime.current?.signal)
      setPlan(null)
      if (summary.config_version !== config.summary.config_version) {
        throw new ApiError('已更新交易流水，任务配置发生变更，请确认最新配置。', 'STALE_VERSION')
      }
      const saved = config.saved.map(task => task.is_dynamic ? { ...task, estimated_ms: summary.t4_estimated_ms } : task)
      const next = rebase(summary, saved, config)
      setConfig(next)
      await preview(next, workers)
    }, true)
  }

  function save() {
    if (!config || !dirty) return
    return perform(async markDraftSaved => {
      const result = await request<TaskSet>('/tasks', 'PUT', {
        tasks: editableTasks(config.draft),
        expected_config_version: config.summary.config_version,
      }, lifetime.current?.signal)
      markDraftSaved()
      setPlan(null)
      if (result.data_version !== config.summary.data_version) {
        throw new ApiError('任务已保存，流水版本发生变更，请确认最新排期。', 'STALE_VERSION')
      }
      const summary = { ...config.summary, config_version: result.config_version }
      const next = rebase(summary, result.tasks)
      setConfig(next)
      await preview(next, workers)
      setNotice('修改已保存。')
    }, true)
  }

  function start() {
    if (!config) return
    return perform(async () => {
      if (dirty) throw new ApiError('请先保存草稿，再启动运行。', 'UNSAVED')
      const bound = await preview(config, workers)
      if (bound.is_draft || !bound.plan_key) throw new ApiError('未取得已保存配置的预演标识，请重新启动运行。', 'INVALID_PLAN')
      const next = await request<RunDetail>('/dag/execute', 'POST', {
        max_workers: bound.max_workers,
        ...(faultTaskIds.length > 1 ? { fail_task_ids: faultTaskIds } : { fail_task_id: faultTaskIds[0] ?? null }),
        expected_data_version: bound.data_version,
        expected_config_version: bound.config_version,
        plan_key: bound.plan_key,
      }, lifetime.current?.signal)
      setRun(next)
    }, true)
  }

  function reload() {
    return perform(async () => {
      restore(await readWorkspace(workers, lifetime.current?.signal), config)
    })
  }

  function toggleFault(taskId: string) {
    if (locked || inFlight.current) return
    setFaultTaskIds(ids => ids.includes(taskId) ? ids.filter(id => id !== taskId) : [...ids, taskId].sort())
  }

  const graphRun = run && plan && !dirty && sameVersion(run, plan) && run.max_workers === workers ? run : null
  return {
    tasks: config?.draft ?? [], plan, run, graphRun, summary: config?.summary ?? null,
    workers, faultTaskIds, dirty, loading, busy, locked, error, notice: streamWarning ?? notice, cycle,
    saveConflicts: config?.conflicts.map(conflict => describeConflict(config, conflict)) ?? [],
    editTask, setWorkers, setCount, toggleFault, save, start, reload,
  }
}
