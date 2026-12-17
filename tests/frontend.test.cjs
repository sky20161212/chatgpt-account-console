// Run with Node's test runner and an installed Playwright or PLAYWRIGHT_MODULE.
// CHROMIUM_PATH optionally selects an installed Chromium, Chrome, or Edge.
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { test, before, after } = require('node:test');
const assert = require('node:assert/strict');
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || 'playwright');

const html = readFileSync(join(__dirname, '..', 'index.html'), 'utf8');
const origin = 'https://console-test.invalid';
let browser;
before(async () => {
  browser = await chromium.launch({
    executablePath: process.env.CHROMIUM_PATH,
    args: ['--disable-background-networking', '--host-resolver-rules=MAP * ~NOTFOUND'],
  });
});
after(async () => browser?.close());

async function open(t, handlers = {}) {
  const context = await browser.newContext({ offline: true, serviceWorkers: 'block' });
  const requests = [];
  const errors = [];
  t.after(async () => {
    await context.close();
    assert.deepEqual(errors, []);
  });
  await context.route('**/*', async route => {
    const request = route.request();
    const url = new URL(request.url());
    const path = url.pathname;
    assert.equal(new URL(request.url()).origin, origin);
    if (path === '/') return route.fulfill({ contentType: 'text/html;charset=utf-8', body: html });
    if (path === '/assets/app.svg') return route.fulfill({ contentType: 'image/svg+xml', body: readFileSync(join(__dirname, '..', 'assets', 'app.svg')) });
    const body = request.postDataJSON();
    const query = Object.fromEntries(url.searchParams);
    requests.push({ path, method: request.method(), body, query });
    const result = await handlers[path]?.(body, query);
    await route.fulfill({ status: result?.status ?? 200, json: result?.data ?? { tasks: [] } });
  });
  const page = await context.newPage();
  page.on('pageerror', error => errors.push(error.message));
  await page.goto(origin);
  return { page, requests };
}
function upload(page, id, text) {
  return page.locator('#' + id).setInputFiles({
    name: 'synthetic.txt', mimeType: 'text/plain', buffer: Buffer.from(text),
  });
}
function until(page, selector, value) {
  return page.waitForFunction(([selector, value]) => document.querySelector(selector)?.textContent.includes(value), [selector, value]);
}
async function assertCenteredPreview(page) {
  const dialog = page.locator('#batchDialog');
  await dialog.waitFor({ state: 'visible' });
  const { x, y, width, height } = await dialog.boundingBox();
  const viewport = page.viewportSize();
  assert.ok(x >= 0 && x + width <= viewport.width && y >= 0 && y + height <= viewport.height,
    'preview fits inside the viewport');
  assert.ok(Math.abs(x + width / 2 - viewport.width / 2) <= 1,
    `preview center x is ${x + width / 2}, expected ${viewport.width / 2}`);
  assert.ok(Math.abs(y + height / 2 - viewport.height / 2) <= 1,
    `preview center y is ${y + height / 2}, expected ${viewport.height / 2}`);
}
function deferred() {
  let resolve;
  const promise = new Promise(done => { resolve = done; });
  return { promise, resolve };
}

const totpReply = (code, seconds = 30) => ({
  data: {code, period: 30, digits: 6, server_time: 180 - seconds, valid_until: 180, label: ''},
});
async function startManualTotp(page) {
  await page.locator('.tab[data-tab="rotate"]').click();
  await page.locator('#totpSecret').fill('JBSWY3DPEHPK3PXP');
  await page.locator('#totpForm button[type=submit]').click();
}
test('manual TOTP counts down locally, clears on rollover and waits for a fresh response', async t => {
  const next = deferred();
  let calls = 0;
  const {page} = await open(t, {'/api/totp': body => {
    assert.deepEqual(body, {secret: 'JBSWY3DPEHPK3PXP'});
    return ++calls === 1 ? totpReply('001234', 4) : next.promise;
  }});
  await page.setViewportSize({width: 390, height: 844});
  await page.clock.install();
  await startManualTotp(page);
  await until(page, '#totpCode', '001234');
  await page.clock.runFor(2100);
  assert.match(await page.locator('#totpCountdown').textContent(), /2 秒/);
  assert.equal(calls, 1);
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  await page.clock.runFor(2000);
  assert.equal(await page.locator('#totpCode').textContent(), '------');
  assert.ok(await page.locator('#totpCopy').isDisabled());
  next.resolve(totpReply('023456'));
  await until(page, '#totpCode', '023456');
  assert.equal(calls, 2);
});
test('manual TOTP copies leading zeros with Clipboard API and legacy fallback', async t => {
  const {page} = await open(t, {'/api/totp': () => totpReply('000123')});
  await startManualTotp(page);
  await until(page, '#totpCode', '000123');
  for (const mode of ['clipboard', 'absent', 'denied']) {
    await page.evaluate(mode => {
      window.copiedCode = null;
      Object.defineProperty(navigator, 'clipboard', {configurable:true,
        value: mode === 'absent' ? undefined : {writeText: async value => {
          if (mode === 'denied') throw new Error('Denied');
          window.copiedCode = ['clipboard', value];
        }}});
      document.execCommand = command => {
        const input = document.activeElement;
        if (!input.closest('#totpPanel') || command !== 'copy') return false;
        window.copiedCode = ['legacy', input.value.slice(input.selectionStart, input.selectionEnd)];
        return true;
      };
    }, mode);
    await page.locator('#totpCopy').click();
    assert.deepEqual(await page.evaluate(() => window.copiedCode),
      [mode === 'clipboard' ? 'clipboard' : 'legacy', '000123']);
    await page.locator('#submissionToastClose').click();
  }
});
test('manual TOTP handles late responses, errors, and stop while fetching', async t => {
  const late = deferred(), stopped = deferred();
  let calls = 0;
  const {page} = await open(t, {'/api/totp': () => {
    calls++;
    if (calls === 1) return late.promise;
    if (calls === 2) return {status: 400, data: {error:'密钥无效'}};
    return stopped.promise;
  }});
  await page.clock.install();
  await startManualTotp(page);
  await page.clock.runFor(2000);
  late.resolve(totpReply('900001', 1));
  await until(page, '#totpFeedback', '等待下一轮');
  assert.ok(await page.locator('#totpCopy').isDisabled());
  assert.equal(await page.locator('#totpCode').textContent(), '------');
  await page.clock.runFor(1100);
  const submit = page.locator('#totpForm button[type=submit]');
  await until(page, '#totpFeedback', '密钥无效');
  await submit.click();
  await page.locator('#totpStop').click();
  stopped.resolve(totpReply('900003'));
  await page.clock.runFor(60000);
  assert.equal(await page.locator('#totpSecret').inputValue(), '');
  assert.equal(await page.locator('#totpCode').textContent(), '------');
  assert.equal(calls, 3);
});
test('manual TOTP suspends on tab and visibility changes and resyncs on return', async t => {
  let calls = 0;
  const {page} = await open(t, {'/api/totp': () => totpReply(String(++calls).padStart(6, '0'))});
  await page.clock.install();
  await startManualTotp(page);
  await until(page, '#totpCode', '000001');
  await page.locator('.tab[data-tab="config"]').click();
  await page.clock.fastForward(61000);
  assert.equal(calls, 1);
  assert.equal(await page.locator('#totpCode').textContent(), '------');
  await page.locator('.tab[data-tab="rotate"]').click();
  await until(page, '#totpCode', '000002');
  async function visibility(value) {
    await page.evaluate(value => {
      Object.defineProperty(document, 'visibilityState', {configurable:true, value});
      document.dispatchEvent(new Event('visibilitychange'));
    }, value);
  }
  await visibility('hidden');
  await page.clock.fastForward(61000);
  assert.equal(calls, 2);
  assert.ok(await page.locator('#totpCopy').isDisabled());
  await visibility('visible');
  await until(page, '#totpCode', '000003');
  await page.evaluate(() => window.dispatchEvent(new Event('offline')));
  await until(page, '#totpFeedback', '网络已断开');
  await page.clock.fastForward(61000);
  assert.equal(calls, 3);
  assert.equal(await page.locator('#totpCode').textContent(), '------');
});

