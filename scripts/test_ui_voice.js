// 纯 Node 单元自测：语音前端的清洗 / 降采样 / VAD / 分帧流解析 + 接线断言。
// 不启服务、不连模型、不需要浏览器；从 static/app.js 抽出纯函数块跑。
//
//   node scripts/test_ui_voice.js
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const ROOT = path.join(__dirname, "..");
const APP = path.join(ROOT, "static", "app.js");
const src = fs.readFileSync(APP, "utf8");
const a = src.indexOf("// ---------- 语音纯函数");
const b = src.indexOf("// ---------- 语音纯函数结束");
if (a < 0 || b < 0 || b <= a) {
  console.error("FAIL  未能从 app.js 抽出语音纯函数块（锚点变了？）");
  process.exit(1);
}
const sandbox = { TextDecoder, Uint8Array, Int16Array, Float32Array,
                  Math, JSON, console, Number, String };
vm.createContext(sandbox);
vm.runInContext(src.slice(a, b) + "\nthis.__api = { cleanSpeechText,"
  + " downsampleTo16k, voiceRms, voiceVadStep, parseVoiceFrames,"
  + " formatVoiceClock, splitSpeechChunks, MIC_SR, VOICE_ERR_MAGIC };", sandbox);
const api = sandbox.__api;

let fail = 0;
const check = (name, got, want) => {
  const ok = JSON.stringify(got) === JSON.stringify(want);
  if (!ok) fail++;
  console.log((ok ? "PASS  " : "FAIL  ") + name + " = " + JSON.stringify(got)
    + (ok ? "" : "（期望 " + JSON.stringify(want) + "）"));
};
const ok = (name, cond) => check(name, !!cond, true);

// ---------------- 文本清洗 ----------------
const cleaned = api.cleanSpeechText(
  "# 标题\n**加粗** 和 `code`\n```py\nprint(1)\n```\n"
  + "[文档](https://a.b) ![图](x.png) 😀 见 https://x.com/y");
ok("清洗：正文保留", cleaned.indexOf("标题") >= 0
  && cleaned.indexOf("加粗") >= 0 && cleaned.indexOf("code") >= 0
  && cleaned.indexOf("文档") >= 0);
ok("清洗：代码块 / URL / 图片 / emoji / markdown 全去掉",
  cleaned.indexOf("print(1)") < 0 && cleaned.indexOf("http") < 0
  && cleaned.indexOf("😀") < 0 && cleaned.indexOf("**") < 0
  && cleaned.indexOf("```") < 0 && cleaned.indexOf("x.png") < 0);
check("清洗：空输入返回空串", api.cleanSpeechText(null), "");
check("清洗：列表 / 引用符号不进朗读",
  api.cleanSpeechText("- 第一条\n> 引用\n| 表 | 格 |"),
  "第一条 引用 表 格");

// ---------------- 降采样 ----------------
const flat = new Float32Array(48000).fill(0.5);
const ds = api.downsampleTo16k(flat, 48000);
ok("降采样：48k→16k 长度正确", ds.length === 16000);
ok("降采样：幅度保持在 int16 范围", ds[0] > 15000 && ds[0] < 17500);
check("降采样：16k 输入不炸", api.downsampleTo16k(flat, 16000).length, 48000);
check("降采样：非法采样率返回空", api.downsampleTo16k(flat, 0).length, 0);
const zeros = new Float32Array(48000);
ok("降采样：静音仍是静音", api.downsampleTo16k(zeros, 48000).every((v) => v === 0));

// ---------------- VAD / RMS ----------------
check("RMS：静音为 0", api.voiceRms(new Int16Array(1024)), 0);
const half = new Int16Array(1024).fill(16384);
ok("RMS：半幅信号约 0.5", Math.abs(api.voiceRms(half) - 0.5) < 0.01);

