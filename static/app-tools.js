// ==== app-tools.js (split from app.js, lines 3737-5161) ====
// ===================== 工具调用卡片（Agent 模式） =====================
// 以下 *_In(root, ...) 系列以“容器元素”为渲染目标：
//   - 对话场景 root = 助手气泡的父列（.msg .col）；
//   - 并行子任务场景 root = 分栏列（.task-col）。
// 这样同一套渲染逻辑既能服务父任务，也能服务 run_tasks 拆分出的子任务。
// 注意：「子任务明细」容器现在也嵌在父汇总行的 .col 内，里面同样有
// .bubble / .tool-calls / .reasoning-box / .actions。父级渲染一律只认直接子元素，
// 否则 querySelector 会把工具卡片 / 思考块插进子任务列里。
function directChild(root, cls) {
  if (!root) return null;
  return Array.from(root.children || [])
    .find(e => e.classList && e.classList.contains(cls)) || null;
}
// 执行类工具共用同一套卡片渲染、徽标与「停止」逻辑：run_bash（统一 POSIX
// shell）与 run_code（运行时执行器）返回的结果结构完全相同。
function isExecTool(name) {
  return name === "run_bash" || name === "run_code";
}

// ---- 执行类工具的标题：只显示工具名 ----
// 单一收敛后 shell 由启动期固定，「实际环境 / 是否自动识别」属于内部细节，
// 不再往摘要行塞说明文字。run_code 直接显示本次用的运行时（python / java …），
// 一眼看得出跑的是哪个执行工具；没传 runtime 时回落成 run_code。
function execToolTitle(name, runtime) {
  const n = String(name || "run_bash");
  const r = String(runtime || "").trim();
  if (n === "run_code") return "◇ " + (r || "run_code");
  return "⌸ " + n;
}

// ---- 命令意图标签（读取 / 修改 / 执行）：只是 UI 分类，不影响工具协议 ----
function buildKindBadge(name, kind) {
  const map = {
    read:  ["📖", "读取", "read"],
    write: ["✏️", "修改", "write"],
    exec:  ["▶", "执行", "exec"],
  };
  const n = String(name || "run_bash");
  // run_code 的标题已显示运行时名（python / java），不再重复挂「代码」标签。
  if (n === "run_code") return null;
  if (isExecTool(n)) {
    const m = map[kind] || ["⌸", "命令", "other"];
    return el("span", "tool-kind kind-" + m[2], m[0] + " " + m[1]);
  }
  if (n === "websearch") return el("span", "tool-kind kind-read", "🔎 搜索");
  if (n === "webfetch") return el("span", "tool-kind kind-read", "🌐 抓取");
  if (n === "run_tasks") return el("span", "tool-kind kind-exec", "⚡ 拆分");
  if (n.startsWith("mcp__")) return el("span", "tool-kind kind-exec", "🔌 外部");
  if (n === "load_skill") return el("span", "tool-kind kind-read", "📚 技能");
  return null;
}

// ===================== 文件改动红绿 diff 卡片 =====================
// 后端按「整轮 dispatch」做一次前后快照，用独立 SSE 事件 file_diff 下发；
// 它不进模型上下文，纯粹是给人看的。文件内容一律用 textContent 写入，
// 绝不拼 innerHTML（命令输出 / 用户文件都可能含 <script>）。
const DIFF_STATUS = {
  added:    ["A", "新增", "added"],
  modified: ["M", "修改", "modified"],
  deleted:  ["D", "删除", "deleted"],
};
// opaque = 检测到了改动但拿不到正文。原因由后端细分，别再一律说成
// "二进制或超过大小上限"——最常见的其实是扫描预算被大目录吃光。
const DIFF_OPAQUE_TEXT = {
  binary:     "二进制文件，不展示正文（文件确实发生了改动）",
  too_large:  "文件超过 200 KB，不展示正文（文件确实发生了改动）",
  budget:     "本轮扫描文件较多、读盘预算用尽，未取到正文（文件确实发生了改动）",
  read_error: "文件读取失败，不展示正文（文件确实发生了改动）",
  unknown:    "有改动，但未取到文件正文",
};

// ---------- 轻量语法着色（自写正则，无第三方库 / 无 CDN） ----------
// 只做关键字 / 字符串 / 注释 / 数字 / 函数名五类，按行独立 token 化：
// 跨行字符串状态不保留，但 diff 卡片本来就是逐行看的，够用且不会误伤性能。
// 未知后缀一律不着色（宁可朴素，也不要把普通文本涂得花里胡哨）。
const DIFF_COMMENTS = {
  py: "#[^\\n]*", sh: "#[^\\n]*",
  js: "//[^\\n]*|/\\*[\\s\\S]*?\\*/", css: "/\\*[\\s\\S]*?\\*/",
  html: "<!--[\\s\\S]*?-->",
};
const DIFF_KEYWORDS = {
  py: "def|class|return|if|elif|else|for|while|in|not|and|or|is|import|from|as|with|try|except|finally|raise|yield|lambda|pass|break|continue|None|True|False|self|async|await|global|nonlocal|assert|del|print",
  js: "const|let|var|function|return|if|else|for|while|of|in|new|class|extends|this|async|await|try|catch|finally|throw|typeof|instanceof|null|true|false|undefined|import|export|from|default|break|continue|switch|case|do",
  sh: "if|then|else|elif|fi|for|in|do|done|while|case|esac|function|return|local|export|source|echo|cd|set",
  css: "important|inherit|none|auto|flex|grid|solid|absolute|relative",
  json: "true|false|null",
  html: "html|head|body|div|span|script|style|link|meta|title",
};
const DIFF_TOKEN_RES = {};

function diffLang(path) {
  const ext = String(path || "").toLowerCase().split(".").pop();
  if (ext === "py") return "py";
  if (["js", "mjs", "cjs", "jsx", "ts", "tsx"].includes(ext)) return "js";
  if (ext === "json") return "json";
  if (ext === "css") return "css";
  if (["html", "htm", "xml", "svg"].includes(ext)) return "html";
  if (["sh", "bash", "zsh"].includes(ext)) return "sh";
  return "plain";
}

function diffTokenRegex(lang) {
  if (DIFF_TOKEN_RES[lang]) return DIFF_TOKEN_RES[lang];
  const parts = [];
  if (DIFF_COMMENTS[lang]) parts.push("(?<com>" + DIFF_COMMENTS[lang] + ")");
  parts.push("(?<str>\"(?:\\\\.|[^\"\\\\])*\"|'(?:\\\\.|[^'\\\\])*'|`(?:\\\\.|[^`\\\\])*`)");
  parts.push("(?<num>\\b\\d+(?:\\.\\d+)?\\b)");
  if (DIFF_KEYWORDS[lang]) parts.push("(?<kw>\\b(?:" + DIFF_KEYWORDS[lang] + ")\\b)");
  parts.push("(?<fn>[A-Za-z_$][\\w$]*)(?=\\s*\\()");
  const re = new RegExp(parts.join("|"), "g");
  DIFF_TOKEN_RES[lang] = re;
  return re;
}

// 整行先 token 化：返回 [{type, text}]，type=plain 时是普通文本节点。
// 顺序很关键——必须先 token 化再叠 diff 的 <mark>，否则字符串 / 注释会被
// 词级分段从中间切断，高亮就花了。超长行返回 null，调用方退回整行渲染。
const DIFF_WORD_RE = /[\w$]+|\s+|[^\s]/g;
const DIFF_TOKEN_LIMIT = 120;

function diffHighlightTokens(text, lang) {
  if (!text) return [];
  if (text.length > 400) return null;
  if (lang === "plain") {
    const parts = text.match(DIFF_WORD_RE) || [];
    return parts.length <= DIFF_TOKEN_LIMIT
      ? parts.map(t => ({ type: "plain", text: t })) : null;
  }
  const re = diffTokenRegex(lang);
  re.lastIndex = 0;
  const out = [];
  let pos = 0, m;
  while ((m = re.exec(text)) !== null) {
    if (!m[0].length) { re.lastIndex++; continue; }   // 防呆：空匹配不推进
    if (m.index > pos) out.push({ type: "plain", text: text.slice(pos, m.index) });
    const g = m.groups || {};
    out.push({ type: g.com ? "com" : g.str ? "str" : g.num ? "num"
      : g.kw ? "kw" : "fn", text: m[0] });
    pos = m.index + m[0].length;
    if (out.length > DIFF_TOKEN_LIMIT) return null;
  }
  if (pos < text.length) out.push({ type: "plain", text: text.slice(pos) });
  return out.length <= DIFF_TOKEN_LIMIT ? out : null;
}

function appendDiffToken(parent, tok) {
  if (tok.type === "plain") parent.appendChild(document.createTextNode(tok.text));
  else parent.appendChild(el("span", "tok-" + tok.type, tok.text));
}

// 把一段文本按 token 着色后追加到 parent；全程 textContent / createTextNode。
function appendDiffTokens(parent, text, lang) {
  const toks = diffHighlightTokens(text, lang);
  if (!toks) {
    parent.appendChild(document.createTextNode(text));
    return;
  }
  for (const tok of toks) appendDiffToken(parent, tok);
}