test('TOTP hides early on a slow connection and waits for the next server period', async t => {
  const delayed = deferred();
  let calls = 0;
  const { page } = await open(t, { '/api/totp': () => ++calls === 1 ? delayed.promise : totpReply('222222') });
  await page.clock.install({ time: new Date('2040-01-01T00:00:00Z') });
  await startManualTotp(page);
  await page.clock.runFor(1000);
  delayed.resolve(totpReply('111111', 5));
  await until(page, '#totpCode', '111111');
  await page.clock.runFor(4100);
  assert.equal(await page.locator('#totpCode').textContent(), '------');
  assert.equal(calls, 1, 'do not request the next code before the server boundary');
  assert.equal(await page.locator('#totpCopy').isDisabled(), true);
  await page.clock.runFor(1100);
  await until(page, '#totpCode', '222222');
  assert.equal(calls, 2);
});

test('successful TOTP task sources expose codes without fetching their secrets and can retry', async t => {
  let calls = 0;
  const { page, requests } = await open(t, {
    '/api/rotate/tasks': () => ({ data: { tasks: [
      { id: 'archived-success', email: 'owner@example.test', status: 'success', has_secret: true, archived: true },
      { id: 'pending', email: 'pending@example.test', status: 'pending_activation', has_secret: true },
      { id: 'failed', email: 'failed@example.test', status: 'failed', has_secret: true },
      { id: 'empty', email: 'empty@example.test', status: 'success', has_secret: false },
    ] } }),
    '/api/totp': body => {
      assert.deepEqual(body, { kind: 'rotate', task_id: 'archived-success' });
      if (++calls === 1) return { status: 503, data: { error: '临时不可用' } };
      const reply = totpReply('000042');
      reply.data.label = 'owner@example.test';
      return reply;
    },
  });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.locator('.tab[data-tab="rotate"]').click();
  await until(page, '#rotateTaskList', 'owner@example.test');
  assert.equal(await page.locator('#rotateTaskList button[data-action="totp"]').count(), 1);
  await page.locator('#totpSecret').fill('PREVIOUS-MANUAL-KEY');
  await page.locator('[data-id="archived-success"] button[data-action="totp"]').click();
  await until(page, '#totpFeedback', '临时不可用');
  assert.equal(await page.locator('#totpSecret').inputValue(), '');
  await page.locator('#totpRetry').click();
  await until(page, '#totpCode', '000042');
  await until(page, '#totpSourceLabel', 'owner@example.test');
  assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
  assert.equal(requests.some(request => request.path === '/api/task/credentials'), false);
  assert.equal(requests.filter(request => request.path === '/api/totp').length, 2);
  await page.locator('#totpStop').click();
  assert.equal(await page.locator('#totpCode').textContent(), '------');
  assert.equal(await page.locator('#totpRetry').isVisible(), false);
});

test('navigation order and editable concurrency live in configuration', async t => {
  const { page, requests } = await open(t, {
    '/api/config': () => ({ data: { max_parallel: 5, proxy: 'direct',
      scheduler: { running: 2, queued: 7, reserved: 0, accepting: true, max_running: 5, max_queued: 200 } } }),
    '/api/settings': body => ({ data: { saved: true, updated: body } }),
  });
  assert.deepEqual(await page.locator('.tabs .tab').evaluateAll(tabs => tabs.map(tab => tab.dataset.tab)),
    ['doctor', 'rebind', 'rotate', 'logout', 'cockpit', 'config']);
  await page.locator('.tab[data-tab="config"]').click();
  await until(page, '#configList', '7 / 200');
  assert.equal(await page.locator('#cfgTotalParallel').inputValue(), '5');
  assert.equal(await page.locator('#cfgQueueLimit').inputValue(), '200');
  await page.locator('#cfgParallel').fill('3');
  await page.locator('#cfgTotalParallel').fill('8');
  await page.locator('#cfgQueueLimit').fill('350');
  await page.locator('#cfgSaveBtn').click();
  await until(page, '#cfgFeedback', '设置已保存');
  assert.equal(requests.find(request => request.path === '/api/settings').body.max_parallel, 3);
  assert.equal(requests.find(request => request.path === '/api/settings').body.max_total_parallel, 8);
  assert.equal(requests.find(request => request.path === '/api/settings').body.max_queued_tasks, 350);
});

test('configuration rejects invalid global limits before sending settings', async t => {
  const { page, requests } = await open(t, {
    '/api/config': () => ({ data: { max_parallel: 5, max_total_parallel: 8, max_queued_tasks: 350 } }),
  });
  await page.locator('.tab[data-tab="config"]').click();
  await page.waitForFunction(() => document.querySelector('#cfgQueueLimit').value === '350');
  for (const invalid of ['0', '129', '1.5', '']) {
    await page.locator('#cfgTotalParallel').fill(invalid);
    await page.locator('#cfgSaveBtn').click();
    await until(page, '#cfgFeedback', '总并发上限必须');
  }
  await page.locator('#cfgTotalParallel').fill('128');
  for (const invalid of ['0', '10001', '2.5', '']) {
    await page.locator('#cfgQueueLimit').fill(invalid);
    await page.locator('#cfgSaveBtn').click();
    await until(page, '#cfgFeedback', '排队上限必须');
  }
  assert.equal(requests.some(request => request.path === '/api/settings'), false);
});