const init = { speaking: false, silenceMs: 0, segMs: 0, floor: 0.001 };
const s0 = api.voiceVadStep(init, 0.001, 64, 0.001);
ok("VAD：安静不启段", !s0.start && !s0.state.speaking && !s0.cut);
const s1 = api.voiceVadStep(init, 0.05, 64, 0.001);
ok("VAD：人声启段", s1.start && s1.state.speaking && !s1.cut);
let st = s1.state, cut = false;
for (let i = 0; i < 20; i++) {
  const r = api.voiceVadStep(st, 0.001, 64, 0.001);
  st = r.state;
  if (r.cut) { cut = true; break; }
}
ok("VAD：静音累计约 0.9s 封段", cut && !st.speaking);
let st2 = s1.state;
const r2 = api.voiceVadStep({ ...st2, segMs: 19990 }, 0.05, 64, 0.001);
ok("VAD：单段 20s 强制封段", r2.cut && !r2.state.speaking);
const loudFloor = api.voiceVadStep(init, 0.02, 64, 0.03);
ok("VAD：噪声底高时阈值随之抬升", !loudFloor.start);

// ---------------- 分帧流解析 ----------------
const u32 = (n) => new Uint8Array([
  (n >>> 24) & 255, (n >>> 16) & 255, (n >>> 8) & 255, n & 255,
]);
const frame = (bytes) => {
  const out = new Uint8Array(4 + bytes.length);
  out.set(u32(bytes.length), 0);
  out.set(bytes, 4);
  return out;
};
const cat = (...arrs) => {
  const n = arrs.reduce((s, x) => s + x.length, 0);
  const out = new Uint8Array(n);
  let off = 0;
  for (const x of arrs) { out.set(x, off); off += x.length; }
  return out;
};
const enc = (s) => new TextEncoder().encode(s);
const one = frame(new Uint8Array([1, 2, 3]));
const two = frame(new Uint8Array([4, 5]));
let p = api.parseVoiceFrames(cat(one, two), new Uint8Array(0));
check("分帧：一次到齐解析出两帧", p.frames.map((f) => Array.from(f)),
  [[1, 2, 3], [4, 5]]);
check("分帧：无残留", [p.rest.length, p.error], [0, ""]);
p = api.parseVoiceFrames(one.subarray(0, 5), new Uint8Array(0));
check("分帧：半帧留在 rest", [p.frames.length, p.rest.length], [0, 5]);
p = api.parseVoiceFrames(one.subarray(5), p.rest);
check("分帧：续上后解析完整", [p.frames.length, Array.from(p.frames[0]), p.rest.length],
  [1, [1, 2, 3], 0]);
const errJson = enc(JSON.stringify({ error: "合成炸了" }));
p = api.parseVoiceFrames(cat(u32(api.VOICE_ERR_MAGIC), u32(errJson.length), errJson),
  new Uint8Array(0));
check("分帧：错误帧带出真因", p.error, "合成炸了");
p = api.parseVoiceFrames(u32(0), new Uint8Array(0));
ok("分帧：零长度帧判错", p.error.length > 0);
p = api.parseVoiceFrames(u32(99999999), new Uint8Array(0));
ok("分帧：超大长度帧判错", p.error.length > 0);

// ---------------- 时钟 ----------------
check("时钟：0 秒", api.formatVoiceClock(0), "00:00");
check("时钟：65 秒", api.formatVoiceClock(65), "01:05");
check("时钟：3599 秒", api.formatVoiceClock(3599), "59:59");

// ---------------- 增量朗读切句（2026-12-02） ----------------
check("增量切句：首块成句即发，尾片留在 rest",
  api.splitSpeechChunks("第一句话已经说完。第二句还没完", true),
  { chunks: ["第一句话已经说完。"], rest: "第二句还没完" });
check("增量切句：后续短句合并到约 20 字再发",
  api.splitSpeechChunks("好的。明白。现在开始说明这个问题的来龙去脉，请稍等。", false),
  { chunks: ["好的。明白。现在开始说明这个问题的来龙去脉，请稍等。"], rest: "" });
