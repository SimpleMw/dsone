"""本地语音能力：SenseVoice 识别（ASR）+ 朗读（TTS，在线 / Kokoro / Matcha / Melo）。

设计要点（2026-11-28 重构，2026-12-03 扩展多本地引擎）
  * 断句交给 Silero VAD（models/voice/silero_vad.onnx），不再用固定阈值能量法；
    模型缺失时才回退自适应能量法。段前后加 padding，避免吃掉首尾字。
  * ASR 输入统一 float32 / 32768 归一化数组（sherpa_onnx 的约定格式），
    不再把 int16 列表 .tolist() 进去。
  * TTS 后端由 voice.tts_engine 选择，默认 matcha：edge / auto 走在线，
    kokoro / matcha / melo 走本地 sherpa-onnx。三者共用同一套逐句流式 WAV
    帧协议，采样率由引擎实际 sample_rate 写入 WAV 头，前端 decodeAudioData
    自适应。
  * Kokoro 用完整配置：三语言 lexicon + 中文 date/number/phone FST +
    dict_dir + num_threads，中英混读、数字、电话、日期读法才正确。
  * Matcha（matcha-icefall-zh-en，16kHz）中文音质好且首帧约 0.05s，但官方
    转换包只带中文 lexicon，英文单词会被当 OOV 跳过；这里额外挂上
    lexicon-us-en.txt（IPA 音素集与它的 tokens 兼容）才真正支持中英混读。
    标贝 22k 版音素集只有中文拼音，无法用同样办法补英文。
  * Matcha / Melo 的中文数字日期 FST 覆盖不全，送引擎前把阿拉伯数字归一
    成汉字读法（2026 年 12 月 3 日 → 二零二六年十二月三日）。
  * 默认音色是 47 = zf_xiaoxiao（中文女声）。原默认 0 = af_alloy 是美式
    女声拿来讲中文，语气生硬；中文候选 sid 45~48 可通过 voice.tts_sid 切换。
    Matcha / Melo 都是单音色模型，忽略 sid 强制用 0。
  * 朗读走「逐句流式」：generate 的 callback 每产出一句就 yield 一个独立 WAV
    帧，服务端边合成边发，前端边收边播，首句延迟从「整段等完」降到 1~2s。
    不再用 tts_max_chars 把长回答直接截断丢掉后半段。
  * ASR / TTS 各自一把锁，互不阻塞；预热状态可查询；合成结果 LRU 缓存。
  * 音频格式：ASR 收 16kHz 16bit 单声道裸 PCM；TTS 出 16/24/44.1kHz 16bit
    单声道 WAV（随引擎），帧头固定 44 字节。

模型目录（默认 models/voice/，config.json 的 voice.model_dir 可覆写）：
  sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17/   ASR
  kokoro-int8-multi-lang-v1_0/                          TTS（Kokoro，54 音色）
  matcha-zh-en/                                         TTS（Matcha 中英，16k）
  melo-zh-en/                                           TTS（MeloTTS 中英，44.1k）
  silero_vad.onnx                                       VAD（断句）
"""
from __future__ import annotations

import os
import queue
import re
import struct
import threading
from collections import OrderedDict
from typing import Any, Iterator

try:
    import numpy as np
except ImportError:
    np = None  # 语音功能需要 numpy，未安装时主服务仍可启动

from .config import get_voice_config

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_VOICE_DIR = os.path.join(PROJECT_ROOT, "models", "voice")

SV_DIRNAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17"
KOKORO_DIRNAME = "kokoro-int8-multi-lang-v1_0"
MATCHA_DIRNAME = "matcha-zh-en"
MELO_DIRNAME = "melo-zh-en"
MATCHA_VOCODER = "vocos-16khz-univ.onnx"
# Matcha 官方包没有英文词条；这份 IPA 词表与它的 tokens 音素集兼容。
MATCHA_EN_LEXICON = "lexicon-us-en.txt"
VAD_FILENAME = "silero_vad.onnx"

# Kokoro v1.0 voices.bin 的 sid → 音色名映射（54 个）。
# 用官方 voices/*.pt 的 style embedding 与 voices.bin 逐块比对校验过：
# 前 53 个按目录名字母序，em_santa 在 v1.0 补录时被追加到 53。
VOICE_NAMES: tuple[str, ...] = (
    "af_alloy", "af_aoede", "af_bella", "af_heart", "af_jessica",
    "af_kore", "af_nicole", "af_nova", "af_river", "af_sarah", "af_sky",
    "am_adam", "am_echo", "am_eric", "am_fenrir", "am_liam", "am_michael",
    "am_onyx", "am_puck", "am_santa",
    "bf_alice", "bf_emma", "bf_isabella", "bf_lily",
    "bm_daniel", "bm_fable", "bm_george", "bm_lewis",
    "ef_dora", "em_alex", "ff_siwis",
    "hf_alpha", "hf_beta", "hm_omega", "hm_psi",
    "if_sara", "im_nicola",
    "jf_alpha", "jf_gongitsune", "jf_nezumi", "jf_tebukuro", "jm_kumo",
    "pf_dora", "pm_alex", "pm_santa",
    "zf_xiaobei", "zf_xiaoni", "zf_xiaoxiao", "zf_xiaoyi",
    "zm_yunjian", "zm_yunxi", "zm_yunxia", "zm_yunyang",
    "em_santa",
)
DEFAULT_TTS_SID = 47          # zf_xiaoxiao：中文女声，吐字清楚、语调自然
# 中文候选（4 女 + 4 男），供 /api/voice 暴露给前端 / 用户挑选（45~52）。
# sid 必须严格对应 VOICE_NAMES 下标：54 个音色，有效范围 0~53；
# 越界值在 tts_stream 里会被 clamp 到 53（em_santa 英文男声），别在 UI 里给出。
ZH_VOICES: tuple[tuple[int, str, str], ...] = (
    (47, "zf_xiaoxiao", "晓晓 · 中文女声（默认）"),
    (46, "zf_xiaoni", "晓妮 · 中文女声"),
    (45, "zf_xiaobei", "晓贝 · 中文女声"),
    (48, "zf_xiaoyi", "晓伊 · 中文女声"),
    (49, "zm_yunjian", "云健 · 中文男声"),
    (50, "zm_yunxi", "云希 · 中文男声"),
    (51, "zm_yunxia", "云夏 · 中文男声"),
    (52, "zm_yunyang", "云扬 · 中文男声"),
)
# 兼容旧引用：只要 4 个中文女声
ZH_FEMALE_VOICES = ZH_VOICES[:4]