test('failed atomic configuration save retains draft while overview refreshes', async t => {
  let configRequests = 0;
  const { page, requests } = await open(t, {
    '/api/config': () => ({ data: { max_parallel: 5, max_total_parallel: 5, max_queued_tasks: 200,
      scheduler: { running: ++configRequests, queued: 9, accepting: true, max_running: 5, max_queued: 200 } } }),
    '/api/settings': () => ({ status: 400, data: { error: '配置写入失败：模拟磁盘只读' } }),
  });
  await page.locator('.tab[data-tab="config"]').click();
  await until(page, '#configList', '9 / 200');
  await page.locator('#cfgTotalParallel').fill('12');
  await page.locator('#cfgQueueLimit').fill('321');
  const beforeSave = requests.filter(request => request.path === '/api/config').length;
  await page.locator('#cfgSaveBtn').click();
  await until(page, '#cfgFeedback', '配置写入失败');
  assert.equal(await page.locator('#cfgFeedback').evaluate(el => el.classList.contains('error')), true);
  assert.equal(requests.filter(request => request.path === '/api/config').length, beforeSave);
  const beforeRefresh = requests.filter(request => request.path === '/api/config').length;
  await page.evaluate(() => refreshConfig());
  assert.equal(requests.filter(request => request.path === '/api/config').length, beforeRefresh + 1);
  assert.equal(await page.locator('#cfgTotalParallel').inputValue(), '12');
  assert.equal(await page.locator('#cfgQueueLimit').inputValue(), '321');
  assert.equal(await page.locator('#cfgSaveBtn').isDisabled(), false);
});

for (const status of [429, 503]) {
  test(`HTTP ${status} batch rejection preserves the complete pasted draft`, async t => {
    const message = status === 429 ? '排队已满，请分批提交或等完成后重试' : '服务正在停止，暂不接收新任务';
    const { page, requests } = await open(t, {
      '/api/logout/submit_batch': () => ({ status, data: { error: message } }),
    });
    const draft = '# comment\nmock@example.test----demo----ABCD\ninvalid';
    await page.locator('.tab[data-tab="logout"]').click();
    await page.locator('#lTextarea').fill(draft);
    await page.locator('#lPasteBtn').click();
    await page.locator('#batchConfirm').click();
    await until(page, '#lPasteFeedback', message);
    await until(page, '#submissionToastMessage', message);
    assert.equal(await page.locator('#submissionToast').isVisible(), true);
    assert.equal(await page.locator('#lTextarea').inputValue(), draft);
    assert.equal(await page.locator('#lPasteBtn').isDisabled(), false);
    assert.equal(requests.filter(request => request.path === '/api/logout/submit_batch').length, 1);
  });
}

test('reuse 2FA results fills export draft with latest successful key without submitting', async t => {
  const { page, requests } = await open(t, {
    '/api/rotate/reuse-candidates': () => ({ data: { tasks: [
      { id: 'old', email: 'one@example.test', status: 'success', created: 1 },
      { id: 'new', email: 'one@example.test', status: 'success', created: 2 },
      { id: 'pending', email: 'two@example.test', status: 'pending_activation', created: 3 },
      { id: 'restored', email: 'three@example.test', status: 'success', created: 4 },
    ] } }),
    '/api/task/credentials': body => ({ data: { email: body.task_id === 'new' ? 'one@example.test' : 'three@example.test',
      password: body.task_id === 'new' ? 'fixture-password' : '', new_secret: 'NEW-FIXTURE-KEY' } }),
  });
  await page.locator('.tab[data-tab="cockpit"]').click();
  await page.locator('#cReuseRotateBtn').click();
  await until(page, '#cPasteFeedback', '已填入 1 条');
  assert.equal(await page.locator('#cTextarea').inputValue(), 'one@example.test----fixture-password----NEW-FIXTURE-KEY');
  assert.deepEqual(requests.filter(request => request.path === '/api/task/credentials').map(request => request.body.task_id).sort(), ['new', 'restored']);
  assert.equal(requests.some(request => request.path === '/api/cockpit/submit' || request.path === '/api/cockpit/submit_batch'), false);
  assert.equal(requests.some(request => request.path === '/api/rotate/tasks'), false);
  assert.equal(requests.filter(request => request.path === '/api/rotate/reuse-candidates').length, 1);
});

test('TXT preview shows original line numbers and sends explicit reception modes', async t => {
  const { page, requests } = await open(t, {
    '/api/submit_batch': ({ tasks }) => ({ data: { count: tasks.length } }),
  });
  const manual = 'old@example.test----demo----ABCD----new@example.test';
  const auto = 'two@example.test----demo----ABCD----next@example.test----client----refresh';
  await upload(page, 'fileInput', '\n# comment\n' + manual + '\nbad\n' + auto);
  await until(page, '#batchRows', '第 3 行 · old@example.test → new@example.test（手动填码）');
  await until(page, '#batchRows', '第 4 行 · 应填');
  await until(page, '#batchRows', '第 5 行 · two@example.test → next@example.test（自动接码）');
  assert.equal(requests.filter(r => r.method === 'POST').length, 0);
  await page.locator('#batchConfirm').click();
  await until(page, '#feedback', '已导入 2 个任务');
  const tasks = requests.find(r => r.path === '/api/submit_batch').body.tasks;
  assert.deepEqual(tasks.map(task => task.mail_mode), ['manual', 'auto']);
  await upload(page, 'fileInput', manual);
  await page.locator('#batchConfirm').click();
  await until(page, '#feedback', '已导入 1 个任务');
  assert.equal(await page.locator('input[name="mail_mode"]:checked').inputValue(), 'manual');
  assert.equal(await page.locator('#clientField').isVisible(), false);
  await upload(page, 'fileInput', auto);
  await page.locator('#batchConfirm').click();
  await until(page, '#feedback', '已导入 1 个任务');
  assert.equal(await page.locator('input[name="mail_mode"]:checked').inputValue(), 'auto');
  assert.equal(await page.locator('#clientField').isVisible(), true);
});

