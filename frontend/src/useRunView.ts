import { useEffect, useState } from 'react'
import { ApiError, readRun } from './api'
import type { RunDetail } from './types'

type View = { kind: 'config' } | { kind: 'live'; id: string } | { kind: 'history'; id: string | null }
type ReadResult = { id: string; run: RunDetail } | { id: string; error: string }

const liveKey = 'finbatch.viewedRunId'
const historyKey = 'finbatch.historyRunId'

function initialView(): View {
  try {
    const history = sessionStorage.getItem(historyKey)
    if (history !== null) return { kind: 'history', id: history || null }
    const live = sessionStorage.getItem(liveKey)
    if (live) return { kind: 'live', id: live }
  } catch { /* Browsing also works without session storage. */ }
  return { kind: 'config' }
}

export function useRunView(latest: RunDetail | null) {
  const [view, setView] = useState<View>(initialView)
  const [result, setResult] = useState<ReadResult | null>(null)
  const [attempt, setAttempt] = useState(0)
  const activeId = latest?.status === 'RUNNING' ? latest.run_id : null
  const historyOpen = !activeId && view.kind === 'history'
  const historyId = historyOpen ? view.id : null

  useEffect(() => { if (activeId) setView({ kind: 'live', id: activeId }) }, [activeId])
  useEffect(() => {
    try {
      if (view.kind === 'history') sessionStorage.setItem(historyKey, view.id ?? '')
      else sessionStorage.removeItem(historyKey)
      if (view.kind === 'live') sessionStorage.setItem(liveKey, view.id)
      else sessionStorage.removeItem(liveKey)
    } catch { /* Keep the current view in memory. */ }
  }, [view])

  useEffect(() => {
    if (!historyId) return
    const controller = new AbortController()
    readRun(historyId, controller.signal).then(({ run }) => {
      if (!controller.signal.aborted) setResult({ id: historyId, run })
    }).catch(cause => {
      if (!controller.signal.aborted) setResult({
        id: historyId, error: cause instanceof ApiError
          ? cause.message : '无法读取这次运行的记录。',
      })
    })
    return () => controller.abort()
  }, [historyId, attempt])

  const detail = historyId && result?.id === historyId ? result : null
  const live = latest && (activeId || (view.kind === 'live' && latest.run_id === view.id)) ? latest : null
  return {
    historyOpen, historyId, run: live ?? (detail && 'run' in detail ? detail.run : null),
    error: detail && 'error' in detail ? detail.error : null,
    openHistory(id: string | null) { setView({ kind: 'history', id }) },
    returnToConfig() { setView({ kind: 'config' }) },
    retry() { setResult(null); setAttempt(count => count + 1) },
  }
}