// ---------- 词级 diff（成对 +/- 行的行内 <mark> 高亮） ----------
// 对整行的 token 序列做 LCS，只把变化的整 token 包进 mark：改一个变量名
// 时只高亮那几个字符，字符串 / 注释也不会被切碎。
function diffMergeTokenSegments(tokens, changed) {
  const segs = [];
  for (let i = 0; i < tokens.length; i++) {
    if (segs.length && segs[segs.length - 1].changed === changed[i]) {
      segs[segs.length - 1].tokens.push(tokens[i]);
    } else {
      segs.push({ changed: changed[i], tokens: [tokens[i]] });
    }
  }
  return segs;
}

function diffInlineSegments(oldText, newText, lang) {
  const a = diffHighlightTokens(oldText, lang);
  const b = diffHighlightTokens(newText, lang);
  if (!a || !b || !a.length || !b.length) return null;
  const n = a.length, m = b.length;
  const dp = [];
  for (let i = 0; i <= n; i++) dp.push(new Uint16Array(m + 1));
  for (let i = n - 1; i >= 0; i--) {
    for (let j = m - 1; j >= 0; j--) {
      dp[i][j] = (a[i].type === b[j].type && a[i].text === b[j].text)
        ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    }
  }
  const ca = new Array(n).fill(false), cb = new Array(m).fill(false);
  let i = 0, j = 0;
  while (i < n && j < m) {
    if (a[i].type === b[j].type && a[i].text === b[j].text) { i++; j++; }
    else if (dp[i + 1][j] >= dp[i][j + 1]) { ca[i++] = true; }
    else { cb[j++] = true; }
  }
  while (i < n) ca[i++] = true;
  while (j < m) cb[j++] = true;
  return { oldSegs: diffMergeTokenSegments(a, ca),
           newSegs: diffMergeTokenSegments(b, cb) };
}

// unified_diff 里一组连续 del 后紧跟一组连续 add，按顺序一一配对。
// 只给配对上的行做词级高亮；整块新增 / 删除不硬凑（那会涂得满屏都是）。
function diffPairMap(rows) {
  const map = new Map();
  let i = 0;
  while (i < rows.length) {
    if (rows[i].t !== "del") { i++; continue; }
    let ds = i;
    while (ds < rows.length && rows[ds].t === "del") ds++;
    let as = ds;
    while (as < rows.length && rows[as].t === "add") as++;
    const dels = rows.slice(i, ds), adds = rows.slice(ds, as);
    const n = Math.min(dels.length, adds.length);
    for (let k = 0; k < n; k++) {
      map.set(i + k, adds[k].s == null ? "" : String(adds[k].s));
      map.set(ds + k, dels[k].s == null ? "" : String(dels[k].s));
    }
    i = as > i ? as : i + 1;
  }
  return map;
}

// 渲染一组 diff 行：卡片首屏、回放、"展开完整改动" 三条路径共用。
function renderDiffLines(body, rows, path) {
  body.textContent = "";
  const lang = diffLang(path);
  const pairs = diffPairMap(rows);
  rows.forEach((row, idx) => {
    if (row.t === "hunk") {
      body.appendChild(el("div", "diff-line diff-hunk", row.s || ""));
      return;
    }
    const line = el("div", "diff-line diff-" + (row.t === "add" ? "add"
      : row.t === "del" ? "del" : "ctx"));
    line.appendChild(el("span", "diff-ln", row.o == null ? "" : String(row.o)));
    line.appendChild(el("span", "diff-ln", row.n == null ? "" : String(row.n)));
    line.appendChild(el("span", "diff-sign",
      row.t === "add" ? "+" : row.t === "del" ? "−" : " "));
    const src = el("span", "diff-src");
    const text = row.s == null ? "" : String(row.s);
    let segs = null;
    const partner = pairs.get(idx);
    if (partner != null && (row.t === "add" || row.t === "del")) {
      // 先算词级分段，再对每一段做语法着色：颜色 span 在里、mark 在外，
      // 顺序反了会把 token 从中间切断，高亮就花了。
      const r = row.t === "del" ? diffInlineSegments(text, partner, lang)
        : diffInlineSegments(partner, text, lang);
      segs = r ? (row.t === "del" ? r.oldSegs : r.newSegs) : null;
    }
    if (!segs) {
      appendDiffTokens(src, text, lang);
    } else {
      for (const seg of segs) {
        const holder = seg.changed
          ? el("mark", row.t === "add" ? "diff-add-mark" : "diff-del-mark")
          : src;
        for (const tok of seg.tokens) appendDiffToken(holder, tok);
        if (seg.changed) src.appendChild(holder);
      }
    }
    line.appendChild(src);
    body.appendChild(line);
  });
}

// 「展开完整改动」：只凭后端给的随机 key 取，服务端不会按路径读任意文件。
async function loadFullDiff(ch, body, btn) {
  if (!ch.full_key) return;
  btn.disabled = true;
  btn.textContent = "加载中…";
  try {
    const res = await fetch("/api/file_diff/full?key=" + encodeURIComponent(ch.full_key));
    const data = await res.json();
    if (!data.ok) {
      btn.textContent = data.error === "expired"
        ? "完整改动已过期（服务重启或超过 30 分钟）"
        : "完整改动不可用";
      return;
    }
    // 先清空再重绘：按钮本身在 body 内，会随旧正文一起消失（展开后不再需要）。
    renderDiffLines(body, data.lines || [], ch.path);
    if (data.truncated) {
      body.appendChild(el("div", "diff-empty", "（完整改动仍超过显示上限，已再次截断）"));
    }
    body.appendChild(el("div", "diff-empty", "已展开完整改动"));
    btn.remove();   // 已脱离 DOM 时是 no-op，两种顺序都安全
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "加载失败，点击重试";
  }
}

function buildDiffCard(ch, round) {
  const meta = DIFF_STATUS[ch.status] || DIFF_STATUS.modified;
  const card = el("details", "diff-card diff-" + meta[2]);
  // 改动本身就是要看的东西 → 默认展开；正文有 max-height，不会撑满页面。
  card.open = (ch.lines || []).length <= 40;
  const summary = el("summary", "diff-summary");
  summary.appendChild(el("span", "diff-badge", meta[0]));
  summary.appendChild(el("span", "diff-path", ch.path || "（未知路径）"));
  summary.appendChild(el("span", "diff-stat",
                         "+" + (ch.added || 0) + " −" + (ch.removed || 0)));
  if (round) summary.appendChild(el("span", "diff-round", "第 " + round + " 轮"));
  card.appendChild(summary);

  const body = el("div", "diff-body");
  const lines = ch.lines || [];
  if (!lines.length) {
    const emptyText = ch.opaque
      ? (DIFF_OPAQUE_TEXT[ch.opaque_reason] || DIFF_OPAQUE_TEXT.unknown)
      : "内容无可见差异";
    body.appendChild(el("div", "diff-empty", emptyText));
  } else {
    renderDiffLines(body, lines, ch.path);
  }
  if (ch.truncated) {
    body.appendChild(el("div", "diff-empty", ch.full_key
      ? "（改动过长，已截断显示）"
      : "（改动过长，已截断显示；本条记录没有完整改动快照）"));
    // 老会话 / 回放里的旧记录没有 full_key，不给点了也没用的按钮。
    if (ch.full_key) {
      const more = el("button", "diff-more", "展开完整改动");
      more.type = "button";
      more.addEventListener("click", () => loadFullDiff(ch, body, more));
      body.appendChild(more);
    }
  }
  card.appendChild(body);
  return card;
}

// 把本轮改动挂进 .col：工具卡片之后、子任务明细 / 最终气泡之前。
// 父会话走 handleChunk，run_tasks 子任务走 handleTaskChunk，两个入口共用此函数。
function addDiffCardIn(root, obj) {
  if (!root || !obj || !(obj.changes || []).length) return;
  let wrap;
  // 有轮号时放到对应 .trace-round 内（工具卡片之后），与思考过程紧邻
  if (obj.round) {
    const host = ensureTraceRound(root, obj.round);
    if (host) {
      wrap = directChild(host, "diff-cards");
      if (!wrap) {
        wrap = el("div", "diff-cards");
        const tools = directChild(host, "tool-calls");
        if (tools) host.insertBefore(wrap, tools.nextSibling);
        else host.appendChild(wrap);
      }
    }
  }
  // 无轮号或找不到对应轮：回落到消息级容器（老数据兼容）
  if (!wrap) {
    wrap = directChild(root, "diff-cards");
    if (!wrap) {
      wrap = el("div", "diff-cards");
      const holder = directChild(root, "tasks-holder");
      const bubble = directChild(root, "bubble");
      if (holder) root.insertBefore(wrap, holder);
      else if (bubble) root.insertBefore(wrap, bubble);
      else root.appendChild(wrap);
    }
  }
  (obj.changes || []).forEach(ch => wrap.appendChild(buildDiffCard(ch, obj.round)));
  scrollToBottom();
}
function addDiffCard(bubble, obj) {
  addDiffCardIn(bubble.parentElement, obj);
}