for (const viewport of [{ width: 1440, height: 960 }, { width: 390, height: 844 }]) {
  test(`TXT and paired previews are centered at ${viewport.width}x${viewport.height}`, async t => {
    const { page, requests } = await open(t);
    await page.setViewportSize(viewport);
    const old = 'old@example.test----demo----ABCD';
    for (const [tab, prefix] of [['rebind', ''], ['rotate', 'r'], ['logout', 'l'], ['cockpit', 'c']]) {
      await page.locator(`.tab[data-tab="${tab}"]`).click();
      const file = prefix ? prefix + 'FileInput' : 'fileInput';
      const retry = prefix ? prefix + 'FilePreviewBtn' : 'filePreviewBtn';
      await upload(page, file, prefix ? old : old + '----new@example.test');
      await assertCenteredPreview(page);
      assert.equal(await page.locator('#batchDialog :focus').getAttribute('value'), 'cancel');
      await page.keyboard.press('Escape');
      await page.locator('#batchDialog').waitFor({ state: 'hidden' });
      await page.locator('#' + retry).click();
      await assertCenteredPreview(page);
      await page.getByRole('button', { name: '返回', exact: true }).click();
    }
    await page.locator('.tab[data-tab="rebind"]').click();
    await upload(page, 'oldFile', old);
    await upload(page, 'newFile', 'new@example.test----demo----client----refresh');
    await page.locator('#pairedBtn').click();
    await assertCenteredPreview(page);
    await page.keyboard.press('Escape');
    assert.equal(requests.some(request => request.method === 'POST'), false);
  });

  test(`a 1000-row import keeps both actions visible at ${viewport.width}x${viewport.height}`, async t => {
    const { page, requests } = await open(t);
    await page.setViewportSize(viewport);
    await page.locator('.tab[data-tab="logout"]').click();
    const entries = Array.from({ length: 1000 }, (_, i) => `account${i + 1}@example.test----demo----ABCD`);
    await upload(page, 'lFileInput', entries.join('\n'));
    await assertCenteredPreview(page);
    const list = page.locator('#batchRows');
    assert.equal(await list.locator('li').count(), entries.length);
    const scrollTop = await list.evaluate(el => {
      el.scrollTop = el.scrollHeight;
      return el.scrollTop;
    });
    assert.ok(scrollTop > 0, 'the preview list scrolls independently');
    assert.ok(await list.evaluate(el => el.scrollWidth === el.clientWidth), 'the list fits its available width');
    const actions = page.locator('#batchDialog .actions button');
    for (const button of await actions.all()) {
      assert.ok(await button.evaluate(el => {
        const { x, y, width, height } = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(x + width / 2, y + height / 2));
      }), 'the action stays visible after scrolling the preview');
    }
    await page.keyboard.press('Escape');
    assert.equal(requests.some(request => request.method === 'POST'), false);
  });
}

test('paired files are matched by physical line number and stop on a shifted row', async t => {
  const { page, requests } = await open(t, {
    '/api/submit_paired': ({ old_lines }) => ({ data: { count: old_lines.length } }),
  });
  const old = '\nfirst@example.test----demo----ABCD\nsecond@example.test----demo----ABCD';
  const first = 'one@example.test----demo----client----refresh';
  const second = 'two@example.test----demo----client----refresh';
  await upload(page, 'oldFile', old);
  await upload(page, 'newFile', first + '\n' + second);
  await page.locator('#pairedBtn').click();
  await until(page, '#batchRows', '第 1 行 · 旧账号文件缺少同一行的记录');
  await until(page, '#batchRows', '第 3 行 · 新邮箱文件缺少同一行的记录');
  await assertCenteredPreview(page);
  assert.equal(await page.locator('#batchConfirm').isVisible(), false);
  assert.equal(requests.filter(r => r.method === 'POST').length, 0);
  await page.getByRole('button', { name: '返回', exact: true }).click();
  await upload(page, 'newFile', '\n' + first + '\n' + second);
  await page.locator('#pairedBtn').click();
  await until(page, '#batchRows', '第 2 行 · first@example.test → one@example.test');
  await until(page, '#batchRows', '第 3 行 · second@example.test → two@example.test');
  await page.locator('#batchConfirm').click();
  await until(page, '#pairedFeedback', '已配对导入 2 个任务');
  assert.deepEqual(requests.find(r => r.path === '/api/submit_paired').body.new_lines, [first, second]);
});

test('batch logout requires confirmation, rejects duplicate submits, and retains a failed draft', async t => {
  const rejected = deferred();
  const { page, requests } = await open(t, {
    '/api/logout/submit_batch': () => rejected.promise,
  });
  const draft = '# comment\n\nmock@example.test----demo----ABCD\ninvalid';
  await page.locator('.tab[data-tab="logout"]').click();
  await page.locator('#lTextarea').fill(draft);
  await page.locator('#lPasteBtn').click();
  await until(page, '#batchRows', '第 3 行 · mock@example.test');
  await until(page, '#batchRows', '第 4 行 · 应填');
  await page.getByRole('button', { name: '返回', exact: true }).click();
  assert.equal(requests.filter(r => r.method === 'POST').length, 0);
  await page.locator('#lPasteBtn').click();
  await page.locator('#batchConfirm').click();
  await until(page, '#lPasteFeedback', '批量提交中');
  assert.equal(await page.locator('#lPasteBtn').isDisabled(), true);
  await page.locator('#lPasteBtn').dispatchEvent('click');
  rejected.resolve({ data: { count: 0 } });
  await until(page, '#lPasteFeedback', '预期 1 条');
  assert.equal(await page.locator('#lTextarea').inputValue(), draft);
  assert.equal(requests.filter(r => r.path === '/api/logout/submit_batch').length, 1);
});

test('polling keeps the live code input and serializes verify and resend', async t => {
  const verify = deferred();
  const awaiting = { id: 'code-task', status: 'awaiting_code', old_email: 'old@example.test', new_email: 'new@example.test' };
  let count = 0;
  const { page, requests } = await open(t, {
    '/api/tasks': () => ({ data: { tasks: [{ ...awaiting, message: `第 ${++count} 次刷新` }] } }),
    '/api/verify': () => verify.promise,
    '/api/rebind/resend': () => ({ data: { ok: true } }),
  });
  const input = page.locator('#code_code-task');
  await input.focus();
  await until(page, '#taskList', '第 2 次刷新');
  assert.equal(await input.evaluate(el => document.activeElement === el), true);
  await input.fill('123456');
  await input.evaluate(el => el.setSelectionRange(1, 4, 'backward'));
  await until(page, '#taskList', '第 3 次刷新');
  assert.deepEqual(await input.evaluate(el => [el.value, el.selectionStart, el.selectionEnd, el.selectionDirection]),
    ['123456', 1, 4, 'backward']);
  await input.press('Enter');
  const resend = page.locator('#taskList button[data-action="resend"]');
  assert.equal(await resend.isDisabled(), true);
  await resend.dispatchEvent('click');
  assert.equal(requests.some(r => r.path === '/api/rebind/resend'), false);
  verify.resolve({ status: 400, data: { ok: false, message: '模拟验证码错误' } });
  await until(page, '#taskList [role="status"]', '模拟验证码错误');
  await resend.click();
  await until(page, '#taskList [role="status"]', '验证码已重发');
  assert.equal(await input.inputValue(), '');
  assert.equal(requests.filter(r => r.path === '/api/verify').length, 1);
});

