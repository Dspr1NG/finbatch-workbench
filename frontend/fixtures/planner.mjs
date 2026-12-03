export class FixtureError extends Error {
  constructor(status, code, message, details) {
    super(message);
    Object.assign(this, { status, code, details });
  }
}

export function invalid(field, reason) {
  throw new FixtureError(400, 'INVALID_PARAMETER', reason, { field, reason });
}

const rows = [
  ['T1', '行情数据同步', 800, [], '模拟拉取收盘行情基准数据'],
  ['T2', '交易流水清洗', 1200, ['T1'], '模拟对日终原始流水进行格式校验与去重'],
  ['T3', '账户持仓核算', 1500, ['T1'], '模拟计算各账户最新资产与持仓分布'],
  ['T4', '高风险交易规则扫描', 1500, ['T2', 'T3'], '读取模拟流水数据，筛选高风险异常交易并生成统计摘要'],
  ['T5', '资金流动性评估', 1000, ['T3'], '模拟评估整体资金敞口与流动性指标'],
  ['T6', '日终风控报表归档', 600, ['T4', 'T5'], '模拟汇总风控扫描与流动性评估结果并归档'],
];
export const defaults = rows.map(([task_id, name, estimated_ms, dependencies, description]) =>
  ({ task_id, name, estimated_ms, dependencies, description, is_dynamic: task_id === 'T4' }));
export const estimateT4 = count => Math.max(400, Math.round(300 + count * 0.4));

export function normalizeTasks(input, count) {
  if (!Array.isArray(input) || input.length !== defaults.length) invalid('tasks', '任务集合须包含 T1 至 T6');
  const byId = new Map(input.map(task => [task?.task_id, task]));
  const tasks = defaults.map(template => {
    const task = byId.get(template.task_id);
    if (!task || !Array.isArray(task.dependencies)) invalid('tasks', '任务编号或前置依赖无效');
    const dependencies = [...new Set(task.dependencies)].sort();
    const unknown = dependencies.filter(id => !defaults.some(item => item.task_id === id));
    if (unknown.length) throw new FixtureError(400, 'INVALID_DEPENDENCY', '依赖了不存在的任务', {
      task_id: task.task_id, invalid_dependencies: unknown,
    });
    const duration = template.is_dynamic ? estimateT4(count) : task.estimated_ms;
    if (!Number.isInteger(duration) || duration < 100 || duration > 10000) {
      throw new FixtureError(400, 'INVALID_DURATION', '预估耗时须为 100 至 10000 毫秒的整数', {
        task_id: task.task_id, estimated_ms: duration,
      });
    }
    return { ...template, estimated_ms: duration, dependencies };
  });
  const visited = new Set();
  function visit(task, path) {
    const index = path.indexOf(task.task_id);
    if (index !== -1) {
      const cycle_nodes = path.slice(index);
      const dependency_chain = [...cycle_nodes, task.task_id];
      const cycle_edges = cycle_nodes.map((id, i) => [dependency_chain[i + 1], id]);
      const message = cycle_edges.map(([pre, next]) => next + ' 依赖 ' + pre).join(' → ');
      throw new FixtureError(400, 'CYCLE_DETECTED', '检测到循环依赖：' + message, {
        dependency_chain, cycle_nodes, cycle_edges,
      });
    }
    if (visited.has(task.task_id)) return;
    for (const id of task.dependencies) visit(tasks.find(item => item.task_id === id), [...path, task.task_id]);
    visited.add(task.task_id);
  }
  for (const task of tasks) visit(task, []);
  return tasks;
}

// Six fixed nodes allow us to enumerate every path, including ties.
function pathsToSinks(tasks, task) {
  const children = tasks.filter(item => item.dependencies.includes(task.task_id));
  if (!children.length) return [{ path: [task.task_id], duration: task.estimated_ms }];
  return children.flatMap(child => pathsToSinks(tasks, child).map(({ path, duration }) =>
    ({ path: [task.task_id, ...path], duration: task.estimated_ms + duration })));
}

