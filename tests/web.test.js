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
      querySelector: () => null, querySelectorAll: () => []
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
  const api = ui.api;
  const state = vm.runInContext('S', ui);
  state.tab = 'files';
  state.state = {
    rows: [A, B].map(unit => ({ unit, who: unit === A ? '甲' : '乙', state: '已停止', host_label: 'lab' })),
    hosts: ['one', 'two'].map(id => ({ id, label: id }))
  };
  ui.api = async (method, url, body) => {
    requests.push({ url, ...body });
    if (url === '/api/hosts/save') return {state: state.state, id: body.host.id};
    if (url === '/api/leases/adjust') return {state: state.state};
    return url.endsWith('/scan') ? scan(body.unit) : {};
  };
  ui.renderFiles();
  const select = unit => {
    el('fUnitSel').value = unit;
    el('fUnitSel').onchange();
  };
  return { ui, state, el, select, requests, prompts, api };
}

test('仅对产生 ETag 的状态快照发起条件请求，304 复用对象且不读取响应体', async () => {
  const { ui, state, api } = page();
  const tags = [], tag = '"snapshot-1"';
  let reads = 0;
  state.state = null;
  ui.fetch = async (url, opts) => {
    assert.equal(url, '/api/state');
    tags.push(opts.headers['If-None-Match']);
    const unchanged = tags.length === 2;
    return {
      ok: !unchanged, status: unchanged ? 304 : 200,
      headers: { get: key => key.toLowerCase() === 'etag' ? tag : null },
      json: async () => ({ version: ++reads })
    };
  };
  const first = state.state = await api('GET', '/api/state');
  assert.equal(await api('GET', '/api/state'), first);
  assert.equal(reads, 1);
  state.state = { ...first };
  assert.equal((await api('GET', '/api/state')).version, 2);
  assert.deepEqual(tags, [undefined, tag, undefined]);
});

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

