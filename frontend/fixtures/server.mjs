// Standalone, in-memory HTTP/SSE fixture for the frontend acceptance scenarios.
import { createServer } from 'node:http';
import { randomUUID } from 'node:crypto';
import { buildPlan, defaults, estimateT4, FixtureError, invalid, normalizeTasks, timeline } from './planner.mjs';
import { distributions, ledger, scan } from './transactions.mjs';

let dataVersion = 1;
let configVersion = 1;
let rows = ledger(3000);
let tasks = normalizeTasks(defaults, rows.length);
let latest = null;
const runs = new Map();
const subscribers = new Map();
const versions = () => ({ data_version: dataVersion, config_version: configVersion, tx_count: rows.length });
const taskResponse = () => ({ ...versions(), tasks });
const now = () => new Date().toISOString();

function summary() {
  const duration = estimateT4(rows.length);
  return { ...versions(), ...distributions(rows), t4_estimated_ms: duration,
    t4_estimate_formula: 'max(400, round(300 + ' + rows.length + ' × 0.4)) = ' + duration + ' ms' };
}

function runHistory(params) {
  const input = params.get('limit') ?? '20';
  const limit = Number(input);
  if (!/^\d+$/.test(input) || limit < 1 || limit > 100) invalid('limit', '每页条数须为 1 至 100 的整数');
  const ordered = [...runs.values()].reverse();
  const before = params.get('before');
  const cursor = before === null ? -1 : ordered.findIndex(run => run.run_id === before);
  if (before !== null && cursor < 0) invalid('before', '运行游标不存在');
  const finished = ordered.slice(cursor + 1).filter(run => run.status !== 'RUNNING');
  const page = finished.slice(0, limit).map(run => ({
    run_id: run.run_id, status: run.status, started_at: run.started_at, created_at: run.created_at,
    actual_total_ms: run.actual_total_ms, tx_count: run.tx_count, max_workers: run.max_workers,
    flagged_count: run.risk_scan_result?.flagged_count ?? null,
  }));
  return { runs: page, next_cursor: finished.length > limit ? page.at(-1).run_id : null };
}

function assertIdle() {
  if (latest?.status === 'RUNNING') {
    throw new FixtureError(409, 'RUN_IN_PROGRESS', '当前运行尚未结束', { active_run_id: latest.run_id });
  }
}

function faultTargets(body) {
  const allowed = new Set(tasks.map(task => task.task_id));
  const single = body.fail_task_id ?? null;
  if (single !== null && !allowed.has(single)) invalid('fail_task_id', '请选择 T1 至 T6');
  if (!Object.hasOwn(body, 'fail_task_ids')) return single === null ? [] : [single];
  if (!Array.isArray(body.fail_task_ids) || body.fail_task_ids.some(id => !allowed.has(id))) {
    invalid('fail_task_ids', '故障节点须为 T1 至 T6 编号的数组');
  }
  const ids = [...new Set(body.fail_task_ids)].sort();
  if (single !== null && (ids.length !== 1 || ids[0] !== single)) invalid('fail_task_ids', '两种故障参数不一致');
  return ids;
}

function validateVersions(body) {
  for (const field of ['expected_data_version', 'expected_config_version']) {
    if (Object.hasOwn(body, field) && (!Number.isInteger(body[field]) || body[field] < 1)) invalid(field, '版本号须为正整数');
  }
  if ((body.expected_data_version !== undefined && dataVersion !== body.expected_data_version)
    || (body.expected_config_version !== undefined && configVersion !== body.expected_config_version)) {
    throw new FixtureError(409, 'STALE_VERSION', '流水或任务版本已更新，请重新评估', {
      expected_data_version: body.expected_data_version ?? null, current_data_version: dataVersion,
      expected_config_version: body.expected_config_version ?? null, current_config_version: configVersion,
    });
  }
}

function validateBinding(body, workers) {
  let key;
  if (Object.hasOwn(body, 'tasks')) invalid('tasks', '启动运行使用已保存任务');
  if (Object.hasOwn(body, 'plan_key')) {
    key = typeof body.plan_key === 'string' && /^v1:([1-9]\d*):([1-9]\d*):([1-6])$/.exec(body.plan_key);
    if (!key || Number(key[1]) !== body.expected_data_version || Number(key[2]) !== body.expected_config_version) {
      invalid('plan_key', '预演标识与绑定的版本不一致');
    }
  }
  validateVersions(body);
  if (key && Number(key[3]) !== workers) {
    throw new FixtureError(409, 'PLAN_MISMATCH', '并发数已变化，请重新评估', {
      planned_max_workers: Number(key[3]), requested_max_workers: workers,
    });
  }
}