test('polling has one request per endpoint and skips hidden or inactive views', async t => {
  const first = deferred();
  const { page, requests } = await open(t, {
    '/api/tasks': () => first.promise,
  });
  await page.waitForFunction(() => document.querySelector('#panel-rebind').classList.contains('active'));
  await page.waitForTimeout(2100);
  assert.equal(requests.filter(r => r.path === '/api/tasks').length, 1);
  await page.locator('.tab[data-tab="rotate"]').click();
  await until(page, '#rotateTaskList', '还没有任务');
  first.resolve({ data: { tasks: [{ id: 'late', status: 'queued', old_email: 'late@example.test' }] } });
  await page.waitForTimeout(100);
  assert.equal(await page.locator('#taskList [data-id="late"]').count(), 0);
  await page.evaluate(() => {
    Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
    document.dispatchEvent(new Event('visibilitychange'));
  });
  const requestCount = requests.length;
  await page.waitForTimeout(2200);
  assert.equal(requests.length, requestCount);
});

test('rebind and recovered 2FA credentials are fetched only after a copy click', async t => {
  const pending = {
    id: 'pending', email: 'pending@example.test', status: 'pending_activation',
    has_secret: true, message: '加密恢复记录保存失败，请立即复制候选密钥。',
  };
  const rebound = { id: 'rebound', old_email: 'old@example.test', new_email: 'new@example.test', status: 'success', has_credentials: true };
  const { page, requests } = await open(t, {
    '/api/tasks': () => ({ data: { tasks: [rebound] } }),
    '/api/rotate/tasks': () => ({ data: { tasks: [pending], recovery_warning: '部分 2FA 恢复记录无法读取，原文件已保留。' } }),
    '/api/task/credentials': ({ kind }) => ({ data: kind === 'rebind'
      ? { ...rebound, password: 'demo', totp_secret: 'REBOUND-SECRET' }
      : { email: pending.email, password: '', new_secret: 'TEST-SECRET' } }),
  });
  await until(page, '#taskList', '换绑成功');
  assert.equal(requests.some(r => r.path === '/api/task/credentials'), false);
  await page.evaluate(() => {
    Object.defineProperty(navigator, 'clipboard', { value: { writeText: async text => { window.copied = text; } } });
  });
  await page.locator('#taskList button[data-action="copy"]').click();
  await until(page, '#feedback', '已复制到剪贴板');
  assert.match(await page.evaluate(() => window.copied), /REBOUND-SECRET/);
  await page.locator('.tab[data-tab="rotate"]').click();
  await until(page, '#rotateTaskList', '此任务不可重试');
  await until(page, '#rotateTaskList', '加密恢复记录保存失败');
  await until(page, '#rotateRecoveryWarning', '部分 2FA 恢复记录无法读取');
  assert.equal(requests.filter(r => r.path === '/api/task/credentials').length, 1);
  assert.equal(await page.locator('#rotateTaskList').getByText('TEST-SECRET').count(), 0);
  await page.locator('#rotateTaskList button[data-action="copy"]').click();
  await until(page, '#rFeedback', '恢复记录未保存原密码');
  assert.equal(await page.evaluate(() => window.copied), 'pending@example.test--------TEST-SECRET');
  assert.deepEqual(requests.filter(r => r.path === '/api/task/credentials').map(r => r.body), [
    { kind: 'rebind', task_id: 'rebound' },
    { kind: 'rotate', task_id: 'pending' },
  ]);
});

test('history pagination uses filtered totals and resets page for search, status and size', async t => {
  const { page, requests } = await open(t, {
    '/api/tasks': (_, query) => ({ data: {
      tasks: [{ id: 'page-' + query.page, status: 'success', old_email: 'match@example.test', new_email: 'next@example.test' }],
      page: Number(query.page), page_size: Number(query.page_size), pages: 3, total: 57,
      stats: { total: 57, success: 44, failed: 12, interrupted: 1 }, history_warning: '历史存储暂不可写，原记录已保留',
    } }),
  });
  await until(page, '#rebindHistoryPage', '共 57 条');
  assert.equal(await page.locator('#rebindStats .stat.total .num').textContent(), '57');
  assert.equal(await page.locator('#rebindStats .stat.success .num').textContent(), '44');
  await until(page, '#rebindHistoryWarning', '原记录已保留');
  assert.equal(await page.locator('#rebindHistoryPrev').isDisabled(), true);
  await page.locator('#rebindHistoryNext').click();
  await until(page, '#rebindHistoryPage', '第 2 /');
  await page.locator('#rebindHistorySearch').fill('match@example.test');
  await page.waitForFunction(() => document.querySelector('#rebindHistoryPage').textContent.includes('第 1 /'));
  assert.deepEqual(requests.filter(r => r.path === '/api/tasks').at(-1).query,
    { page: '1', page_size: '20', q: 'match@example.test', status: '' });
  await page.locator('#rebindHistoryNext').click();
  await until(page, '#rebindHistoryPage', '第 2 /');
  await page.locator('#rebindHistoryStatus').selectOption('success');
  await until(page, '#rebindHistoryPage', '第 1 /');
  await page.locator('#rebindHistoryNext').click();
  await until(page, '#rebindHistoryPage', '第 2 /');
  await page.locator('#rebindHistorySize').selectOption('50');
  await until(page, '#rebindHistoryPage', '第 1 /');
  assert.deepEqual(requests.filter(r => r.path === '/api/tasks').at(-1).query,
    { page: '1', page_size: '50', q: 'match@example.test', status: 'success' });
});

test('history search debounces input and ignores an old response after a new filter', async t => {
  const old = deferred();
  const { page, requests } = await open(t, {
    '/api/tasks': (_, query) => !query.q ? old.promise : ({ data: { tasks: [
      { id: 'new-match', old_email: query.q, new_email: 'next@example.test', status: 'queued' },
    ], total: 1, page: 1, pages: 1 } }),
  });
  await page.locator('#rebindHistorySearch').fill('first');
  await page.waitForTimeout(150);
  await page.locator('#rebindHistorySearch').fill('latest@example.test');
  await page.waitForTimeout(150);
  assert.equal(requests.filter(r => r.path === '/api/tasks').length, 1);
  await until(page, '#taskList', 'latest@example.test');
  old.resolve({ data: { tasks: [{ id: 'stale', status: 'queued', old_email: 'stale@example.test' }], total: 999 } });
  await page.waitForTimeout(100);
  assert.equal(await page.locator('#taskList [data-id="stale"]').count(), 0);
  await until(page, '#rebindHistoryPage', '共 1 条');
  assert.deepEqual(requests.filter(r => r.path === '/api/tasks').map(r => r.query.q), ['', 'latest@example.test']);
});

