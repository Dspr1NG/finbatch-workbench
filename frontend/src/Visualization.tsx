import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import type { Plan, RunDetail, Task } from './types'
import { FaultSelector } from './FaultSelector'
import './visualization.css'

type Cycle = { cycle_nodes: string[]; cycle_edges: string[][] }
type Props = {
  tasks: Task[]
  plan: Plan | null
  run: RunDetail | null
  selected: string
  onSelect: (id: string) => void
  cycle: Cycle | null
  faultTaskIds: string[]
  onToggleFault: (taskId: string) => void
  faultsLocked: boolean
  viewingRun: boolean
}

const seconds = (milliseconds: number) => `${(milliseconds / 1000).toFixed(2)} s`
const statusText = {
  PENDING: '待执行', RUNNING: '运行中', SUCCESS: '成功', FAILED: '失败', SKIPPED: '未执行',
}

function Metrics({ plan }: Pick<Props, 'plan'>) {
  const values = [
    ['并行预估耗时', plan ? seconds(plan.parallel_total_ms) : '—'],
    ['串行耗时', plan ? seconds(plan.serial_total_ms) : '—'],
    ['加速比', plan ? `${plan.speedup_ratio.toFixed(2)}×` : '—'],
  ]
  return <dl className="viz-metrics" aria-label="调度指标">
    <svg className="viz-metric-traces" viewBox="0 0 290 108" aria-hidden="true">
      {[0, 1, 2].map(i => <path key={i} transform={`translate(${i * 11},${i * 9})`}
        d="M 0 115 L 55 60 Q 58 57 63 57 H 193 Q 199 57 199 51 V 22 Q 199 16 205 16 H 292" />)}
    </svg>
    {values.map(([label, value]) => <div className="viz-metric" key={label}>
      <dt>{label}</dt><dd>{value}</dd>
    </div>)}
  </dl>
}

function useSize(initialWidth: number, initialHeight: number) {
  const [element, ref] = useState<HTMLDivElement | null>(null)
  const [size, setSize] = useState({ width: initialWidth, height: initialHeight })
  useLayoutEffect(() => {
    if (!element) return
    const measure = () => {
      const { width, height } = element.getBoundingClientRect()
      if (width && height) setSize(previous =>
        previous.width === width && previous.height === height ? previous : { width, height })
    }
    measure()
    const observer = new ResizeObserver(measure)
    observer.observe(element)
    return () => observer.disconnect()
  }, [element])
  return { ref, element, ...size }
}

// Ignore DFS back edges for placement only. Every dependency is still drawn.
function graphColumns(tasks: Task[]) {
  const successors = new Map(tasks.map(task => [task.task_id, [] as string[]]))
  for (const task of tasks) {
    for (const parent of task.dependencies) successors.get(parent)?.push(task.task_id)
  }
  const visiting = new Set<string>()
  const visited = new Set<string>()
  const order: string[] = []
  const forward = new Map<string, string[]>()
  function visit(id: string) {
    if (visited.has(id)) return
    visiting.add(id)
    const children: string[] = []
    for (const child of successors.get(id) ?? []) {
      if (visiting.has(child)) continue
      visit(child)
      children.push(child)
    }
    forward.set(id, children)
    visiting.delete(id)
    visited.add(id)
    order.push(id)
  }
  tasks.forEach(task => visit(task.task_id))
  const depth = new Map(tasks.map(task => [task.task_id, 0]))
  for (const id of order.reverse()) {
    for (const child of forward.get(id) ?? []) {
      depth.set(child, Math.max(depth.get(child)!, depth.get(id)! + 1))
    }
  }
  const ranks: Task[][] = []
  for (const task of tasks) (ranks[depth.get(task.task_id)!] ??= []).push(task)
  return ranks.flatMap(rank => {
    const size = ranks.length === 1 ? 2 : 3
    const columns: Task[][] = []
    for (let start = 0; start < rank.length; start += size) columns.push(rank.slice(start, start + size))
    return columns
  })
}

type Card = { id: string; column: number; x: number; y: number; width: number; height: number }

function useCardHeights(canvas: HTMLDivElement | null, taskIds: string) {
  const [heights, setHeights] = useState<Record<string, number>>({})
  useLayoutEffect(() => {
    if (!canvas) return
    const nodes = Array.from(canvas.querySelectorAll<HTMLButtonElement>('[data-node]'))
    const measure = () => {
      const next = Object.fromEntries(nodes.map(node => [node.dataset.node!, node.getBoundingClientRect().height]))
      setHeights(current => Object.keys(next).length === Object.keys(current).length &&
        Object.keys(next).every(id => next[id] === current[id]) ? current : next)
    }
    measure()
    const observer = new ResizeObserver(measure)
    nodes.forEach(node => observer.observe(node, { box: 'border-box' }))
    return () => observer.disconnect()
  }, [canvas, taskIds])
  return heights
}

