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
import tempfile
import types
import wave
from pathlib import Path
from unittest import mock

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
from app import config as _cfg_mod  # noqa: E402
from app.config import get_voice_config  # noqa: E402
from app.config import _VOICE_DEFAULTS  # noqa: E402
# 测试不依赖用户 ~/.dsone/config.json：把 voice 段替换为代码默认值，
# 否则用户改过 tts_sid 等字段时断言会随环境漂移（原地改，保证
# voice.default_sid()/status() 等内部调用也看到同一份配置）。
_cfg_mod._APP_CONFIG["voice"] = dict(_VOICE_DEFAULTS)
cfg = get_voice_config()
check("config：新增键都在默认值里",
      {"vad_threshold", "vad_min_silence", "tts_chunk_chars",
       "tts_cache_size", "tts_threads"} <= set(cfg), sorted(cfg))
check("音色：默认中文女声 zf_xiaoxiao",
      cfg.get("tts_sid") == 47 and voice.default_sid() == 47
      and voice.voice_name(47) == "zf_xiaoxiao", cfg.get("tts_sid"))
_kok_cfg = dict(cfg)
_kok_cfg["tts_engine"] = "kokoro"
with mock.patch.object(voice, "get_voice_config", lambda: dict(_kok_cfg)):
    check("音色：中文候选 8 个（4 女 + 4 男）sid / 名称对应",
          [(v["sid"], v["name"]) for v in voice.voice_choices()] == [
              (47, "zf_xiaoxiao"), (46, "zf_xiaoni"),
              (45, "zf_xiaobei"), (48, "zf_xiaoyi"),
              (49, "zm_yunjian"), (50, "zm_yunxi"),
              (51, "zm_yunxia"), (52, "zm_yunyang")], voice.voice_choices())
    check("音色：候选 sid 全部在 VOICE_NAMES 有效范围内",
          all(0 <= v["sid"] < len(voice.VOICE_NAMES)
              and voice.voice_name(v["sid"]) == v["name"]
              for v in voice.voice_choices()))
    check("status：暴露当前音色与候选表",
          voice.status().get("tts_sid") == 47
          and voice.status().get("tts_voice") == "zf_xiaoxiao"
          and len(voice.status().get("tts_voices", [])) == 8)
check("音色：sid 边界与非法值回退",
      voice.voice_name(53) == "em_santa"
      and voice.voice_name(99) == "unknown"
      and voice.voice_name("x") == "unknown")
_index_now = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
_app_js_now = (ROOT / "static" / "app-voice.js").read_text(encoding="utf-8")
check("设置面板：Kokoro 下拉含 4 男声、无越界 55、48 拼写正确",
      all(f'value="{s}"' in _index_now for s in (45, 46, 47, 48, 49, 50, 51, 52))
      and 'value="55"' not in _index_now
      and "48 — zf_xiaoyi 晓伊" in _index_now
      and "48 — zf_xiaoxia " not in _index_now)
check("设置面板：edge 下拉只列实测存在的音色",
      "zh-CN-YunyangNeural" in _index_now
      and "zh-CN-XiaomoNeural" not in _index_now
      and "zh-CN-XiaomoNeural" not in _app_js_now)

# ---------------- 4b. 多本地引擎（纯逻辑，不加载模型） ----------------
def _engine_cfg(engine):
    c = dict(cfg)
    c["tts_engine"] = engine
    return mock.patch.object(voice, "get_voice_config", lambda: dict(c))


for _e in ("auto", "edge", "kokoro", "matcha", "melo"):
    with _engine_cfg(_e):
        check(f"引擎：{_e} 被正确识别", voice._tts_engine() == _e)
with _engine_cfg("not-exist"):
    check("引擎：未知值回退 auto", voice._tts_engine() == "auto")