check("增量切句：无标点长串按 60 字硬切，余量留 rest",
  (() => { const r = api.splitSpeechChunks("啊".repeat(75), false);
           return [r.chunks.length, r.chunks[0].length, r.rest.length]; })(),
  [1, 60, 15]);
check("增量切句：空输入安全", api.splitSpeechChunks("", true),
  { chunks: [], rest: "" });

// ---------------- 接线断言 ----------------
const read = (f) => fs.readFileSync(path.join(ROOT, f), "utf8");
const html = read("static/index.html");
const css = read("static/styles.css");
const worklet = read("static/voice-worklet.js");
const server = read("app/server.py");
// 路由拆分（2026-11 结构治理）后：/api/voice 的 elif 在 routes_core.py，
// tts_stream / 错误帧在 routes_voice.py，_VOICE_ERR_MAGIC 常量仍在 server.py。
const routesCore = read("app/api/routes_core.py");
const routesVoice = read("app/api/routes_voice.py");
ok("接线：AudioWorklet 经 /voice-worklet.js 加载且 0 增益静音",
  src.indexOf('addModule("/voice-worklet.js")') >= 0
  && src.indexOf("mute.gain.value = 0") >= 0);
ok("接线：采集回退 ScriptProcessor 时走抗混叠降采样",
  src.indexOf("createScriptProcessor(4096") >= 0
  && src.indexOf("downsampleTo16k(") >= 0);
ok("接线：朗读走 stream=1 分帧流 + Web Audio 队列",
  src.indexOf("stream: 1") >= 0 && src.indexOf("streamVoiceFrames") >= 0
  && src.indexOf("decodeAudioData") >= 0 && src.indexOf("stopSpeech()") >= 0);
ok("接线：停止 / 切消息统一复位按钮",
  src.indexOf("function stopSpeech()") >= 0
  && src.indexOf("_resetSpeechButton(play.btn)") >= 0);
ok("接线：HUD 三件套齐全",
  html.indexOf('id="voiceHud"') >= 0
  && html.indexOf('id="voiceLevelBar"') >= 0
  && html.indexOf('id="voiceHudStop"') >= 0
  && css.indexOf(".voice-hud-meter") >= 0);
ok("接线：worklet 注册名与 addModule 一致",
  worklet.indexOf('registerProcessor("dsone-pcm16"') >= 0
  && src.indexOf('"dsone-pcm16"') >= 0);
ok("接线：/api/voice 走 elif + tts_stream 流式分支 + 错误帧 magic（路由已拆到 app/api/）",
  routesCore.indexOf('elif p.path == "/api/voice":') >= 0
  && routesVoice.indexOf("voice_mod.tts_stream") >= 0
  && routesVoice.indexOf("_VOICE_ERR_MAGIC") >= 0
  && server.indexOf("_VOICE_ERR_MAGIC") >= 0);
ok("接线：旧的一次性整段朗读已移除",
  src.indexOf("new Audio(url)") < 0 && src.indexOf("_voice.playing") < 0);
ok("接线：合成引擎下拉含 5 个后端（含 matcha / melo）",
  ["auto", "edge", "kokoro", "matcha", "melo"].every(
    (e) => html.indexOf(`value="${e}"`) >= 0)
  && html.indexOf("matcha / melo 为单音色") >= 0);

// ---------------- 语音三开关解耦（2026-12-02） ----------------
// 原「🎧 语音对话模式」捆绑自动发送 + 自动朗读 + voice_mode 降级，现拆成三个独立开关。
const iTop = html.indexOf('class="topbar"');
const iRead = html.indexOf('id="voiceAutoReadBtn"');
const iComposer = html.indexOf('class="composer"');
ok("接线：三个语音开关按钮齐全，🔊 自动朗读在顶栏右上角",
  html.indexOf('id="voiceAutoSendBtn"') >= 0
  && html.indexOf('id="voiceAutoBtn"') >= 0
  && iTop >= 0 && iRead > iTop && iRead < iComposer
  && html.indexOf('id="clearBtn"') < iRead);
