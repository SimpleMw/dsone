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
  + " formatVoiceClock, MIC_SR, VOICE_ERR_MAGIC };", sandbox);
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

// ---------------- 接线断言 ----------------
const read = (f) => fs.readFileSync(path.join(ROOT, f), "utf8");
const html = read("static/index.html");
const css = read("static/styles.css");
const worklet = read("static/voice-worklet.js");
const server = read("app/server.py");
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
ok("接线：服务端 elif 修复 + 流式分支",
  server.indexOf('elif p.path == "/api/voice":') >= 0
  && server.indexOf("voice_mod.tts_stream") >= 0
  && server.indexOf("_VOICE_ERR_MAGIC") >= 0);
ok("接线：旧的一次性整段朗读已移除",
  src.indexOf("new Audio(url)") < 0 && src.indexOf("_voice.playing") < 0);

console.log("\n结果：" + (fail ? "FAIL " + fail : "全部通过"));
process.exit(fail ? 1 : 0);