// tool_call：在容器内插入一张卡片（命令 + 执行中状态）
function addToolCallCardIn(root, obj) {
  const wrap = ensureRoundTools(root, obj && obj.round);
  if (!wrap) return;
  const card = el("details", "tool-card");
  card.dataset.call = obj.call_id || "";
  // summary：工具名 + 状态 + 命令预览（折叠态也能看到跑的是什么）
  const summary = el("summary", "tool-summary");
  const args = obj.arguments || {};
  let cmd, prefix = "$ ";
  if (obj.name === "run_tasks") {
    // 任务拆分：预览为“子任务标题列表”，避免把整份 JSON 堆在摘要行
    const titles = (args.tasks || []).map(t => t.title || "").filter(Boolean);
    cmd = "拆分 " + (args.tasks || []).length + " 个子任务"
      + (titles.length ? "：" + titles.join(" / ") : "");
  } else if (obj.name === "websearch") {
    // 网页搜索：预览成搜索关键词，别把 {"query": ...} 当命令显示
    cmd = String(args.query || "")
      + (args.max_results ? "（最多 " + args.max_results + " 条）" : "");
    prefix = "🔍 ";
  } else if (obj.name === "webfetch") {
    // 网页抓取：预览成网址，别把 {"url": ...} 当命令显示
    cmd = String(args.url || "")
      + (args.max_chars ? "（最多 " + args.max_chars + " 字符）" : "");
    prefix = "🌐 ";
  } else if (obj.name === "load_skill") {
    // 技能加载：摘要显示技能名 + 可选附件，别把整份参数 JSON 摊开
    cmd = String(args.name || "") + (args.file ? " / " + args.file : "");
    prefix = "📚 ";
  } else if (String(obj.name || "").startsWith("mcp__")) {
    // MCP 外部工具：名字已含服务器与工具，摘要只放参数的短预览
    const raw = JSON.stringify(args);
    cmd = raw.length > 160 ? raw.slice(0, 160) + "…" : raw;
    prefix = "🔌 ";
  } else {
    cmd = typeof args.command === "string" ? args.command : JSON.stringify(args);
  }
  const isMcp = String(obj.name || "").startsWith("mcp__");
  const isSkill = obj.name === "load_skill";
  const nameText = isExecTool(obj.name)
    ? execToolTitle(obj.name, args.runtime)
    : (obj.name === "websearch" ? "🔎 "
        : (obj.name === "webfetch" ? "🌐 "
          : (isMcp ? "🔌 " : (isSkill ? "📚 " : "⌸ "))))
      + (obj.name || "run_bash");
  summary.appendChild(el("span", "tool-name", nameText));
  const kb = buildKindBadge(obj.name, obj.command_kind);
  if (kb) summary.appendChild(kb);
  summary.appendChild(el("span", "tool-state running", "执行中…"));
  summary.appendChild(el("span", "tool-cmd-prev", prefix + cmd));
  // 运行中的 run_bash 直接提供“停止”按钮：用户可随时杀掉这条命令
  // （比如启动了一个常驻服务想中途关掉它）。父任务与 run_tasks 子任务分栏
  // 内都加——子任务的 bash 会用其自身 call_id 精确登记，点这个按钮只杀那一条
  // bash（比整列“停止”更精细）；整列“停止”则连带按 req_id+task_index 杀掉
  // 该子任务的全部 bash。run_tasks 本身不是 bash，自然不会加。
  if (isExecTool(obj.name)) {
    const stopBtn = el("button", "tool-stop", "■ 停止");
    stopBtn.type = "button";
    stopBtn.dataset.call = obj.call_id || "";
    stopBtn.addEventListener("click", (e) => {
      e.stopPropagation();  // 别触发卡片折叠
      stopToolCall(card, obj.call_id || "");
    });
    summary.appendChild(stopBtn);
  }
  card.appendChild(summary);
  card.appendChild(el("div", "tool-cmd", prefix + cmd));
  card.appendChild(el("div", "tool-out", ""));
  // 默认收起：摘要行已经能看到「工具名 + 执行中… + 命令预览」，正文（stdout）
  // 点开再看。执行多个子任务时若全部自动展开，页面会被一屏卡片撑满。
  card.open = false;
  card.addEventListener("toggle", () => {
    if (card.open) card.dataset.pinned = "1";
  });
  wrap.appendChild(card);
  scrollToBottom();
}
function addToolCallCard(bubble, obj) {
  addToolCallCardIn(bubble.parentElement, obj);
}

// ===================== 按需授权（按 ask_reasons 分类渲染） =====================
// 服务端在 run_bash 执行前发现需要确认，会推 approval_required 并阻塞在那条
// 命令上等决定；这里把用户的选择 POST /api/approval 唤醒 Agent 线程。
// 旧版把标题 / 路径行 / 按钮全写死成「写目标超出工作空间 / 永久允许该目录」，
// 于是不透明命令、内网访问、只读越界的弹窗文案全错，且「永久允许」记不住东西。
// 父消息传 bubble.parentElement，子任务传对应分栏列，两处复用同一套渲染。
const APPROVAL_REASONS = {
  outside:      { title: "需要授权：写目标超出工作空间", label: "越界路径", always: "永久允许该目录" },
  opaque:       { title: "需要授权：含不透明命令", label: "涉及命令", always: "永久允许该命令" },
  network:      { title: "需要授权：访问内网 / 本机地址", label: "目标主机", always: "永久允许该主机" },
  read_outside: { title: "需要授权：只读目标超出可读范围", label: "只读路径", always: "永久允许读取该目录" },
  rule_ask:     { title: "需要授权：命中 ask 规则", label: "相关路径", always: "" },
  manual:       { title: "需要授权：写操作需确认", label: "写入路径", always: "" },
};
function approvalDetail(obj, kind) {
  const vs = obj.violations || [];
  if (kind === "outside") return vs.filter(v => v.kind === "outside").map(v => v.path).filter(Boolean);
  if (kind === "opaque") return obj.opaque_hits || [];
  if (kind === "network") {
    return (obj.network_hosts || []).length ? obj.network_hosts
      : vs.filter(v => v.kind === "network").map(v => v.path).filter(Boolean);
  }
  if (kind === "read_outside") return obj.out_of_scope_reads || [];
  return (obj.write_targets || vs.map(v => v.path) || []).filter(Boolean);
}
// 子任务分栏 / 编排面板默认收起：worker 的授权框如果渲染在里面，用户根本
// 看不到按钮，只能等 300 秒超时自动拒绝（2026-11-27 实测编排因此卡了 8 分钟）。
// 授权框出现时主动展开所有收起的祖先容器，并把它滚到视口中间。
function revealApproval(root, box) {
  let n = root || null;
  let expanded = false;
  while (n && n !== document.body && n.parentElement) {
    if (n.classList && n.classList.contains("tasks-holder")
        && n.classList.contains("collapsed")) {
      const bar = n.querySelector(".tasks-holder-bar");
      if (bar) bar.click(); else n.classList.remove("collapsed");
      expanded = true;
    }
    if (n.tagName === "DETAILS" && !n.open) {
      n.open = true;
      expanded = true;
    }
    n = n.parentElement;
  }
  if (box && box.scrollIntoView) box.scrollIntoView({ block: "center" });
  if (expanded) toast("有子任务命令等待授权，已展开明细面板");
}