function layoutCards(tasks: Task[], width: number, height: number, heights: Record<string, number>) {
  const columns = graphColumns(tasks)
  const cards = new Map<string, Card>()
  if (!columns.length) return { cards, minHeight: 0 }
  const margin = Math.max(18, width * 0.026)
  const inner = width - margin * 2
  const preferredGap = Math.min(width * 0.082, inner / (columns.length * 3.1))
  const gap = columns.length === 1 ? 0 : Math.max(14, Math.min(preferredGap,
    (inner - columns.length * 128) / (columns.length - 1)))
  const weights = columns.map(column => column.length === 1 ? 1 : 1.09)
  const unit = (inner - gap * (columns.length - 1)) / weights.reduce((sum, w) => sum + w, 0)
  // The browser sizes cards from their text, including wrapped Chinese names.
  const cardHeight = (task: Task) => heights[task.task_id] ?? 72
  const columnHeights = columns.map(column => column.reduce((sum, task) => sum + cardHeight(task), 0))
  const minHeight = 22 + Math.max(...columns.map((column, i) => columnHeights[i] + 8 * column.length))
  const usableHeight = Math.max(height, minHeight) - 22
  let x = margin
  columns.forEach((column, index) => {
    const cardWidth = unit * weights[index]
    const rowGap = (usableHeight - columnHeights[index]) / column.length
    let y = 11 + rowGap / 2
    column.forEach(task => {
      const h = cardHeight(task)
      cards.set(task.task_id, { id: task.task_id, column: index, x, y, width: cardWidth, height: h })
      y += h + rowGap
    })
    x += cardWidth + gap
  })
  return { cards, minHeight }
}

function portY(card: Card, peers: Card[], peer: Card) {
  const centerY = (item: Card) => item.y + item.height / 2
  const sorted = [...peers].sort((a, b) => centerY(a) - centerY(b) || a.id.localeCompare(b.id))
  const center = centerY(card)
  if (peers.length < 2) return center
  const straight = sorted.findIndex(other => Math.abs(centerY(other) - center) < 0.1)
  const base = straight < 0 ? (peers.length - 1) / 2 : straight
  const spread = Math.max(1, base, peers.length - 1 - base)
  return center + (sorted.indexOf(peer) - base) * card.height * 0.27 / spread
}

function drawEdges(tasks: Task[], cards: Map<string, Card>, graphHeight: number) {
  const edges = tasks.flatMap(task => task.dependencies.flatMap(parent => {
    const a = cards.get(parent), b = cards.get(task.task_id)
    return a && b ? [{ a, b }] : []
  }))
  let detours = 0
  return edges.map(({ a, b }) => {
    const startX = a.x + a.width, endX = b.x - 2
    const startY = portY(a, edges.filter(edge => edge.a === a).map(edge => edge.b), b)
    const endY = portY(b, edges.filter(edge => edge.b === b).map(edge => edge.a), a)
    let d: string
    if (b.column === a.column + 1) {
      const mid = (startX + endX) / 2
      d = `M ${startX} ${startY} H ${mid} V ${endY} H ${endX}`
    } else {
      // Carry long and returning edges through the gutters around the card rows.
      const track = 4 + Math.floor(detours / 2) % 5 * 3
      const upper = detours++ % 2 === 0
      const trackY = upper ? track : graphHeight - track
      const elbow = 8 + track / 2
      d = `M ${startX} ${startY} h ${elbow} V ${trackY} H ${endX - elbow} V ${endY} H ${endX}`
    }
    return { from: a.id, to: b.id, key: `${a.id}-${b.id}`, d }
  })
}

function PathLegend({ plan, cycle }: Pick<Props, 'plan' | 'cycle'>) {
  const [open, setOpen] = useState(false)
  const ref = useRef<HTMLDivElement>(null)
  const id = useId()
  return <div className="viz-legend" ref={ref} onBlur={e => {
    if (!ref.current?.contains(e.relatedTarget)) setOpen(false)
  }} onKeyDown={e => { if (e.key === 'Escape') setOpen(false) }}>
    <button type="button" className="viz-legend-button" onClick={() => setOpen(!open)}
      aria-expanded={open} aria-controls={id} disabled={!plan || Boolean(cycle)}>
      <i aria-hidden="true" />关键路径{plan && plan.critical_paths.length > 1 && ` × ${plan.critical_paths.length}`}
    </button>
    {open && plan && !cycle && <div className="viz-paths" id={id}>
      <strong>依赖关键路径 · {seconds(plan.cpm_min_total_ms)}</strong>
      {plan.critical_paths.map(path => <div key={path.join('-')}>{path.join(' → ')}</div>)}
    </div>}
  </div>
}

