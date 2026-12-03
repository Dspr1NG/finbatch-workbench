export interface Versions {
  data_version: number
  config_version: number
  tx_count: number
}

export interface Task {
  task_id: string
  name: string
  description: string
  dependencies: string[]
  estimated_ms: number
  is_dynamic: boolean
}

export interface TaskSet extends Versions {
  tasks: Task[]
}

export interface DataSummary extends Versions {
  by_risk_level: Record<string, number>
  by_tx_type: Record<string, number>
  t4_estimated_ms: number
  t4_estimate_formula: string
}

export interface ScheduleItem extends Omit<Task, 'description'> {
  worker_slot: number
  planned_start_ms: number
  planned_end_ms: number
  is_critical: boolean
}

interface Timing extends Versions {
  max_workers: number
  parallel_total_ms: number
  serial_total_ms: number
  cpm_min_total_ms: number
  critical_paths: string[][]
  critical_nodes: string[]
  critical_edges: string[][]
}

export interface Plan extends Timing {
  is_draft: boolean
  plan_key: string | null
  saved_ms: number
  speedup_ratio: number
  schedule: ScheduleItem[]
}

export interface CycleDetails {
  dependency_chain: string[]
  cycle_nodes: string[]
  cycle_edges: string[][]
}

export interface RiskResult {
  total_scanned: number
  flagged_count: number
  flagged_rate: number
  flagged_total_amount_cents: number
  scan_ms: number
  rule_definitions: { rule_code: string; rule_name: string; threshold_desc: string }[]
  rule_hit_counts: Record<string, number>
  by_risk_level: Record<string, number>
  by_tx_type: Record<string, number>
  top_anomalies: {
    tx_id: string
    account_id: string
    tx_type: string
    amount_cents: number
    risk_level: string
    hit_rules: string[]
  }[]
}

export type RunStatus = 'RUNNING' | 'SUCCESS' | 'FAILED'
export type NodeStatus = 'PENDING' | RunStatus | 'SKIPPED'

export interface RunNode extends ScheduleItem {
  status: NodeStatus
  actual_start_offset_ms: number | null
  actual_end_offset_ms: number | null
  actual_ms: number | null
  scan_ms: number | null
  started_at: string | null
  finished_at: string | null
  message: string | null
}

export interface RunDetail extends Timing {
  run_id: string
  status: RunStatus
  fail_task_id: string | null
  fail_task_ids?: string[]
  actual_total_ms: number | null
  error_message: string | null
  last_seq: number
  created_at: string
  started_at: string | null
  finished_at: string | null
  nodes: RunNode[]
  risk_scan_result: RiskResult | null
}