_SR = 16000              # ASR 采样率
_TTS_DEFAULT_SR = 24000  # Kokoro 输出采样率
_VAD_WINDOW = 512        # Silero VAD 窗口（样本数）
_PAD_BEFORE = 0.20       # 段前保留 200ms，防首字被切
_PAD_AFTER = 0.25        # 段后保留 250ms，防尾字被切
_MIN_SEG_SEC = 0.24      # 短于此视为噪声
_MAX_INPUT_SEC = 180     # 单次 ASR 输入硬上限
_MAX_TTS_CHARS = 6000    # 单次朗读文本硬上限（防滥用，非截断朗读的常规路径）
_MAX_TTS_FRAME = 20 * 1024 * 1024


def _tts_engine() -> str:
    """TTS 后端：edge / auto（在线）、kokoro / matcha / melo（本地 sherpa-onnx）。"""
    e = str(get_voice_config().get("tts_engine") or "auto").strip().lower()
    return e if e in ("edge", "kokoro", "auto", "matcha", "melo") else "auto"


def _local_model() -> str:
    """实际要加载的本地模型；edge/auto 的在线失败回退仍用 Kokoro。"""
    e = _tts_engine()
    return e if e in ("matcha", "melo") else "kokoro"


def _edge_voice() -> str:
    return str(get_voice_config().get("tts_edge_voice")
               or "zh-CN-XiaoxiaoNeural").strip()


def _edge_chunk_wav(chunk: str, voice: str, speed: float) -> bytes:
    """edge-tts 在线合成单个文本块 → 24kHz 16bit 单声道 WAV 字节。

    edge-tts 出 MP3，用 miniaudio（内置 minimp3）解成 PCM，与 Kokoro 路径
    共用同一 WAV 帧协议，前端无感知。speed 1.0 = 原速，映射到 rate ±N%。
    """
    import asyncio
    import os
    import tempfile

    import edge_tts
    import miniaudio

    pct = int(round((speed - 1.0) * 100))
    fd, path = tempfile.mkstemp(suffix=".mp3", prefix="dsone-edge-")
    os.close(fd)
    try:
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(
                edge_tts.Communicate(chunk, voice, rate=f"{pct:+d}%").save(path))
        finally:
            loop.close()
        buf = miniaudio.decode_file(
            path, output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1, sample_rate=24000)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass
    if not buf.samples:
        raise RuntimeError("edge-tts 未返回可解码的音频")
    return _pcm16_wav(np.frombuffer(buf.samples, dtype="<i2"), 24000)


def _edge_stream_to_queue(chunk: str, voice: str, speed: float,
                          q: queue.Queue, cancel: threading.Event) -> int:
    """edge-tts 块级流式：MP3 包边下边解码，连续 PCM 按 ~0.4s 发完整 WAV 帧。

    原 ``_edge_chunk_wav`` 用 ``Communicate.save()`` 等整块 MP3 下完才解码，
    长文本会卡十几秒；在线服务偶发的尾部长尾（音频已下完、连接迟迟不关）
    也会把首声一起拖住。实测 ``stream()`` 的每个 audio 包约 720B（24kHz
    下约 0.06s），且「累积到当前」的 MP3 用 miniaudio 全量解码时，PCM 是
    稳定前缀（前 k 包解出的样本恰好是前 k+n 包的前缀），所以每次取新增
    切片即可拼出连续 PCM。

    关键收益：前端仍是「每帧一个完整 WAV」的既有协议，``decodeAudioData``
    直接能播，不需要 MSE / 裸 PCM 改造；只有 HTTP ``stream=1`` 走这条路径，
    非流式 ``tts()`` 仍按整块合成，句间 0.1s 停顿不受影响。
    返回已发出的帧数（中途失败时可能 >0，供 auto 回退避免重读）。
    """
    import asyncio

    import edge_tts
    import miniaudio

    sr = 24000
    pct = int(round((speed - 1.0) * 100))
    every = 8                        # 每 8 个 MP3 包发一帧（实测约 0.48s）
    acc = bytearray()                # 累积的 MP3 字节
    pending = bytearray()            # 尚未发帧的 PCM 增量
    prev = 0                         # 上次全量解码得到的 PCM 长度
    n_msg = 0
    emitted = 0

    def _emit() -> None:
        nonlocal prev, pending, emitted
        buf = miniaudio.decode(
            bytes(acc), output_format=miniaudio.SampleFormat.SIGNED16,
            nchannels=1, sample_rate=sr)
        pcm = bytes(buf.samples)
        pending.extend(pcm[prev:])
        prev = len(pcm)
        if not pending:
            return
        wav = _pcm16_wav(np.frombuffer(pending, dtype="<i2"), sr)
        if len(wav) > _MAX_TTS_FRAME:
            raise RuntimeError("单句音频过大，已中止合成")
        q.put(wav)
        emitted += 1
        pending = bytearray()

    async def _pull() -> None:
        nonlocal n_msg
        c = edge_tts.Communicate(chunk, voice, rate=f"{pct:+d}%")
        async for msg in c.stream():
            if cancel.is_set():
                return
            if msg.get("type") != "audio":
                continue
            acc.extend(msg["data"])
            n_msg += 1
            if n_msg % every == 0:
                _emit()
        if acc:
            _emit()   # 收尾：最后一次全量解码，吐出尾部不足一帧的 PCM

    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(_pull())
    finally:
        loop.close()
    if not emitted and not cancel.is_set():
        raise RuntimeError("edge-tts 未返回可解码的音频")
    return emitted

