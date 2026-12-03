import { useState } from 'react'
import type { ReactNode } from 'react'
import type { Task } from './types'
import { Visualization } from './Visualization'
import { RiskPanel, statusNames } from './RiskPanel'
import { RunHistory, RunTime } from './RunHistory'
import { runPlan } from './api'
import { useRunView } from './useRunView'
import { faultsForRun, useWorkbench } from './useWorkbench'

function Chevron() {
  return <svg aria-hidden="true" viewBox="0 0 16 16" width="16" height="16" fill="none"><path d="m3 6 5 5 5-5" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" /></svg>
}

function Select({ id, label, value, disabled, onChange, children }: {
  id?: string; label: string; value: string | number; disabled?: boolean;
  onChange: (value: string) => void; children: ReactNode;
}) {
  return <div className="select-wrap">
    <select id={id} aria-label={label} value={value} disabled={disabled} onChange={e => onChange(e.target.value)}>{children}</select><Chevron />
  </div>
}

function Dependencies({ task, tasks, disabled, onChange }: {
  task: Task; tasks: Task[]; disabled: boolean; onChange: (deps: string[]) => void;
}) {
  const toggle = (id: string) => onChange(task.dependencies.includes(id)
    ? task.dependencies.filter(value => value !== id) : [...task.dependencies, id].sort())
  return <fieldset className="editor-field" disabled={disabled}>
    <legend className="field-label">前置依赖</legend>
    <div className="dependencies">
      {tasks.filter(item => item.task_id !== task.task_id).map(item =>
        <label key={item.task_id} className="dependency-choice">
          <input type="checkbox" aria-label={`依赖 ${item.task_id}`} aria-describedby={`dep-name-${item.task_id}`}
            checked={task.dependencies.includes(item.task_id)} onChange={() => toggle(item.task_id)} />
          <b>{item.task_id}</b><span id={`dep-name-${item.task_id}`}>{item.name}</span>
        </label>)}
    </div>
  </fieldset>
}