function frame(name, sequence, payload) {
  return 'id: ' + sequence + '\nevent: ' + name + '\ndata: ' + JSON.stringify(payload) + '\n\n';
}

function publish(run, name, fields) {
  const seq = ++run.last_seq;
  const event = frame(name, seq, { seq, run_id: run.run_id, ...fields });
  for (const res of subscribers.get(run.run_id) ?? []) {
    res.write(event);
    if (name === 'run_finished') res.end();
  }
}

function startRun(body) {
  assertIdle();
  const workers = body.max_workers === undefined ? 2 : body.max_workers;
  const failIds = faultTargets(body);
  const plan = buildPlan(tasks, workers, versions(), false);
  validateBinding(body, workers);
  const { schedule, is_draft, plan_key, saved_ms, speedup_ratio, ...details } = plan;
  const startedAt = now();
  const clock = performance.now();
  const run = { ...details, run_id: 'run_' + randomUUID(), status: 'RUNNING',
    fail_task_ids: failIds, fail_task_id: failIds.length === 1 ? failIds[0] : null,
    created_at: startedAt, started_at: startedAt, finished_at: null, actual_total_ms: null, last_seq: 0,
    risk_scan_result: null, error_message: null,
    nodes: schedule.map(item => ({ ...item, status: 'PENDING', actual_start_offset_ms: null, actual_end_offset_ms: null,
      actual_ms: null, scan_ms: null, started_at: null, finished_at: null, message: null }))
      .sort((a, b) => a.task_id.localeCompare(b.task_id)),
  };
  const records = rows;
  runs.set(run.run_id, run);
  latest = run;
  const byTime = new Map();
  for (const event of timeline(tasks, workers, failIds)) {
    if (!byTime.has(event.time)) byTime.set(event.time, []);
    byTime.get(event.time).push(event);
  }
  // Execute simultaneous fixture transitions in one JS turn so GET sees a consistent snapshot.
  for (const [time, events] of byTime) {
    setTimeout(() => {
      const offset = Math.round(performance.now() - clock);
      for (const { id, status, failedUpstream } of events) {
        const node = run.nodes.find(item => item.task_id === id);
        node.status = status;
        const fields = { node };
        if (status === 'RUNNING') {
          node.started_at = now();
          node.actual_start_offset_ms = offset;
        } else if (status === 'SKIPPED') {
          node.message = '上游节点 ' + failedUpstream + ' 执行失败，已熔断跳过';
        } else {
          node.finished_at = now();
          node.actual_end_offset_ms = offset;
          node.actual_ms = offset - node.actual_start_offset_ms;
          if (status === 'FAILED') node.message = '模拟执行失败：节点 ' + id + ' 触发故障熔断演练';
          if (id === 'T4' && status === 'SUCCESS') {
            run.risk_scan_result = scan(records);
            node.scan_ms = run.risk_scan_result.scan_ms;
            fields.risk_scan_result = run.risk_scan_result;
          }
        }
        publish(run, 'node_updated', fields);
      }
      if (run.nodes.some(node => node.status === 'PENDING' || node.status === 'RUNNING')) return;
      const skipped = run.nodes.filter(node => node.status === 'SKIPPED').map(node => node.task_id);
      const failed = run.nodes.filter(node => node.status === 'FAILED').map(node => node.task_id);
      const finish = {
        status: failed.length ? 'FAILED' : 'SUCCESS', actual_total_ms: offset, finished_at: now(),
        error_message: !failed.length ? null : '节点 ' + failed.join('、') + ' 执行失败，跳过 ' + skipped.length + ' 个节点'
          + (skipped.length ? '（' + skipped.join('、') + '）' : ''),
      };
      Object.assign(run, finish);
      publish(run, 'run_finished', finish);
    }, time);
  }
  return run;
}