# ASR / TTS 分开加锁：朗读合成时不应把语音识别一起卡住。
# 加载与推理共用同一把锁（sherpa_onnx 引擎非线程安全），但两者互不影响。
_ASR_LOCK = threading.RLock()
_TTS_LOCK = threading.RLock()
_CACHE_LOCK = threading.RLock()
_asr: Any = None
_tts: Any = None
_vad: Any = None
_vad_kind = "energy"     # 实际生效的断句方式，供 /api/voice 展示
_tts_sr = _TTS_DEFAULT_SR
_tts_model_key = ""      # 当前 _tts 单例对应的本地模型；配置切换时触发重建
_tts_cache: "OrderedDict[tuple, list[bytes]]" = OrderedDict()
_prewarm = {"running": False, "asr": False, "tts": False, "error": ""}

_TAG_RE = re.compile(r"<\|[^|]*\|>")
_EMOJI_RE = re.compile("[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F]")
_HTML_RE = re.compile(r"<[^>]{1,200}>")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.I)
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_MD_LINK_RE = re.compile(r"\[([^\]]*)\]\([^)]*\)")
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")


def _voice_dir() -> str:
    return str(get_voice_config().get("model_dir") or DEFAULT_VOICE_DIR)


def _cfg_int(key: str, default: int) -> int:
    try:
        return int(get_voice_config().get(key) or default)
    except (TypeError, ValueError):
        return default


def _cfg_float(key: str, default: float) -> float:
    try:
        return float(get_voice_config().get(key) or default)
    except (TypeError, ValueError):
        return default


def default_sid() -> int:
    """配置里的默认音色；缺配置时用中文女声，不退回 af_alloy。"""
    raw = get_voice_config().get("tts_sid")
    try:
        sid = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_TTS_SID
    return sid if 0 <= sid < len(VOICE_NAMES) else DEFAULT_TTS_SID


def voice_name(sid: int) -> str:
    try:
        i = int(sid)
    except (TypeError, ValueError):
        return "unknown"
    return VOICE_NAMES[i] if 0 <= i < len(VOICE_NAMES) else "unknown"


def voice_choices() -> list[dict]:
    """当前引擎可选音色；单音色模型返回一项，避免展示无效的 Kokoro sid。"""
    model = _local_model()
    if model == "matcha":
        return [{"sid": 0, "name": "matcha-zh-en",
                 "label": "Matcha · 中英混读女声（16kHz）"}]
    if model == "melo":
        return [{"sid": 0, "name": "melo-zh-en",
                 "label": "MeloTTS · 中英混读女声（44.1kHz）"}]
    return [{"sid": sid, "name": name, "label": label}
            for sid, name, label in ZH_VOICES]


# --------------------------------------------------------------------------
# 模型加载
# --------------------------------------------------------------------------
def _get_asr():
    """懒加载 SenseVoice 识别器（int8，中文为主 + 标点 / ITN）。"""
    global _asr
    if _asr is not None:
        return _asr
    import sherpa_onnx
    cfg = get_voice_config()
    sv_dir = os.path.join(_voice_dir(), SV_DIRNAME)
    model = os.path.join(sv_dir, "model.int8.onnx")
    if not os.path.isfile(model):
        raise RuntimeError(f"SenseVoice 模型缺失：{model}")
    _asr = sherpa_onnx.OfflineRecognizer.from_sense_voice(
        model=model,
        tokens=os.path.join(sv_dir, "tokens.txt"),
        num_threads=max(1, _cfg_int("asr_threads", 4)),
        use_itn=True)
    return _asr


def _build_kokoro_tts(sherpa_onnx):
    """构造 Kokoro TTS（int8 多语言 v1.0，24kHz，54 个音色）。

    关键点：只挂 lexicon-zh.txt 时英文单词查不到发音，中英混读会含糊甚至
    报错；中文数字 / 日期 / 电话号码靠 rule_fsts 归一化，否则会逐位念数字。
    """
    kdir = os.path.join(_voice_dir(), KOKORO_DIRNAME)
    model = os.path.join(kdir, "model.int8.onnx")
    if not os.path.isfile(model):
        raise RuntimeError(f"Kokoro TTS 模型缺失：{model}")

    kokoro = sherpa_onnx.OfflineTtsKokoroModelConfig()
    kokoro.model = model
    kokoro.voices = os.path.join(kdir, "voices.bin")
    kokoro.tokens = os.path.join(kdir, "tokens.txt")
    lexicons = [os.path.join(kdir, x) for x in
                ("lexicon-zh.txt", "lexicon-us-en.txt", "lexicon-gb-en.txt")]
    kokoro.lexicon = ",".join(p for p in lexicons if os.path.isfile(p)) or \
        os.path.join(kdir, "lexicon-zh.txt")
    espeak = os.path.join(kdir, "espeak-ng-data")
    kokoro.data_dir = espeak if os.path.isdir(espeak) else kdir
    dict_dir = os.path.join(kdir, "dict")
    if os.path.isdir(dict_dir):
        kokoro.dict_dir = dict_dir
    kokoro.lang = "zh"

    model_cfg = sherpa_onnx.OfflineTtsModelConfig()
    model_cfg.kokoro = kokoro
    model_cfg.num_threads = max(1, _cfg_int("tts_threads", 4))
    tts_config = sherpa_onnx.OfflineTtsConfig()
    tts_config.model = model_cfg
    fsts = [os.path.join(kdir, x) for x in
            ("date-zh.fst", "number-zh.fst", "phone-zh.fst")]
    rule_fsts = ",".join(p for p in fsts if os.path.isfile(p))
    if rule_fsts:
        tts_config.rule_fsts = rule_fsts
    tts_config.silence_scale = 0.2
    # Kokoro 忽略 max_num_sentences != 1，显式设 1 免得每次合成刷一条 warning。
    tts_config.max_num_sentences = 1

    return sherpa_onnx.OfflineTts(tts_config)