export function App() {
  const work = useWorkbench()
  const view = useRunView(work.run)
  const [selected, setSelected] = useState('T4')
  const [historyNode, setHistoryNode] = useState<string | null>(null)
  const [lastHistoryId, setLastHistoryId] = useState<string | null>(null)
  const [customCount, setCustomCount] = useState<string | null>(null)
  const task = work.tasks.find(item => item.task_id === selected)
  const count = work.summary?.tx_count
  const countOptions = [...new Set([1000, 1750, 2000, 3000, 4000, 5000, ...(count ? [count] : [])])].sort((a,b) => a-b)
  const snapshot = view.run
  const readingDetail = Boolean(view.historyId)
  const reviewing = view.historyOpen || Boolean(snapshot)
  const graphTasks = snapshot ? snapshot.nodes.map(node => ({
    ...node, description: work.tasks.find(task => task.task_id === node.task_id)?.description ?? '',
  })) : readingDetail ? [] : work.tasks
  const graphPlan = snapshot ? runPlan(snapshot) : readingDetail ? null : work.plan
  const graphRun = snapshot ?? (readingDetail ? null : work.graphRun)
  function selectHistory(id: string) {
    setHistoryNode(null)
    setLastHistoryId(id)
    view.openHistory(id)
  }
  function backToHistoryList() {
    setLastHistoryId(view.historyId)
    setHistoryNode(null)
    view.openHistory(null)
  }
  return <main className="workbench">
    <Visualization tasks={graphTasks} plan={graphPlan} run={graphRun}
      selected={view.historyOpen ? historyNode ?? selected : selected} onSelect={view.historyOpen ? setHistoryNode : setSelected}
      cycle={snapshot || readingDetail ? null : work.cycle} faultTaskIds={snapshot ? faultsForRun(snapshot) : work.faultTaskIds}
      onToggleFault={work.toggleFault} faultsLocked={work.locked || reviewing} viewingRun={reviewing} />
    <aside className={reviewing ? 'control-panel live-panel' : 'control-panel'}>
      {reviewing && <header className="live-heading">
        <div className="section-title flex items-center">
          <h2>{readingDetail ? '历史运行详情' : view.historyOpen ? '历史风控结果' : '运行实况'}</h2>
          {snapshot && <span className={`status run-indicator status-${snapshot.status}`} role="status">{statusNames[snapshot.status]}</span>}
        </div>
        {readingDetail
          ? <button className="text-button" onClick={backToHistoryList}>返回列表</button>
          : snapshot?.status !== 'RUNNING' && <button className="text-button" onClick={view.returnToConfig}>返回配置</button>}
      </header>}
      {view.historyOpen && <div className="control-scroll" hidden={readingDetail}>
        <RunHistory onSelect={selectHistory} selectedId={view.historyId ?? lastHistoryId} />
      </div>}
      {(snapshot || readingDetail) && <div className="control-scroll" key={view.historyId ?? snapshot?.run_id}>
        {readingDetail && snapshot && <div className="history-detail-meta">
          <RunTime run={snapshot} /><span>{snapshot.tx_count.toLocaleString('zh-CN')} 笔 · {snapshot.max_workers} 通道</span>
        </div>}
        {snapshot ? <RiskPanel run={snapshot} /> : view.error ? <div className="feedback error" role="alert">
          {view.error} <button className="text-button" onClick={view.retry}>重试</button>
        </div> : <p className="feedback" role="status">正在读取运行快照…</p>}
      </div>}
      <div className="control-scroll" hidden={reviewing}>
          <section className="parameters">
            <div className="section-title flex items-center justify-between"><h2>运行参数</h2>
              {!reviewing && work.run && <span className={`status run-indicator status-${work.run.status}`}>{statusNames[work.run.status]}</span>}
            </div>
            <div className="param-row"><label htmlFor="tx-count">交易流水</label>
              <Select id="tx-count" label="交易流水" value={customCount !== null ? 'custom' : count ?? ''} disabled={work.locked}
                onChange={value => { if (value === 'custom') setCustomCount(String(count ?? 3000)); else { setCustomCount(null); void work.setCount(Number(value)) } }}>
                {!count && <option value="">加载中…</option>}
                {countOptions.map(n => <option key={n} value={n}>{n.toLocaleString('zh-CN')} 笔</option>)}
                <option value="custom">自定义数量…</option>
              </Select></div>
            {customCount !== null && <form className="custom-count" onSubmit={event => {
              event.preventDefault(); setCustomCount(null); void work.setCount(Number(customCount))
            }}><input autoFocus type="number" aria-label="自定义流水笔数" min="1000" max="5000" required value={customCount}
              disabled={work.locked} onChange={e => setCustomCount(e.target.value)} /><button className="small-button" disabled={work.locked}>应用</button></form>}
            <div className="param-row"><label htmlFor="workers">并发通道</label>
              <Select id="workers" label="并发通道" value={work.workers} disabled={work.locked} onChange={v => void work.setWorkers(Number(v))}>
                {[1, 2, 3, 4, 5, 6].map(n => <option key={n} value={n}>{n} 通道</option>)}
              </Select></div>
          </section>
          <section className="editor" aria-label="节点配置">
            <div className="section-title flex items-center justify-between"><h2>节点配置</h2>
              {work.dirty && <span className="draft-label">草稿未保存</span>}
            </div>
            <Select label="选择节点" value={selected} disabled={!work.tasks.length} onChange={setSelected}>
              {work.tasks.map(t => <option key={t.task_id} value={t.task_id}>{t.task_id}　{t.name}</option>)}
            </Select>
            {task && <>
              <Dependencies task={task} tasks={work.tasks} disabled={work.locked}
                onChange={dependencies => work.editTask(selected, { dependencies })} />
              <div className="editor-field"><label className="field-label" htmlFor="duration">预估耗时</label>
                {task.is_dynamic ? <div className="duration-field readonly" title={work.summary?.t4_estimate_formula}>
                  <input id="duration" readOnly value={`${task.estimated_ms} ms`} />
                  <svg aria-label="动态耗时，只读" role="img" width="17" height="19" viewBox="0 0 20 22" fill="none" stroke="currentColor" strokeWidth="1.6"><path d="M5.5 9V6.2a4.5 4.5 0 0 1 9 0V9"/><rect x="2.5" y="9" width="15" height="11" rx="2"/><path d="M10 13v3"/></svg>
                </div> : <div className="duration-field"><input id="duration" type="number" step="1" min="100" max="10000" disabled={work.locked} value={task.estimated_ms || ''}
                  onChange={e => work.editTask(selected, { estimated_ms: Number(e.target.value) })} /><span>ms</span></div>}
              </div>
              {work.saveConflicts.length > 0 && <div className="feedback error" role="alert">
                {work.saveConflicts.map(message => <div key={message}>{message}</div>)}
                确认保存将采用本页草稿中的值。
              </div>}
              <div className="save-row"><button type="button" className="small-button" disabled={work.locked || !work.dirty}
                onClick={() => void work.save()}>{work.saveConflicts.length ? '确认保存' : '保存修改'}</button></div>
            </>}
          </section>
      </div>
      {(!reviewing || snapshot?.status === 'RUNNING') && <div className="control-bottom">
        {work.error ? <div role="alert" className="feedback error">{work.error}
          {(!work.summary || /接口服务|无法连接|重新载入/.test(work.error)) &&
            <button className="text-button" disabled={work.busy} onClick={() => void work.reload()}>重新连接</button>}</div>
          : (work.notice || work.loading) && <div role="status" className="feedback">{work.loading ? '正在读取工作台…' : work.notice}</div>}
        {!reviewing && <>
          <nav className="extra-panels" aria-label="运行工具">
            <button type="button" disabled={work.loading || work.busy} onClick={() => {
              setHistoryNode(null); setLastHistoryId(null); view.openHistory(null)
            }}>历史风控结果</button>
          </nav>
          <div className="action-row">
            <button className="start" disabled={work.locked || work.dirty} title={work.dirty ? '先保存草稿再启动运行' : undefined} onClick={() => void work.start()}>
              <svg aria-hidden="true" width="17" height="17" viewBox="0 0 16 16"><path d="M3 1.4v13.2L14.4 8z" fill="currentColor"/></svg>
              启动运行
            </button>
          </div>
        </>}
      </div>}
    </aside>
  </main>
}