function showApprovalIn(root, obj) {
  if (!root) return;
  let card = null;
  for (const c of root.querySelectorAll(".tool-card")) {
    if (c.dataset.call === (obj.call_id || "")) { card = c; break; }
  }
  // 事件乱序（tool_call 还没渲染）时退化为独立提示块，绝不能让用户看不到按钮。
  // 挂到消息行（.msg）而非 .col：行级重建（懒展开/切会话）后按 data-mid 找回行即可重挂。
  const host = (card && card.closest(".msg")) || root;
  // 去重要看两个范围：同一 token 的框可能上次挂在 .msg 行、这次补画 host 是 .col
  // （或反之，事件流与 renderPendingApprovals 补画同时到达）。只在 host 内查会漏掉
  // 另一个范围的旧框，导致同一审批画出两个授权块。
  const msgRow = host.closest ? host.closest(".msg") : null;
  const dupScopes = msgRow && msgRow !== host ? [host, msgRow] : [host];
  let existing = null;
  const dupSeen = new Set();
  for (const scope of dupScopes) {
    for (const b of scope.querySelectorAll(".approval-box")) {
      if (dupSeen.has(b)) continue;
      dupSeen.add(b);
      if (b.dataset.token === obj.token) { existing = b; break; }
    }
    if (existing) break;
  }
  if (existing) return;
  // 清掉 host 内其它 token 的旧框（沿用原行为：一个 host 只留一个审批框）
  const stale = host.querySelector(".approval-box");
  if (stale) stale.remove();
  const box = el("div", "approval-box");
  box.dataset.token = obj.token || "";
  // 兼容旧服务端没有 ask_reasons 的 payload：退回按 violations 猜一次。
  let reasons = (obj.ask_reasons || []).filter(r => APPROVAL_REASONS[r]);
  if (!reasons.length) {
    const vs = obj.violations || [];
    reasons = [vs.some(v => v.kind === "network") ? "network"
      : vs.some(v => v.kind === "outside") ? "outside"
      : obj.mode === "manual" ? "manual" : "outside"];
  }
  const primary = APPROVAL_REASONS[reasons[0]];
  const title = primary.title + (reasons.length > 1 ? "（另有 " + (reasons.length - 1) + " 项原因）" : "");
  box.appendChild(el("div", "approval-title", title));
  box.appendChild(el("div", "approval-reason", String(obj.reason || "")));
  const paths = approvalDetail(obj, reasons[0]);
  if (paths.length) {
    box.appendChild(el("div", "approval-paths", primary.label + "：" + paths.join("、")));
  }
  const alwaysBits = reasons.map(r => APPROVAL_REASONS[r].always).filter(Boolean);
  const alwaysLabel = alwaysBits.length === 0 ? ""
    : alwaysBits.length === 1 ? alwaysBits[0] : "永久允许（记住本次全部对象）";
  const row = el("div", "approval-actions");
  const actions = [["allow_once", "允许本次"]];
  if (alwaysLabel) actions.push(["allow_always", alwaysLabel]);
  actions.push(["deny", "拒绝"]);
  actions.forEach(([action, label]) => {
      const b = el("button", "btn " + (action === "deny" ? "" : "primary"), label);
      b.type = "button";
      b.addEventListener("click", async (e) => {
        e.stopPropagation();  // 别触发工具卡片折叠
        row.querySelectorAll("button").forEach(x => { x.disabled = true; });
        b.textContent = "提交中…";
        try {
          const resp = await fetch("/api/approval", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ token: obj.token, action }),
          });
          const data = await resp.json().catch(() => ({}));
          if (!resp.ok || data.ok === false) {
            b.textContent = "提交失败";
            toast("授权失败：" + (data.error || resp.status));
            row.querySelectorAll("button").forEach(x => { x.disabled = false; });
          } else {
            const hint = box.querySelector(".approval-hint");
            const msg = String(data.message || "");
            // /api/approval 的 message 里带「永久允许记住了什么」；
            // 持久化失败时服务端不带这段，就只说本次已授权，不谎称已永久保存。
            if (hint) hint.textContent = action === "deny" ? "已拒绝本次执行"
              : action === "allow_always" ? (msg || "已授权，命令继续执行")
              : "已授权，命令继续执行";
          }
        } catch (err) {
          b.textContent = "提交失败";
          toast("授权失败：" + err.message);
          row.querySelectorAll("button").forEach(x => { x.disabled = false; });
        }
      });
      row.appendChild(b);
    });
  box.appendChild(row);
  const hintText = alwaysLabel
    ? "「" + alwaysLabel + "」会写入配置并立即对本轮后续命令生效；"
      + "「允许本次」只放行这一条。等待选择…（" + (obj.timeout_seconds || 60) + " 秒后自动拒绝）"
    : "该原因没有可永久记住的对象（来自权限规则 / 权限模式），请到「设置 → 目录权限」调整。"
      + "等待选择…（" + (obj.timeout_seconds || 60) + " 秒后自动拒绝）";
  box.appendChild(el("div", "approval-hint", hintText));
  host.appendChild(box);
  if (card) {
    const st = card.querySelector(".tool-state");
    if (st) { st.textContent = "等待授权…"; st.className = "tool-state waiting"; }
    card.open = true;   // 授权按钮必须可见，不能被默认收起
  }
  scrollToBottom();
  revealApproval(root, box);
}

function resolveApprovalIn(root, obj) {
  if (!root) return;
  // showApprovalIn 找到 tool-card 时把框挂到 card.closest(".msg") 行，找不到时
  // 才挂到 root（.col）。而调用方传进来的 root 恒为 bubble.parentElement（.col）
  // 或子任务分栏列——从 .col 往下 querySelectorAll 根本看不到挂在父级 .msg 上的框，
  // 于是用户点了「允许 / 拒绝」后框残留、工具卡片的「等待授权…」也不更新。
  // 两个范围都查：root 自身（覆盖挂 .col 的旧路径）+ root 所在的 .msg 行（新路径）。
  const msgRow = root.closest ? root.closest(".msg") : null;
  const scopes = msgRow && msgRow !== root ? [root, msgRow] : [root];
  const seen = new Set();
  for (const scope of scopes) {
    for (const b of scope.querySelectorAll(".approval-box")) {
      if (seen.has(b) || b.dataset.token !== (obj.token || "")) continue;
      seen.add(b);
      const remembered = String(obj.remembered || "");
      if (remembered) {
        // 留一小会儿让用户看见「到底记住了什么」，这是排查「为什么还弹窗」的关键。
        const hint = b.querySelector(".approval-hint");
        if (hint) hint.textContent = remembered;
        b.classList.add("approval-remembered");
        setTimeout(() => b.remove(), 6000);
      } else {
        b.remove();
      }
    }
  }
  for (const scope of scopes) {
    let hit = false;
    for (const c of scope.querySelectorAll(".tool-card")) {
      if (c.dataset.call !== (obj.call_id || "")) continue;
      const st = c.querySelector(".tool-state");
      if (st && st.classList.contains("waiting")) {
        st.textContent = obj.action === "deny" ? "已拒绝" : "执行中…";
        st.className = "tool-state " + (obj.action === "deny" ? "failed" : "running");
      }
      hit = true;
      break;
    }
    if (hit) break;
  }
}
// tool_progress：长命令心跳 + 实时输出 tail（旁路展示，绝不回喂模型）
function updateToolProgressIn(root, obj) {
  if (!root) return;
  const cards = root.querySelectorAll(".tool-card");
  let card = null;
  for (const c of cards) {
    if (c.dataset.call === (obj.call_id || "")) { card = c; break; }
  }
  if (!card) return;
  // 正在被用户手动终止的卡片：心跳不要再把它刷回“执行中”
  if (card.dataset && card.dataset.stopping) return;
  const state = card.querySelector(".tool-state");
  if (state && state.classList.contains("running")) {
    const sec = obj.elapsed || 0;
    state.textContent = "执行中 " + sec + "s…"
      + (sec >= 30 ? " · 可点「停止」终止" : "");
  }
  if (!obj.live) return;
  let box = card.querySelector(".tool-live");
  if (!box) {
    box = document.createElement("pre");
    box.className = "tool-live";
    if (obj.stream === "stderr") box.classList.add("tool-live-err");
    card.appendChild(box);
  }
  // 只留最近 4000 字符，避免长构建把 DOM 撑爆；一律 textContent，防注入。
  const MAX_LIVE = 4000;
  box.textContent = (box.textContent + obj.live).slice(-MAX_LIVE);
  box.scrollTop = box.scrollHeight;
}
function updateToolProgress(bubble, obj) {
  updateToolProgressIn(bubble.parentElement, obj);
}
// 用户点 bash 卡片上的“停止”：乐观更新为“终止中…”，并通知后端杀掉该进程树。
// 后端杀掉进程后，run_bash 会正常返回 killed_by_user 结果，由 updateToolCallCardIn
// 把卡片最终标成“已停止”——这样“执行中计时”不会再残留。对于后台启动的命令
// （父 shell 已退、run_bash 早已返回），不会有后续 tool_result 事件，所以这里在
// 请求成功返回后直接收尾卡片。
function stopToolCall(card, callId) {
  if (!card) return;
  const btn = card.querySelector(".tool-stop");
  if (btn) { btn.disabled = true; btn.textContent = "终止中…"; }
  const state = card.querySelector(".tool-state");
  if (state && !state.classList.contains("stopped")) {
    state.classList.remove("running");
    state.textContent = "⏹ 终止中…";
  }
  card.dataset.stopping = "1";
  if (!callId) return;
  fetch("/api/bash/stop", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ call_id: callId }),
  }).then((r) => {
    // 成功杀掉（含已后台脱离、run_bash 不会再回传结果的进程）→ 直接收尾卡片，
    // 避免一直停在“终止中…”。tool_result 随后到达时会再次幂等收尾。
    if (r && r.ok) {
      const st = card.querySelector(".tool-state");
      if (st) { st.textContent = "⏹ 已停止"; st.className = "tool-state stopped"; }
      card.classList.remove("failed");
      const sb = card.querySelector(".tool-stop");
      if (sb) sb.remove();
      if (card.dataset) delete card.dataset.stopping;
      if (card.dataset) delete card.dataset.background;
      scrollToBottom();
    }
  }).catch(() => {});
}
// 范围型停止（列「⏹ 停止」/ 全局「停止」）杀掉了后台化 bash 时，这类卡片因
// run_bash 早已返回、不会有后续 tool_result 事件来自行收尾，这里统一兜底：
// 把 root 内所有仍处于运行态（仍带「停止」按钮）的 run_bash 卡片标成「已停止」
// 并移除按钮。已是终态（按钮已被移除）的卡片会被自动跳过，故对点过单卡片停止
// 或正常完成的卡片无副作用；对确实被本范围停止杀掉的前台 bash 也幂等（随后
// 到达的 tool_result 会再次收尾，结论一致）。
function finalizeRunningBashCards(root) {
  if (!root) return;
  root.querySelectorAll(".tool-card").forEach((card) => {
    const sb = card.querySelector(".tool-stop");
    if (!sb) return;  // 已收尾（含单卡片停止 / 正常完成），跳过
    const st = card.querySelector(".tool-state");
    if (st) { st.textContent = "⏹ 已停止"; st.className = "tool-state stopped"; }
    card.classList.remove("failed");
    sb.remove();
    if (card.dataset) { delete card.dataset.stopping; delete card.dataset.background; }
  });
  scrollToBottom();
}
// tool_result：按 call_id 找到对应卡片，更新状态与输出
function updateToolCallCardIn(root, obj) {
  if (!root) return;
  const cards = root.querySelectorAll(".tool-card");
  let card = null;
  for (const c of cards) {
    if (c.dataset.call === (obj.call_id || "")) { card = c; break; }
  }
  if (!card) card = cards[cards.length - 1]; // 兜底：最近一张
  if (!card) return;
  // run_tasks 的结果是子任务清单汇总，不按 bash 输出渲染
  if (obj.name === "run_tasks") {
    let result = {};
    try { result = JSON.parse(obj.result || "{}"); } catch (e) {}
    const state = card.querySelector(".tool-state");
    const n = (result.tasks || []).length;
    if (state) {
      const ok = obj.ok === true;
      state.textContent = ok ? ("✓ 已拆分 " + n + " 个子任务") : "⚠️ 拆分无效";
      state.className = "tool-state " + (ok ? "done" : "failed");
    }
    card.classList.toggle("failed", obj.ok !== true);
    const out = card.querySelector(".tool-out");
    if (out) {
      out.textContent = (result.tasks || [])
        .map(t => "· " + (t.title || "") + (t.ok ? "" : "（无结果）")).join("\n")
        || (result.error || "（无子任务）");
    }
    if (!card.dataset.pinned) card.open = false;
    scrollToBottom();
    return;
  }
  let result = {};
  try { result = JSON.parse(obj.result || "{}"); } catch (e) {}
  // 收尾时移除执行中的实时输出盒：完整输出已写入 tool-out，留着会重复显示
  card.querySelectorAll(".tool-live").forEach(el => el.remove());
  // env / command_type 只随 tool_result 回喂模型，不再显示在卡片标题上。
  const state = card.querySelector(".tool-state");
  // 后台启动的命令（如 `nohup xxx &`）：父 shell 已退出但子进程（服务）仍
  // 在跑。保持“运行中”并保留“停止”按钮，让用户随时能杀掉它；不标完成。
  if (result.background) {
    if (state) { state.textContent = "⏳ 后台运行"; state.className = "tool-state running"; }
    const out = card.querySelector(".tool-out");
    if (out) {
      const head = (result.stdout ? String(result.stdout).trim() + "\n" : "");
      out.textContent = head + "（已在后台启动，进程仍在运行；点「停止」可关闭）";
    }
    if (card.dataset) card.dataset.background = "1";
    // 仍然默认收起：摘要行的「⏳ 后台运行」+ 命令预览已足够提示，正文点开再看
    scrollToBottom();
    return;
  }
  if (result.killed_by_user) {
    // 用户手动终止（点卡片“停止”或全局“停止”连带杀掉）：明确标成“已停止”
    if (state) { state.textContent = "⏹ 已停止"; state.className = "tool-state stopped"; }
    card.classList.remove("failed");
  } else {
    const ok = obj.ok === true || result.ok === true;
    if (state) {
      let label = ok ? "✓ 完成" : "⚠️ 失败";
      // 网页搜索：直接显示命中条数，比笼统的「完成」更有用；stdout 里是
      // 标题 / 链接 / 摘要的格式化列表，仍由下面通用分支原样展示。
      if (obj.name === "websearch") {
        const n = (result.count !== undefined && result.count !== null) ? result.count : 0;
        label = ok ? ("✓ 找到 " + n + " 条结果") : "⚠️ 搜索失败";
      } else if (obj.name === "webfetch") {
        const n = (result.chars !== undefined && result.chars !== null) ? result.chars : 0;
        label = ok ? ("✓ 抓取 " + n + " 字符") : "⚠️ 抓取失败";
      } else if (String(obj.name || "").startsWith("mcp__")) {
        label = ok ? "✓ MCP 工具完成" : "⚠️ MCP 调用失败";
      } else if (obj.name === "load_skill") {
        label = ok ? "✓ 技能已加载" : "⚠️ 技能加载失败";
      }
      state.textContent = label;
      state.className = "tool-state " + (ok ? "done" : "failed");
    }
    card.classList.toggle("failed", !ok);
  }
  const out = card.querySelector(".tool-out");
  if (out) {
    const parts = [];
    // exit 0 且命令有输出时，退出码是噪音，不占正文；失败或非零退出、无输出时照常显示
    const hasOut = !!(result.stdout || result.stderr || (result.error && !result.stderr) || result.hint);
    if (result.exit_code !== null && result.exit_code !== undefined && !result.killed_by_user
        && !(result.exit_code === 0 && hasOut)) {
      parts.push("exit " + result.exit_code);
    }
    if (result.stdout) parts.push(String(result.stdout).trim());
    if (result.stderr) parts.push(String(result.stderr).trim());
    if (result.error && !result.stderr) parts.push(String(result.error));
    // 服务端对「语法与 shell 不匹配」给的可操作改法，之前前端没展示，
    // 用户在页面上完全看不到，只会在模型的下一轮里被消耗掉。
    if (result.hint) parts.push("提示：" + String(result.hint).trim());
    out.textContent = parts.join("\n") || (result.killed_by_user ? "（已手动停止）" : "（无输出）");
  }
  // 收尾：移除“停止”按钮、清除“终止中”标记，避免执行中计时残留
  const sb = card.querySelector(".tool-stop");
  if (sb) sb.remove();
  if (card.dataset) delete card.dataset.stopping;
  // 完成后默认收起整个卡片（仅当前执行中的保持展开）；用户手动展开的卡片保留展开态
  if (!card.dataset.pinned) card.open = false;
  scrollToBottom();
}
function updateToolCallCard(bubble, obj) {
  updateToolCallCardIn(bubble.parentElement, obj);
}