def _matcha_en_lexicon() -> str:
    """Matcha 英文 IPA 词表的可用路径；两处都找不到时返回空串。

    官方 matcha-icefall-zh-en 包不带英文词条，重新解压官方包很容易漏掉
    手工补的那份，英文又会变回 OOV 被吞。Kokoro 包里同源的
    lexicon-us-en.txt 可直接复用，所以先找 Matcha 目录、再回退 Kokoro
    目录，让「修复版」不依赖一次性的手工复制。是否挂上由
    ``status()['tts_en_lexicon']`` 暴露，便于部署后自检。
    """
    for d in (os.path.join(_voice_dir(), MATCHA_DIRNAME),
              os.path.join(_voice_dir(), KOKORO_DIRNAME)):
        p = os.path.join(d, MATCHA_EN_LEXICON)
        if os.path.isfile(p):
            return p
    return ""


def _build_matcha_tts(sherpa_onnx):
    """构造 Matcha 中英混读 TTS（16kHz，单音色）。

    官方 matcha-icefall-zh-en 转换包只带中文 lexicon，英文单词会被当 OOV
    跳过。它的 tokens 里含 IPA 音素，补挂 lexicon-us-en.txt（与 Kokoro 同源）
    后英文可以正常读出。标贝 22k 版 tokens 全是中文拼音，不能这样补。
    """
    mdir = os.path.join(_voice_dir(), MATCHA_DIRNAME)
    model = os.path.join(mdir, "model-steps-3.onnx")
    vocoder = os.path.join(mdir, MATCHA_VOCODER)
    if not os.path.isfile(model) or not os.path.isfile(vocoder):
        raise RuntimeError(
            f"Matcha TTS 模型缺失：{model} / {vocoder}；请把 "
            "matcha-icefall-zh-en 解压到 models/voice/matcha-zh-en/，"
            "或把 voice.tts_engine 改成 kokoro / auto / edge")

    m = sherpa_onnx.OfflineTtsMatchaModelConfig()
    m.acoustic_model = model
    m.vocoder = vocoder
    m.tokens = os.path.join(mdir, "tokens.txt")
    lex = os.path.join(mdir, "lexicon.txt")
    en_lex = _matcha_en_lexicon()
    m.lexicon = ",".join(p for p in (lex, en_lex)
                         if p and os.path.isfile(p))
    espeak = os.path.join(mdir, "espeak-ng-data")
    m.data_dir = espeak if os.path.isdir(espeak) else mdir
    dict_dir = os.path.join(mdir, "dict")
    if os.path.isdir(dict_dir):
        m.dict_dir = dict_dir

    model_cfg = sherpa_onnx.OfflineTtsModelConfig()
    model_cfg.matcha = m
    model_cfg.num_threads = max(1, _cfg_int("tts_threads", 4))
    tts_config = sherpa_onnx.OfflineTtsConfig()
    tts_config.model = model_cfg
    fsts = [os.path.join(mdir, x) for x in
            ("date-zh.fst", "number-zh.fst", "phone-zh.fst")]
    rule_fsts = ",".join(p for p in fsts if os.path.isfile(p))
    if rule_fsts:
        tts_config.rule_fsts = rule_fsts
    tts_config.silence_scale = 0.2
    tts_config.max_num_sentences = 1
    return sherpa_onnx.OfflineTts(tts_config)


def _build_melo_tts(sherpa_onnx):
    """构造 MeloTTS 中英混读 TTS（44.1kHz，单音色）。"""
    mdir = os.path.join(_voice_dir(), MELO_DIRNAME)
    # 官方包里的 model.int8.onnx 是 Git LFS 指针，用实打实的 fp32 model.onnx。
    model = os.path.join(mdir, "model.onnx")
    if not os.path.isfile(model):
        raise RuntimeError(f"MeloTTS 模型缺失：{model}")

    v = sherpa_onnx.OfflineTtsVitsModelConfig()
    v.model = model
    v.tokens = os.path.join(mdir, "tokens.txt")
    v.lexicon = os.path.join(mdir, "lexicon.txt")
    dict_dir = os.path.join(mdir, "dict")
    if os.path.isdir(dict_dir):
        v.dict_dir = dict_dir

    model_cfg = sherpa_onnx.OfflineTtsModelConfig()
    model_cfg.vits = v
    model_cfg.num_threads = max(1, _cfg_int("tts_threads", 4))
    tts_config = sherpa_onnx.OfflineTtsConfig()
    tts_config.model = model_cfg
    fsts = [os.path.join(mdir, x) for x in
            ("phone.fst", "date.fst", "number.fst", "new_heteronym.fst")]
    rule_fsts = ",".join(p for p in fsts if os.path.isfile(p))
    if rule_fsts:
        tts_config.rule_fsts = rule_fsts
    tts_config.silence_scale = 0.2
    tts_config.max_num_sentences = 1
    return sherpa_onnx.OfflineTts(tts_config)