function subscribe(res, run) {
  res.writeHead(200, { 'Content-Type': 'text/event-stream; charset=utf-8', 'Cache-Control': 'no-cache',
    Connection: 'keep-alive', 'X-Accel-Buffering': 'no' });
  res.write(frame('snapshot', run.last_seq, run));
  if (run.status !== 'RUNNING') return res.end();
  if (!subscribers.has(run.run_id)) subscribers.set(run.run_id, new Set());
  const clients = subscribers.get(run.run_id);
  clients.add(res);
  const heartbeat = setInterval(() => res.write(': heartbeat\n\n'), 15_000);
  res.on('close', () => {
    clearInterval(heartbeat);
    clients.delete(res);
    if (!clients.size) subscribers.delete(run.run_id);
  });
}

async function readBody(req) {
  let raw = '';
  for await (const chunk of req) raw += chunk;
  let body;
  try { body = JSON.parse(raw || '{}'); } catch { invalid('body', '请求体须为有效 JSON'); }
  if (!body || Array.isArray(body) || typeof body !== 'object') invalid('body', '请求体须为对象');
  return body;
}

const server = createServer(async (req, res) => {
  const { pathname: path, searchParams } = new URL(req.url, 'http://localhost');
  const route = req.method + ' ' + path;
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Headers', 'Content-Type, Last-Event-ID');
  res.setHeader('Access-Control-Allow-Methods', 'GET, POST, PUT, OPTIONS');
  const json = (data, status = 200) => {
    res.writeHead(status, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
    res.end(JSON.stringify(data));
  };
  try {
    if (req.method === 'OPTIONS') return res.writeHead(204).end();
    if (route === 'GET /api/health') return json({ ...versions(), initialized: true, status: 'ok',
      active_run_id: latest?.status === 'RUNNING' ? latest.run_id : null });
    if (route === 'GET /api/data/summary') return json(summary());
    if (route === 'GET /api/tasks') return json(taskResponse());
    if (route === 'GET /api/dag/runs') return json(runHistory(searchParams));
    if (route === 'GET /api/dag/runs/latest') return json({ run: latest });
    const runPath = /^\/api\/dag\/runs\/([^/]+)(\/events)?$/.exec(path);
    if (req.method === 'GET' && runPath) {
      const run = runs.get(runPath[1]);
      if (!run) throw new FixtureError(404, 'RUN_NOT_FOUND', '找不到该运行', { run_id: runPath[1] });
      return runPath[2] ? subscribe(res, run) : json({ run });
    }
    const body = await readBody(req);
    if (route === 'POST /api/dag/dry-run') {
      const draft = body.tasks != null;
      return json(buildPlan(draft ? normalizeTasks(body.tasks, rows.length) : tasks,
        body.max_workers === undefined ? 2 : body.max_workers, versions(), draft));
    }
    if (route === 'POST /api/dag/execute') return json(startRun(body), 202);
    if (route === 'PUT /api/tasks' || route === 'POST /api/tasks/reset') {
      assertIdle();
      if (req.method === 'PUT' && Object.hasOwn(body, 'expected_config_version')) {
        validateVersions({ expected_config_version: body.expected_config_version });
      }
      tasks = normalizeTasks(req.method === 'PUT' ? body.tasks : defaults, rows.length);
      configVersion++;
      return json(taskResponse());
    }
    if (route === 'POST /api/data/init') {
      assertIdle();
      const count = body.count === undefined ? 3000 : body.count;
      if (!Number.isInteger(count) || count < 1000 || count > 5000) invalid('count', '流水条数须为 1000 至 5000 的整数');
      if (body.seed != null && !Number.isSafeInteger(body.seed)) invalid('seed', '随机种子须为整数');
      if (body.reset_tasks !== undefined && typeof body.reset_tasks !== 'boolean') invalid('reset_tasks', '请使用布尔值');
      rows = ledger(count, body.seed);
      tasks = normalizeTasks(body.reset_tasks ? defaults : tasks, count);
      dataVersion++;
      if (body.reset_tasks) configVersion++;
      return json(summary());
    }
    return json({ code: 'NOT_FOUND', message: '未找到该测试接口', details: {} }, 404);
  } catch (error) {
    return json({ code: error.code ?? 'FIXTURE_ERROR', message: error.message, details: error.details ?? {} }, error.status ?? 500);
  }
});

server.listen(Number(process.env.PORT ?? 8011), '127.0.0.1', () => {
  console.log('FinBatch 独立前端测试服务 http://127.0.0.1:' + server.address().port);
});