for _e, _name in (("matcha", "matcha-zh-en"), ("melo", "melo-zh-en")):
    with _engine_cfg(_e):
        _choices = voice.voice_choices()
        check(f"{_e}：单音色候选 sid=0", len(_choices) == 1
              and _choices[0]["sid"] == 0 and _choices[0]["name"] == _name,
              _choices)
        check(f"{_e}：忽略配置里的 Kokoro sid",
              voice._effective_sid(47) == 0
              and voice._effective_sid(None) == 0
              and voice._local_model() == _e)
with _engine_cfg("auto"):
    check("auto 在线失败回退仍用 Kokoro",
          voice._local_model() == "kokoro"
          and voice._effective_sid(None) == 47)

check("数字归一化：日期不再被读成 121 月",
      voice.normalize_local_digits("今天是 2026 年 12 月 3 日")
      == "今天是 二零二六年 十二月 三日",
      voice.normalize_local_digits("今天是 2026 年 12 月 3 日"))
check("数字归一化：订单号逐位、小数、百分比",
      voice.normalize_local_digits("订单 12345，耗时 1.5 秒，接通率 98%")
      == "订单 一二三四五，耗时 一点五 秒，接通率 百分之九十八",
      voice.normalize_local_digits("订单 12345，耗时 1.5 秒，接通率 98%"))
check("数字归一化：英文单词与标点不变",
      voice.normalize_local_digits("let's go together, API v2")
      == "let's go together, API v二",
      voice.normalize_local_digits("let's go together, API v2"))

_vsrc = (ROOT / "app" / "voice.py").read_text(encoding="utf-8")
_cfgsrc = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
check("配置：voice 字段白名单已放开 matcha / melo",
      '("auto", "edge", "kokoro", "matcha", "melo")' in _cfgsrc)
check("Matcha：挂英文 IPA 词表修 OOV（标贝版不能这样补）",
      "MATCHA_EN_LEXICON" in _vsrc and "def _matcha_en_lexicon" in _vsrc)
check("Matcha：英文词表支持 Kokoro 目录回退，status 暴露自检字段",
      "KOKORO_DIRNAME" in _vsrc.split("def _matcha_en_lexicon")[1]
      .split("def _build_matcha_tts")[0]
      and '"tts_en_lexicon"' in _vsrc)
check("Matcha / Melo：中文数字归一化只对本地新引擎生效",
      'if _local_model() != "kokoro":' in _vsrc)
check("引擎切换：配置热生效会重建单例、采样率随引擎",
      "_tts_model_key" in _vsrc and "_tts_sr = int(engine.sample_rate" in _vsrc)
check("设置面板：新增 matcha / melo 下拉",
      'value="matcha"' in _index_now and 'value="melo"' in _index_now)
_md = ROOT / "models" / "voice"
check("模型部署：Matcha 声码器 / 英文词表（两处任一）/ Melo 主模型就位",
      (_md / voice.MATCHA_DIRNAME / voice.MATCHA_VOCODER).is_file()
      and bool(voice._matcha_en_lexicon())
      and (_md / voice.MELO_DIRNAME / "model.onnx").is_file())

# ---------------- 4c. Matcha zh-en 修复版：定稿默认 + 词表自愈 ----------------
from app import config as app_config  # noqa: E402

check("定稿：项目默认 tts_engine=matcha / tts_chunk_chars=40",
      app_config._VOICE_DEFAULTS["tts_engine"] == "matcha"
      and app_config._VOICE_DEFAULTS["tts_chunk_chars"] == 40)
_ex_cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
check("定稿：config.example.json 同步为 matcha / 40",
      _ex_cfg["voice"]["tts_engine"] == "matcha"
      and _ex_cfg["voice"]["tts_chunk_chars"] == 40)


def _fake_sherpa(made):
    """只提供 _build_matcha_tts 用到的构造器，不加载任何 ONNX。"""
    def _matcha_cfg():
        o = types.SimpleNamespace()
        made.append(o)
        return o
    return types.SimpleNamespace(
        OfflineTtsMatchaModelConfig=_matcha_cfg,
        OfflineTtsModelConfig=lambda: types.SimpleNamespace(),
        OfflineTtsConfig=lambda: types.SimpleNamespace(),
        OfflineTts=lambda cfg: types.SimpleNamespace(cfg=cfg, sample_rate=16000),
    )