def _get_tts():
    """懒加载当前本地 TTS 引擎；配置热切换到另一个模型时自动重建单例。

    缓存 key 已含 tts_engine，切换后不会读到旧模型的音频帧。
    """
    global _tts, _tts_sr, _tts_model_key
    model = _local_model()
    if _tts is not None and _tts_model_key == model:
        return _tts
    import sherpa_onnx
    if model == "matcha":
        engine = _build_matcha_tts(sherpa_onnx)
    elif model == "melo":
        engine = _build_melo_tts(sherpa_onnx)
    else:
        engine = _build_kokoro_tts(sherpa_onnx)
    _tts_sr = int(engine.sample_rate or _TTS_DEFAULT_SR)
    _tts = engine
    _tts_model_key = model
    return _tts


def _effective_sid(sid: int | None) -> int:
    """Matcha / Melo 是单音色模型，忽略配置里的 Kokoro sid，强制用 0。"""
    if _local_model() != "kokoro":
        return 0
    return default_sid() if sid is None else \
        max(0, min(int(sid), len(VOICE_NAMES) - 1))


def _get_vad():
    """懒加载 Silero VAD；模型不存在返回 None（走能量法回退）。"""
    global _vad, _vad_kind
    if _vad is not None:
        return _vad
    import sherpa_onnx
    cfg = get_voice_config()
    path = str(cfg.get("vad_model") or "").strip() or \
        os.path.join(_voice_dir(), VAD_FILENAME)
    if not os.path.isfile(path):
        return None
    vad_cfg = sherpa_onnx.VadModelConfig(
        silero_vad=sherpa_onnx.SileroVadModelConfig(
            model=path,
            threshold=max(0.1, min(0.95, _cfg_float("vad_threshold", 0.5))),
            min_silence_duration=max(0.05, _cfg_float("vad_min_silence", 0.30)),
            min_speech_duration=max(0.05, _cfg_float("vad_min_speech", 0.15)),
            window_size=_VAD_WINDOW,
            max_speech_duration=20.0),
        sample_rate=_SR, num_threads=1, debug=False)
    _vad = sherpa_onnx.VoiceActivityDetector(vad_cfg, buffer_size_in_seconds=90)
    _vad_kind = "silero"   # 加载成功即可对外宣告策略，不必等第一次识别
    return _vad


# --------------------------------------------------------------------------
# 断句
# --------------------------------------------------------------------------
def _energy_segments(samples: np.ndarray) -> list[tuple[int, int]]:
    """能量法回退：自适应噪声底 + 迟滞，20ms 窗 RMS，静音 0.5s 封段。

    原实现固定阈值 300、段尾硬截、无 padding：安静环境低音量整段被丢弃，
    嘈杂环境又把噪声当语音送去识别（SenseVoice 会幻觉出文字）。
    """
    win, hop = 320, 160
    n = len(samples)
    if n < win:
        return []
    f = samples.astype(np.float32) / 32768.0
    frames = []
    for i in range(0, n - win + 1, hop):
        chunk = f[i:i + win]
        frames.append(float(np.sqrt(np.mean(chunk * chunk))))
    if not frames:
        return []
    ordered = sorted(frames)
    floor = ordered[max(0, int(len(ordered) * 0.10) - 1)]
    thr = max(0.004, min(0.06, floor * 3.0))   # float32 幅度阈值
    open_thr, close_thr = thr * 1.6, thr * 0.8
    silence_close = int(0.5 * _SR / hop)
    max_len = int(20.0 * _SR)
    min_len = int(_MIN_SEG_SEC * _SR)
    pad_before = int(_PAD_BEFORE * _SR)
    pad_after = int(_PAD_AFTER * _SR)
    segs: list[tuple[int, int]] = []
    start: int | None = None
    silent = 0
    for idx, rms in enumerate(frames):
        pos = idx * hop
        if rms > (open_thr if start is None else close_thr):
            if start is None:
                start = max(0, pos - pad_before)
            silent = 0
        elif start is not None:
            silent += 1
            if silent >= silence_close:
                end = min(n, pos + pad_after)
                if end - start >= min_len:
                    segs.append((start, end))
                start = None
                silent = 0
        if start is not None and pos - start >= max_len:
            segs.append((start, min(n, pos + pad_after)))
            start = None
            silent = 0
    if start is not None and n - start >= min_len:
        segs.append((start, n))
    return segs


def _silero_segments(samples: np.ndarray) -> list[tuple[int, int]] | None:
    """Silero VAD 分段，返回带 padding 的 (起, 止) 样本区间。"""
    global _vad_kind
    det = _get_vad()
    if det is None:
        return None
    try:
        det.reset()
        f = samples.astype(np.float32) / 32768.0
        for i in range(0, len(f), _VAD_WINDOW):
            block = f[i:i + _VAD_WINDOW]
            if len(block) < _VAD_WINDOW:
                block = np.pad(block, (0, _VAD_WINDOW - len(block)))
            det.accept_waveform(block)
        det.flush()
        n = len(f)
        pad_before = int(_PAD_BEFORE * _SR)
        pad_after = int(_PAD_AFTER * _SR)
        min_len = int(_MIN_SEG_SEC * _SR)
        segs: list[tuple[int, int]] = []
        while not det.empty():
            seg = det.front
            s = max(0, int(seg.start) - pad_before)
            e = min(n, int(seg.start) + len(seg.samples) + pad_after)
            if e - s >= min_len:
                segs.append((s, e))
            det.pop()
        _vad_kind = "silero"
        return segs
    except Exception:  # noqa: BLE001 - VAD 异常不能让识别整体失败
        return None