const failedExportPath = '/api/failed-accounts/export';
const failedDismissPath = '/api/failed-accounts/dismiss';
const failedRows = 'page-one@example.test----synthetic-password-1----SYNTHETIC2FA1\npage-two@example.test----synthetic-password-2----SYNTHETIC2FA2\n';
const failedFile = { text: failedRows, filename: '失败账号.txt', count: 2,
  total_failed: 5, skipped_count: 2, duplicate_count: 1, export_id: 'synthetic-receipt' };

test('all four history pages expose failed export and visibility controls on a narrow screen', async t => {
  const { page, requests } = await open(t, {
    [failedExportPath]: () => ({ data: { count: 0, total_failed: 0, skipped_count: 0, duplicate_count: 0 } }),
  });
  await page.setViewportSize({ width: 390, height: 844 });
  for (const kind of ['rebind', 'rotate', 'cockpit', 'logout']) {
    if (kind !== 'rebind') await page.locator(`.tab[data-tab="${kind}"]`).click();
    const toolbar = page.locator('#' + kind + 'History');
    const button = toolbar.getByRole('button', { name: '导出失败账号' });
    assert.match(await button.getAttribute('title'), /跨页.+忽略状态筛选/);
    assert.equal(await toolbar.getByRole('checkbox', { name: '显示已导出失败' }).isChecked(), false);
    assert.ok(await toolbar.evaluate(element => element.scrollWidth <= element.clientWidth));
    await toolbar.getByRole('combobox', { name: '任务状态' }).selectOption('success');
    await button.click();
    await until(page, `#${kind}HistoryExportFeedback`, '没有可导出的失败账号');
    assert.deepEqual(requests.filter(r => r.path === failedExportPath).at(-1).body,
      { kind, q: '', include_exported: false });
  }
  assert.equal(requests.filter(r => r.path === failedDismissPath).length, 0);
});

test('failed export downloads complete cross-page text before dismissal and reloads history counts', async t => {
  let dismissed = false;
  const { page, requests } = await open(t, {
    '/api/tasks': (_, query) => {
      const show = query.show_exported === '1';
      const visible = !dismissed || show;
      const pages = visible ? 2 : 1;
      const current = Math.min(pages, Number(query.page));
      const total = visible ? 21 : 18;
      const task = { id: `match-${current}`, status: 'failed', archived: true, failed_exported: dismissed,
        old_email: `page-${current === 1 ? 'one' : 'two'}@example.test` };
      const skipped = { id: 'skipped', status: 'failed', archived: true, old_email: 'skipped@example.test' };
      const tasks = current === 2 ? [task] : visible ? [task, skipped] : [skipped];
      return { data: { tasks, page: current, pages, total, stats: { total, failed: total } } };
    },
    [failedExportPath]: () => ({ data: { ...failedFile, total_failed: 21, skipped_count: 18 } }),
    [failedDismissPath]: () => {
      dismissed = true;
      return { data: { hidden: 3 } };
    },
  });
  await page.locator('#rebindHistorySearch').fill('  @example.test  ');
  await page.locator('#rebindHistoryStatus').selectOption('failed');
  await until(page, '#taskList', 'page-one@example.test');
  await page.locator('#rebindHistoryNext').click();
  await until(page, '#taskList', 'page-two@example.test');
  await page.evaluate(() => {
    const nativeDownload = download;
    download = async (...args) => {
      await nativeDownload(...args);
      await new Promise(resolve => { window.releaseFailedDownload = resolve; });
    };
  });
  const downloadEvent = page.waitForEvent('download');
  await page.locator('#rebindHistoryExport').click();
  const file = await downloadEvent;
  assert.equal(file.suggestedFilename(), failedFile.filename);
  assert.equal(readFileSync(await file.path(), 'utf8'), failedRows);
  assert.equal(requests.some(r => r.path === failedDismissPath), false);
  await until(page, '#taskList', 'page-two@example.test');
  assert.equal(await page.locator('#rebindHistoryExport').isDisabled(), true);
  await page.locator('.tab[data-tab="rotate"]').click();
  assert.equal(await page.locator('#rotateHistoryExport').isDisabled(), true);
  await page.locator('.tab[data-tab="rebind"]').click();
  await page.locator('#rebindHistoryExport').dispatchEvent('click');
  assert.deepEqual(requests.filter(r => r.path === failedExportPath).map(r => r.body),
    [{ kind: 'rebind', q: '@example.test', include_exported: false }]);
  await page.evaluate(() => window.releaseFailedDownload());
  await until(page, '#submissionToastMessage', '已开始下载 2 条失败账号（跳过 18 条，合并 1 条重复记录），已收起 3 条失败记录');
  assert.deepEqual(requests.filter(r => r.path === failedDismissPath).map(r => r.body), [{ export_id: failedFile.export_id }]);
  await until(page, '#rebindHistoryPage', '第 1 / 1 页 · 共 18 条');
  assert.equal(await page.locator('#rebindStats .stat.failed .num').textContent(), '18');
  assert.equal(await page.locator('#taskList [data-id^="match-"]').count(), 0);
  await until(page, '#taskList', 'skipped@example.test');
  assert.equal(await page.locator('#rebindHistoryExport').isDisabled(), false);
  const visibility = page.locator('#rebindHistoryShowExported');
  await visibility.check();
  await until(page, '#rebindHistoryPage', '第 1 / 2 页 · 共 21 条');
  assert.deepEqual(requests.filter(r => r.path === '/api/tasks').at(-1).query,
    { page: '1', page_size: '20', q: '@example.test', status: 'failed', show_exported: '1' });
  await until(page, '#taskList', 'page-one@example.test');
  await page.locator('#rebindHistoryNext').click();
  await until(page, '#rebindHistoryPage', '第 2 / 2 页');
  await visibility.uncheck();
  await until(page, '#rebindHistoryPage', '第 1 / 1 页 · 共 18 条');
  assert.deepEqual(requests.filter(r => r.path === '/api/tasks').at(-1).query,
    { page: '1', page_size: '20', q: '@example.test', status: 'failed' });
});