// ===================== 按轮分组（思考 + 该轮工具卡片） =====================
// 旧实现一条助手消息只有一个 .reasoning-box 和一个 .tool-calls：多轮时思考
// 全堆在顶部、bash 全堆在下面，无法看出哪段思考对应哪批命令。现在每轮一个
// .trace-round 容器，两者同组。后端 SSE 事件带 round；缺省 1 兼容普通 chat
// 和旧服务端（此时行为与旧版一致，只是多一个分组外壳）。
function normalizeRound(v) {
  const n = Number(v);
  return Number.isFinite(n) && n > 0 ? Math.floor(n) : 1;
}
function ensureTraceRound(root, round) {
  if (!root) return null;
  const r = normalizeRound(round);
  let last = null;
  for (const c of root.children || []) {
    if (!c.classList || !c.classList.contains("trace-round")) continue;
    if (normalizeRound(c.dataset.round) === r) return c;
    last = c;
  }
  const node = el("div", "trace-round");
  node.dataset.round = String(r);
  node.appendChild(el("div", "trace-round-label", "第 " + r + " 轮"));
  // 已有分组就接在最后一组之后（轮号递增）；否则排在明细 / diff / 答案之前
  const anchor = last ? last.nextSibling
    : (directChild(root, "tasks-holder") || directChild(root, "diff-cards")
       || directChild(root, "bubble"));
  if (anchor) root.insertBefore(node, anchor);
  else root.appendChild(node);
  return node;
}
function ensureRoundTools(root, round) {
  const host = ensureTraceRound(root, round);
  if (!host) return null;
  let wrap = directChild(host, "tool-calls");
  if (!wrap) {
    wrap = el("div", "tool-calls");
    host.appendChild(wrap);
  }
  return wrap;
}
function buildReasoningBox(text, round) {
  const box = el("details", "reasoning-box");
  box.dataset.round = String(normalizeRound(round));
  box.appendChild(el("summary", null, "💭 思考过程"));
  box.appendChild(el("div", "reasoning-body", text || ""));
  box.open = false;
  return box;
}
// 计划/结论卡片：模型显式输出的计划（delta_retract），独立于思考折叠块，
// 放在同轮「思考块之后、工具卡片之前」，默认直接可见。
function ensurePlanCard(host, round, plan) {
  if (!host) return null;
  let card = directChild(host, "reasoning-plan");
  if (!plan) { if (card) card.remove(); return null; }
  if (!card) {
    card = el("div", "reasoning-plan");
    const box = directChild(host, "reasoning-box");
    const tools = directChild(host, "tool-calls");
    const anchor = tools || (box && box.nextSibling) || null;
    if (anchor && anchor !== card) host.insertBefore(card, anchor);
    else host.appendChild(card);
  }
  card.textContent = "📋 " + plan;
  return card;
}
function updateReasoningBoxBody(box, text, round) {
  const r = normalizeRound(round);
  const body = box.querySelector(".reasoning-body");
  if (body) body.textContent = text;
  // 不自动展开：执行期间 reasoning 动辄上千字，自动展开会把页面撑满。
  // 折叠态在摘要行显示轮号 + 字数，点开即看全文，之后不再动它的开合。
  const sum = box.querySelector("summary");
  if (sum) sum.textContent = box.open ? "💭 第 " + r + " 轮思考"
    : "💭 第 " + r + " 轮思考 · " + text.length + " 字";
}

// ===================== 思考过程块（Agent 模式） =====================
// reasoning：模型在工具轮中的思考/计划，折叠展示在**同轮**工具卡片上方
function updateReasoningBoxIn(root, text, round, plan) {
  if (!root || (!text && !plan)) return;
  const r = normalizeRound(round);
  const host = ensureTraceRound(root, r);
  if (!host) return;
  if (text) {
    let box = directChild(host, "reasoning-box");
    if (!box) {
      box = buildReasoningBox(text, r);
      // 插到该轮工具卡片之前，保持「思考 → 计划 → 工具 → 答案」的阅读顺序
      const tools = directChild(host, "tool-calls");
      if (tools) host.insertBefore(box, tools);
      else host.appendChild(box);
    }
    updateReasoningBoxBody(box, text, r);
  }
  ensurePlanCard(host, r, plan);
  scrollToBottom();
}
function updateReasoningBox(bubble, text, round, plan) {
  updateReasoningBoxIn(bubble.parentElement, text, round, plan);
}