def _build_with_layout(en_in_matcha, en_in_kokoro):
    with tempfile.TemporaryDirectory() as td:
        md = Path(td) / voice.MATCHA_DIRNAME
        kd = Path(td) / voice.KOKORO_DIRNAME
        md.mkdir(); kd.mkdir()
        for n in ("model-steps-3.onnx", voice.MATCHA_VOCODER,
                  "tokens.txt", "lexicon.txt"):
            (md / n).touch()
        if en_in_matcha:
            (md / voice.MATCHA_EN_LEXICON).touch()
        if en_in_kokoro:
            (kd / voice.MATCHA_EN_LEXICON).touch()
        made = []
        with mock.patch.object(voice, "_voice_dir", lambda: td):
            engine = voice._build_matcha_tts(_fake_sherpa(made))
            en_path = voice._matcha_en_lexicon()
        return made[0].lexicon, en_path, engine.sample_rate


_lex, _en, _sr = _build_with_layout(False, True)
check("词表自愈：Matcha 目录缺英文词表时回退 Kokoro 同名文件",
      _lex.count(",") == 1 and voice.MATCHA_DIRNAME in _lex
      and voice.KOKORO_DIRNAME in _lex
      and voice.MATCHA_EN_LEXICON in _en and _sr == 16000, _lex)
_lex, _, _ = _build_with_layout(True, True)
check("词表自愈：Matcha 目录自带英文词表时优先用本地",
      voice.MATCHA_DIRNAME in _lex.split(",")[1], _lex)
_lex, _en, _ = _build_with_layout(False, False)
check("词表自愈：两处都缺时只挂中文词表且不编造路径",
      _lex.endswith("lexicon.txt") and "," not in _lex and _en == "",
      (_lex, _en))

with _engine_cfg("matcha"):
    with mock.patch.object(voice, "_matcha_en_lexicon", lambda: ""):
        check("status：词表缺失时 tts_en_lexicon=false",
              voice.status()["tts_en_lexicon"] is False)
    with mock.patch.object(voice, "_matcha_en_lexicon", lambda: "some/path"):
        check("status：词表就位时 tts_en_lexicon=true",
              voice.status()["tts_en_lexicon"] is True)
with _engine_cfg("kokoro"):
    check("status：非 Matcha 引擎不报英文词表可用",
          voice.status()["tts_en_lexicon"] is False)

# ---------------- 5. 静态接线断言 ----------------
server = server_code()
app_js = (ROOT / "static" / "app-voice.js").read_text(encoding="utf-8")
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

# ---------------- edge 块级流式（离线模拟，不联网、不依赖模型） ----------------
# 用假的 edge_tts / miniaudio 复现「MP3 包边下边解码」：验证多帧、PCM 连续、
# 非 audio 消息跳过、取消静默收尾，以及 HTTP stream=1 的接线。
import inspect  # noqa: E402
import queue as _queue  # noqa: E402
import threading as _threading  # noqa: E402
import types  # noqa: E402
from unittest import mock  # noqa: E402

_PACK = 720          # 每个假 MP3 包字节数
_SAMPLES = 1440      # 每包解码出的 int16 样本数（0.06s @ 24kHz）


class _FakeCommunicate:
    last_rate = None

    def __init__(self, text, voice, rate=None):
        _FakeCommunicate.last_rate = rate

    async def stream(self):
        for i in range(20):
            yield {"type": "audio", "data": bytes([i & 0xFF]) * _PACK}
        yield {"type": "WordBoundary", "text": "x"}   # 非音频消息必须跳过

    async def save(self, path):
        with open(path, "wb") as f:
            f.write(b"\x00" * _PACK)