ok("接线：独立开关不触发 voice_mode 降级（Agent 模式完整保留）",
  src.indexOf("voice_mode: _voice.auto || undefined") >= 0
  && src.indexOf("voice_mode: _voice.autoSend") < 0
  && src.indexOf("voice_mode: _voice.autoRead") < 0);
ok("接线：done 分别按 autoRead / autoSend 解耦朗读与排队",
  src.indexOf("if (_voice.auto || _voice.autoRead)") >= 0
  && src.indexOf("if (_voice.auto || _voice.autoSend)") >= 0
  && src.indexOf("if ((_voice.auto || _voice.autoSend) && d.text.trim())") >= 0);
ok("接线：两个独立开关持久化到 localStorage",
  src.indexOf('_voicePref("auto_send", _voice.autoSend)') >= 0
  && src.indexOf('_voicePref("auto_read", _voice.autoRead)') >= 0
  && src.indexOf('_readVoicePref("auto_read")') >= 0
  && src.indexOf('localStorage.setItem("dsone_voice_"') >= 0);
ok("接线：🎧 与独立开关统一绘制 + 新按钮纳入显隐",
  src.indexOf("function _paintVoiceToggles()") >= 0
  && src.indexOf('getElementById("voiceAutoSendBtn")') >= 0
  && src.indexOf('getElementById("voiceAutoReadBtn")') >= 0);
// TDZ 回归防线：_voice 是 const，initVoiceAutoToggles() 提前调用会抛
// ReferenceError 并中断整个 app.js 顶层执行（页面直接失效）。
const voiceInitCalls = src.match(/^[ \t]*initVoiceAutoToggles\(\);[ \t]*$/gm) || [];
const iVoiceDef = src.indexOf("const _voice = {");
const iVoiceInit = src.search(/^[ \t]*initVoiceAutoToggles\(\);[ \t]*$/m);
ok("接线：initVoiceAutoToggles() 只在 const _voice 之后调用一次（防 TDZ 中断整个 app.js）",
  iVoiceDef >= 0 && voiceInitCalls.length === 1 && iVoiceInit > iVoiceDef);
ok("接线：开启态 .on 高亮样式存在且位于窄屏 media 之前",
  css.indexOf(".btn.on, .send.on") >= 0
  && css.indexOf(".btn.on, .send.on") < css.lastIndexOf("@media"));

// ---------------- 增量朗读接线（2026-12-02） ----------------
ok("接线：delta 送增量 / done 冲刷 / retract 撤回 / 两条 finally 兜底",
  src.indexOf("feedLiveSpeech(acc);") >= 0
  && src.indexOf("abortLiveSpeech(acc);") >= 0
  && src.indexOf("if (S && S.play) flushLiveSpeech(acc);") >= 0
  && (src.match(/flushLiveSpeech\(acc\);/g) || []).length >= 3);
ok("接线：撤回后前缀视为已处理，不重读旧内容",
  src.indexOf("function abortLiveSpeech(acc)") >= 0
  && src.indexOf("sentLen: acc.text.length, buf: \"\", first: true") >= 0);
ok("接线：单播放会话帧队列 + 句子串行泵 + 停止唤醒 + 不污染整段缓存",
  src.indexOf("function _liveSpeechFrames(play)") >= 0
  && src.indexOf("function _liveSpeechPump(play)") >= 0
  && src.indexOf("await _fetchLiveSentence(play, s)") >= 0
  && src.indexOf("play.live.frames.push(f)") >= 0
  && src.indexOf("if (play.frames.length && play.key && !play.live)") >= 0
  && (src.match(/_wakeLiveSpeech\(play\)/g) || []).length >= 4);
ok("接线：手动点朗读仍走原整段流式路径",
  src.indexOf("async function speakBubble(btn, getTextFn)") >= 0
  && src.indexOf("streamVoiceFrames(r.body)") >= 0);

