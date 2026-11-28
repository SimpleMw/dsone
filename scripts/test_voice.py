"""
语音能力自测：断句 / 清洗 / WAV 编码 / ASR 回环 / 流式 TTS / 缓存 / 接线。

    D:/soft/miniconda/envs/myenv/python.exe scripts/test_voice.py
    DSONE_VOICE_SKIP_MODELS=1 ...   # 只跑不依赖模型的逻辑与静态断言

模型存在时额外跑真实识别与合成回环（约 10~20s）；模型缺失自动跳过。
不写 config.json、不启服务、不改任何用户数据。
"""
from __future__ import annotations
from server_sources import server_code, server_ast  # noqa: E402

import json
import os
import struct
import sys
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import voice  # noqa: E402

PASS = 0
FAIL = 0
SKIP = 0


def check(name, cond, extra=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print("PASS  " + name)
    else:
        FAIL += 1
        print("FAIL  " + name + (("  -> " + str(extra)) if extra else ""))


def skip(name, why):
    global SKIP
    SKIP += 1
    print("SKIP  " + name + "（" + why + "）")


# ---------------- 1. 文本清洗 / 分句 ----------------
t = voice.clean_tts_text(
    "# 标题\n**加粗** 和 `code`\n```py\nprint(1)\n```\n"
    "[文档](https://a.b) ![图](x.png) 😀 见 https://x.com/y")
check("清洗：去掉 markdown 标记", "**" not in t and "`" not in t and "#" not in t)
check("清洗：代码块整块跳过", "print(1)" not in t)
check("清洗：链接只留文字", "文档" in t and "https://" not in t and "www." not in t)
check("清洗：emoji 去掉", "😀" not in t)
check("清洗：保留正文", "标题" in t and "加粗" in t and "code" in t)

parts = voice.split_tts_text("第一句。第二句！第三句？", 120)
check("分句：按中文标点断句", parts == ["第一句。第二句！第三句？"], parts)
long = voice.split_tts_text("甲" * 300 + "。", 120)
check("分句：超长句按块切且不丢字", len(long) >= 3
      and all(len(x) <= 120 for x in long)
      and "".join(long).count("甲") == 300, long)
check("分句：空文本返回空列表", voice.split_tts_text("  \n ") == [])
check("ASR 文本：去掉 SenseVoice 标签",
      voice._clean_asr_text("<|zh|><|NEUTRAL|>你好 😊") == "你好")
check("ASR 拼接：中文不加空格", voice._join_parts(["你好", "世界"]) == "你好世界")
check("ASR 拼接：英文补空格",
      voice._join_parts(["hello", "world"]) == "hello world")

# ---------------- 2. WAV 编码 ----------------
sil = np.zeros(100, dtype="<i2")
w = voice._pcm16_wav(sil, 24000)
check("WAV：RIFF/WAVE 头", w[:4] == b"RIFF" and w[8:12] == b"WAVE")
check("WAV：长度 = 44 + 数据", len(w) == 44 + 200, len(w))
check("WAV：采样率写入 fmt", struct.unpack("<I", w[24:28])[0] == 24000)
joined = voice._concat_wavs([w, w])
check("WAV：多帧合并带句间静音",
      joined[:4] == b"RIFF" and len(joined) > 2 * len(w) - 44,
      len(joined))

# ---------------- 3. 断句（纯算法，不依赖模型） ----------------
sr = 16000
tone = (np.sin(2 * np.pi * 200 * np.arange(sr) / sr) * 8000).astype("<i2")
quiet = np.zeros(sr, dtype="<i2")
segs = voice._energy_segments(np.concatenate([quiet, tone, quiet]))
check("能量法：检出中间语音段", 1 <= len(segs) <= 2, segs)
check("能量法：段边界合法且带 padding",
      all(0 <= s < e <= 3 * sr for s, e in segs), segs)
check("能量法：全静音不产生段",
      voice._energy_segments(np.zeros(sr * 2, dtype="<i2")) == [])

# ---------------- 4. 状态 / 配置 ----------------
st = voice.status()
check("status：声明流式能力", st.get("stream") is True)
check("status：暴露 VAD 与预热状态",
      {"vad", "ready", "loading", "vad_model"} <= set(st), st)
from app.config import get_voice_config  # noqa: E402
cfg = get_voice_config()
check("config：新增键都在默认值里",
      {"vad_threshold", "vad_min_silence", "tts_chunk_chars",
       "tts_cache_size", "tts_threads"} <= set(cfg), sorted(cfg))
check("音色：默认中文女声 zf_xiaoxiao",
      cfg.get("tts_sid") == 47 and voice.default_sid() == 47
      and voice.voice_name(47) == "zf_xiaoxiao", cfg.get("tts_sid"))
check("音色：中文女声候选 sid / 名称对应",
      [(v["sid"], v["name"]) for v in voice.voice_choices()] == [
          (47, "zf_xiaoxiao"), (46, "zf_xiaoni"),
          (45, "zf_xiaobei"), (48, "zf_xiaoyi")], voice.voice_choices())
check("音色：sid 边界与非法值回退",
      voice.voice_name(53) == "em_santa"
      and voice.voice_name(99) == "unknown"
      and voice.voice_name("x") == "unknown")
check("status：暴露当前音色与候选表",
      st.get("tts_sid") == 47 and st.get("tts_voice") == "zf_xiaoxiao"
      and len(st.get("tts_voices", [])) == 4, st)

# ---------------- 5. 静态接线断言 ----------------
server = server_code()
app_js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")
index = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
css = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
worklet = (ROOT / "static" / "voice-worklet.js")
check("接线：/api/voice 是 elif（不再二次响应）",
      'elif p.path == "/api/voice":' in server)
check("接线：server 有流式 TTS 与错误帧",
      "voice_mod.tts_stream" in server
      and 'struct.pack(">I", len(wav))' in server
      and "_VOICE_ERR_MAGIC" in server)
check("接线：前端引用 AudioWorklet 与分帧解析",
      "/voice-worklet.js" in app_js and "parseVoiceFrames" in app_js
      and "stream: 1" in app_js)
check("接线：朗读按钮恒创建 + HUD",
      "tts-btn" in app_js and 'id="voiceHud"' in index
      and 'id="voiceHudStop"' in index and ".voice-hud" in css)
check("接线：旧实现已清除",
      "_voice.playing" not in app_js and "_downsampleTo16k" not in app_js)
check("接线：worklet 注册名一致",
      worklet.is_file()
      and 'registerProcessor("dsone-pcm16"' in worklet.read_text(encoding="utf-8"))
example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
check("接线：config.example.json 含 voice 段",
      example.get("voice", {}).get("tts_cache_size") == 24)
check("接线：config.example.json 默认音色为女声",
      example.get("voice", {}).get("tts_sid") == 47)
check("接线：/api/tts 缺省 sid 走配置默认音色",
      'data.get("sid", voice_mod.default_sid())' in server)
# 回归：新增 voice 面板时 GET/POST /api/config 都调用了这两个函数，
# 一旦漏在 .config 的 import 清单里，请求线程会抛 NameError、连接被直接掐断，
# 前端所有依赖 /api/config 的面板（Agent 工具 / 模型 / MCP…）会一起空白。
_cfg_import_line = next((ln for ln in server.splitlines()
                         if ln.startswith("from .config import")), "")
_cfg_imports = {x.strip() for x in _cfg_import_line.split("import", 1)[-1].split(",")}
check("接线：/api/config 语音读写函数已导入（缺失会打挂整个配置接口）",
      {"get_voice_config", "save_voice_config"} <= _cfg_imports,
      sorted(_cfg_imports))
check("接线：GET/POST /api/config 都回显 voice",
      server.count('"voice": get_voice_config()') >= 2)

# ---------------- 6. 真实模型回环（可选） ----------------
vdir = Path(voice._voice_dir())
sv = vdir / voice.SV_DIRNAME / "model.int8.onnx"
kk = vdir / voice.KOKORO_DIRNAME / "model.int8.onnx"
zh = vdir / voice.SV_DIRNAME / "test_wavs" / "zh.wav"
if os.environ.get("DSONE_VOICE_SKIP_MODELS") == "1":
    skip("模型回环", "DSONE_VOICE_SKIP_MODELS=1")
elif not (sv.is_file() and kk.is_file() and zh.is_file()):
    skip("模型回环", "模型文件不全")
else:
    try:
        import sherpa_onnx  # noqa: F401
    except ImportError:
        skip("模型回环", "未安装 sherpa_onnx")
    else:
        with wave.open(str(zh), "rb") as f:
            pcm = f.readframes(f.getnframes())
        r = voice.asr(pcm)
        check("ASR：真实中文音频识别", "早上9点" in r["text"] or "9点" in r["text"], r)
        check("ASR：走 Silero VAD", r["vad"] == "silero", r)
        r0 = voice.asr(b"\x00" * sr * 2)
        check("ASR：全静音不幻觉出文字", r0["text"] == "" and r0["empty"], r0)

        text = "你好，这是语音测试。第二句包含 English 和 123 元。"
        frames = list(voice.tts_stream(text))
        # edge/auto 按「块」合成（短文本一整块 = 一帧），Kokoro 的
        # generate(callback) 按句回调（两句 = 两帧）；两种引擎都合法。
        _mode = voice._tts_engine()
        _min_frames = 1 if _mode in ("edge", "auto") else 2
        check("TTS：流式产出 WAV 帧（edge 按块 / Kokoro 按句）",
              len(frames) >= _min_frames,
              f"engine={_mode}, frames={len(frames)}")
        check("TTS：每帧都是完整 WAV",
              all(f[:4] == b"RIFF" and f[8:12] == b"WAVE" for f in frames))
        check("TTS：缓存命中不再合成",
              list(voice.tts_stream(text)) == frames)
        single = voice.tts(text)
        check("TTS：非流式接口仍返回单 WAV",
              single[:4] == b"RIFF" and len(single) > 44)
        gen = voice.tts_stream("第一句。第二句。第三句。第四句。")
        first = next(gen)
        gen.close()   # 模拟用户点停止：不得抛异常、不得卡死
        check("TTS：中途停止可安全关闭生成器", first[:4] == b"RIFF")

print(f"\n结果：PASS {PASS} / FAIL {FAIL} / SKIP {SKIP}")
sys.exit(1 if FAIL else 0)