test('cancelled download click does not dismiss failed records', async t => {
  const { page, requests } = await open(t, {
    '/api/failed-accounts/export': () => ({ data: failedFile }),
  });
  await page.evaluate(() => document.addEventListener('click', event => {
    if (event.target.matches('a[download]')) event.preventDefault();
  }, true));
  await page.locator('#rebindHistoryExport').click();
  await until(page, '#rebindHistoryExportFeedback', '下载动作已取消');
  assert.equal(requests.some(request => request.path === failedDismissPath), false);
});

test('failed export preserves cards on errors and retries only dismissal after a download', async t => {
  let dismissed = false, dismissCalls = 0, downloads = 0;
  const replies = [
    { data: { count: 0, total_failed: 2, skipped_count: 2 } },
    { status: 500, data: { error: '导出服务离线' } },
    { data: { ...failedFile, export_id: '' } },
    { data: { ...failedFile, text: '' } },
    { data: failedFile },
    { data: failedFile },
  ];
  const { page, requests } = await open(t, {
    '/api/tasks': (_, query) => ({ data: { tasks: dismissed && query.show_exported !== '1' ? [] : [
      { id: 'failed', status: 'failed', archived: true, old_email: 'failure@example.test' },
    ] } }),
    [failedExportPath]: () => replies.shift(),
    [failedDismissPath]: () => {
      if (++dismissCalls === 1) return { status: 500, data: { error: '历史不可写' } };
      dismissed = true;
      return { data: { hidden: 1 } };
    },
  });
  page.on('download', () => downloads++);
  const button = page.locator('#rebindHistoryExport');
  await page.locator('#rebindHistoryShowExported').check();
  await until(page, '#taskList', 'failure@example.test');
  await page.evaluate(() => {
    const nativeDownload = download;
    download = async (...args) => {
      if (!window.failedDownloadAllowed) throw new Error('下载启动失败');
      await nativeDownload(...args);
    };
  });
  for (const message of ['没有可导出的失败账号（跳过 2 条）', '导出服务离线', '收起凭据无效', '收起凭据无效', '下载启动失败']) {
    await button.click();
    await until(page, '#rebindHistoryExportFeedback', message);
    assert.equal(await button.isDisabled(), false);
    assert.equal(await page.locator('#taskList .task').count(), 1);
    assert.equal(requests.some(r => r.path === failedDismissPath), false);
    assert.equal(downloads, 0);
  }
  await page.evaluate(() => { window.failedDownloadAllowed = true; });
  const downloadEvent = page.waitForEvent('download');
  await button.click();
  await downloadEvent;
  await until(page, '#submissionToastMessage', '文件已开始下载，收起失败，可重试。历史不可写');
  assert.equal(await page.locator('#taskList .task').count(), 1);
  assert.equal(await button.textContent(), '重试收起');
  await button.click();
  await until(page, '#submissionToastMessage', '已收起 1 条失败记录');
  await page.locator('#rebindHistoryShowExported').uncheck();
  await until(page, '#taskList', '还没有任务');
  assert.deepEqual(requests.filter(r => r.path === failedExportPath).map(r => r.body),
    Array(6).fill({ kind: 'rebind', q: '', include_exported: true }));
  assert.deepEqual(requests.filter(r => r.path === failedDismissPath).map(r => r.body),
    Array(2).fill({ export_id: failedFile.export_id }));
  assert.equal(downloads, 1);
  assert.equal(await button.textContent(), '导出失败账号');
});

test('late failed export dismissal refreshes only current history after changing the search and visibility', async t => {
  const stale = deferred(), dismissal = deferred();
  const currentHistory = q => ({ data: { tasks: [{ id: 'current', status: 'failed', old_email: q }], page: 1, pages: 1, total: 1 } });
  const { page, requests } = await open(t, {
    '/api/tasks': (_, query) => query.q === 'old@example.test' ? stale.promise : currentHistory(query.q),
    [failedExportPath]: () => ({ data: failedFile }),
    [failedDismissPath]: () => dismissal.promise,
  });
  const oldRequest = page.waitForRequest(request => new URL(request.url()).searchParams.get('q') === 'old@example.test');
  await page.locator('#rebindHistorySearch').fill('old@example.test');
  await oldRequest;
  const startedDismissal = page.waitForRequest(request => request.url().endsWith(failedDismissPath));
  await page.locator('#rebindHistoryExport').click();
  await startedDismissal;
  await page.locator('#rebindHistorySearch').fill('new@example.test');
  await page.locator('#rebindHistoryShowExported').check();
  await until(page, '#taskList', 'new@example.test');
  await page.locator('.tab[data-tab="logout"]').click();
  stale.resolve(currentHistory('stale@example.test'));
  dismissal.resolve({ data: { hidden: 1 } });
  await until(page, '#rebindHistoryExportFeedback', '已收起 1 条失败记录');
  assert.equal(await page.locator('#submissionToast').isVisible(), false);
  await page.locator('.tab[data-tab="rebind"]').click();
  await until(page, '#taskList', 'new@example.test');
  assert.deepEqual(requests.filter(r => r.path === failedExportPath).at(-1).body,
    { kind: 'rebind', q: 'old@example.test', include_exported: false });
  assert.deepEqual(requests.filter(r => r.path === '/api/tasks').at(-1).query,
    { page: '1', page_size: '20', q: 'new@example.test', status: '', show_exported: '1' });
});

for (const kind of ['rebind', 'rotate', 'cockpit', 'logout']) {
  test(`${kind} interrupted and archived history has safe actions`, async t => {
    const path = kind === 'rebind' ? '/api/tasks' : `/api/${kind}/tasks`;
    const listId = kind === 'rebind' ? 'taskList' : kind + 'TaskList';
    const { page, requests } = await open(t, {
      [path]: () => ({ data: { tasks: [
        { id: 'interrupted', status: 'interrupted', archived: true, can_retry: false, email: 'interrupted@example.test' },
        { id: 'archived-failed', status: 'failed', archived: true, can_retry: false, email: 'failed@example.test' },
        { id: 'no-result', status: 'success', archived: true, has_credentials: false, has_result: false, has_secret: false },
      ], total: 3, page: 1, pages: 1, stats: { total: 3, interrupted: 1, failed: 1, success: 1 } } }),
    });
    if (kind !== 'rebind') await page.locator(`.tab[data-tab="${kind}"]`).click();
    await until(page, '#' + listId, '上次运行已中断');
    assert.equal(await page.locator(`#${listId} [data-id="interrupted"] .badge`).textContent(), '待确认');
    assert.equal(await page.locator(`#${listId} button`).count(), 0);
    await until(page, '#' + listId, '历史记录未保留重试凭据');
    assert.equal(requests.some(r => r.path.endsWith('/retry') || r.path === '/api/task/credentials'), false);
  });
}