export function analyze(tasks) {
  const paths = tasks.filter(task => !task.dependencies.length).flatMap(task => pathsToSinks(tasks, task));
  const cpm = Math.max(...paths.map(item => item.duration));
  const critical_paths = paths.filter(item => item.duration === cpm).map(item => item.path);
  const edges = new Map();
  for (const path of critical_paths) {
    for (let i = 1; i < path.length; i++) edges.set(path[i - 1] + path[i], [path[i - 1], path[i]]);
  }
  return {
    cpm_min_total_ms: cpm,
    critical_paths,
    critical_nodes: [...new Set(critical_paths.flat())].sort(),
    critical_edges: [...edges.values()],
  };
}

// Each entry describes one transition and its offset from the start of the fixture run.
export function timeline(tasks, workers, failIds = []) {
  const faultTargets = new Set(failIds);
  const longest = new Map(tasks.map(task =>
    [task.task_id, Math.max(...pathsToSinks(tasks, task).map(path => path.duration))]));
  const priority = [...tasks].sort((a, b) =>
    longest.get(b.task_id) - longest.get(a.task_id) || a.task_id.localeCompare(b.task_id));
  const states = new Map(tasks.map(task => [task.task_id, 'PENDING']));
  const events = [];
  const running = new Map();
  let time = 0;
  function change(id, status, slot, failedUpstream) {
    states.set(id, status);
    events.push({ id, status, slot, time, failedUpstream });
  }
  do {
    const newlyFailed = [];
    for (const [slot, item] of running) {
      if (item.end !== time) continue;
      running.delete(slot);
      const fails = faultTargets.has(item.id);
      change(item.id, fails ? 'FAILED' : 'SUCCESS', slot);
      if (fails) newlyFailed.push(item.id);
    }
    for (const failId of newlyFailed.sort()) {
      // Mark all descendants in the same tick before dispatching independent work.
      const downstream = new Set([failId]);
      let previous;
      do {
        previous = downstream.size;
        for (const task of tasks) {
          if (task.dependencies.some(id => downstream.has(id))) downstream.add(task.task_id);
        }
      } while (downstream.size !== previous);
      for (const id of [...downstream].sort()) {
        if (states.get(id) === 'PENDING') change(id, 'SKIPPED', null, failId);
      }
    }
    for (let slot = 1; slot <= workers; slot++) {
      if (running.has(slot)) continue;
      const task = priority.find(task => states.get(task.task_id) === 'PENDING'
        && task.dependencies.every(id => states.get(id) === 'SUCCESS'));
      if (!task) break;
      change(task.task_id, 'RUNNING', slot);
      const runtime = faultTargets.has(task.task_id) ? Math.round(task.estimated_ms * 0.6) : task.estimated_ms;
      running.set(slot, { id: task.task_id, end: time + runtime });
    }
    time = Math.min(...[...running.values()].map(item => item.end));
  } while (running.size);
  return events;
}

export function buildPlan(tasks, workers, versions, draft) {
  if (!Number.isInteger(workers) || workers < 1 || workers > 6) invalid('max_workers', '并发通道数须为 1 至 6 的整数');
  const graph = analyze(tasks);
  const schedule = timeline(tasks, workers).filter(event => event.status === 'RUNNING').map(event => {
    const { task_id, name, dependencies, is_dynamic, estimated_ms } = tasks.find(task => task.task_id === event.id);
    return { task_id, name, dependencies, is_dynamic, estimated_ms, planned_start_ms: event.time,
      planned_end_ms: event.time + estimated_ms, worker_slot: event.slot, is_critical: graph.critical_nodes.includes(task_id) };
  });
  const serial = tasks.reduce((sum, task) => sum + task.estimated_ms, 0);
  const parallel = Math.max(...schedule.map(task => task.planned_end_ms));
  return { ...versions, ...graph, max_workers: workers, is_draft: draft,
    plan_key: draft ? null : ['v1', versions.data_version, versions.config_version, workers].join(':'),
    schedule, serial_total_ms: serial, parallel_total_ms: parallel, saved_ms: serial - parallel,
    speedup_ratio: Number((serial / parallel).toFixed(2)) };
}
