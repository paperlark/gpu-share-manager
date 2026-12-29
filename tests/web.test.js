// 运行原页面的事件处理函数。测试仅替换浏览器控件和网络请求，不访问真实目录。
const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const html = fs.readFileSync(path.join(__dirname, '../app/web/index.html'), 'utf8');
const script = html.split('<script>')[1].split('</script>')[0];
const A = 'gpu-lease-aaaaaaaaaaaaaaaa', B = 'gpu-lease-bbbbbbbbbbbbbbbb';
const scan = unit => ({
  summary: { unit, token: 'all-' + unit, disks: {
    Home: { path: '/work/' + unit, name: '主目录', token: 'one-' + unit, status: 'present' }
  } },
  page: { unit, rows: [] }
});

function page() {
  const nodes = new Map(), requests = [], prompts = [];
  function el(id) {
    if (!nodes.has(id)) nodes.set(id, {
      value: '', dataset: {}, style: {}, classList: { toggle() {}, add() {}, remove() {} },
      querySelectorAll: () => []
    });
    return nodes.get(id);
  }
  const ui = vm.createContext({
    document: { getElementById: el, documentElement: el('root'), querySelectorAll: () => [] },
    localStorage: { getItem: () => null },
    confirm: msg => { prompts.push(msg); return true; },
    setTimeout() {}, clearTimeout() {}, setInterval() {}, clearInterval() {}
  });
  vm.runInContext(script.slice(0, script.indexOf('(async function boot()')), ui);
  const state = vm.runInContext('S', ui);
  state.tab = 'files';
  state.state = {
    rows: [A, B].map(unit => ({ unit, who: unit === A ? '甲' : '乙', state: '已停止', host_label: 'lab' })),
    hosts: ['one', 'two'].map(id => ({ id, label: id }))
  };
  ui.api = async (method, url, body) => {
    requests.push({ url, ...body });
    return url.endsWith('/scan') ? scan(body.unit) : {};
  };
  ui.renderFiles();
  const select = unit => {
    el('fUnitSel').value = unit;
    el('fUnitSel').onchange();
  };
  return { ui, state, el, select, requests, prompts };
}

test('切换授权后清空预览，过期的整盘和单目录操作均无效', async () => {
  const { ui, state, el, select, requests, prompts } = page();
  await el('btnScanFiles').onclick();
  assert.equal(state.fileSummary.unit, A);
  select(B);
  assert.equal(state.fileSummary, null);
  assert.doesNotMatch(el('content').innerHTML, /purgeFiles\(/);
  await ui.purgeFiles(A, 'all-' + A, '');
  await ui.purgeFiles(A, 'one-' + A, 'Home');
  assert.equal(prompts.length, 0);
  assert.equal(requests.length, 1);
  await el('btnScanFiles').onclick();
  await ui.purgeFiles(B, 'one-' + B, 'Home');
  assert.match(prompts[0], /乙/);
  assert.ok(prompts[0].includes(B));
  assert.deepEqual(requests.filter(x => x.url.endsWith('/purge')), [
    { url: '/api/files/purge', unit: B, token: 'one-' + B, disk: 'Home' }
  ]);
});

test('旧扫描返回时不得覆盖较新的授权，即使切回原授权', async () => {
  const { ui, state, el, select } = page();
  let finish;
  const api = ui.api;
  ui.api = () => new Promise(resolve => { finish = resolve; });
  const old = el('btnScanFiles').onclick();
  select(B);
  select(A);
  ui.api = api;
  await el('btnScanFiles').onclick();
  const fresh = state.fileSummary;
  finish(scan(A));
  await old;
  assert.equal(state.fileSummary, fresh);
});

test('旧分页结果不能恢复已切走的文件清单', async () => {
  const { ui, state, el, select } = page();
  await el('btnScanFiles').onclick();
  let finish;
  ui.api = () => new Promise(resolve => { finish = resolve; });
  const old = ui.loadFilePage(1);
  select(B);
  finish({ unit: A, rows: [] });
  await old;
  assert.equal(state.filePage, null);
});

test('切换监控目标后，先发后到的采样不得覆盖新主机', async () => {
  const { ui, state, el } = page();
  state.tab = 'monitor';
  ui.renderMonitor();
  const replies = {};
  ui.api = (_, url, body) => new Promise(resolve => {
    replies[body.target] = () => resolve({ target: body.target, live: [] });
  });
  const first = ui.pollMonitor();
  el('mSource').value = 'host:two';
  el('mSource').onchange();
  replies.two();
  await new Promise(resolve => setImmediate(resolve));
  replies.one();
  await first;
  assert.equal(state.monSource, 'host:two');
  assert.equal(state.monData.target, 'two');
});

test('主机卡池使用实际探测到的设备编号', () => {
  const { ui, el } = page();
  ui.renderHostGpuPool(2, [3], [{ index: 1 }, { index: 3 }]);
  const pool = el('hEnabledGpus').innerHTML;
  assert.doesNotMatch(pool, /value="0"/);
  assert.doesNotMatch(pool, /value="1" checked/);
  assert.match(pool, /value="3" checked/);
});