test('长列表局部更新不替换其他组，点击子元素后能切换授权并清空文件预览', () => {
  const { ui, state, el } = page();
  const list = el('leaseList');
  const rows = state.state.rows = Array.from({length: 80}, (_, i) => ({
    unit: 'gpu-lease-' + String(i).padStart(16, '0'), who: '用户' + i, state: '已停止'
  }));
  ui.renderSidebar();
  assert.equal((list.innerHTML.match(/class="lease-item /g) || []).length, rows.length);
  const groups = list.innerHTML.match(/class="lease-group"/g);
  assert.ok(groups.length > 1);
  const writes = [];
  list.children = groups.map((_, i) => ({set outerHTML(value) { writes.push([i,value]); }}));
  ui.renderSidebar();
  assert.equal(writes.length, 0);
  rows[0].who = '<新姓名>';
  ui.renderSidebar();
  assert.equal(writes.length, 1);
  assert.equal(writes[0][0], 0);
  assert.match(writes[0][1], /&lt;新姓名&gt;/);
  state.fileSummary = { unit: rows[0].unit };
  const unit = rows[1].unit;
  list.onclick({target: {closest: () => ({dataset:{unit}})}});
  assert.equal(state.selectedUnit, unit);
  assert.equal(state.tab, 'detail');
  assert.equal(state.fileSummary, null);
  el('searchInput').oninput({target:{value:'不存在的名称'}});
  assert.match(list.innerHTML, /暂无授权记录/);
  el('searchInput').oninput({target:{value:'用户79'}});
  assert.match(list.innerHTML, /用户79/);
  assert.doesNotMatch(list.innerHTML, /用户78/);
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

test('刚打开监控就显示后台曲线，实时请求失败后仍保留', async () => {
  const { ui, state, el } = page();
  let fail;
  const history = [10, 40].map(t => ({ t, gpus: [{ i: 3, u: t }] }));
  ui.api = async (_, url) => {
    if (url.endsWith('/history')) return { history };
    if (url.endsWith('/live')) return new Promise((_, reject) => { fail = reject; });
    return new Promise(() => {});
  };
  ui.switchTab('monitor');
  await new Promise(resolve => setImmediate(resolve));
  assert.match(el('gpuTrend').innerHTML, /<polyline/);
  assert.doesNotMatch(el('content').innerHTML, /实时状态/);
  fail(new Error('offline'));
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(state.monPending, null);
  assert.match(el('gpuTrend').innerHTML, /<polyline/);
});

test('迟到的历史预览不能覆盖已刷新的实时数据', async () => {
  const { ui, state } = page();
  state.tab = 'monitor';
  ui.renderMonitor();
  let finish;
  const fresh = { target: 'one', live_time: 42, history: [] };
  ui.api = (_, url) => url.endsWith('/history')
    ? new Promise(resolve => { finish = resolve; }) : Promise.resolve(fresh);
  await ui.pollMonitor(true);
  finish({ history: [{ t: 1, gpus: [] }] });
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(state.monData, fresh);
});

test('缺采可折叠或按原比例展示，悬停只对照两端的真实读数', () => {
  const { ui, state } = page();
  const rows = [[0,0,0],[60,97,48.5],[960,0,0],[990,78,39]].map(([t,u,avg]) => ({
    t: 1700000000+t, gap: t===960, gpus:[{i:0, u, avg, m:8888, mt:24564}]
  }));
  const chart = ui.buildTrendSvg(rows,1045);
  assert.equal(chart.match(/<polyline/g).length, 6);
  assert.doesNotMatch(chart, /<polygon/);
  const {x,folded} = ui.trendLayout(rows,1045);
  assert.equal(folded,1);
  assert.ok(x(rows[2])-x(rows[1])<=74);
  assert.match(chart,/已折叠 1 段缺采/);
  const gap = ui.trendHit(rows,1045,(x(rows[2])+x(rows[1]))/2);
  assert.match(gap.html, /无采样/);
  assert.match(gap.html, /15分/);
  assert.match(gap.html, /97% → 0%/);
  assert.doesNotMatch(gap.marker, /circle/);
  assert.match(ui.trendHit(rows,1045,x(rows[1])).html,/48.5%/);
  state.monFold = false;
  assert.equal(ui.trendLayout(rows,1045).x(rows[1]),103);
  assert.match(ui.trendHit(rows,1045,543).html,/无采样/);
  const peak = ui.trendHit(rows,1045,103);
  assert.match(peak.html, /97%/);
  assert.match(peak.html, /48.5%/);
  assert.match(peak.html, /36.2%/);
  assert.match(ui.trendHit(rows,1045,1033).html, /39%/);
});

test('隐藏的 GPU 不出现在折线或悬停详情里，单点也可查看', () => {
  const { ui, state } = page();
  const sample = { t: 1700000000, gpus: [{ i:1, u:98 }, { i:3, u:52 }] };
  state.monHidden.add(1);
  const chart = ui.buildTrendSvg([sample]);
  assert.match(chart, /circle/);
  const hit = ui.trendHit([sample],820,400);
  assert.match(hit.html, /GPU 3/);
  assert.doesNotMatch(hit.html, /GPU 1/);
  assert.match(hit.html, /52%/);
});

test('两张趋势图和悬停共用一次布局，卡序变化与单卡缺采不串线', () => {
  const { ui, state, el } = page();
  const a = {i:3, u:65, m:2048, mt:8192}, b = {i:11, u:29, m:3072, mt:24576};
  const rows = [[a,b], [b], [b,a]].map((gpus, i) => ({ t:1700000000+i*30, gpus }));
  const root = el('gpuTrend');
  root.clientWidth = 900;
  let calls = 0, layout;
  const original = ui.trendLayout;
  ui.trendLayout = (...args) => { calls++; return layout = original(...args); };
  state.monData = { history:rows, hours:[] };
  ui.bindTrend(rows);
  assert.equal(calls, 1);
  assert.equal(root.innerHTML.match(/class="trend-marker"/g).length, 2);
  assert.equal(root.innerHTML.match(/<polyline/g).length, 3);
  assert.equal(root.innerHTML.match(/<circle/g).length, 6);
  const hit = i => ui.trendHit(rows, 900, layout.x(rows[i]), layout);
  assert.doesNotMatch(hit(1).html, /GPU 3/);
  assert.match(hit(1).html, /GPU 11.*29%/);
  state.monHidden.add(11);
  assert.match(hit(2).html, /GPU 3.*65%/);
  assert.match(hit(2).memMarker, /cy="104\.5"/);
  assert.doesNotMatch(hit(2).html, /GPU 11/);
  assert.equal(calls, 1);
});

test('热力图仅重绘有变化的日期和小时，清空后可重新加载', () => {
  const { ui, el } = page();
  const stamp = ui.fmtTime(Date.now()/1000).slice(0,13);
  const hours = [{stamp, gpus:[{i:2, n:1, total:50, peak:50, idle:0, mem:4096}]}];
  const root = el('gpuHours'), changed = [], table = [];
  root.children = [{},{}];
  root.querySelectorAll = () => Array.from({length:7}, (_, i) => ({
    set innerHTML(value) { changed.push([i, value]); }
  }));
  const readout = { textContent:'旧读数' };
  root.querySelector = sel => sel === '.hour-readout' ? readout :
    {rows:[{set outerHTML(value) { table.push(value); }}]};
  ui.hourReport(hours, root);
  assert.match(root.innerHTML, /平均 50\.0%/);
  ui.hourReport(hours, root);
  assert.equal(changed.length + table.length, 0);
  assert.match(readout.textContent, /移动鼠标/);
  hours[0].gpus[0].total = 25;
  ui.hourReport(hours, root);
  assert.equal(changed.length, 1);
  assert.equal(changed[0][0], 6);
  assert.match(changed[0][1], /平均 25\.0%/);
  assert.equal(table.length, 1);
  assert.match(table[0], /25\.0%/);
  ui.hourReport([], root);
  assert.equal(root.innerHTML, '');
  ui.hourReport(hours, root);
  assert.match(root.innerHTML, /平均 25\.0%/);
});

test('手动切换时间范围只读历史，保留当次实时状态', async () => {
  const { ui, state, el, requests } = page();
  state.tab = 'monitor';
  ui.renderMonitor();
  state.monData = {live_time: 123, history: []};
  ui.renderMonitor();
  el('mRange').value = '86400';
  await el('mRange').onchange();
  assert.equal(requests.length, 1);
  assert.equal(requests[0].url, '/api/monitor/history');
  assert.equal(requests[0].window_sec, 86400);
  assert.equal(state.monData.live_time, 123);
});

test('30 天热力图按卡样本加权统计，未采样小时和隐藏的卡不参与', () => {
  const { ui, state } = page();
  const stamp = ui.fmtTime(Date.now()/1000).slice(0,13);
  const hours = [{stamp,gpus:[{i:0,n:1,total:0,peak:0,mem:400,idle:1},
    {i:1,n:3,total:200,peak:99,mem:8192,idle:0}]}];
  state.monWindow = 2592000;
  const report = ui.hourReport(hours);
  assert.equal(report.match(/data-info=/g).length, 720);
  assert.match(report,/平均 50.0%　峰值 99%　空闲 25.0%　单卡最高显存 8.0 GiB/);
  assert.equal(report.match(/无采样"/g).length,719);
  state.monWindow = 604800;
  state.monHidden.add(0);
  const week = ui.hourReport(hours);
  assert.equal(week.match(/data-info=/g).length,168);
  assert.match(week,/平均 66.7%　峰值 99%　空闲 0.0%/);
  hours[0].gpus[1].mem = 9216;
  assert.match(ui.hourReport(hours), /单卡最高显存 9\.0 GiB/);
  hours[0].gpus[1].peak = 94;
  assert.match(ui.hourReport(hours), /峰值 94%/);
  hours[0].gpus[1].idle = 1;
  assert.match(ui.hourReport(hours), /空闲 33\.3%/);
  const rows = [{t:1700000000, gpus:[{i:1,u:42,m:9216,mt:24576,tp:61,pw:134}]}];
  const tip = ui.trendHit(rows,960,300).html;
  assert.match(tip,/9\.0 GiB/);
  assert.doesNotMatch(tip,/°C|134 W/);
});

test('监控页面保留左侧栏，算力与显存分卡独立绘图，多卡默认隐藏瞬时细线且进程带运行时间', () => {
  const { ui, state, el } = page();
  assert.doesNotMatch(html, /\.layout:has\(#mSource\)\s*\.sidebar\s*\{\s*display\s*:\s*none/);
  const rows = [
    { t: 1700000000, gpus: [{ i: 0, u: 62, avg: 41.2, m: 12288, mt: 24576, tp: 55, pw: 210 }] },
    { t: 1700000030, gpus: [{ i: 0, u: 74, avg: 44.5, m: 12288, mt: 24576, tp: 58, pw: 230 }] }
  ];
  const chart = ui.buildTrendSvg(rows, 820);
  assert.match(chart, /data-chart="util"/);
  assert.match(chart, /data-chart="mem"/);
  assert.match(chart, /<linearGradient/);
  assert.match(chart, /<path d="M/);
  const utilTip = ui.trendHit(rows, 820, 43, undefined, 'util').html;
  const memTip = ui.trendHit(rows, 820, 43, undefined, 'mem').html;
  assert.match(utilTip, /62%.*算力/);
  assert.match(memTip, /12\.0 GiB.*50\.0%/);
  assert.doesNotMatch(utilTip, /°C|210 W/);
  const fourGpus = [0, 30].map(dt => ({
    t: 1700000000 + dt,
    gpus: [0, 1, 2, 3].map(i => ({ i, u: 90, avg: 40, m: 8192, mt: 24576 }))
  }));
  const cleanMulti = ui.buildTrendSvg(fourGpus, 820);
  assert.equal(cleanMulti.match(/<polyline/g).length, 8);
  assert.doesNotMatch(cleanMulti, /<path d="M/);
  assert.match(cleanMulti, /已隐藏/);
  state.tab = 'monitor';
  ui.renderMonitor();
  state.monData = { live_time: 1700005000, live: [], history: [], procs: [{ gpu: 0, pid: '123', user: 'alice', name: 'python', mem: 10240, start_time: 1700001400, elapsed: 3600 }] };
  ui.renderMonitor();
  assert.match(el('content').innerHTML, /启动 · 已运行 1时/);
});

test('主机卡池使用实际探测到的设备编号', () => {
  const { ui, el } = page();
  ui.renderHostGpuPool(2, [3], [{ index: 1 }, { index: 3 }]);
  const pool = el('hEnabledGpus').innerHTML;
  assert.doesNotMatch(pool, /value="0"/);
  assert.doesNotMatch(pool, /value="1" checked/);
  assert.match(pool, /value="3" checked/);
});

test('编辑附加目录显示名时保留原 ID，重新开通仍能选中该目录', async () => {
  const { ui, el, state, requests } = page();
  const row = { dataset: {}, style: {}, querySelector: el };
  ui.document.createElement = () => row;
  el('hExtraList').appendChild = () => {};
  el('.ed-path').dataset.dirBound = '1';
  ui.addExtraDirRow({ id: 'disk7', name: '旧名称', path: '/data' });
  el('.ed-name').value = '实验数据';
  el('.ed-path').value = '/data';
  ui.document.querySelectorAll = sel => sel === '#hExtraList > div' ? [row] : [];
  await el('btnSaveHost').onclick();
  const extras = requests[0].host.extra_dirs;
  assert.equal(extras[0].id, 'disk7');
  assert.equal(extras[0].name, '实验数据');
  state.state = {hosts: [{id: 'lab', enabled_gpus: [0], extra_dirs: extras}]};
  el('gHost').value = 'lab';
  ui.populateHostGrantOptions({extra_dirs: [{id: 'disk7'}]});
  assert.match(el('gExtras').innerHTML, /value="disk7" checked/);
});

test('手动调整显卡数量不会重新勾选保留卡或自动扩大受限卡池', () => {
  const { ui, el } = page();
  const inputs = [{value: '0', checked: false}, {value: '1', checked: true}];
  ui.document.querySelectorAll = sel => sel.endsWith(':checked') ? inputs.filter(i => i.checked) : inputs;
  const change = value => {
    el('hGpuCount').onchange({target: {value}});
    return el('hEnabledGpus').innerHTML;
  };
  const expanded = change('3');
  assert.match(expanded, /value="1" checked/);
  assert.doesNotMatch(expanded, /value="[02]" checked/);
  assert.doesNotMatch(change('1'), /checked/);
  inputs[0].checked = true;
  assert.match(change('3'), /value="2" checked/);
});

test('未接管的主机不显示为空闲，新建授权只选择可用主机', async () => {
  const { ui, state, el } = page();
  state.state.hosts = ['one', 'two'].map(id => ({id, enabled_gpus:[0], available:id === 'two'}));
  ui.renderHosts();
  assert.match(el('content').innerHTML, /未接管/);
  await ui.openGrantModal();
  assert.equal(el('gHost').value, 'two');
  assert.doesNotMatch(el('gHost').innerHTML, /value="one"/);
  state.state.rows[0].target = 'one';
  await ui.openGrantModal(A);
  assert.match(el('toast').textContent, /不可用|未接管/);
});

test('直接恢复跳过表单，始终从原记录读取配置', async () => {
  const {ui, el, state, requests} = grantPage();
  ui.switchTab = () => {};
  ui.api = async (method, url, body) => {
    requests.push({url, ...body});
    return {unit:A, state:state.state};
  };
  await ui.directRestore(A, false, el('restore'));
  assert.deepEqual(requests.at(-1), {url:'/api/leases/grant', target:'one', source:A,
    restore_saved:true, retry_resume:false, wait_live:true});
  assert.notEqual(el('grantModal').style.display, 'flex');
});

test('换码单独确认、保留原主机，取消后不会污染沿用原码和普通开通', async () => {
  const { ui, el, state, requests } = grantPage();
  await ui.openGrantModal(A, null, 'replace');
  assert.equal(el('gHost').disabled, true);
  assert.equal(el('gNetModeField').style.display, 'flex');
  assert.match(el('gReopenNote').textContent, /永久失效/);
  assert.equal(state.grantSource, null);
  assert.equal(state.replaceSource, A);
  ui.confirm = () => false;
  await el('btnSubmitGrant').onclick();
  assert.ok(!requests.some(r => r.url === '/api/leases/grant'));
  await ui.openGrantModal(A);
  assert.equal(state.replaceSource, null);
  assert.equal(state.grantSource, A);
  assert.equal(el('gNetModeField').style.display, 'none');
  await ui.openGrantModal(A, null, 'live');
  assert.equal(el('gUnlimited').disabled, true);
  assert.equal(state.editingLive, true);
  await ui.openGrantModal();
  assert.equal(state.editingLive, false);
  assert.equal(el('gUnlimited').disabled, false);
  assert.equal(state.grantSource, null);
});

function grantPage() {
  const p = page();
  p.state.state.hosts = [{id:'one', enabled_gpus:[0], available:true}];
  Object.assign(p.state.state.rows[0], {target:'one', role:'外借', memory:0, cpu:2, net_mode:'lan', purpose:'训练'});
  p.ui.document.querySelectorAll = sel => sel === '#gGpus input:checked' ? [{value:'0'}] : [];
  return p;
}

test('重新开通恢复原内存和 CPU 配额，新授权不继承上次表单', async () => {
  const {ui, el} = grantPage();
  el('gMem').value = '64';
  el('gCpu').value = '16';
  await ui.openGrantModal(A);
  assert.equal(el('gMem').value, '0');
  assert.equal(el('gCpu').value, '2');
  assert.match(html.split('id="gCpu"')[1].split('</select>')[0], /value="2"/);
  el('gLanPeer').value = '192.168.1.20';
  await ui.openGrantModal();
  assert.equal(el('gMem').value, '24');
  assert.equal(el('gCpu').value, '8');
  assert.equal(el('gLanPeer').value, '');
});

test('有效期拒绝截断小数和混合文本，只有明确输入 0 才改为不过期', async () => {
  const {ui, el, requests} = grantPage();
  for (const value of ['0.5', '1.9', '60min', '1e3', '', '525601']) {
    ui.prompt = () => value;
    await ui.promptExtend(A, 3);
    el('gMinutes').value = value;
    await el('btnSubmitGrant').onclick();
  }
  assert.equal(requests.length, 0);
  ui.prompt = () => '0';
  await ui.promptExtend(A, 3);
  assert.deepEqual(requests[0], {url:'/api/leases/adjust', unit:A, revision:3, minutes:0, unlimited:true});
});

test('设备和中转测速返回时不覆盖已选择的局域网模式', async () => {
  const {ui, state, el} = grantPage();
  let finish;
  ui.api = (_, url) => url === '/api/easytier' ? new Promise(r => {finish = r;}) : Promise.resolve({});
  const opening = ui.openGrantModal();
  ui.setGrantNetMode('lan');
  finish({});
  await opening;
  assert.equal(state.grantNet, 'lan');
  assert.equal(el('gLanSection').style.display, 'block');
});

test('仅在 Tailscale 模式按当前设备填入建议备注和角色，保留手动修改', async () => {
  const {ui, el} = grantPage();
  const devices = [{ip:'100.64.0.1', is_self:true, suggested_who:'我的电脑'},
                   {ip:'100.64.0.2', is_self:false, suggested_who:'同学'}];
  el('gPeer').value = devices[0].ip;
  ui.api = async () => ({devices});
  await ui.openGrantModal();
  assert.equal(el('gWho').value, '');
  assert.equal(el('gRole').value, '外借');
  ui.setGrantNetMode('tailscale');
  assert.equal(el('gWho').value, '我的电脑');
  assert.equal(el('gRole').value, '自用');
  el('gPeer').value = devices[1].ip;
  el('gPeer').onchange();
  assert.equal(el('gWho').value, '同学');
  el('gWho').value = '手填备注';
  el('gRole').value = '自用';
  ui.setGrantNetMode('lan');
  assert.equal(el('gWho').value, '手填备注');
  assert.equal(el('gRole').value, '自用');
});

test('姓名、用途和设备备注含单引号时仍可打开编辑框', async () => {
  const {ui, state, el} = page();
  state.selectedUnit = A;
  Object.assign(state.state.rows[0], {who:"O'Neil", purpose:"Li's job", can_rename_device:true, device_alias:"Li's PC"});
  ui.renderDetail();
  const input = [];
  ui.prompt = (_, value) => { input.push(value); return input.length === 1 ? value : null; };
  const buttons = el('content').innerHTML.matchAll(/onclick="(promptRename\w+\([^"]+\))"/g);
  for (const [, action] of buttons) await vm.runInContext(action.replaceAll('&#39;', "'"), ui);
  assert.deepEqual(input, ["O'Neil", "Li's job", "Li's PC"]);
});

test('迟到的轮询不会恢复已经撤销的授权或覆盖较新的列表', async () => {
  const {ui, state} = page();
  const original = state.state;
  const updated = {...original, rows:[]};
  let finish;
  ui.api = () => new Promise(r => {finish = r;});
  const pending = ui.refreshState();
  ui.api = async () => ({state:updated});
  await ui.doRevoke(A, true);
  finish(original);
  await pending;
  assert.equal(state.state, updated);
});

test('侧边栏精简为两行卡片且设置弹窗同步自动恢复开关', async () => {
  const { ui, state, el, requests } = page();
  state.state = {
    app_version: '1.1.0',
    github_repo: 'paperlark/gpu-share-manager',
    platform: 'linux',
    data_dir: '/tmp/data',
    settings: { auto_resume: false, autostart_supported: true, autostart: false },
    hosts: [{ id: 'lab', label: 'lab', gpu_model: 'RTX 4090', gpu_count: 2, port: 24090 }],
    rows: [
      { unit: A, who: '甲', purpose: '课程训练', state: '使用中', host_label: 'lab', gpu_model: 'RTX 4090', gpus: '0', role: '外借', created: 1700000000 },
      { unit: B, who: '乙', purpose: '共享使用', state: '已撤销', host_label: 'lab', gpu_model: 'RTX 4090', gpus: '0', role: '外借', created: 1700000000 }
    ]
  };
  ui.renderSidebar();
  const listHtml = el('leaseList').innerHTML;
  assert.equal((listHtml.match(/class="lease-sub"/g) || []).length, 2);
  assert.match(listHtml, /<div class="lease-sub">RTX 4090 · 课程训练<\/div>/);
  assert.doesNotMatch(listHtml, /<div class="lease-sub">[^<]*共享使用/);
  ui.openSettingsModal();
  assert.equal(el('setAutoResume').checked, false);
  assert.equal(el('setAutoStartWrap').style.display, '');
  el('setAutoResume').checked = true;
  await el('setAutoResume').onchange({ target: el('setAutoResume') });
  assert.deepEqual(requests.filter(x => x.url === '/api/settings'), [
    { url: '/api/settings', auto_resume: true }
  ]);
});

test('侧边栏显示已导入连接，无授权记录时自动置顶展开并支持搜索和跳转', () => {
  const { ui, state, el } = page();
  state.state = {
    app_version: '1.1.0',
    github_repo: 'paperlark/gpu-share-manager',
    platform: 'windows',
    data_dir: 'D:\\GPUShareManager\\data',
    settings: { auto_resume: false },
    hosts: [],
    rows: []
  };
  state.borrower = {
    tailscale_ok: true,
    links: [
      { alias: 'gpu-4090_2-2', user: 'zhou', hostname: '10.144.48.1', port: '24483', net_mode: 'easytier', code_short: 'AAF7', et_status: { running: false, label: '待连接（SSH 自动拉起）' } },
      { alias: 'gpu-xmu88', user: 'cx2', hostname: '10.144.178.1', port: '24342', net_mode: 'easytier', code_short: '1C25', et_status: { running: true, mode: 'p2p', label: 'P2P 直连 · 12ms' } }
    ]
  };
  ui.renderSidebar();
  assert.equal(el('brandSub').textContent, '已导入 2 个 GPU 连接');
  assert.match(el('statusRight').textContent, /已导入 2 个连接/);
  assert.equal(el('leaseFilters').style.display, 'none');
  assert.equal(el('leaseList').style.display, 'none');
  assert.equal(el('linkSection').style.display, '');
  assert.match(el('linkList').innerHTML, /gpu-4090_2-2/);
  assert.match(el('linkList').innerHTML, /已就绪/);
  assert.match(el('linkList').innerHTML, /P2P 已连/);
  el('searchInput').oninput({ target: { value: 'xmu88' } });
  assert.match(el('linkList').innerHTML, /gpu-xmu88/);
  assert.doesNotMatch(el('linkList').innerHTML, /gpu-4090_2-2/);
  el('searchInput').oninput({ target: { value: '' } });
  el('linkList').onclick({ target: { closest: () => ({ dataset: { alias: 'gpu-4090_2-2' } }) } });
  assert.equal(state.selectedLink, 'gpu-4090_2-2');
  assert.equal(state.tab, 'borrower');
  assert.match(el('content').innerHTML, /selected-row/);
  // 同时存在授权记录和已导入连接时，两者并存显示
  state.state.rows = [{ unit: A, who: '甲', state: '使用中', host_label: 'lab' }];
  ui.renderSidebar();
  assert.equal(el('leaseFilters').style.display, '');
  assert.equal(el('leaseList').style.display, '');
  assert.equal(el('linkSection').style.display, '');
});

test('左下角有更新胶囊可直接点击弹出更新确认，无需绕进设置', async () => {
  const { ui, state, el, prompts } = page();
  const opened = [];
  ui.window = { open: url => opened.push(url) };
  ui.api = async (_, url) => {
    assert.equal(url, '/api/update');
    return {
      current: '1.1.0', latest: '1.1.1', has_update: true, force: false,
      message: '新版本可用', release_url: 'https://github.com/paperlark/gpu-share-manager/releases/tag/v1.1.1'
    };
  };
  await ui.checkUpdateAction(false);
  assert.equal(el('verTag').textContent, '有更新');
  assert.equal(prompts.length, 0);
  await el('verTag').onclick();
  assert.equal(prompts.length, 1);
  assert.match(prompts[0], /v1\.1\.1/);
  assert.deepEqual(opened, ['https://github.com/paperlark/gpu-share-manager/releases/tag/v1.1.1']);
});