// 回放：把 agent-history.json 里某条消息的思考 + 工具轨迹渲染进助手行
function renderAgentTrace(col, trace) {
  if (!col || !trace) return;
  // 上下文压缩事件：消息顶部回放「什么时候压缩过」（agent-history.json 落盘）
  renderContextChips(col, trace);
  // 结束状态落盘回放：truncated / unfinished 以前只存在于 SSE 事件里，
  // 刷新后查不到；现在由 completion 段还原一条可见提示（showTruncNote 自带去重）。
  const comp = trace.completion;
  if (comp && (comp.truncated || comp.unfinished)) {
    const b = directChild(col, "bubble");
    if (b) showTruncNote(b, comp.unfinished
      ? "⚠️ 本轮未形成结论，完整输出已移到上方思考块——发送“继续”可接续"
      : "⚠️ 本轮回复被生成长度上限截断——发送“继续”可接续");
  }
  // 新结构按轮分组：每段思考与它产生的那批工具卡片放进同一个 .trace-round。
  // 老会话的 agent-history.json 没有 rounds，退回单块思考 + 平铺工具卡片。
  const groups = Array.isArray(trace.rounds) && trace.rounds.length
    ? trace.rounds : null;
  const allTools = [];
  if (groups) {
    for (const g of groups) {
      const r = normalizeRound(g.round);
      const host = ensureTraceRound(col, r);
      if (g.reasoning && host && !directChild(host, "reasoning-box")) {
        const box = buildReasoningBox(g.reasoning, r);
        updateReasoningBoxBody(box, g.reasoning, r);
        const tools = directChild(host, "tool-calls");
        if (tools) host.insertBefore(box, tools);
        else host.appendChild(box);
      }
      if (g.plan && host) ensurePlanCard(host, r, g.plan);
      // worker 互发消息（send_message 在轮边界注入）落盘回放：纯展示，
      // 按发生顺序排在对应轮的工具卡片之前，重连重复渲染用 id 去重。
      if (host && Array.isArray(g.worker_msgs) && g.worker_msgs.length) {
        const wmTools = directChild(host, "tool-calls");
        const wmBubble = directChild(host, "bubble");
        const wmSeen = new Set(Array.from(host.querySelectorAll(".trace-worker-msg"))
          .map(x => x.dataset.wmId || ""));
        for (const m of g.worker_msgs) {
          const wmId = String((m && m.id) || "");
          if (wmId && wmSeen.has(wmId)) continue;
          const chip = el("div", "trace-worker-msg");
          chip.dataset.wmId = wmId;
          chip.textContent = "📨 " + String((m && m.content) || "");
          if (wmTools) host.insertBefore(chip, wmTools);
          else if (wmBubble) host.insertBefore(chip, wmBubble);
          else host.appendChild(chip);
          wmSeen.add(wmId);
        }
      }
      for (const t of (g.tools || [])) {
        allTools.push(Object.assign({}, t, { round: r }));
      }
    }
  } else {
    if (trace.reasoning) {
      const box = el("details", "reasoning-box");
      const summary = el("summary", null, "💭 思考过程");
      box.appendChild(summary);
      box.appendChild(el("div", "reasoning-body", trace.reasoning));
      box.open = false; // 回放默认收起，避免刷屏；点开可看
      col.insertBefore(box, directChild(col, "bubble"));
    }
    for (const t of (trace.tools || [])) allTools.push(t);
  }
  for (const t of allTools) {
    let wrap;
    if (groups) {
      wrap = ensureRoundTools(col, t.round);
    } else {
      wrap = directChild(col, "tool-calls");
      if (!wrap) {
        wrap = el("div", "tool-calls");
        // 若明细区已在同一列（异常顺序 / 提前安置），工具卡片仍要排在它之前
        const holder = directChild(col, "tasks-holder");
        const bubble = directChild(col, "bubble");
        if (holder) col.insertBefore(wrap, holder);
        else if (bubble) col.insertBefore(wrap, bubble);
        else col.appendChild(wrap);
      }
    }
    if (!wrap) continue;
    const card = el("details", "tool-card" + (t.ok ? "" : " failed"));
    const summary = el("summary", "tool-summary");
    const ok = t.ok === true;
    const isRt = (t.name || "") === "run_tasks";
    const tName = t.name || "run_bash";
    const tArgs = t.arguments || {};
    // 与实时卡片一致：搜索预览关键词、抓取预览网址，别把空 command 显示成 "$ "。
    const prevPrefix = tName === "websearch" ? "🔍 "
      : (tName === "webfetch" ? "🌐 " : (isRt ? "⚡ " : "$ "));
    const cmd = isRt ? "任务拆分执行（run_tasks）"
      : (tName === "websearch" ? String(tArgs.query || "")
        : (tName === "webfetch" ? String(tArgs.url || "") : (t.command || "")));
    // 老会话没有 runtime 字段时回落成 run_code，回放保持兼容；
    // env / command_type 是内部细节，标题上不展示。
    const tPrefix = tName === "websearch" ? "🔎 "
      : (tName === "webfetch" ? "🌐 "
        : (String(tName).startsWith("mcp__") ? "🔌 "
          : (tName === "load_skill" ? "📚 " : "⌸ ")));
    summary.appendChild(el("span", "tool-name",
      isExecTool(tName) ? execToolTitle(tName, t.runtime) : tPrefix + tName));
    const kb = buildKindBadge(tName, t.command_kind);
    if (kb) summary.appendChild(kb);
    const state = el("span", "tool-state " + (ok ? "done" : "failed"),
                     ok ? "✓ 完成" : "⚠️ 失败");
    if (t.duration_ms) state.textContent += " · " + (t.duration_ms / 1000).toFixed(1) + "s";
    summary.appendChild(state);
    summary.appendChild(el("span", "tool-cmd-prev", prevPrefix + cmd));
    card.appendChild(summary);
    card.appendChild(el("div", "tool-cmd", prevPrefix + cmd));
    const parts = [];
    if (isRt) {
      parts.push(ok ? "已拆分并执行子任务，结果已综合进最终回答（详见下方分栏）"
                    : "拆分未生效或无效");
    } else {
      const hasOut = !!(t.stdout || t.stderr || t.error || t.hint);
      if (t.exit_code !== null && t.exit_code !== undefined
          && !(t.exit_code === 0 && hasOut)) parts.push("exit " + t.exit_code);
      if (t.stdout) parts.push(String(t.stdout).trim());
      if (t.stderr) parts.push(String(t.stderr).trim());
      if (t.error) parts.push(String(t.error).trim());
      if (t.hint) parts.push("提示：" + String(t.hint).trim());
    }
    card.appendChild(el("div", "tool-out", parts.join("\n") || "（无输出）"));
    card.open = false; // 回放默认收起，点开可看
    wrap.appendChild(card);
  }
  // 刷新回放：把 agent-history.json 里存的文件改动重新画成红绿卡片。
  // 按轮分组：有轮号的放到对应思考轮后面，没有的（老数据）放底部。
  if (trace.diffs && trace.diffs.length) {
    const byRound = {};
    for (const ch of trace.diffs) {
      const dr = ch.round || 0;
      if (!byRound[dr]) byRound[dr] = [];
      byRound[dr].push(ch);
    }
    for (const dr of Object.keys(byRound).sort((a, b) => a - b)) {
      addDiffCardIn(col, { changes: byRound[dr], round: Number(dr) || undefined });
    }
  }
}

// 根据后端 context 事件更新顶栏“上下文”徽标
function updateCtxBadge(info) {
  const badge = document.getElementById("ctxBadge");
  const names = {
    passthrough: "完整历史（前缀缓存）",
    truncate: "固定前缀 + 尾部窗口",
    summary: "冻结摘要分叉",
  };
  const summaryRequested = info.requested_strategy === "summary" || info.strategy === "summary";
  const strat = (summaryRequested && info.strategy === "passthrough")
    ? "完整历史（压缩未触发）"
    : (names[info.strategy] || info.strategy || "未知");
  let detail = "";
  if (info.strategy === "summary") {
    detail = info.summarized
      ? "新建分叉 · 压缩 " + (info.compressed_turns || 0) + " 条 → " + (info.summary_tokens || 0) + " token"
      : (info.frozen ? "复用冻结摘要 · 未重算" : "未触发分叉（完整历史）");
    if (info.segments) detail += "（累计 " + info.segments + " 段）";
  } else if (info.strategy === "truncate" && info.dropped_turns > 0) {
    detail = "丢弃中间 " + info.dropped_turns + " 条 · 头部锚 " + (info.head_kept || 0) + " 条";
  } else if (info.strategy === "passthrough") {
    detail = "前缀稳定 · 未裁剪";
  } else {
    detail = "未触发裁剪";
  }
  if (info.guard) detail = "⚠ 窗口保护强制裁剪 · " + detail;
  if (info.excluded) detail += " · 排除 " + info.excluded + " 条";
  badge.textContent = "上下文：" + strat + " · " + detail;
  const p = info.profile || {};
  const tips = [
    "原始 " + info.original_total + " 条 → 发送 " + info.managed_total + " 条",
    "估算历史 " + (info.history_tokens || 0) + " token",
    "后端 " + (p.label || p.backend || "unknown") + "（" + (p.match_mode || "?") + "）",
    "窗口 " + (p.max_context ? p.max_context + " token" : "未知"),
    "身份指纹 " + (info.identity || "—"),
    "选择理由：" + (info.strategy_reason || "—"),
  ];
  badge.title = tips.join("\n");
}