test('cleanup cancellation makes no mutation and confirmation sends only preview IDs', async t => {
  let cleaned = false;
  const { page, requests } = await open(t, {
    '/api/logout/tasks': (_, query) => ({ data: {
      tasks: [{ id: 'still-active', status: 'running', email: 'active@example.test' }],
      page: cleaned ? 1 : Number(query.page), pages: 2, total: cleaned ? 1 : 25,
    } }),
    '/api/history/cleanup-preview': () => ({ data: { ids: ['done-before-preview'], count: 1, total: 1, limit: 500 } }),
    '/api/history/cleanup': body => { assert.deepEqual(body, { kind: 'logout', ids: ['done-before-preview'] }); cleaned = true; return { data: { deleted: 1, protected: 0 } }; },
  });
  await page.locator('.tab[data-tab="logout"]').click();
  await until(page, '#logoutHistoryPage', '共 25 条');
  await page.locator('#logoutHistorySearch').fill('done');
  await page.waitForFunction(() => taskHistory.logout.q === 'done');
  await page.waitForTimeout(400);
  await page.locator('#logoutHistoryStatus').selectOption('success');
  await page.waitForTimeout(50);
  await page.locator('#logoutHistoryNext').click();
  await until(page, '#logoutHistoryPage', '第 2 /');
  page.once('dialog', async dialog => {
    assert.match(dialog.message(), /将删除 1 条历史/);
    assert.match(dialog.message(), /不影响活动任务、待确认任务与已下载文件/);
    await dialog.dismiss();
  });
  await page.locator('#logoutHistoryCleanup').click();
  await until(page, '#logoutHistoryFeedback', '已取消清理');
  assert.equal(requests.some(r => r.path === '/api/history/cleanup'), false);
  assert.deepEqual(requests.find(r => r.path === '/api/history/cleanup-preview').query,
    { kind: 'logout', q: 'done', status: 'success' });
  page.once('dialog', dialog => dialog.accept());
  await page.locator('#logoutHistoryCleanup').click();
  await until(page, '#logoutHistoryFeedback', '已清理 1 条');
  await until(page, '#logoutHistoryPage', '第 1 /');
  assert.equal(requests.filter(r => r.path === '/api/logout/tasks').at(-1).query.page, '2');
  assert.equal(await page.locator('#logoutHistorySearch').inputValue(), 'done');
  assert.equal(await page.locator('#logoutHistoryStatus').inputValue(), 'success');
  await until(page, '#logoutTaskList', 'active@example.test');
});

test('empty or failed cleanup retains current history filters and page', async t => {
  let fail = false;
  let mutate = false;
  const { page, requests } = await open(t, {
    '/api/tasks': (_, query) => ({ data: { tasks: [], page: Number(query.page), total: 30, pages: 2 } }),
    '/api/history/cleanup-preview': () => mutate ? { data: { ids: ['done'], count: 1, total: 1 } } : fail
      ? { status: 500, data: { error: '历史存储只读' } }
      : { data: { ids: [], count: 0, total: 0, limit: 500 } },
    '/api/history/cleanup': () => ({ status: 500, data: { error: '清理写入失败' } }),
  });
  await until(page, '#rebindHistoryPage', '共 30 条');
  await page.locator('#rebindHistoryNext').click();
  await until(page, '#rebindHistoryPage', '第 2 /');
  await page.locator('#rebindHistoryCleanup').click();
  await until(page, '#rebindHistoryFeedback', '没有可清理');
  fail = true;
  await page.locator('#rebindHistoryCleanup').click();
  await until(page, '#rebindHistoryFeedback', '历史存储只读');
  await until(page, '#rebindHistoryPage', '第 2 /');
  assert.equal(requests.some(r => r.path === '/api/history/cleanup'), false);
  mutate = true;
  const reads = requests.filter(r => r.path === '/api/tasks').length;
  page.once('dialog', dialog => dialog.accept());
  await page.locator('#rebindHistoryCleanup').click();
  await until(page, '#rebindHistoryFeedback', '清理写入失败');
  await until(page, '#rebindHistoryPage', '第 2 /');
  assert.equal(requests.filter(r => r.path === '/api/tasks').length, reads);
  assert.equal(await page.locator('#rebindHistoryCleanup').isDisabled(), false);
});

test('single account submission feedback is centered without moving focus', async t => {
  const { page, requests } = await open(t, {
    '/api/rotate/submit': () => ({ data: { task_id: 'created-task' } }),
  });
  await page.locator('.tab[data-tab="rotate"]').click();
  await page.locator('#r_email').fill('demo@example.test');
  await page.locator('#r_password').fill('private-fixture-password');
  await page.locator('#r_totp').fill('PRIVATE-FIXTURE-KEY');
  await page.locator('#rSubmitBtn').click();
  await until(page, '#submissionToastMessage', '已提交');
  const position = await page.locator('#submissionToast').evaluate(el => {
    const rect = el.getBoundingClientRect();
    return { x: rect.x + rect.width / 2, y: rect.y + rect.height / 2, width: innerWidth, height: innerHeight };
  });
  assert.ok(Math.abs(position.x - position.width / 2) < 1);
  assert.ok(Math.abs(position.y - position.height / 2) < 1);
  assert.doesNotMatch(await page.locator('#submissionToast').textContent(), /private-fixture-password|PRIVATE-FIXTURE-KEY/);
  assert.equal(requests.filter(r => r.path === '/api/rotate/submit').length, 1);
  await page.locator('#r_email').focus();
  await page.evaluate(() => feedback('rFeedback', '已提交另一个任务', 'ok'));
  assert.equal(await page.locator('#r_email').evaluate(el => el === document.activeElement), true);
  await page.waitForTimeout(3300);
  assert.equal(await page.locator('#submissionToast').isVisible(), false);
});

test('a newer centered failure survives the previous success timer and closes manually', async t => {
  const { page } = await open(t);
  await page.evaluate(() => feedback('feedback', '旧的成功提示', 'ok'));
  await page.waitForTimeout(1900);
  await page.evaluate(() => feedback('feedback', '新的提交失败提示', 'error'));
  await page.waitForTimeout(1500);
  await until(page, '#submissionToastMessage', '新的提交失败提示');
  assert.equal(await page.locator('#submissionToast').isVisible(), true);
  await page.locator('#submissionToastClose').click();
  assert.equal(await page.locator('#submissionToast').isVisible(), false);
  await page.evaluate(() => feedback('feedback', '下一条成功提示', 'ok'));
  await upload(page, 'fileInput', 'old@example.test----password----KEY----new@example.test');
  await page.locator('#batchDialog').waitFor({ state: 'visible' });
  assert.equal(await page.locator('#batchDialog').isVisible(), true);
  assert.equal(await page.locator('#submissionToast').isVisible(), false);
});