function NodeFill({ startedAt, estimatedMs }: { startedAt: string | null; estimatedMs: number }) {
  // A restored running node joins the animation at its own elapsed time.
  const [offset] = useState(() => startedAt ? Math.min(estimatedMs, Math.max(0, Date.now() - Date.parse(startedAt))) : 0)
  return <span aria-hidden="true" className="viz-card-fill"
    style={{ animationDelay: `-${offset}ms`, animationDuration: `${estimatedMs}ms` }} />
}

function DependencyGraph({ tasks, plan, run, cycle, selected, onSelect, faultTaskIds = [], onToggleFault, faultsLocked, viewingRun }: Props) {
  const { ref, element, width, height } = useSize(920, 256)
  const heights = useCardHeights(element, tasks.map(task => task.task_id).join(','))
  const { cards, minHeight } = layoutCards(tasks, width, height, heights)
  const edges = drawEdges(tasks, cards, Math.max(minHeight, height))
  const marker = useId().replace(/[^a-zA-Z0-9_-]/g, '')
  const cycleEdges = new Set(cycle?.cycle_edges.map(edge => edge.join('-')))
  const criticalEdges = new Set(plan?.critical_edges.map(edge => edge.join('-')))
  return <section aria-labelledby={`${marker}-title`} className="viz-panel viz-graph">
    <div className="viz-heading">
      <h2 id={`${marker}-title`}>任务依赖图</h2>
      <PathLegend plan={plan} cycle={cycle} />
      <FaultSelector key={viewingRun || run?.status === 'RUNNING' ? run?.run_id ?? 'live' : 'config'}
        tasks={tasks} selected={faultTaskIds} onToggle={onToggleFault}
        locked={faultsLocked || run?.status === 'RUNNING'} viewingRun={viewingRun} />
      {cycle && <span className="viz-cycle-legend"><i />循环依赖</span>}
      {!cycle && plan && plan.cpm_min_total_ms !== plan.parallel_total_ms &&
        <span className="viz-cpm">依赖关键路径 {seconds(plan.cpm_min_total_ms)}</span>}
    </div>
    <div className="viz-graph-scroll"><div className="viz-canvas" ref={ref} style={{ minHeight }}>
      <svg width="100%" height="100%" className="viz-connectors" aria-hidden="true">
        <defs>{['normal', 'critical', 'cycle'].map(tone =>
          <marker id={`${marker}-${tone}`} key={tone} viewBox="0 0 8 10" refX="7" refY="5"
            markerUnits="userSpaceOnUse" markerWidth="9" markerHeight="12" orient="auto">
            <path className={`viz-arrow ${tone}`} d="M0 0 L8 5 L0 10 Z" />
          </marker>)}</defs>
        {edges.map(edge => ({
          ...edge, priority: cycleEdges.has(edge.key) ? 2 : !cycle && criticalEdges.has(edge.key) ? 1 : 0,
        })).sort((a, b) => a.priority - b.priority).map(edge => {
          const tone = ['normal', 'critical', 'cycle'][edge.priority]
          return <path key={edge.key} data-edge={edge.key} className={`viz-wire ${tone}`}
            d={edge.d} markerEnd={`url(#${marker}-${tone})`} />
        })}
      </svg>
      {tasks.map(task => {
        const id = task.task_id
        const card = cards.get(id)!
        const node = run?.nodes.find(node => node.task_id === id)
        const tone = cycle?.cycle_nodes.includes(id) ? 'cycle' : !cycle && plan?.critical_nodes.includes(id) ? 'critical' : ''
        const status = node ? statusText[node.status] : ''
        return <button type="button" key={id} data-node={id} data-status={node?.status}
          aria-label={`${id} ${task.name}，${task.estimated_ms} 毫秒${status ? '，' + status : ''}`}
          aria-pressed={selected === id} onClick={() => onSelect(id)}
          title={[`${id} · ${task.name}`, node?.message || task.description, status].filter(Boolean).join('\n')}
          className={`viz-card ${tone} ${card.width < 138 ? 'compact' : ''} ${selected === id ? 'selected' : ''}`}
          style={{ left: card.x, top: card.y, width: card.width }}>
          {(node?.status === 'RUNNING' || node?.status === 'SUCCESS') &&
            <NodeFill key={`${run?.run_id}/${node.started_at}`} startedAt={node.started_at} estimatedMs={node.estimated_ms} />}
          <span className="viz-card-heading"><strong>{id}</strong>
            {node && <span className={`viz-state ${node.status.toLowerCase()}`}>{status}</span>}</span>
          <span className="viz-card-name">{task.name}</span>
          <span className="viz-card-duration">{task.estimated_ms} ms</span>
        </button>
      })}
    </div></div>
  </section>
}

