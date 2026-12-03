import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { EventEmitter, once } from 'node:events';
import { existsSync } from 'node:fs';
import { mkdir } from 'node:fs/promises';
import { createServer as createSocket } from 'node:net';
import { resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { chromium } from 'playwright';
import { createServer } from 'vite';

const root = fileURLToPath(new URL('../', import.meta.url));
const screenshots = resolve(process.env.SCREENSHOT_DIR || resolve(root, 'screenshots'));
let base = process.env.BASE_URL;
let fixture, vite, browser;

// A normal invocation creates a fresh, private test service and never contacts port 8000.
async function isolatedWorkbench() {
  fixture = spawn(process.execPath, ['fixtures/server.mjs'], {
    cwd: root, env: { ...process.env, PORT: '0', FINBATCH_FIXTURE_ZERO_HITS: '0' }, stdio: ['ignore', 'pipe', 'inherit'],
  });
  const target = await new Promise((ok, fail) => {
    fixture.once('error', fail);
    fixture.once('exit', code => fail(new Error('独立测试服务已退出，退出码 ' + code)));
    let output = '';
    fixture.stdout.on('data', chunk => {
      output += chunk.toString();
      const match = /http:\/\/127\.0\.0\.1:\d+(?=\s)/.exec(output);
      if (match) ok(match[0]);
    });
  });
  const socket = createSocket().listen(0, '127.0.0.1');
  await once(socket, 'listening');
  const port = socket.address().port;
  await new Promise(resolve => socket.close(resolve));
  vite = await createServer({ root, mode: 'fixture', logLevel: 'warn',
    server: { host: '127.0.0.1', port, strictPort: false, proxy: { '/api': { target } } } });
  await vite.listen();
  return 'http://127.0.0.1:' + vite.httpServer.address().port;
}

async function checkConcurrentSaves(getTasks) {
  const context = await browser.newContext({ locale: 'zh-CN' });
  const [a, b] = await Promise.all([context.newPage(), context.newPage()]);
  const tasksUrl = new URL('/api/tasks', base).href;
  const previewUrl = new URL('/api/dag/dry-run', base).href;
  async function openEditors() {
    await Promise.all([a, b].map(async tab => {
      await tab.goto(base, { waitUntil: 'domcontentloaded' });
      await tab.getByRole('button', { name: '启动运行' }).waitFor();
      await tab.locator('[data-node="T2"]').waitFor();
    }));
    return (await getTasks()).config_version;
  }
  async function previewEdit(tab, id, action, matches) {
    await tab.locator('[data-node="' + id + '"]').click();
    const [response] = await Promise.all([
      tab.waitForResponse(r => r.url() === previewUrl && r.request().postDataJSON().tasks
        ?.some(task => task.task_id === id && matches(task))),
      action(),
    ]);
    assert(response.ok());
    const plan = await response.json();
    assert.equal(plan.is_draft, true);
    return plan.config_version;
  }
  function edit(tab, id, ms) {
    return previewEdit(tab, id, () => tab.locator('#duration').fill(String(ms)), task => task.estimated_ms === ms);
  }
  function addDependency(tab, id, dependency) {
    return previewEdit(tab, id, () => tab.getByRole('checkbox', { name: '依赖 ' + dependency, exact: true }).check(),
      task => task.dependencies.includes(dependency));
  }
  async function saveDraft(tab, expectedVersion, status, label = '保存修改') {
    const [response] = await Promise.all([
      tab.waitForResponse(r => r.url() === tasksUrl && r.request().method() === 'PUT'),
      tab.getByRole('button', { name: label, exact: true }).click(),
    ]);
    assert.equal(response.request().postDataJSON().expected_config_version, expectedVersion);
    assert.equal(response.status(), status);
    const data = await response.json();
    if (status === 409) {
      assert.equal(data.code, 'STALE_VERSION');
      assert.equal(data.details.expected_config_version, expectedVersion);
      assert.equal(data.details.current_config_version, expectedVersion + 1);
    } else {
      assert.equal(data.config_version, expectedVersion + 1);
      await tab.getByRole('status').filter({ hasText: '已保存' }).waitFor();
    }
  }
  async function checkSaved(version, t2, t3) {
    const stored = await getTasks();
    assert.deepEqual([stored.config_version,
      ...['T2', 'T3'].map(id => stored.tasks.find(task => task.task_id === id).estimated_ms)], [version, t2, t3]);
  }
  async function reviewConflict(id, local, remote) {
    await a.getByRole('alert').filter({ hasText: id })
      .filter({ hasText: '另一页已保存 ' + remote }).filter({ hasText: '本页草稿为 ' + local }).waitFor();
    await a.locator('[data-bar="' + id + '"]').waitFor();
  }

  try {
    let version = await openEditors();
    assert.deepEqual(await Promise.all([edit(a, 'T2', 900), edit(b, 'T3', 1700)]), [version, version]);
    await saveDraft(b, version, 200);
    await saveDraft(a, version, 409);
    await a.locator('[data-node="T3"] .viz-card-duration').filter({ hasText: '1700 ms' }).waitFor();
    assert.equal(await a.locator('#duration').inputValue(), '900', '刷新版本后，本页草稿应仍可核对');
    await checkSaved(version + 1, 1200, 1700);
    await saveDraft(a, version + 1, 200);
    await checkSaved(version + 2, 900, 1700);

    // Both editors previewed the same field before either user saved.
    version = await openEditors();
    assert.deepEqual(await Promise.all([edit(a, 'T2', 820), edit(b, 'T2', 950)]), [version, version]);
    await saveDraft(b, version, 200);
    await saveDraft(a, version, 409);
    await reviewConflict('T2', '820 ms', '950 ms');
    assert.equal(await a.locator('#duration').inputValue(), '820');
    await checkSaved(version + 1, 950, 1700);
    await saveDraft(a, version + 1, 200, '确认保存');
    await checkSaved(version + 2, 820, 1700);

    // The stale page's very first draft preview can discover a newer version before PUT.
    version = await openEditors();
    assert.equal(await edit(b, 'T2', 970), version);
    await saveDraft(b, version, 200);
    assert.equal(await edit(a, 'T2', 860), version + 1);
    await reviewConflict('T2', '860 ms', '970 ms');
    assert.equal(await a.locator('#duration').inputValue(), '860');
    await checkSaved(version + 1, 970, 1700);
    await saveDraft(a, version + 1, 200, '确认保存');
    await checkSaved(version + 2, 860, 1700);

    version = await openEditors();
    assert.deepEqual(await Promise.all([edit(a, 'T2', 780), addDependency(b, 'T2', 'T3')]), [version, version]);
    await saveDraft(b, version, 200);
    await saveDraft(a, version, 409);
    await a.locator('[data-edge="T3-T2"]').waitFor();
    assert(await a.getByRole('checkbox', { name: '依赖 T3', exact: true }).isChecked());
    assert.equal(await a.locator('#duration').inputValue(), '780');
    await saveDraft(a, version + 1, 200);
    await checkSaved(version + 2, 780, 1700);
    assert.deepEqual((await getTasks()).tasks.find(t => t.task_id === 'T2').dependencies, ['T1', 'T3']);

    version = await openEditors();
    assert.deepEqual(await Promise.all([addDependency(a, 'T6', 'T1'), addDependency(b, 'T6', 'T3')]), [version, version]);
    await saveDraft(b, version, 200);
    await saveDraft(a, version, 409);
    await reviewConflict('T6', 'T1、T4、T5', 'T3、T4、T5');
    const t6Dependencies = async () => (await getTasks()).tasks.find(t => t.task_id === 'T6').dependencies;
    assert.deepEqual(await t6Dependencies(), ['T3', 'T4', 'T5']);
    await saveDraft(a, version + 1, 200, '确认保存');
    assert.deepEqual(await t6Dependencies(), ['T1', 'T4', 'T5']);
    console.log('通过：双标签保存保留不同任务和同一任务的不同字段；预演或保存发现同字段冲突时展示双方耗时或依赖集合，确认后再写入');
  } finally {
    await context.close();
  }
}

async function runBrowser() {
  base ||= await isolatedWorkbench();
  await mkdir(screenshots, { recursive: true });
  const executablePath = process.env.CHROME_PATH || [chromium.executablePath(),
    'C:/Program Files/Google/Chrome/Application/chrome.exe', 'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
  ].find(existsSync);
  browser = await chromium.launch({ executablePath, headless: true });
  const page = await browser.newPage({ viewport: { width: 1366, height: 768 }, deviceScaleFactor: 1, locale: 'zh-CN' });
  page.setDefaultTimeout(12000);
  const cdp = await page.context().newCDPSession(page);
  const arrivals = new EventEmitter();
  const frames = [];
  cdp.on('Network.eventSourceMessageReceived', message => {
    const payload = JSON.parse(message.data);
    frames.push({ name: message.eventName, request: message.requestId, id: message.eventId, payload });
    arrivals.emit(payload.run_id);
  });
  await cdp.send('Network.enable');
  const framesOf = runId => frames.filter(frame => frame.payload.run_id === runId);
  async function waitFrame(runId, name, match = () => true) {
    const timeout = AbortSignal.timeout(5000);
    for (;;) {
      const found = framesOf(runId).find(frame => frame.name === name && match(frame));
      if (found) return found;
      await once(arrivals, runId, { signal: timeout });
    }
  }
  function checkEventSequence(runId, request) {
    const messages = framesOf(runId).filter(frame => frame.request === request);
    assert.equal(messages[0]?.name, 'snapshot');
    let cursor = messages[0].payload.last_seq;
    assert.equal(messages[0].id, String(cursor));
    for (const message of messages.slice(1)) {
      if (message.name === 'snapshot') {
        assert(message.payload.last_seq >= cursor);
        cursor = message.payload.last_seq;
      } else {
        assert.equal(message.payload.seq, ++cursor, '同一订阅内的 SSE 序号应连续');
      }
      assert.equal(message.id, String(cursor));
    }
  }
  const errors = [];
  page.on('pageerror', error => errors.push(error.message));
  const url = path => new URL('/api' + path, base).href;
  async function get(path) {
    const response = await page.request.get(url(path));
    assert(response.ok(), path + ' HTTP ' + response.status());
    return response.json();
  }
  const initial = await get('/tasks');
  assert.equal(initial.tx_count, 3000, '验收需要新初始化的独立数据');
  assert.equal((await get('/dag/runs/latest')).run, null, '目标已有历史，请改用空的测试实例或省略 BASE_URL');
  assert.deepEqual(initial.tasks.map(t => [t.task_id, t.estimated_ms, t.dependencies]),
    [['T1', 800, []], ['T2', 1200, ['T1']], ['T3', 1500, ['T1']], ['T4', 1500, ['T2', 'T3']],
      ['T5', 1000, ['T3']], ['T6', 600, ['T4', 'T5']]], '目标须为默认测试配置');
  if (process.argv.includes('--concurrent-saves')) {
    await checkConcurrentSaves(() => get('/tasks'));
    return;
  }

  const button = name => page.getByRole('button', { name, exact: true });
  const dep = id => page.getByRole('checkbox', { name: '依赖 ' + id, exact: true });
  const node = id => page.locator('[data-node="' + id + '"]');
  const marker = page.locator('[data-execution-marker]');
  const elapsed = async () => Number(await marker.getAttribute('data-elapsed-ms'));
  const fillScale = card => {
    const fill = card.querySelector('.viz-card-fill');
    if (!fill) return 0;
    const style = getComputedStyle(fill);
    if (style.display === 'none' || style.visibility === 'hidden') return 0;
    return style.transform === 'none' ? 1 : new DOMMatrix(style.transform).a;
  };
  const risk = page.locator('.risk-content');
  const faultToggle = page.locator('[data-fault-toggle]');
  const faultOptions = page.locator('[data-fault-options]');
  const faultOption = id => page.locator('[data-fault-task="' + id + '"]');
  async function faultMenu(open) {
    if (await faultToggle.getAttribute('aria-expanded') !== String(open)) await faultToggle.click();
    await faultOptions.waitFor({ state: open ? 'visible' : 'hidden' });
  }
  async function traceFaultMenu(open) {
    const trace = await faultOptions.evaluateHandle(group => {
      const samples = [];
      let frame;
      function record() {
        samples.push([group.getBoundingClientRect().width, Number(getComputedStyle(group).opacity)]);
        frame = requestAnimationFrame(record);
      }
      record();
      return { samples, stop: () => cancelAnimationFrame(frame) };
    });
    try {
      await faultMenu(open);
      await page.waitForFunction(open => {
        const group = document.querySelector('[data-fault-options]');
        return Number(getComputedStyle(group).opacity) === Number(open)
          && !group.getAnimations().some(animation => animation.playState === 'running');
      }, open);
      const samples = await trace.evaluate(({ samples }) => samples);
      const partial = samples.filter(([width, opacity]) => width > 1 && opacity > 0.01 && opacity < 0.99);
      assert(partial.length >= 2, '开合过程中应实际渲染多个半透明中间帧');
      const change = partial.at(-1)[0] - partial[0][0];
      assert(open ? change > 1 : change < -1, '故障标签栏的可见宽度应随淡入淡出连续变化');
      assert.equal(await faultOptions.getAttribute('aria-hidden'), String(!open));
      assert.equal(await faultOptions.evaluate(group => group.inert), !open);
    } finally {
      await trace.evaluate(({ stop }) => stop());
      await trace.dispose();
    }
  }
  async function selectFault(id, pressed) {
    const chip = faultOption(id);
    assert(await chip.isEnabled());
    if (await chip.getAttribute('aria-pressed') !== String(pressed)) await chip.click();
    assert.equal(await chip.getAttribute('aria-pressed'), String(pressed));
  }
  const selectedFaultCount = async () => Number((await faultToggle.locator('[data-fault-count]').innerText()).match(/\d+/)?.[0]);
  const live = page.locator('.live-panel');
  const progress = live.getByRole('progressbar');
  const history = page.locator('[data-history-list]');
  const historyRow = id => history.locator('[data-history-run="' + id + '"]');
  async function openHistory() {
    await button('历史风控结果').click();
    await page.getByRole('heading', { level: 2, name: '历史风控结果', exact: true }).waitFor();
    await history.waitFor();
  }
  async function openRecord(id) {
    await historyRow(id).click();
    await page.getByRole('heading', { level: 2, name: '历史运行详情', exact: true }).waitFor();
    await page.locator('.risk-content[data-run-id="' + id + '"]').waitFor();
    assert.equal(await button('返回配置').count(), 0, '历史详情仅提供返回列表');
  }
  async function backToHistory(id, expectedRows) {
    await button('返回列表').click();
    await page.getByRole('heading', { level: 2, name: '历史风控结果', exact: true }).waitFor();
    await historyRow(id).waitFor();
    const rows = history.locator('[data-history-run]');
    assert.deepEqual(await rows.evaluateAll(items => items.map(item => item.dataset.historyRun)), expectedRows,
      '返回列表后保留已加载的批次及顺序');
    assert.deepEqual(await history.locator('[aria-current="true"][data-history-run]').evaluateAll(items => items.map(item => item.dataset.historyRun)),
      [id], '列表应仅标记刚查看的批次');
  }
  async function expectLive(id) {
    await live.getByRole('heading', { name: '运行实况', exact: true }).waitFor();
    await live.locator('.risk-content[data-run-id="' + id + '"]').waitFor();
    for (const hidden of [page.locator('#workers'), page.locator('#tx-count'), page.getByLabel('选择节点'),
      button('启动运行'), button('保存修改')]) {
      assert.equal(await hidden.isVisible(), false, '运行实况应隐藏配置与启动操作');
    }
  }
  async function backToConfig() {
    await button('返回配置').click();
    await page.getByRole('heading', { name: '节点配置', exact: true }).waitFor();
    assert.equal(await live.isVisible(), false);
    assert(await page.locator('#workers').isEnabled() && await button('启动运行').isEnabled());
  }
  const responseFor = (path, status = 200) => page.waitForResponse(r => r.url() === url(path) && r.status() === status);
  async function metric(value) {
    await page.locator('.viz-metric dd').first().filter({ hasText: value }).waitFor();
  }
  async function inspectLayout() {
    const layout = await page.evaluate(() => {
      const rect = element => {
        const { x, y, width, height, right, bottom } = element.getBoundingClientRect();
        return { x, y, width, height, right, bottom };
      };
      return { width: innerWidth, height: innerHeight,
        left: rect(document.querySelector('.viz-workspace')), right: rect(document.querySelector('.control-panel')),
        bounds: [...document.querySelectorAll('[data-node], [data-bar], .viz-lane, .action-row button, .save-row button, #duration')].map(rect),
        covered: [...document.querySelectorAll('[data-node], [data-bar], .save-row button, .action-row button')].some(element => {
          const box = rect(element);
          return !element.contains(document.elementFromPoint(box.x + box.width / 2, box.y + box.height / 2));
        }),
        scroll: [document.documentElement.scrollWidth, document.documentElement.scrollHeight] };
    });
    assert.deepEqual(layout.scroll, [layout.width, layout.height], '页面不应溢出首屏');
    assert.equal(layout.covered, false, '节点、排期条和操作按钮应可直接看到');
    assert(Math.abs(layout.left.y - layout.right.y) < 2 && Math.abs(layout.left.bottom - layout.right.bottom) < 2);
    assert(Math.abs(layout.left.width / (layout.left.width + layout.right.width) - 0.73) < 0.025);
    for (const rect of layout.bounds) assert(rect.width > 0 && rect.height > 0 &&
      rect.x >= 0 && rect.y >= 0 && rect.right <= layout.width && rect.bottom <= layout.height,
    '图、排期和操作区均须完整显示在首屏');
  }
  async function screenshot(file) {
    await page.screenshot({ path: resolve(screenshots, file), animations: 'disabled' });
  }
  async function checkCardText(width, requireWrap) {
    const previous = page.viewportSize();
    try {
      await page.setViewportSize({ width, height: 638 });
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      const results = await page.locator('[data-node]').evaluateAll(cards => cards.map(card => {
        const bounds = card.getBoundingClientRect();
        const parts = [...card.querySelectorAll('.viz-card-heading,.viz-card-name,.viz-card-duration')];
        const name = card.querySelector('.viz-card-name');
        const textBounds = part => {
          const range = document.createRange();
          range.selectNodeContents(part);
          return [...range.getClientRects()];
        };
        const inside = r => r.top >= bounds.top - 1 && r.bottom <= bounds.bottom + 1
          && r.left >= bounds.left - 1 && r.right <= bounds.right + 1;
        const heights = [card, name].map(e => [e.clientHeight, e.scrollHeight]);
        return { id: card.dataset.node, status: card.dataset.status, lines: textBounds(name).length, heights,
          fits: parts.length === 3 && heights.every(([client, scroll]) => scroll <= client + 1)
            && parts.every(part => inside(part.getBoundingClientRect()) && textBounds(part).every(inside)) };
      }));
      assert.equal(results.length, 6);
      for (const card of results) assert(card.fits, width + 'px 下内容被裁切：' + JSON.stringify(card));
      if (requireWrap) assert(results.some(card => card.lines > 1), '窄图应实际触发中文名称换行');
      else assert(results.some(card => card.status === 'FAILED'), '宽屏低视口应覆盖失败节点');
    } finally {
      await page.setViewportSize(previous);
    }
  }
  async function renderedPlan(plan) {
    await metric((plan.parallel_total_ms / 1000).toFixed(2) + ' s');
    assert.equal(await page.locator('.viz-lane').count(), plan.max_workers);
    const highlighted = await page.locator('.viz-wire.critical').evaluateAll(wires => wires.map(w => w.dataset.edge).sort());
    assert.deepEqual(highlighted, plan.critical_edges.map(edge => edge.join('-')).sort());
    const bars = await page.locator('[data-bar]').evaluateAll(items => items.map(element => {
      const track = element.parentElement;
      const bar = element.getBoundingClientRect(), container = track.getBoundingClientRect();
      return { id: element.dataset.bar, slot: Number(track.closest('[data-slot]').dataset.slot),
        start: (bar.left - container.left - track.clientLeft) / track.clientWidth, width: bar.width / track.clientWidth };
    }));
    assert.equal(bars.length, plan.schedule.length);
    for (const item of plan.schedule) {
      const bar = bars.find(b => b.id === item.task_id);
      assert(bar && bar.slot === item.worker_slot);
      assert(Math.abs(bar.start - item.planned_start_ms / plan.parallel_total_ms) < 0.003, item.task_id + ' 起点');
      assert(Math.abs(bar.width - item.estimated_ms / plan.parallel_total_ms) < 0.003, item.task_id + ' 宽度');
    }
  }
  async function change(select, value) {
    const [response] = await Promise.all([responseFor('/dag/dry-run'), select.selectOption(value)]);
    const plan = await response.json();
    await renderedPlan(plan);
    return plan;
  }
  async function toggleDependency(id, checked) {
    const box = dep(id);
    assert(await box.isVisible() && await box.isEnabled());
    assert.equal(await box.isChecked(), !checked);
    await box.click();
    assert.equal(await box.isChecked(), checked, '前置依赖应支持一次点击直接增删');
  }
  async function checkDependencyChoices() {
    for (const current of initial.tasks) {
      await node(current.task_id).click();
      for (const candidate of initial.tasks) {
        const box = dep(candidate.task_id);
        if (candidate.task_id === current.task_id) {
          assert.equal(await box.count(), 0, '当前节点不应出现在依赖候选中');
          continue;
        }
        assert(await box.isVisible() && await box.isEnabled(), '其他节点应直接可选');
        assert.equal(await box.isChecked(), current.dependencies.includes(candidate.task_id));
      }
    }
    await node('T4').click();
  }
  async function checkRapidUndo() {
    // Let the server calculate an older draft, then release that response only after undoing the edit.
    const events = new EventEmitter();
    let release;
    const gate = new Promise(resolve => { release = resolve; });
    const older = request => request.url() === url('/dag/dry-run')
      && request.postDataJSON().tasks?.find(task => task.task_id === 'T4')?.dependencies.join() === 'T2';
    const intercept = async route => {
      if (!older(route.request())) return route.continue();
      const response = await route.fetch();
      events.emit('held', await response.json());
      await gate;
      await route.fulfill({ response });
    };
    await page.route(url('/dag/dry-run'), intercept);
    const held = once(events, 'held', { signal: AbortSignal.timeout(10000) });
    const done = Promise.any(['requestfinished', 'requestfailed'].map(event => page.waitForEvent(event, older)));
    try {
      await toggleDependency('T3', false);
      const [oldPlan] = await held;
      assert.equal(oldPlan.parallel_total_ms, 4100);
      await toggleDependency('T3', true);
      await metric('4.40 s');
      release();
      await done;
      await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
      await renderedPlan(initialPlan);
      assert.equal(await dep('T3').isChecked(), true);
    } finally {
      release();
      await page.unroute(url('/dag/dry-run'), intercept);
    }
  }
  async function save() {
    const [response] = await Promise.all([responseFor('/tasks'), button('保存修改').click()]);
    assert.equal(response.request().method(), 'PUT');
    await page.getByRole('status').filter({ hasText: '已保存' }).waitFor();
    return response.json();
  }
  async function start(failIds = []) {
    const [preview, execution] = await Promise.all([responseFor('/dag/dry-run'), responseFor('/dag/execute', 202), button('启动运行').click()]);
    const plan = await preview.json();
    assert.equal(plan.is_draft, false);
    assert(plan.plan_key);
    assert.equal(preview.request().postDataJSON().tasks ?? null, null);
    const single = failIds.length === 1 ? failIds[0] : null;
    const faultBody = failIds.length > 1 ? { fail_task_ids: failIds } : { fail_task_id: single };
    assert.deepEqual(execution.request().postDataJSON(), { max_workers: plan.max_workers, ...faultBody,
      expected_config_version: plan.config_version, expected_data_version: plan.data_version, plan_key: plan.plan_key });
    const run = await execution.json();
    assert.deepEqual(run.fail_task_ids, failIds);
    assert.equal(run.fail_task_id, single);
    assert.equal(run.status, 'RUNNING');
    assert.equal(run.last_seq, 0);
    assert(!(await get('/dag/runs')).runs.some(item => item.run_id === run.run_id), '历史仅列出已结束的运行');
    await expectLive(run.run_id);
    await page.locator('.run-indicator.status-RUNNING').waitFor();
    assert(!await button('返回配置').isVisible() || await button('返回配置').isDisabled());
    await risk.locator('[data-scan-stage="pending"]').waitFor();
    assert.equal(await risk.locator('.risk-summary,.anomaly').count(), 0, '新运行不得继承以前的风控结果');
    return run.run_id;
  }
  const counts = page.locator('#tx-count'), workers = page.locator('#workers');
  const [initialPreview] = await Promise.all([responseFor('/dag/dry-run'), page.goto(base)]);
  const initialPlan = await initialPreview.json();
  await renderedPlan(initialPlan);
  assert.equal(await button('调度评估').count(), 0, '配置区只需启动运行，修改后自动预演');
  assert.equal(await marker.count(), 0, '仅预演时隐藏执行位置');
  assert.deepEqual(await page.locator('.viz-metric dd').allTextContents(), ['4.40 s', '6.60 s', '1.50×']);
  assert.deepEqual(initialPlan.critical_paths, [['T1', 'T3', 'T4', 'T6']]);
  assert.equal(await page.getByLabel('选择节点').inputValue(), 'T4');
  assert.equal(await page.locator('#duration').getAttribute('readonly'), '');
  assert.equal(await page.locator('[data-node]').count(), 6);
  assert.equal(await faultToggle.getAttribute('aria-expanded'), 'false');
  assert.equal(await selectedFaultCount(), 0);
  await inspectLayout();
  await screenshot('default.png');
  await openHistory();
  await history.locator('[data-history-empty]').waitFor();
  assert.deepEqual(await get('/dag/runs?limit=20'), { runs: [], next_cursor: null });
  assert.equal(await history.locator('[data-history-run]').count(), 0);
  await backToConfig();
  await page.setViewportSize({ width: 1366, height: 638 });
  await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
  await inspectLayout();
  await screenshot('compact.png');
  const t3Choice = page.locator('label').filter({ has: dep('T3') });
  const row = await t3Choice.boundingBox();
  // Click the far side of the row, away from the checkbox itself.
  const [compactDraft] = await Promise.all([responseFor('/dag/dry-run'),
    t3Choice.click({ position: { x: row.width - 6, y: row.height / 2 } })]);
  assert.equal(await dep('T3').isChecked(), false);
  await renderedPlan(await compactDraft.json());
  assert(await button('保存修改').isEnabled());
  await inspectLayout();
  await button('保存修改').click({ trial: true });
  assert.equal(await page.locator('.control-scroll').evaluate(e => e.scrollTop), 0, '可视高度 638 时，保存草稿应无须滚动');
  await toggleDependency('T3', true);
  await metric('4.40 s');
  await page.setViewportSize({ width: 1366, height: 768 });
  await checkDependencyChoices();
  console.log('通过：1366×768 及 1366×638 默认首屏、T4 只读、默认关键路径、按时间比例排期');

  const single = await change(workers, '1');
  assert.equal(single.parallel_total_ms, 6600);
  assert.equal(single.cpm_min_total_ms, 4400);
  assert.match(await page.locator('.viz-cpm').innerText(), /4\.40 s/);
  await change(workers, '2');
  const tie = await change(counts, '1750');
  assert.equal(await page.locator('#duration').inputValue(), '1000 ms');
  assert.deepEqual(tie.critical_paths, [['T1', 'T3', 'T4', 'T6'], ['T1', 'T3', 'T5', 'T6']]);
  await page.getByRole('button', { name: /^关键路径/ }).click();
  for (const path of tie.critical_paths) await page.getByText(path.join(' → '), { exact: true }).waitFor();
  await page.keyboard.press('Escape');
  await change(workers, '6');
  await inspectLayout();
  await change(workers, '2');
  await change(counts, '3000');
  console.log('通过：1、2、6 通道，1750 笔下两条并列关键路径');

  await checkRapidUndo();
  const [automatic] = await Promise.all([responseFor('/dag/dry-run'), toggleDependency('T3', false)]);
  const autoPlan = await automatic.json();
  assert(autoPlan.is_draft && autoPlan.plan_key === null);
  assert.equal(autoPlan.parallel_total_ms, 4100);
  await renderedPlan(autoPlan);
  assert.equal((await get('/tasks')).config_version, initial.config_version);
  console.log('通过：依赖一键增删自动预演，快速撤销后过期响应未覆盖最新排期');
  assert.equal(await page.locator('[data-edge="T3-T4"]').count(), 0);
  await node('T3').click();
  assert.equal(await page.getByLabel('选择节点').inputValue(), 'T3');
  const [draftResponse] = await Promise.all([responseFor('/dag/dry-run'), page.locator('#duration').fill('300')]);
  const draft = await draftResponse.json();
  assert(draft.is_draft && draft.plan_key === null);
  await renderedPlan(draft);
  assert.deepEqual(draft.critical_paths, [['T1', 'T2', 'T4', 'T6']]);
  assert.equal(await page.locator('[data-edge="T3-T4"]').count(), 0);
  assert.equal((await get('/tasks')).config_version, initial.config_version);
  assert(await button('启动运行').isDisabled());
  const saved = await save();
  assert(saved.config_version > initial.config_version);
  await page.reload();
  await metric('4.10 s');
  assert.equal(await dep('T3').isChecked(), false);
  await node('T3').click();
  assert.equal(await page.locator('#duration').inputValue(), '300');
  await page.locator('#duration').fill('1500');
  await node('T4').click();
  await toggleDependency('T3', true);
  assert.equal(await page.locator('[data-edge="T3-T4"]').count(), 1);
  await save();
  await metric('4.40 s');

  await node('T1').click();
  const [cycleResponse] = await Promise.all([responseFor('/dag/dry-run', 400), toggleDependency('T6', true)]);
  const cycle = await cycleResponse.json();
  assert.equal(cycle.code, 'CYCLE_DETECTED');
  await page.getByRole('alert').filter({ hasText: cycle.message }).waitFor();
  assert(await dep('T6').isChecked());
  const red = (value, contrast = 40) => {
    const rgb = value.match(/^rgba?\(\s*(\d+),\s*(\d+),\s*(\d+)(?:,\s*([\d.]+))?\)$/);
    if (!rgb) return false;
    const [r, g, b] = rgb.slice(1, 4).map(Number);
    return Number(rgb[4] ?? 1) > 0 && r - g >= contrast && r - b >= contrast && g - b <= (r - b) / 2;
  };
  for (const id of cycle.details.cycle_nodes) {
    assert(red(await node(id).evaluate(e => getComputedStyle(e).borderTopColor)), id + ' 循环节点应标红');
  }
  for (const edge of cycle.details.cycle_edges) {
    const wire = page.locator('[data-edge="' + edge.join('-') + '"]');
    assert(red(await wire.evaluate(e => getComputedStyle(e).stroke)), edge + ' 循环连线应标红');
  }
  assert.deepEqual((await get('/tasks')).tasks[0].dependencies, []);
  await screenshot('cycle.png');
  const [corrected] = await Promise.all([responseFor('/dag/dry-run'), toggleDependency('T6', false)]);
  assert.equal((await corrected.json()).parallel_total_ms, 4400);
  await metric('4.40 s');
  console.log('通过：节点联动、未保存依赖和耗时预演、保存后刷新、循环红色节点及连线');

  await traceFaultMenu(true);
  const triggerBox = await faultToggle.boundingBox(), optionsBox = await faultOptions.boundingBox();
  assert(optionsBox.x >= triggerBox.x + triggerBox.width - 1 &&
    optionsBox.y < triggerBox.y + triggerBox.height && optionsBox.y + optionsBox.height > triggerBox.y,
  '故障节点标签应在标题行的开关右侧展开');
  assert.equal(await page.locator('[data-fault-task]').count(), 6);
  for (const task of initial.tasks) {
    const chip = faultOptions.getByRole('button', { name: task.task_id + ' ' + task.name, exact: true });
    assert.equal(await chip.getAttribute('aria-pressed'), 'false');
  }
  const desktopViewport = page.viewportSize();
  await page.setViewportSize({ width: 320, height: 638 });
  assert(await faultOptions.evaluate(group => {
    const bounds = group.getBoundingClientRect();
    return group.scrollWidth === group.clientWidth && [...group.querySelectorAll('button')].every(chip => {
      const box = chip.getBoundingClientRect();
      return box.left >= bounds.left && box.right <= bounds.right && box.top >= bounds.top && box.bottom <= bounds.bottom;
    });
  }), '窄屏下六个标签应完整换行显示，无须滚动');
  await page.setViewportSize(desktopViewport);
  await selectFault('T1', true);
  await selectFault('T1', false);
  await traceFaultMenu(false);
  assert.equal(await selectedFaultCount(), 0);
  const normalId = await start();
  await marker.waitFor();
  assert.equal(await marker.getAttribute('data-run-id'), normalId);
  const firstPosition = await marker.boundingBox();
  assert(firstPosition.width <= 20 && firstPosition.height <= 20 && await marker.textContent() === '');
  await page.waitForFunction(first => {
    const mark = document.querySelector('[data-execution-marker]');
    return Number(mark?.dataset.elapsedMs) > first.time && mark.getBoundingClientRect().x > first.x;
  }, { time: await elapsed(), x: firstPosition.x });
  await screenshot('running.png');
  const normalSnapshot = await waitFrame(normalId, 'snapshot');
  assert.equal(normalSnapshot.payload.status, 'RUNNING');
  const active = page.locator('[data-node="T3"][data-status="RUNNING"]');
  await active.waitFor();
  const activeInfo = live.locator('[data-active-node="T3"]');
  await activeInfo.waitFor();
  const activeText = await activeInfo.innerText();
  assert(activeText.includes(initial.tasks.find(task => task.task_id === 'T3').name));
  assert(/\d(?:[.,]\d+)?\s*(?:ms|s|毫秒|秒)/i.test(activeText), '活动节点应提供实时耗时');
  assert(Number(await progress.getAttribute('aria-valuenow')) > 0 && Number(await progress.getAttribute('aria-valuenow')) < 6);
  assert.equal(await page.locator('[data-node="T6"][data-status="PENDING"]').evaluate(fillScale), 0);
  const firstFill = await active.evaluate(fillScale);
  assert(firstFill >= 0 && firstFill < 1);
  await page.waitForFunction(previous => {
    const fill = document.querySelector('[data-node="T3"][data-status="RUNNING"] .viz-card-fill');
    if (!fill) return false;
    const style = getComputedStyle(fill);
    const scale = new DOMMatrix(style.transform).a;
    const [r, g, b] = style.backgroundColor.match(/\d+/g).map(Number);
    return g > r && g > b && parseFloat(style.transformOrigin) === 0 && scale > previous + 0.01 && scale <= 0.961;
  }, firstFill);
  await risk.locator('[data-scan-stage="running"]').waitFor();
  assert.equal(await risk.locator('.risk-summary').count(), 0, '扫描尚未返回时不应展示统计值');
  const sample = await page.waitForFunction(total => {
    const metric = document.querySelector('.risk-summary[data-counting="true"] [data-risk-metric="total_scanned"]');
    const value = Number(metric?.textContent.replace(/\D/g, ''));
    return value > 0 && value < total ? value : false;
  }, normalSnapshot.payload.tx_count);
  const scanned = await waitFrame(normalId, 'node_updated', frame => frame.payload.node.task_id === 'T4'
    && frame.payload.node.status === 'SUCCESS' && frame.payload.risk_scan_result != null);
  const intermediate = await sample.jsonValue();
  assert(intermediate > 0 && intermediate < scanned.payload.risk_scan_result.total_scanned);
  await sample.dispose();
  await risk.locator('[data-scan-stage="ready"]').waitFor();
  const normalEnd = await waitFrame(normalId, 'run_finished');
  assert.equal(normalEnd.payload.status, 'SUCCESS');
  checkEventSequence(normalId, normalEnd.request);
  await page.locator('.run-indicator.status-SUCCESS').waitFor();
  assert.equal(await page.locator('[data-node][data-status="SUCCESS"]').count(), 6);
  for (const task of initial.tasks) assert.equal(await node(task.task_id).evaluate(fillScale), 1, '成功后填满节点卡片');
  await expectLive(normalId);
  assert.equal(await progress.getAttribute('aria-valuenow'), '6');
  const full = (await get('/dag/runs/' + normalId)).run;
  assert.equal(await elapsed(), full.actual_total_ms);
  const result = full.risk_scan_result;
  assert.equal(await risk.getAttribute('data-run-id'), normalId);
  assert(result && result.total_scanned === 3000 && result.flagged_count > 0);
  assert.deepEqual(result, scanned.payload.risk_scan_result, '实况使用本轮 T4 已提交的扫描结果');
  const amount = cents => '¥' + Math.floor(cents / 100).toLocaleString('zh-CN') + '.' + String(cents % 100).padStart(2, '0');
  await risk.locator('.risk-summary[data-counting="false"]').waitFor();
  const metrics = {
    flagged_count: result.flagged_count.toLocaleString('zh-CN'),
    flagged_total_amount_cents: amount(result.flagged_total_amount_cents),
    total_scanned: result.total_scanned.toLocaleString('zh-CN') + ' 笔',
    flagged_rate: (result.flagged_rate * 100).toFixed(2) + '%',
    scan_ms: result.scan_ms.toLocaleString('zh-CN') + ' ms',
  };
  for (const [key, formatted] of Object.entries(metrics)) {
    const value = await risk.locator('[data-risk-metric="' + key + '"]').innerText();
    assert.equal(value, formatted, key + ' 动画结束后应与接口值一致');
  }
  for (const rule of result.rule_definitions) {
    const row = risk.locator('.rule-counts > div').filter({ hasText: rule.rule_name });
    assert.equal(await row.locator('dd').innerText(), result.rule_hit_counts[rule.rule_code] + ' 笔');
  }
  await screenshot('success.png');
  await risk.getByText(/^异常明细/).click();
  assert.equal(await risk.locator('.anomaly').count(), result.top_anomalies.length);
  const entries = await risk.locator('.anomaly').allInnerTexts();
  result.top_anomalies.forEach((tx, i) => assert(entries[i].includes(tx.tx_id) && entries[i].includes(amount(tx.amount_cents))));
  if (result.top_anomalies.length === result.flagged_count) {
    assert.equal(result.top_anomalies.reduce((sum, x) => sum + x.amount_cents, 0), result.flagged_total_amount_cents);
  }
  console.log('通过：首轮已绑定保存态预演，6 节点成功，风控规则、金额和异常明细对账', normalId);
  assert.equal(await elapsed(), full.actual_total_ms, '成功收口后标记冻结');

  await page.reload();
  await expectLive(normalId);
  await backToConfig();
  await openHistory();
  await openRecord(normalId);
  await backToHistory(normalId, [normalId]);
  await backToConfig();
  await faultMenu(true);
  await selectFault('T2', true);
  await selectFault('T3', true);
  await faultMenu(false);
  assert.equal(await selectedFaultCount(), 2);
  await faultMenu(true);
  assert.equal(await faultOption('T2').getAttribute('aria-pressed'), 'true');
  assert.equal(await faultOption('T3').getAttribute('aria-pressed'), 'true');
  await selectFault('T3', false);
  await faultMenu(false);
  assert.equal(await selectedFaultCount(), 1);
  const failedId = await start(['T2']);
  assert.notEqual(normalId, failedId);
  const beforeRefresh = await waitFrame(failedId, 'snapshot');
  assert.equal(beforeRefresh.payload.status, 'RUNNING');
  await page.locator('[data-node="T2"][data-status="RUNNING"]').waitFor();
  await waitFrame(failedId, 'node_updated', frame => frame.request === beforeRefresh.request);
  const elapsedBeforeReload = await elapsed();
  const [latest, stream] = await Promise.all([
    responseFor('/dag/runs/latest'), responseFor('/dag/runs/' + failedId + '/events'),
    page.reload({ waitUntil: 'domcontentloaded' }),
  ]);
  const restored = (await latest.json()).run;
  assert.equal(restored.run_id, failedId);
  assert.equal(restored.status, 'RUNNING');
  assert.match(stream.headers()['content-type'], /text\/event-stream/);
  const afterRefresh = await waitFrame(failedId, 'snapshot', frame => frame.request !== beforeRefresh.request);
  assert.equal(afterRefresh.payload.status, 'RUNNING');
  assert(afterRefresh.payload.last_seq >= restored.last_seq);
  assert.equal(afterRefresh.payload.risk_scan_result, null);
  await expectLive(failedId);
  assert.equal(await risk.locator('.anomaly,.risk-summary').count(), 0);
  await marker.waitFor();
  assert.equal(await marker.getAttribute('data-run-id'), failedId);
  assert(await elapsed() >= elapsedBeforeReload, '刷新同一轮时从当前耗时续接');
  await page.locator('[data-node="T2"][data-status="FAILED"]').waitFor();
  await page.locator('.run-indicator.status-RUNNING').waitFor();
  const interim = (await get('/dag/runs/latest')).run;
  assert.equal(interim.run_id, failedId);
  assert.equal(interim.status, 'RUNNING');
  assert(interim.nodes.some(n => ['T3', 'T5'].includes(n.task_id) && ['PENDING', 'RUNNING'].includes(n.status)));
  await page.locator('.run-indicator.status-FAILED').waitFor();
  await waitFrame(failedId, 'node_updated', frame => frame.request === afterRefresh.request);
  const failedEnd = await waitFrame(failedId, 'run_finished', frame => frame.request === afterRefresh.request);
  assert.equal(failedEnd.payload.status, 'FAILED');
  checkEventSequence(failedId, beforeRefresh.request);
  checkEventSequence(failedId, afterRefresh.request);
  await expectLive(failedId);
  assert.equal(await progress.getAttribute('aria-valuenow'), '6');
  await risk.locator('[data-scan-stage="skipped"]').waitFor();
  assert.equal(await risk.getAttribute('data-run-id'), failedId);
  await risk.getByText('本轮未扫描', { exact: true }).waitFor();
  assert.equal(await risk.locator('.anomaly,.risk-summary').count(), 0);
  const failed = (await get('/dag/runs/latest')).run;
  assert.equal(failed.risk_scan_result, null);
  const expected = { T1: 'SUCCESS', T2: 'FAILED', T3: 'SUCCESS', T4: 'SKIPPED', T5: 'SUCCESS', T6: 'SKIPPED' };
  for (const n of failed.nodes) {
    assert.equal(n.status, expected[n.task_id]);
    assert.equal(await node(n.task_id).getAttribute('data-status'), expected[n.task_id]);
    if (n.status === 'FAILED' || n.status === 'SKIPPED') assert.equal(await node(n.task_id).evaluate(fillScale), 0);
    if (n.status === 'SKIPPED') {
      assert.deepEqual([n.started_at, n.finished_at, n.actual_ms], [null, null, null]);
      assert.match(await node(n.task_id).innerText(), /未执行/);
    }
  }
  await risk.getByText('节点执行明细', { exact: true }).click();
  const affected = failed.nodes.filter(n => n.status === 'FAILED' || n.status === 'SKIPPED');
  async function checkCardColor(id) {
    const colors = await node(id).evaluate(e => {
      const style = getComputedStyle(e);
      return { border: style.borderTopColor, fill: style.backgroundColor, gradient: style.backgroundImage,
        selectedRing: style.boxShadow, label: getComputedStyle(e.querySelector('.viz-card-name')).color,
        status: getComputedStyle(e.querySelector('.viz-state')).color };
    });
    assert(red(colors.border) && red(colors.label) && red(colors.status), id + ' 应显示红色边框和文字：' + JSON.stringify(colors));
    const fills = colors.gradient === 'none' ? [colors.fill] : colors.gradient.match(/rgba?\([^)]+\)/g);
    assert(fills?.some(color => red(color, 5)), id + ' 应使用浅红底色：' + JSON.stringify(colors));
    if (await node(id).getAttribute('aria-pressed') === 'true' && colors.selectedRing !== 'none') {
      assert(colors.selectedRing.match(/rgba?\([^)]+\)/g)?.some(color => red(color)),
        id + ' 选中边框应保持红色：' + colors.selectedRing);
    }
  }
  for (const n of affected) {
    const label = risk.locator('.execution-list li').filter({ has: page.getByText(n.task_id, { exact: true }) }).locator('.status');
    assert(red(await label.evaluate(element => getComputedStyle(element).color)), n.task_id + ' 运行明细的状态应标红');
    await checkCardColor(n.task_id);
  }
  await screenshot('failure.png');
  await checkCardText(1920, false);
  assert.equal(await elapsed(), failed.actual_total_ms, '故障收口后标记冻结在实际耗时');
  await backToConfig();
  for (const n of affected) {
    await node(n.task_id).click();
    assert.equal(await node(n.task_id).getAttribute('aria-pressed'), 'true');
    await checkCardColor(n.task_id);
  }
  await node('T4').click();
  await toggleDependency('T3', false);
  await marker.waitFor({ state: 'detached' });
  // Six dependency levels create narrower cards using real task names and an unsaved draft.
  await toggleDependency('T5', true);
  await node('T3').click();
  await toggleDependency('T2', true);
  await metric('6.60 s');
  await checkCardText(640, true);
  await change(workers, '3');
  const [updated] = await Promise.all([responseFor('/dag/dry-run'), page.locator('#duration').fill('1575')]);
  const configDraft = await updated.json();
  await renderedPlan(configDraft);
  const editedNode = await page.getByLabel('选择节点').inputValue();
  assert.equal(editedNode, 'T3');

  const firstPage = await get('/dag/runs?limit=1');
  assert.deepEqual(firstPage.runs.map(item => item.run_id), [failedId]);
  assert.equal(firstPage.next_cursor, failedId);
  assert.equal(firstPage.runs[0].flagged_count, null);
  const secondPage = await get('/dag/runs?limit=1&before=' + encodeURIComponent(firstPage.next_cursor));
  assert.deepEqual(secondPage.runs.map(item => item.run_id), [normalId]);
  assert.equal(secondPage.runs[0].flagged_count, result.flagged_count);
  assert.equal(secondPage.next_cursor, null);
  // Use real one-record pages to exercise the "load more" button with these two real runs.
  const isHistory = uri => uri.pathname === '/api/dag/runs';
  const oneRecord = async route => {
    const address = new URL(route.request().url());
    address.searchParams.set('limit', '1');
    await route.fulfill({ response: await route.fetch({ url: address.href }) });
  };
  await page.route(isHistory, oneRecord);
  try {
    await openHistory();
    await historyRow(failedId).waitFor();
    assert.equal(await historyRow(normalId).count(), 0);
    await history.locator('[data-history-more]').click();
    await historyRow(normalId).waitFor();
    assert.deepEqual(await history.locator('[data-history-run]').evaluateAll(items => items.map(e => e.dataset.historyRun)),
      [failedId, normalId], '列表应按创建顺序倒排，加载不重复');
    assert.equal(await history.locator('[data-history-more]').count(), 0);
    await openRecord(normalId);
    await renderedPlan({ ...full, schedule: full.nodes });
    assert.equal(await marker.getAttribute('data-run-id'), normalId);
    await risk.locator('.risk-summary[data-counting="false"]').waitFor();
    assert.equal(await risk.locator('[data-risk-metric="flagged_total_amount_cents"]').innerText(), amount(result.flagged_total_amount_cents));
    assert.equal(await page.locator('[data-node][data-status="SUCCESS"]').count(), 6);
    await node('T6').click();
    await backToHistory(normalId, [failedId, normalId]);
    await openRecord(failedId);
    await renderedPlan({ ...failed, schedule: failed.nodes });
    assert.equal(await page.locator('[data-edge="T2-T3"]').count(), 0, '历史图显示该轮冻结的依赖');
    await risk.getByText('本轮未扫描', { exact: true }).waitFor();
    await backToHistory(failedId, [failedId, normalId]);
  } finally {
    await page.unroute(isHistory, oneRecord);
  }
  await button('返回配置').click();
  await page.getByRole('heading', { name: '节点配置', exact: true }).waitFor();
  await renderedPlan(configDraft);
  assert.equal(await page.getByLabel('选择节点').inputValue(), editedNode);
  assert.equal(await workers.inputValue(), '3');
  assert.equal(await page.locator('#duration').inputValue(), '1575');
  assert(await dep('T2').isChecked() && await button('保存修改').isEnabled(), '返回配置应保留未保存的依赖和排期');
  console.log('通过：空历史、倒序游标分页、较早成功运行与失败运行单独回看、返回保留所选编辑节点和草稿');
  console.log('通过：1920×638 失败节点、640×638 六层窄图，中文名称换行及三行内容完整显示');
  console.log('通过：实际执行位置随时间右移、刷新续接、终态冻结、草稿隐藏历史标记');
  assert.deepEqual(errors, [], '浏览器运行时错误');
  console.log('通过：第二轮 T2 故障、运行中刷新与 SSE 续接、独立分支成功、T4/T6 未执行、本轮未扫描', failedId);
  console.log('Chrome 实收 SSE：首轮', framesOf(normalId).length, '帧；第二轮', framesOf(failedId).length,
    '帧；刷新前后快照游标', beforeRefresh.id, '→', afterRefresh.id, '；终态游标', failedEnd.id);
  // Discard the unsaved layout draft before exercising both independent default branches.
  await page.reload();
  await metric('4.40 s');
  const multiple = ['T2', 'T3'];
  await faultMenu(true);
  await selectFault('T2', false);
  await selectFault('T3', true);
  await selectFault('T2', true);
  await faultMenu(false);
  const multiId = await start(multiple);
  const firstMulti = await waitFrame(multiId, 'snapshot');
  assert.deepEqual(firstMulti.payload.fail_task_ids, multiple);
  const [reloaded] = await Promise.all([responseFor('/dag/runs/latest'), page.reload({ waitUntil: 'domcontentloaded' })]);
  const restoredMulti = (await reloaded.json()).run;
  assert.equal(restoredMulti.run_id, multiId);
  assert.equal(restoredMulti.status, 'RUNNING');
  const reconnected = await waitFrame(multiId, 'snapshot', frame => frame.request !== firstMulti.request);
  assert.deepEqual(reconnected.payload.fail_task_ids, multiple);
  await expectLive(multiId);
  await faultMenu(true);
  const selections = await faultOptions.getByRole('button').evaluateAll(items => items.map(chip =>
    ({ id: chip.dataset.faultTask, checked: chip.getAttribute('aria-pressed') === 'true', locked: chip.matches(':disabled') })));
  assert.equal(selections.length, 6);
  assert(selections.every(item => item.locked), '续接后故障选择应锁定');
  assert.deepEqual(selections.filter(item => item.checked).map(item => item.id).sort(), multiple);
  await faultMenu(false);
  const multiEnd = await waitFrame(multiId, 'run_finished', frame => frame.request === reconnected.request);
  assert.equal(multiEnd.payload.status, 'FAILED');
  checkEventSequence(multiId, reconnected.request);
  const multiResult = (await get('/dag/runs/' + multiId)).run;
  assert.deepEqual(multiResult.fail_task_ids, multiple);
  assert.equal(multiResult.fail_task_id, null);
  assert.equal(multiResult.risk_scan_result, null);
  await live.locator('.run-indicator.status-FAILED').waitFor();
  const multiStates = { T1: 'SUCCESS', T2: 'FAILED', T3: 'FAILED', T4: 'SKIPPED', T5: 'SKIPPED', T6: 'SKIPPED' };
  for (const item of multiResult.nodes) {
    assert.equal(item.status, multiStates[item.task_id]);
    assert.equal(await node(item.task_id).getAttribute('data-status'), item.status);
  }
  const faulted = multiResult.nodes.filter(item => multiple.includes(item.task_id));
  assert.equal(faulted.length, 2);
  assert(faulted.every(item => item.actual_ms > 0));
  assert(Math.max(...faulted.map(item => Date.parse(item.started_at))) < Math.min(...faulted.map(item => Date.parse(item.finished_at))),
    '两个故障节点应实际并发执行，随后分别失败');
  assert.deepEqual(errors, [], '多故障浏览器运行时错误');
  console.log('通过：故障选择折叠、取消、旧请求兼容、多故障配置续接锁定、T2/T3 两个独立分支均失败', multiId);
  await checkConcurrentSaves(() => get('/tasks'));
  console.log('浏览器截图目录', screenshots);
}

try {
  await runBrowser();
} finally {
  await browser?.close();
  await vite?.close();
  fixture?.kill();
}
