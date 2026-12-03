import { useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import type { Task } from './types'

type Props = {
  tasks: Task[]
  selected: string[]
  locked: boolean
  viewingRun: boolean
  onToggle: (id: string) => void
}

export function FaultSelector({ tasks, selected, locked, viewingRun, onToggle }: Props) {
  const [open, setOpen] = useState(false)
  const root = useRef<HTMLDivElement>(null)
  const trigger = useRef<HTMLButtonElement>(null)
  const options = useRef<HTMLDivElement>(null)
  const focusOnOpen = useRef(false)
  const id = useId()
  const readOnly = locked || viewingRun

  function focusFirst() {
    const target = options.current?.querySelector<HTMLButtonElement>('button:enabled') ?? trigger.current
    target?.focus({ preventScroll: true })
  }

  useLayoutEffect(() => {
    if (open && focusOnOpen.current) {
      focusFirst()
      focusOnOpen.current = false
    }
  }, [open])

  useEffect(() => {
    if (!open) return
    const outside = (event: PointerEvent) => {
      if (!root.current?.contains(event.target as Node)) setOpen(false)
    }
    document.addEventListener('pointerdown', outside, true)
    return () => document.removeEventListener('pointerdown', outside, true)
  }, [open])

  return <div className="viz-fault" ref={root} onBlur={event => {
    if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setOpen(false)
  }} onKeyDown={event => {
    if (event.key === 'Escape' && open) {
      event.preventDefault()
      trigger.current?.focus({ preventScroll: true })
      setOpen(false)
    }
  }}>
    <button type="button" className="viz-fault-toggle" ref={trigger} data-fault-toggle
      aria-label="故障演练" aria-describedby={`${id}-count`} aria-expanded={open} aria-controls={id}
      disabled={!tasks.length} onClick={() => setOpen(!open)} onKeyDown={event => {
        if (event.key === 'ArrowRight' || event.key === 'ArrowDown') {
          event.preventDefault()
          if (open) focusFirst()
          else { focusOnOpen.current = true; setOpen(true) }
        }
      }}>
      故障演练<span className="viz-fault-count" data-fault-count>({selected.length})</span>
      <svg aria-hidden="true" viewBox="0 0 12 12"><path d="m4.5 2.5 3.5 3.5-3.5 3.5" /></svg>
    </button>
    <span id={`${id}-count`} hidden>已选 {selected.length} 个故障节点{readOnly ? '，只读' : ''}</span>
    <div className="viz-fault-rail">
      <div className="viz-fault-options" id={id} ref={options} role="group" aria-label="故障节点"
        data-fault-options aria-hidden={!open} inert={!open}
        onKeyDown={event => {
          const direction = event.key === 'ArrowRight' ? 1 : event.key === 'ArrowLeft' ? -1 : 0
          if (!direction || readOnly) return
          event.preventDefault()
          const list = event.currentTarget
          const buttons = Array.from(list.querySelectorAll<HTMLButtonElement>('button'))
          const index = buttons.indexOf(document.activeElement as HTMLButtonElement)
          buttons[Math.max(0, Math.min(index + direction, buttons.length - 1))]?.focus()
        }}>
        <div className="viz-fault-tags">
          {tasks.map(task => {
            const pressed = selected.includes(task.task_id)
            const name = `${task.task_id} ${task.name}`
            return <button key={task.task_id} type="button" className="viz-fault-tag"
              data-fault-task={task.task_id} aria-pressed={pressed} disabled={readOnly}
              aria-label={name} title={name} onClick={() => onToggle(task.task_id)}>
              <svg aria-hidden="true" viewBox="0 0 10 10"><path d="m1.3 4.9 2.4 2.4 5-5" /></svg>
              <span>{task.task_id}</span>
            </button>
          })}
        </div>
      </div>
    </div>
  </div>
}