(async () => {
  // -------- 增量朗读流水线模拟：不发真实请求，验证帧队列 / 句子泵不死锁 --------
  const liveSrc = src.slice(src.indexOf("// --------------------------- 增量朗读"));
  const requests = [], played = [];
  const liveBox = {
    _voice: { auto: true, autoRead: false, play: null, cache: new Map(),
              token: 0, sid: 47, speed: 1.3 },
    cleanSpeechText: api.cleanSpeechText,
    splitSpeechChunks: api.splitSpeechChunks,
    toast: () => {},
    document: { createElement: () => ({ title: "" }) },
    AbortController, Promise, Math, String, Number, JSON, Uint8Array,
    console, setTimeout,
    streamVoiceFrames: async function* (body) {
      for (const f of body.frames) yield f;
    },
    fetch: async (url, opt) => {
      const text = JSON.parse(opt.body).text;
      requests.push(text);
      return { ok: true, headers: { get: () => "application/octet-stream" },
               body: { frames: ["f:" + text.slice(0, 4)] } };
    },
    playSpeechFrames: async (play, frames) => {
      for await (const f of frames) played.push(f);
      liveBox.finishSpeech(play);
    },
    finishSpeech: (play) => {
      if (play.done) return;
      play.done = true;
      liveBox.__live._wakeLiveSpeech(play);
      if (liveBox._voice.play === play) liveBox._voice.play = null;
    },
    stopSpeech: () => {
      const play = liveBox._voice.play;
      if (!play) return;
      play.done = true;
      liveBox.__live._wakeLiveSpeech(play);
      if (liveBox._voice.play === play) liveBox._voice.play = null;
    },
  };
  vm.createContext(liveBox);
  vm.runInContext(liveSrc + "\n;this.__live = { feedLiveSpeech, flushLiveSpeech,"
    + " abortLiveSpeech, _wakeLiveSpeech };", liveBox);
  const L = liveBox.__live;

  const acc = { text: "" };
  acc.text += "第一句话已经说完。";           L.feedLiveSpeech(acc);
  acc.text += "第二句话也说完，内容稍微长一点了。"; L.feedLiveSpeech(acc);
  acc.text += "末尾没有标点";                 L.feedLiveSpeech(acc);
  L.flushLiveSpeech(acc);
  await new Promise((r) => setTimeout(r, 120));
  ok("增量流水线：首块立刻送合成，不等 done",
    requests.length > 0 && requests[0] === "第一句话已经说完。");
  ok("增量流水线：正文不丢，含末尾无标点残句",
    requests.join("").indexOf("第二句话") >= 0
    && requests.join("").indexOf("末尾没有标点") >= 0);
  check("增量流水线：每句产出的帧都被播放且顺序不乱",
    played, requests.map((t) => "f:" + t.slice(0, 4)));
  ok("增量流水线：flush 后队列正常收尾，无悬挂",
    liveBox._voice.play === null);

  // delta_retract：撤回正文不再新增请求，后续最终答案从新前缀起算
  const acc2 = { text: "" };
  acc2.text += "这是工具轮被撤回的答案。";
  L.feedLiveSpeech(acc2);
  acc2.text = acc2.text.replace("这是工具轮被撤回的答案。", "");
  L.abortLiveSpeech(acc2);
  requests.length = 0;
  acc2.text += "真正的最终答案第一句。";
  L.feedLiveSpeech(acc2);
  L.flushLiveSpeech(acc2);
  await new Promise((r) => setTimeout(r, 120));
  ok("增量流水线：retract 后不重读被撤正文",
    requests.join("").indexOf("被撤回") < 0
    && requests.join("").indexOf("最终答案") >= 0);
  ok("增量流水线：retract 后新一轮正常收尾",
    liveBox._voice.play === null);

  console.log("\n结果：" + (fail ? "FAIL " + fail : "全部通过"));
  process.exit(fail ? 1 : 0);
})();