def _fake_decode(data, output_format=None, nchannels=1, sample_rate=24000):
    return types.SimpleNamespace(samples=b"\x00" * (len(data) // _PACK * _SAMPLES * 2))


_fake_edge = types.ModuleType("edge_tts")
_fake_edge.Communicate = _FakeCommunicate
_fake_mini = types.ModuleType("miniaudio")
_fake_mini.SampleFormat = types.SimpleNamespace(SIGNED16=1)
_fake_mini.decode = _fake_decode
_fake_mini.decode_file = lambda path, **kw: _fake_decode(b"\x00" * _PACK)
_fake_modules = {"edge_tts": _fake_edge, "miniaudio": _fake_mini}

with mock.patch.dict(sys.modules, _fake_modules):
    _q = _queue.Queue()
    _ev = _threading.Event()
    n_frames = voice._edge_stream_to_queue("测试文本。", "zh-CN-XiaoyiNeural",
                                           1.3, _q, _ev)
    frames = []
    while not _q.empty():
        frames.append(_q.get_nowait())
    check("edge 增量：20 个 MP3 包切成 3 帧（8/8/4）",
          n_frames == 3 and len(frames) == 3, f"n={n_frames}, len={len(frames)}")
    check("edge 增量：语速映射 rate=+30%", _FakeCommunicate.last_rate == "+30%",
          _FakeCommunicate.last_rate)
    check("edge 增量：每帧都是 24kHz 单声道完整 WAV",
          all(f[:4] == b"RIFF" and f[8:12] == b"WAVE"
              and struct.unpack("<I", f[24:28])[0] == 24000
              and struct.unpack("<H", f[22:24])[0] == 1 for f in frames))
    total_samples = sum((len(f) - 44) // 2 for f in frames)
    check("edge 增量：PCM 连续无重复无丢失",
          total_samples == 20 * _SAMPLES, total_samples)

    _q2, _ev2 = _queue.Queue(), _threading.Event()
    _ev2.set()   # 用户点停止：不得抛异常、不得产出半截帧
    try:
        n2 = voice._edge_stream_to_queue("测试文本。", "zh-CN-XiaoyiNeural",
                                         1.0, _q2, _ev2)
        check("edge 增量：取消时静默收尾", n2 == 0 and _q2.empty(), n2)
    except Exception as e:  # noqa: BLE001
        check("edge 增量：取消时静默收尾", False, repr(e))

    _cfg = dict(voice.get_voice_config())
    _cfg.update(tts_engine="edge", tts_chunk_chars=40,
                tts_edge_voice="zh-CN-XiaoyiNeural")
    with mock.patch.object(voice, "get_voice_config", lambda: dict(_cfg)):
        voice._tts_cache.clear()
        inc = list(voice.tts_stream("这是一句用于验证增量帧的文本。",
                                    incremental=True))
        check("edge 增量：stream=1 路径产出多帧 WAV",
              len(inc) == 3 and all(f[:4] == b"RIFF" for f in inc), len(inc))
        voice._tts_cache.clear()
        old = list(voice.tts_stream("这是一句用于验证增量帧的文本。"))
        check("edge 整块：非流式路径仍是一块一帧", len(old) == 1, len(old))
        voice._tts_cache.clear()

check("edge 增量：tts_stream 默认 incremental=False（不改旧调用）",
      inspect.signature(voice.tts_stream).parameters["incremental"].default is False)
check("edge 增量：HTTP stream=1 已开启增量",
      "incremental=True" in (ROOT / "app" / "api" / "routes_voice.py").read_text(encoding="utf-8"))
check("edge 增量：缓存 key 区分增量与整块",
      "bool(incremental)" in (ROOT / "app" / "voice.py").read_text(encoding="utf-8"))

print(f"\n结果：PASS {PASS} / FAIL {FAIL} / SKIP {SKIP}")
sys.exit(1 if FAIL else 0)