def _segments(samples: np.ndarray) -> tuple[list[tuple[int, int]], str]:
    """选择断句策略；全静音返回空列表（否则会把噪声识别成文字）。"""
    global _vad_kind
    segs = _silero_segments(samples)
    if segs is not None:
        if segs:
            return segs, "silero"
        # VAD 判定全程无人声：直接判空，不再把噪声交给 ASR 产生幻觉。
        return [], "silero"
    _vad_kind = "energy"
    return _energy_segments(samples), "energy"


def _clean_asr_text(text: str) -> str:
    """去掉 SenseVoice 可能带出的语言 / 情感 / 事件标签与表情。"""
    t = _TAG_RE.sub("", str(text or ""))
    t = _EMOJI_RE.sub("", t)
    return re.sub(r"\s+", " ", t).strip()


def _join_parts(parts: list[str]) -> str:
    """中文直接拼；英文段之间补空格，避免多段识别后单词粘连。"""
    out = ""
    for p in parts:
        if out and re.search(r"[A-Za-z0-9]$", out) and re.match(r"^[A-Za-z0-9]", p):
            out += " "
        out += p
    return out.strip()


def asr(pcm: bytes) -> dict:
    """16kHz 16bit 单声道裸 PCM → 识别文本。"""
    global _vad_kind
    if len(pcm) < int(_MIN_SEG_SEC * _SR * 2):
        raise RuntimeError("录音太短（至少约 0.3 秒）")
    dur = len(pcm) / 2 / _SR
    max_sec = max(10, _cfg_int("asr_max_input_sec", _MAX_INPUT_SEC))
    if dur > max_sec:
        raise RuntimeError(f"音频超过 {max_sec}s 上限（{dur:.1f}s）")
    if len(pcm) % 2:
        pcm = pcm[:-1]
    samples = np.frombuffer(pcm, dtype="<i2")
    with _ASR_LOCK:
        rec = _get_asr()
        segs, kind = _segments(samples)
        parts: list[str] = []
        for s, e in segs:
            stream = rec.create_stream()
            stream.accept_waveform(_SR, samples[s:e].astype(np.float32) / 32768.0)
            rec.decode_streams([stream])
            t = _clean_asr_text(
                getattr(stream, "result", None) and stream.result.text or "")
            if t:
                parts.append(t)
        text = _join_parts(parts)
    return {"ok": True, "text": text, "segments": len(segs),
            "duration": round(dur, 2), "vad": kind, "empty": not text}


# --------------------------------------------------------------------------
# WAV 编解码 / 文本清洗 / 分句
# --------------------------------------------------------------------------
def _pcm16_wav(pcm: np.ndarray, sr: int) -> bytes:
    """int16 单声道 PCM → WAV 字节（固定 44 字节头，便于拼接时跳过）。"""
    arr = np.asarray(pcm, dtype="<i2")
    data = arr.tobytes()
    buf = bytearray()
    buf += b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVE"
    buf += b"fmt " + struct.pack("<IHHIIHH", 16, 1, 1, sr, sr * 2, 2, 16)
    buf += b"data" + struct.pack("<I", len(data)) + data
    return bytes(buf)


def _samples_to_wav(audio) -> bytes:
    """sherpa_onnx GeneratedAudio / callback 的 float32 样本 → 16bit WAV。"""
    arr = np.asarray(audio, dtype=np.float32)
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    if peak > 1.0:
        arr = arr / peak
    sr = _tts_sr if _tts is not None else _TTS_DEFAULT_SR
    return _pcm16_wav((np.clip(arr, -1.0, 1.0) * 32767.0).astype("<i2"), sr)


def _audio_to_wav(audio) -> bytes:
    """兼容旧调用：sherpa_onnx AudioData → WAV。"""
    return _samples_to_wav(audio.samples)


_CN_DIGITS = "零一二三四五六七八九"
_DIGIT_RUN_RE = re.compile(r"\d+(?:\.\d+)?%?")