// ---------- 上下文压缩事件提示条（实时 + 回放共用） ----------
// 后端只在「真的发生压缩」时推送/落盘：summary 分叉 / 摘要失败兜底裁剪 /
// 窗口保护强制裁剪 / truncate 实际丢条。其余轮次不打扰。
// 数据一律走 SSE 旁路 + agent-history.json（sidecar），不进 context.json 的消息。
function contextEventList(info) {
  if (!info) return [];
  if (Array.isArray(info)) return info.filter(Boolean);
  // 回放优先用累加列表（一轮可能发生多次压缩，例如并行子任务）
  if (Array.isArray(info.context_events) && info.context_events.length) {
    return info.context_events;
  }
  if (info.context_event) return [info.context_event];  // 实时 SSE 的标准事件
  if (info.context) return [info.context];              // 旧数据：单值
  return [info];                                       // 实时 SSE：整体作为候选
}

function ctxEventTime(ev) {
  const s = String((ev && ev.time) || "");
  // "2026-11-19T16:52:03" → "11-19 16:52:03"：回放时一眼看到压缩发生时刻
  return s.length >= 19 ? s.slice(5, 19).replace("T", " ") : s;
}

function buildContextChip(info) {
  if (!info) return null;
  // 实时 SSE 事件携带标准 context_event 时优先用它，保证与落盘内容一致
  const ev = info.context_event || info;
  const kind = ev.kind || (ev.summarized ? "summary"
    : ev.fallback ? "fallback_truncate"
    : ev.guard ? "guard_truncate"
    : (ev.dropped_turns ? "truncate" : ""));
  let label = "";
  if (kind === "summary") {
    label = "上下文压缩 " + (ev.compressed_turns || 0) + " 条 → 1 条摘要"
      + (ev.summary_tokens ? "（" + ev.summary_tokens + " token）" : "")
      + (ev.segments ? " · 累计 " + ev.segments + " 段" : "");
  } else if (kind === "fallback_truncate") {
    label = "上下文压缩：摘要失败，兜底裁剪丢弃中间 " + (ev.dropped_turns || 0) + " 条";
  } else if (kind === "guard_truncate") {
    label = "上下文压缩：后端窗口保护强制裁剪"
      + (ev.dropped_turns ? "，丢弃中间 " + ev.dropped_turns + " 条" : "（未丢条）");
  } else if (kind === "truncate") {
    label = "上下文压缩：丢弃中间 " + (ev.dropped_turns || 0) + " 条"
      + (ev.head_kept ? " · 头部锚 " + ev.head_kept + " 条" : "");
  } else {
    return null;  // 未发生压缩，不显示
  }
  const when = ctxEventTime(ev);
  let text = "🗜 " + (when ? when + " · " : "") + label;
  if (ev.task_index != null) text += " · 子任务 #" + ev.task_index;
  const chip = el("div", "ctx-event-chip", text);
  // 稳定 key：实时用后端生成的 key，回放用落盘里的同一个 key；
  // 老数据没有 key 时退回「时间 + 类型 + 子任务编号」。
  chip.dataset.ctxKey = String(ev.key
    || (String(ev.time || "") + "|" + kind + "|"
        + (ev.task_index == null ? "" : ev.task_index)));
  const tips = [];
  if (ev.time) tips.push("发生时间：" + ev.time);
  if (ev.strategy) tips.push("策略：" + ev.strategy);
  if (ev.note) tips.push(ev.note);
  if (ev.fallback_reason) tips.push("原因：" + ev.fallback_reason);
  if (ev.history_tokens || ev.managed_tokens) {
    tips.push("历史 " + (ev.history_tokens || 0) + " token → 发送 "
      + (ev.managed_tokens || 0) + " token");
  }
  chip.title = tips.join("\n");
  return chip;
}

// 把一条/多条压缩事件插到气泡上方（beforeNode）或容器顶部。
// 实时 SSE 与历史回放共用：同一 key 只渲染一次，刷新重建 DOM 后按落盘数据还原。
function renderContextChips(host, info, beforeNode) {
  if (!host) return;
  const anchor = beforeNode || host.firstChild;
  for (const ev of contextEventList(info)) {
    const chip = buildContextChip(ev);
    if (!chip) continue;
    const key = chip.dataset.ctxKey;
    const dup = Array.prototype.some.call(host.children, (n) =>
      n.classList && n.classList.contains("ctx-event-chip")
      && n.dataset && n.dataset.ctxKey === key);
    if (dup) continue;
    host.insertBefore(chip, anchor || null);
  }
}

// ===================== 助手消息（带保存按钮 + 带入开关） =====================
function addAssistantMessage(text, getTextFn, msgObj) {
  return appendRow("assistant", text, msgObj, getTextFn);
}

// 增量渲染：同一会话切回时不整表重建——已渲染且 id 序列一致的消息保留 DOM，
// 只回放轨迹变化；会话切换（id 对不上）才全量重建并滚到底。
// 懒渲染：历史只渲染底部 LAZY_TAIL 条，更早的折叠成「加载更早」条，点一下展开
// 50 条（长会话首屏 DOM 规模可控，滚动/时间轴逻辑不受影响）。
const LAZY_TAIL = 50;
let lazyExpanded = false;

// 真正会渲染成顶层 .msg[data-mid] 行的消息，口径必须与 renderMessagesFull 的
// 跳过规则完全一致：system 渲染成 .sysnote（无 mid），mem:/tool/tc/steer 不渲染，
// 带 _group 的并行/单任务消息走分栏路径、无法与顶层行一一对应。旧实现对账用的
// vis 含 system/mem/tool/tc，而 DOM 首行恒为第一条 user，导致 sameSession 永不成立、
// 增量分支从未命中（每次 renderMessages 全量重建，lazyExpanded 被重置）。
function isTopLevelRenderable(m) {
  if (!m) return false;
  const id = String(m.id || "");
  if (id.indexOf(":steer:") >= 0) return false;
  if (id.indexOf("mem:") === 0) return false;
  if (m.role === "system" || m.role === "tool") return false;
  if (m.role === "assistant" && m.tool_calls && m.tool_calls.length) return false;
  if (m._group != null) return false;
  return true;
}

function renderMessages(list, traceByMsg) {
  list = list || [];
  const topMsgs = list.filter(isTopLevelRenderable);
  const domRows = logEl.querySelectorAll(":scope > .msg[data-mid]");
  const domIds = Array.from(domRows).map((r) => r.dataset.mid);
  const sameSession = domIds.length > 0 && domIds.length === topMsgs.length &&
    domIds.every((id, i) => id === String(topMsgs[i].id));
  if (sameSession) {
    // 同会话且顶层消息序列一致（如切走又切回 / 后台刷新）：保留 DOM，只回放轨迹。
    // 关键：不在此分支重置 lazyExpanded —— 用户点过「加载更早」展开的历史，
    // 不能被任意一次 chat_done 刷新重新折叠。
    if (!lazyExpanded) collapseLazyTail(list, traceByMsg);
    for (let i = 0; i < topMsgs.length; i++) {
      const m = topMsgs[i];
      if (m.role === "assistant") {
        const trace = traceByMsg && (traceByMsg[m.id] || traceByMsg[String(m.id)]);
        if (trace) renderAgentTrace(domRows[i].querySelector(":scope > .col"), trace);
      }
    }
    syncContextFlags(topMsgs);
    scrollToBottom();
    if (typeof rebuildTurnRail === "function") rebuildTurnRail();
    return;
  }
  lazyExpanded = false;
  logEl.innerHTML = "";
  renderMessagesFull(list, traceByMsg);
}

function syncContextFlags(vis) {
  for (let i = 0; i < vis.length; i++) {
    const m = vis[i];
    const row = logEl.querySelectorAll(":scope > .msg[data-mid]")[i];
    if (row && m) row.classList.toggle("excluded", m.include_in_context === false);
  }
}

function collapseLazyTail(list, traceByMsg) {
  const rows = Array.from(logEl.querySelectorAll(":scope > .msg[data-mid]"));
  if (rows.length <= LAZY_TAIL) return;
  const vis = list.filter(isTopLevelRenderable);
  const keep = rows.slice(rows.length - LAZY_TAIL);
  const dropped = rows.slice(0, rows.length - LAZY_TAIL);
  // 移除前先量高：remove() 之后 offsetHeight 归零，展开时就拿不到补偿值
  const droppedHeight = dropped.reduce((s, r) => s + r.offsetHeight, 0);
  const bar = el("div", "lazy-bar");
  const btn = el("button", "mini", "⌃ 加载更早的 " + dropped.length + " 条消息");
  btn.type = "button";
  btn.addEventListener("click", () => {
    lazyExpanded = true;
    // 展开后 keep[0] 上方多了 droppedHeight、少了 barHeight，
    // scrollTop 补偿这个差值，视口内容才不动（点击时 bar 仍在文档里）
    const anchor = logEl.scrollTop + droppedHeight - bar.offsetHeight;
    for (const r of dropped) {
      const m = vis.find((x) => String(x.id) === r.dataset.mid);
      const trace = m && m.role === "assistant" && traceByMsg
        ? (traceByMsg[m.id] || traceByMsg[String(m.id)]) : null;
      logEl.insertBefore(r, keep[0]);
      if (trace) renderAgentTrace(r.querySelector(":scope > .col"), trace);
      if (m && m.role === "assistant") restoreOrchPanelsInCol(r.querySelector(":scope > .col"), trace);
    }
    bar.remove();
    logEl.scrollTop = anchor;
    if (typeof rebuildTurnRail === "function") rebuildTurnRail();
    updateJumpButtons();
  });
  bar.appendChild(btn);
  for (const r of dropped) r.remove();
  logEl.insertBefore(bar, keep[0]);
}