function tickLabel(value: number) {
  const digits = value % 100 === 0 ? 1 : value % 10 === 0 ? 2 : 3
  return `${(value / 1000).toFixed(digits)} s`
}

function ExecutionMarker({ run, total }: { run: RunDetail; total: number }) {
  const [now, setNow] = useState(Date.now)
  const running = run.status === 'RUNNING'
  useEffect(() => {
    if (!running) return
    const timer = window.setInterval(() => setNow(Date.now()), 50)
    return () => window.clearInterval(timer)
  }, [running])

  const elapsed = running ? Math.max(0, now - Date.parse(run.started_at ?? run.created_at)) : run.actual_total_ms
  if (elapsed === null || !Number.isFinite(elapsed)) return null
  const position = Math.min(1, elapsed / total)
  return <span className="viz-execution-marker" role="img" aria-label={`执行位置 ${seconds(elapsed)}`}
    data-execution-marker data-run-id={run.run_id} data-elapsed-ms={elapsed} style={{ left: `${position * 100}%` }} />
}

function Timeline({ plan, run, onSelect }: Pick<Props, 'plan' | 'run' | 'onSelect'>) {
  const axis = useSize(820, 20)
  const total = plan?.parallel_total_ms ?? 0
  const times = Array.from(new Set(plan?.schedule.flatMap(s => [s.planned_start_ms, s.planned_end_ms]))).sort((a, b) => a - b)
  const ticks: number[] = []
  for (const time of times) {
    const gap = (time - (ticks.at(-1) ?? 0)) / total * axis.width
    if (time === 0 || time === total || gap >= 49 && (total - time) / total * axis.width >= 49) ticks.push(time)
  }
  return <section aria-label="通道排期" className={`viz-panel viz-timeline ${(plan?.max_workers ?? 2) > 3 ? 'dense' : ''}`}>
    <div className="viz-heading"><h2>通道排期</h2></div>
    {plan && total > 0 ? <div className="viz-time-grid">
      <div className="viz-axis" ref={axis.ref}>{ticks.map(time =>
        <span key={time} className="viz-tick" style={{ left: `${time / total * 100}%` }}>
          <span>{tickLabel(time)}</span></span>)}
        {run && <ExecutionMarker key={run.run_id} run={run} total={total} />}
      </div>
      {Array.from({ length: plan.max_workers }, (_, index) => {
        const slot = index + 1
        return <div className="viz-lane" data-slot={slot} key={slot}>
          <span className="viz-lane-label">通道 {slot}</span>
          <div className="viz-lane-track">
            {plan.schedule.filter(s => s.worker_slot === slot).map(s => {
              const node = run?.nodes.find(item => item.task_id === s.task_id)
              const status = node && statusText[node.status]
              const interrupted = node?.status === 'FAILED' || node?.status === 'SKIPPED'
              const interval = `计划 ${tickLabel(s.planned_start_ms)} 至 ${tickLabel(s.planned_end_ms)}`
              return <button type="button" key={s.task_id} data-bar={s.task_id} data-status={node?.status}
                aria-label={[`通道 ${slot}`, s.task_id, interval, status].filter(Boolean).join('，')}
                title={[`${s.task_id} · ${s.name}`, interval, status, node?.message].filter(Boolean).join('\n')}
                className={`viz-bar ${s.is_critical ? 'critical' : ''}`}
                onClick={() => onSelect(s.task_id)}
                style={{ left: `${s.planned_start_ms / total * 100}%`, width: `${(s.planned_end_ms - s.planned_start_ms) / total * 100}%` }}>
                {s.task_id}{interrupted && <span className="viz-bar-state">{status}</span>}
              </button>
            })}
          </div>
        </div>
      })}
    </div> : <div className="viz-empty-schedule">等待有效排期</div>}
  </section>
}

export function Visualization(props: Props) {
  return <div className={`viz-workspace ${(props.plan?.max_workers ?? 2) > 3 ? 'many-lanes' : ''}`}>
    <Metrics plan={props.plan} />
    <DependencyGraph {...props} />
    <Timeline plan={props.plan} run={props.run} onSelect={props.onSelect} />
  </div>
}
