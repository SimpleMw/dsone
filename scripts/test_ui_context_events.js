/*
 * 上下文压缩提示条（实时 SSE + 历史回放）纯函数回归。
 *
 *     node scripts/test_ui_context_events.js
 *
 * 不启浏览器/服务：把 static/app.js 里这段函数抽进 vm，用最小 DOM stub 驱动，
 * 验证「未压缩不显示 / 显示发生时间 / 多事件按序渲染 / 同一 key 不重复」。
 */
'use strict';
const fs = require('fs');
const vm = require('vm');
const path = require('path');

const ROOT = path.resolve(__dirname, '..');
const src = fs.readFileSync(path.join(ROOT, 'static', 'app.js'), 'utf8');
let PASS = 0, FAIL = 0;
function check(name, cond, extra) {
  if (cond) PASS += 1;
  else { FAIL += 1; console.log('  FAIL ' + name + (extra ? ' ' + extra : '')); }
}
function slice(startMark, endMark) {
  const s = src.indexOf(startMark);
  const e = src.indexOf(endMark, s);
  if (s < 0 || e < 0) throw new Error('抽取失败: ' + startMark);
  return src.slice(s, e);
}

// ---- 最小 DOM ----
function makeNode(tag) {
  const n = {
    tagName: tag, className: '', textContent: '', title: '', dataset: {},
    children: [],
    get firstChild() { return this.children[0] || null; },
    insertBefore(node, anchor) {
      const i = anchor ? this.children.indexOf(anchor) : -1;
      if (i < 0) this.children.push(node); else this.children.splice(i, 0, node);
    },
  };
  n.classList = { contains: (c) => String(n.className).split(/\s+/).indexOf(c) >= 0 };
  return n;
}
const sandbox = { document: { createElement: (tag) => makeNode(tag) }, console };
vm.createContext(sandbox);
vm.runInContext(slice('function el(tag, cls, text)', 'function newId()'), sandbox);
vm.runInContext(slice('function contextEventList(info)', '// ===================== 助手消息'), sandbox);
const { el, contextEventList, buildContextChip, renderContextChips } = sandbox;

const EV1 = { key: 'k1', time: '2026-11-19T16:52:03', kind: 'truncate',
  strategy: 'truncate', dropped_turns: 3, head_kept: 2,
  history_tokens: 9000, managed_tokens: 4000, note: '固定前缀 + 尾部窗口' };
const EV2 = { key: 'k2', time: '2026-11-19T16:52:05', kind: 'summary',
  strategy: 'summary', compressed_turns: 8, summary_tokens: 120, segments: 2 };

console.log('[1] 未压缩不打扰');
check('passthrough 返回 null', buildContextChip({ strategy: 'passthrough', dropped_turns: 0 }) === null);
check('空对象返回 null', buildContextChip({}) === null);
check('null 返回 null', buildContextChip(null) === null);
const idle = makeNode('div');
renderContextChips(idle, { type: 'context', strategy: 'passthrough', dropped_turns: 0 });
check('未压缩不插 DOM', idle.children.length === 0);

console.log('[2] 实时 SSE（context_event）与回放一致');
const sse = { type: 'context', strategy: 'truncate', context_event: EV1 };
const live = makeNode('div');
renderContextChips(live, sse);
check('实时插入一条提示条', live.children.length === 1, String(live.children.length));
const chip = live.children[0];
check('提示条带发生时间', chip.textContent.indexOf('11-19 16:52:03') >= 0, chip.textContent);
check('提示条带压缩详情', chip.textContent.indexOf('丢弃中间 3 条') >= 0, chip.textContent);
check('提示条带头部锚', chip.textContent.indexOf('头部锚 2 条') >= 0);
check('title 带完整时间', chip.title.indexOf('发生时间：2026-11-19T16:52:03') >= 0);
check('title 带 token 变化', chip.title.indexOf('9000 token') >= 0);
check('data-ctx-key 与落盘 key 一致', chip.dataset.ctxKey === 'k1');
check('class 正确', chip.classList.contains('ctx-event-chip'));

console.log('[3] 历史回放（context_events 优先）');
const trace = { context: EV2, context_events: [EV1, EV2] };
check('回放优先累加列表', contextEventList(trace).length === 2);
check('旧数据单值回退', contextEventList({ context: EV2 })[0] === EV2);
check('SSE 标准事件回退', contextEventList(sse)[0] === EV1);
const replay = makeNode('div');
renderContextChips(replay, trace);
check('两条事件都渲染', replay.children.length === 2, String(replay.children.length));
check('按发生顺序排列', replay.children[0].dataset.ctxKey === 'k1'
  && replay.children[1].dataset.ctxKey === 'k2');
check('第二条是摘要文案', replay.children[1].textContent.indexOf('8 条 → 1 条摘要') >= 0);
renderContextChips(replay, trace);
check('重复渲染不刷屏', replay.children.length === 2, String(replay.children.length));

console.log('[4] 插到气泡上方 / 子任务编号');
const row = makeNode('div');
const other = el('div', 'tool-calls', '工具卡');
const bubble = el('div', 'bubble', '回答');
row.insertBefore(other, null);
row.insertBefore(bubble, null);
renderContextChips(row, { context_event: { ...EV2, task_index: 2 } }, bubble);
check('提示条位于气泡之前', row.children.indexOf(row.children.find(
  (n) => n.classList.contains('ctx-event-chip'))) < row.children.indexOf(bubble));
check('提示条标注子任务', row.children.find((n) => n.classList.contains('ctx-event-chip'))
  .textContent.indexOf('子任务 #2') >= 0);

console.log('[5] 老数据无 key 也能渲染');
const legacy = { time: '2026-11-18T09:10:00', kind: 'guard_truncate', dropped_turns: 7 };
const oldChip = buildContextChip(legacy);
check('老事件生成提示条', !!oldChip);
check('老事件有稳定 key', !!oldChip.dataset.ctxKey && oldChip.dataset.ctxKey.indexOf('guard_truncate') >= 0);
check('老事件文案含窗口保护', oldChip.textContent.indexOf('窗口保护') >= 0);

console.log('[6] 子任务事件路由 / 样式');
const taskTypes = slice('const TASK_EVENT_TYPES = new Set([', ']);');
check('TASK_EVENT_TYPES 含 context', /"context"/.test(taskTypes));
const css = fs.readFileSync(path.join(ROOT, 'static', 'styles.css'), 'utf8');
check('样式表含 .ctx-event-chip', css.indexOf('.ctx-event-chip') >= 0);

console.log('\n结果：' + PASS + ' 通过 / ' + FAIL + ' 失败');
process.exit(FAIL ? 1 : 0);