function renderMessagesFull(list, traceByMsg) {
  // steer 引导消息只服务于发给模型的历史协议，不在对话流里显示：实时路径由
  // steering_applied 事件单独处理，这里必须与之同口径，否则切会话/刷新后会把
  // 引导消息渲染成普通用户气泡（renderMessages 的 vis 过滤了，旧版全量路径没过滤）。
  list = (list || []).filter((m) => !(m && String(m.id || "").indexOf(":steer:") >= 0));
  // 并行任务（带 _group）按「拆分批次 seq + group」归并到同一个分栏块；
  // 其余消息按常规单行渲染。
  let pendingSeq = null;       // 当前正在累积的拆分批次（后端落盘的 _seq）
  let pendingGroup = null;     // 当前正在累积的 group 编号
  let pendingCols = [];        // [{ user, assistant }]
  // 历史回放同样包进「过程区」容器：与实时渲染保持一致的顺序与折叠条。
  // 后端 messages 里子任务项排在父汇总之前，容器先建好，等渲染到父汇总消息时
  // 再挂进那一行的 .col（run_tasks 卡片之后、汇总气泡之前），顺序与实时一致。
  // 一轮里模型可能连续调多次 run_tasks，每次拆分是**独立一块明细**（seq 不同），
  // 各自挂到自己那次调用的汇总气泡之前 —— 旧实现整轮只建一个 holder，
  // 第二批明细只能挤到更后面，回放时脱离所在轮次（用户反馈的问题）。
  let pendingHolder = null;
  let orphanHolder = null;   // 明细区已 flush、还没遇到汇总行时暂存
  const ensureHolder = (n) => {
    if (pendingHolder) return pendingHolder;
    pendingHolder = buildSubtaskHolder(n);
    pendingHolder.dataset.replay = "1";   // 回放产物：不参与实时路径的自动开合
    logEl.appendChild(pendingHolder);
    const cnt = pendingHolder.querySelector(".tasks-holder-count");
    const bar = pendingHolder.querySelector(".tasks-holder-bar");
    if (cnt) cnt.textContent = n + "/" + n;   // 历史任务都已结束，直接标记为完成
    if (bar) bar.classList.add("all-done");
    // 历史明细默认收起：buildSubtaskHolder 建出来就是 collapsed，这里不用
    // 再动。与实时路径「跑完自动收起」的终态一致，切会话回放不刷屏。
    return pendingHolder;
  };
  const flushGroup = () => {
    if (pendingGroup == null) return;
    if (pendingCols.length === 1) {
      // 单任务：仍按普通行渲染，保持简洁，但加宽到整行（与多任务分栏块对齐）
      const { user, assistant } = pendingCols[0];
      const uBubble = addMessage("user", user.content || "", user);
      if (uBubble) uBubble.closest(".msg")?.classList.add("task-single");
      const bubble = addAssistantMessage(assistant.content || "", () => assistant.content || "", assistant);
      const singleRow = bubble && bubble.closest(".msg");
      if (singleRow) singleRow.classList.add("task-single");
      const trace = traceByMsg && (traceByMsg[assistant.id] || traceByMsg[String(assistant.id)]);
      if (trace) renderAgentTrace(bubble.parentElement, trace);
      if (singleRow) restoreOrchPanelsInCol(bubble.parentElement, trace);
    } else {
      // 多任务并行：分栏并排（无停止按钮、无“执行中”态，纯展示）
      const block = el("div", "msg tasks-group");
      block.dataset.group = pendingGroup;
      if (pendingSeq) block.dataset.seq = pendingSeq;   // 回放定位：批次序号
      block.appendChild(el("div", "avatar", "⚡"));
      const colWrap = el("div", "col"); colWrap.style.flex = "1";
      const split = el("div", "task-split");
      colWrap.appendChild(split);
      block.appendChild(colWrap);
      for (const { user, assistant } of pendingCols) {
        const col = buildTaskCol(user.content || "", assistant, { title: assistant._title || "任务" });
        split.appendChild(col);
        // 子任务的思考/工具痕迹按子消息 id 回放（与单条消息一致）
        const trace = traceByMsg && (traceByMsg[assistant.id] || traceByMsg[String(assistant.id)]);
        if (trace) renderAgentTrace(col, trace);
      }
      const holder = ensureHolder(pendingCols.length);
      holder.appendChild(block);
      // 编排 worker 列：按该列工具痕迹里的 orchestrate 调用还原黑板面板
      for (let k = 0; k < pendingCols.length; k++) {
        const a = pendingCols[k].assistant;
        const tr = traceByMsg && (traceByMsg[a.id] || traceByMsg[String(a.id)]);
        if (tr) restoreOrchPanelsInCol(split.children[k], tr);
      }
    }
    pendingSeq = null; pendingGroup = null; pendingCols = [];
  };
  for (const m of list || []) {
    // 工具轨迹（assistant(tool_calls) / role=tool）只服务于「发给模型的历史协议」，
    // 不在对话流里渲染气泡：工具卡片与思考块已由 agent-history.json 的痕迹回放。
    // 必须放在最前面跳过，否则会误触发下面子任务分组的 flushGroup，打乱列顺序。
    if (m.role === "tool" ||
        (m.role === "assistant" && m.tool_calls && m.tool_calls.length)) continue;
    if (String(m.id || "").indexOf("mem:") === 0) continue;  // 记忆预检索块：不渲染成用户气泡
    if (m.role === "system") {
      flushGroup();
      pendingHolder = null; orphanHolder = null;   // 明细区结束，后续消息回到常规顺序
      const c = m.content || "";
      const shown = c.length > 80 ? c.slice(0, 80) + "…" : c;
      logEl.appendChild(el("div", "sysnote", "系统提示：" + shown));
      continue;
    }
    const g = m._group;
    if (g != null) {
      const sq = (typeof m._seq === "number") ? m._seq : 0;
      // 换批次（seq 变）或换组（group 变）都要先把上一块收口，于是
      // 「批次 A 明细 → 批次 A 汇总 → 批次 B 明细 → 批次 B 汇总」各自成块。
      // 注意 group 只在**批次内**唯一（orchestrate 全部 worker 都是 group=0），
      // 所以必须 seq 优先比较，否则跨批次同 group 会被并成一块。
      if (sq !== pendingSeq || g !== pendingGroup) {
        // 先收口上一批明细并暂存容器引用：等本批的汇总气泡渲染出来再安置，
        // 否则多批拆分时前一批的明细会滞留在 logEl 末尾、脱离所在轮次。
        flushGroup();
        if (pendingHolder) orphanHolder = pendingHolder;
        pendingHolder = null;
        pendingSeq = sq; pendingGroup = g;
      }
      if (m.role === "user") pendingCols.push({ user: m, assistant: null });
      else if (m.role === "assistant") {
        // 同一 group 内按出现顺序成对：关联到最近一个尚未配对的 user
        const pair = pendingCols.find(p => p.assistant === null) || pendingCols[pendingCols.length - 1];
        if (pair) pair.assistant = m;
      }
    } else {
      flushGroup();
      const holderToPlace = pendingHolder || orphanHolder;
      pendingHolder = null; orphanHolder = null;   // 明细区结束，后续消息回到常规顺序
      if (m.role === "user") {
        addMessage("user", m.content || "", m);
        // 汇总行缺失（异常历史）时保留引用，等下一条 assistant 再安置
        if (holderToPlace) orphanHolder = holderToPlace;
      } else if (m.role === "assistant") {
        const bubble = addAssistantMessage(m.content || "", () => m.content || "", m);
        const trace = traceByMsg && (traceByMsg[m.id] || traceByMsg[String(m.id)]);
        // 先渲染工具痕迹（run_tasks 卡片插到 bubble 之前），再把明细区插到
        // bubble 之前 —— 于是顺序为 run_tasks 卡片 → 明细区 → 汇总答案。
        if (trace) renderAgentTrace(bubble.parentElement, trace);
        // 编排黑板面板按父消息的 orchestrate 工具痕迹还原（插在工具卡片之后）
        if (trace) restoreOrchPanelsInCol(bubble.parentElement, trace);
        if (holderToPlace) {
          const col = bubble.parentElement;
          col.insertBefore(holderToPlace, bubble);
          const row = bubble.closest(".msg");
          if (row) row.classList.add("final-answer");
        }
      }
    }
  }
  flushGroup();
  // 长会话首屏只渲染底部 LAZY_TAIL 条（历史回放路径专用；实时流式追加不受影响）
  if (!lazyExpanded) collapseLazyTail(list, traceByMsg);
  scrollToBottom();
  // 重放 / 切会话 / 清空后统一重建时间轴
  if (typeof rebuildTurnRail === "function") rebuildTurnRail();
}