def _cn_small_int(s: str) -> str:
    """1~2 位整数按数值读：12 → 十二，3 → 三，0 → 零。"""
    n = int(s)
    if n == 0:
        return "零"
    if n < 10:
        return _CN_DIGITS[n]
    if n < 20:
        return "十" + (_CN_DIGITS[n % 10] if n % 10 else "")
    return (_CN_DIGITS[n // 10] + "十"
            + (_CN_DIGITS[n % 10] if n % 10 else ""))


def _cn_digit_run(s: str) -> str:
    if s.endswith("%"):
        return "百分之" + _cn_digit_run(s[:-1])
    if "." in s:
        head, tail = s.split(".", 1)
        return (_cn_digit_run(head) + "点"
                + "".join(_CN_DIGITS[int(c)] for c in tail))
    # 年份 / 订单号 / 型号这类 3 位以上数字逐位读，避免「121 月」这种错读。
    if len(s) >= 3:
        return "".join(_CN_DIGITS[int(c)] for c in s)
    return _cn_small_int(s)


def normalize_local_digits(text: str) -> str:
    """Matcha / Melo 的数字日期 FST 覆盖不全，送引擎前把阿拉伯数字换成汉字读法。

    Kokoro 自带 number/date FST 已能正确处理，保持原文不重复归一化。
    英文单词、字母、标点原样保留，避免破坏技术术语。
    """
    out = _DIGIT_RUN_RE.sub(lambda m: _cn_digit_run(m.group(0)),
                            str(text or ""))
    # 原文常写成「2026 年 12 月 3 日」，数字替换后汉字与年月日之间的空格
    # 会被读成停顿，甚至让年份少一个零；这里只收掉日期单位前的空格。
    return re.sub(r"(?<=[零一二三四五六七八九十百])\s+(?=[年月日])", "", out)


def clean_tts_text(text: str) -> str:
    """朗读前的文本清洗：代码块 / 链接 / emoji / markdown 标记 / URL。

    前端也做一遍（更贴近渲染出的正文），这里兜底外部直接调 /api/tts 的情况。
    """
    t = str(text or "")
    t = _CODE_BLOCK_RE.sub(" ", t)
    t = _INLINE_CODE_RE.sub(r"\1", t)
    t = _MD_IMAGE_RE.sub(" ", t)
    t = _MD_LINK_RE.sub(r"\1", t)
    t = _HTML_RE.sub(" ", t)
    t = _URL_RE.sub(" ", t)
    t = _EMOJI_RE.sub("", t)
    t = re.sub(r"^\s{0,3}#{1,6}\s*", "", t, flags=re.M)
    t = re.sub(r"^\s{0,3}>\s*", "", t, flags=re.M)
    t = t.replace("**", "").replace("__", "")
    t = re.sub(r"[`*_~|]", " ", t)
    t = re.sub(r"^\s*[-+•]\s+", "", t, flags=re.M)
    t = re.sub(r"\s+", " ", t)
    return t.strip()


def split_tts_text(text: str, max_chars: int = 120) -> list[str]:
    """按句切成不超过 max_chars 的块，避免一句话把首帧延迟拖到十几秒。"""
    max_chars = max(20, int(max_chars))
    src = str(text or "").strip()
    if not src:
        return []
    rough = re.split(r"(?<=[。！？!?；;…\n])", src)
    rough = [x.strip() for x in rough if x and x.strip()]
    merged: list[str] = []
    for piece in rough:
        while len(piece) > max_chars:
            # 优先在块内靠后的逗号 / 空格处切，实在没有再按字数硬切
            head = piece[:max_chars]
            cut = max(head.rfind("，"), head.rfind(","), head.rfind("、"),
                      head.rfind(" "), head.rfind("："))
            if cut < max_chars // 2:
                cut = max_chars
            else:
                cut += 1
            merged.append(piece[:cut].strip())
            piece = piece[cut:].strip()
        if piece:
            if merged and len(merged[-1]) + len(piece) <= max_chars:
                merged[-1] += piece
            else:
                merged.append(piece)
    return [x for x in merged if x]


def _concat_wavs(frames: list[bytes]) -> bytes:
    """流式帧合并成单个 WAV（非流式 /api/tts 用）。帧头固定 44 字节。"""
    if not frames:
        raise RuntimeError("合成失败：无音频输出")
    sr = _tts_sr if _tts is not None else _TTS_DEFAULT_SR
    gap = np.zeros(int(sr * 0.10), dtype="<i2")
    parts: list[np.ndarray] = []
    for i, w in enumerate(frames):
        parts.append(np.frombuffer(w[44:], dtype="<i2"))
        if i < len(frames) - 1:
            parts.append(gap)
    return _pcm16_wav(np.concatenate(parts), sr)


# --------------------------------------------------------------------------
# TTS：逐句流式 + LRU 缓存
# --------------------------------------------------------------------------
def _cache_get(key: tuple) -> list[bytes] | None:
    with _CACHE_LOCK:
        hit = _tts_cache.get(key)
        if hit is not None:
            _tts_cache.move_to_end(key)
            return list(hit)
    return None


def _cache_put(key: tuple, frames: list[bytes]) -> None:
    limit = max(0, _cfg_int("tts_cache_size", 24))
    if limit <= 0 or not frames:
        return
    with _CACHE_LOCK:
        _tts_cache[key] = list(frames)
        _tts_cache.move_to_end(key)
        while len(_tts_cache) > limit:
            _tts_cache.popitem(last=False)


def tts_stream(text: str, sid: int | None = None,
               speed: float = 1.0,
               incremental: bool = False) -> Iterator[bytes]:
    """逐句产出 16bit 单声道 WAV 帧；每帧是一个可独立解码的 WAV 文件。

    generate 的 callback 会在每句合成完时回调一次，把样本放进队列；本生成器
    边取边 yield，HTTP 层边写边 flush，前端边收边播。取消（用户点停止）时
    生成器被 close()，finally 里置 cancel 事件，callback 返回 0 让引擎提前收工。
    WAV 头里的采样率取自当前引擎（Kokoro 24k / Matcha 16k / Melo 44.1k），
    前端 decodeAudioData 自适应，帧协议不变。

    ``incremental=True``（仅 HTTP ``stream=1`` 使用）让 edge-tts 路径把 MP3
    包边下边解码成多个小 WAV 帧，首包到就出声；本地引擎本身已是句级
    流式，行为不变。非流式 ``tts()`` 保持整块合成，帧间停顿不受影响。
    """
    cleaned = clean_tts_text(text)
    if _local_model() != "kokoro":
        cleaned = normalize_local_digits(cleaned)
    if not cleaned:
        raise RuntimeError("没有可朗读的文本")
    if len(cleaned) > max(100, _cfg_int("tts_max_chars", _MAX_TTS_CHARS)):
        cleaned = cleaned[:max(100, _cfg_int("tts_max_chars", _MAX_TTS_CHARS))]
    sid = _effective_sid(sid)
    speed = max(0.5, min(float(speed), 2.0))
    # 只有 edge 路径在增量模式下帧序列不同；Kokoro 路径帧完全一致，
    # 不加变体维度，避免升级后白白 miss 一次历史缓存。
    engine = _tts_engine()
    variant = bool(incremental) and engine in ("edge", "auto")
    key = (cleaned, sid, round(speed, 2), engine, _edge_voice(), variant)

    cached = _cache_get(key)
    if cached is not None:
        for wav in cached:
            yield wav
        return

    chunks = split_tts_text(
        cleaned, max(20, _cfg_int("tts_chunk_chars", 120)))
    if not chunks:
        raise RuntimeError("没有可朗读的文本")
    frames: list[bytes] = []
    cancel = threading.Event()
    done = object()
    q: queue.Queue = queue.Queue()

    def _producer() -> None:
        try:
            mode = _tts_engine()
            use_edge = mode in ("edge", "auto")
            edge_voice = _edge_voice()
            i = 0
            if use_edge:
                for idx, chunk in enumerate(chunks):
                    if cancel.is_set():
                        break
                    try:
                        if incremental:
                            # 边下边解码：一个文本块可产出多个 WAV 帧
                            _edge_stream_to_queue(chunk, edge_voice, speed,
                                                  q, cancel)
                        else:
                            wav = _edge_chunk_wav(chunk, edge_voice, speed)
                            if len(wav) > _MAX_TTS_FRAME:
                                raise RuntimeError("单句音频过大，已中止合成")
                            q.put(wav)
                    except Exception as e:  # noqa: BLE001
                        if mode == "edge":
                            raise e
                        print(f"[voice] edge-tts 失败，回退 Kokoro：{e}",
                              flush=True)
                        # 失败块交给 Kokoro 重读；增量路径可能已发出该块的
                        # 部分帧，跳过它以免重复朗读同一段文字。
                        i = idx + 1 if incremental else idx
                        use_edge = False
                        break
                    i = idx + 1
            if not use_edge:
                with _TTS_LOCK:
                    engine = _get_tts()
                    for chunk in chunks[i:]:
                        if cancel.is_set():
                            break

                        def _on_sentence(samples, _progress, _q=q):
                            if cancel.is_set():
                                return 0
                            _q.put(np.asarray(samples, dtype=np.float32).copy())
                            return 1

                        engine.generate(chunk, sid=sid, speed=speed,
                                        callback=_on_sentence)
        except Exception as e:  # noqa: BLE001
            q.put(e)
        finally:
            q.put(done)

    try:
        worker = threading.Thread(target=_producer, daemon=True,
                                  name="voice-tts-generate")
        worker.start()
        while True:
            item = q.get()
            if item is done:
                break
            if isinstance(item, Exception):
                raise item
            # edge 路径直接产 WAV 字节；Kokoro 路径产 float32 样本
            wav = bytes(item) if isinstance(item, (bytes, bytearray)) \
                else _samples_to_wav(item)
            if len(wav) > _MAX_TTS_FRAME:
                raise RuntimeError("单句音频过大，已中止合成")
            frames.append(wav)
            yield wav
        worker.join(timeout=1.0)
        if not frames:
            raise RuntimeError("合成失败：无音频输出（文本可能全是生僻符号）")
        _cache_put(key, frames)
    finally:
        # 提前停止 / 断连：让 callback 返回 0，别把整篇继续合成完。
        cancel.set()


def tts(text: str, sid: int | None = None, speed: float = 1.0) -> bytes:
    """兼容旧接口：整段文本 → 单个 WAV（内部同样走逐句合成与缓存）。"""
    frames = list(tts_stream(text, sid=sid, speed=speed))
    return _concat_wavs(frames)


# --------------------------------------------------------------------------
# 状态与预热
# --------------------------------------------------------------------------
def enabled() -> bool:
    return bool(get_voice_config().get("enabled", True))


def prewarm() -> None:
    """后台预热 ASR / VAD / TTS，并跑一次短合成消除首次 ONNX 推理开销。"""
    def _run() -> None:
        _prewarm.update({"running": True, "asr": False, "tts": False, "error": ""})
        try:
            if not enabled():
                return
            with _ASR_LOCK:
                _get_asr()
                _get_vad()
                _prewarm["asr"] = True
            with _TTS_LOCK:
                _get_tts()
                _prewarm["tts"] = True
            # 首次 generate 会做一次算子初始化，实测比后续同长度慢一截。
            list(tts_stream("语音已就绪。"))
            print("[voice] ASR/VAD/TTS 预热完成", flush=True)
        except Exception as e:  # noqa: BLE001
            _prewarm["error"] = str(e)
            print(f"[voice] 预热失败（首次调用时再懒加载）: {e}", flush=True)
        finally:
            _prewarm["running"] = False
    threading.Thread(target=_run, daemon=True, name="voice-prewarm").start()


def status() -> dict:
    """供 /api/voice：前端据此决定按钮显隐与「模型加载中」提示。"""
    cfg = get_voice_config()
    asr_ready = _asr is not None
    tts_ready = _tts is not None
    return {
        "enabled": enabled(),
        "asr_loaded": asr_ready,
        "tts_loaded": tts_ready,
        "ready": asr_ready and tts_ready,
        "loading": bool(_prewarm["running"]),
        "prewarm_error": _prewarm["error"],
        "vad": _vad_kind,
        "vad_model": os.path.isfile(
            str(cfg.get("vad_model") or "").strip()
            or os.path.join(_voice_dir(), VAD_FILENAME)),
        "tts_sid": default_sid(),
        "tts_voice": voice_name(default_sid()),
        "tts_engine": _tts_engine(),
        "tts_model": _local_model(),
        "tts_sample_rate": _tts_sr if _tts is not None else 0,
        # 只有 Matcha 需要补英文词表；false 表示当前部署会吞英文单词。
        "tts_en_lexicon": (_local_model() == "matcha"
                           and bool(_matcha_en_lexicon())),
        "tts_edge_voice": _edge_voice(),
        "tts_voices": voice_choices(),
        "tts_speed": float(cfg.get("tts_speed") or 1.0),
        "tts_max_chars": max(100, _cfg_int("tts_max_chars", _MAX_TTS_CHARS)),
        "model_dir": _voice_dir(),
        "stream": True,
    }
