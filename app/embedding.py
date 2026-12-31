"""本地 ONNX 向量模型封装（bge-small-zh-v1.5 int8，512 维）。

设计取舍：
- 不引入 transformers / torch：分词用纯 Python 实现的 BERT WordPiece
  （vocab.txt 随模型下载；中文按单字切分，与 BERT 官方行为一致）。
- 模型缺失时自动从 hf-mirror.com 下载（国内可达）；失败则永久 NotReady，
  memory 工具自动降级为纯子串检索，进程不受影响。
- 推理走 onnxruntime CPU，intra_op_num_threads=2。
"""
from __future__ import annotations

import os
import threading
import urllib.request

from . import diag
from pathlib import Path

import numpy as np

# ---------------------------------------------------------------- 路径常量

MODELS_DIR = Path(__file__).resolve().parent / "models"
MODEL_FILE = MODELS_DIR / "model_int8.onnx"
VOCAB_FILE = MODELS_DIR / "vocab.txt"

# 下载清单：(本地文件名, 远端 URL, 期望字节数)。
# 来源：Xenova/bge-small-zh-v1.5（HF 仓库，int8 量化版，约 24MB）。
# 期望大小用于下载完整性校验；换模型时同步更新。
_HF_BASE = "https://hf-mirror.com/Xenova/bge-small-zh-v1.5/resolve/main"
MANIFEST = [
    ("model_int8.onnx", _HF_BASE + "/onnx/model_int8.onnx", 23903394),
    ("vocab.txt", _HF_BASE + "/vocab.txt", 109540),
]

MAX_LEN = 512  # bge-small 系列最大序列长度

# ---------------------------------------------------------------- 异常


class EmbeddingNotReady(Exception):
    """模型未就绪（下载失败 / 加载失败 / 仍在后台加载）。"""


# ---------------------------------------------------------------- 分词
# 纯 Python BERT WordPiece，行为对齐 transformers.BertWordPieceTokenizer：
# - 非 ASCII（含中文）按单字成词
# - ASCII 词走 wordpiece 贪心切分，切不动则 [UNK]
# - 输出加 [CLS] / [SEP]，截断到 MAX_LEN - 2


class _WordPiece:
    def __init__(self, vocab: dict):
        self.vocab = vocab
        self.unk = vocab.get("[UNK]", 100)
        self.cls = vocab.get("[CLS]", 101)
        self.sep = vocab.get("[SEP]", 102)

    def tokenize(self, text: str) -> list:
        tokens = []
        for word in self._pre_split(text):
            tokens.extend(self._wordpiece(word))
        return tokens

    @staticmethod
    def _pre_split(text: str) -> list:
        """按 BERT 规则预切分：空白分词 + 中文单字 + 标点独立。"""
        out = []
        buf = []
        for ch in text:
            if ch.isspace():
                if buf:
                    out.append("".join(buf))
                    buf = []
            elif ord(ch) > 127:
                # 非 ASCII：先 flush ASCII 缓冲，单字独立成词
                if buf:
                    out.append("".join(buf))
                    buf = []
                out.append(ch)
            else:
                buf.append(ch)
        if buf:
            out.append("".join(buf))
        return out

    def _wordpiece(self, word: str) -> list:
        tokens = []
        start = 0
        lower = word.lower()
        while start < len(lower):
            end = len(lower)
            while start < end:
                piece = ("##" if start > 0 else "") + lower[start:end]
                if piece in self.vocab:
                    break
                end -= 1
            if end <= start:
                tokens.append("[UNK]")
                start = len(lower)
            else:
                tokens.append(piece)
                start = end
        return tokens


# ---------------------------------------------------------------- 模型封装

class _Embedder:
    def __init__(self):
        self._session = None
        self._wp = None
        self._input_names = []
        self._ready = False
        self._lock = threading.Lock()
        self._started = False

    def warmup(self) -> None:
        """启动后台 daemon 线程加载模型；幂等，不阻塞调用方。"""
        with self._lock:
            if self._started:
                return
            self._started = True
        t = threading.Thread(target=self._load, daemon=True, name="embedding-warmup")
        t.start()

    def _download_missing(self) -> bool:
        MODELS_DIR.mkdir(parents=True, exist_ok=True)
        for name, url, expect in MANIFEST:
            fp = MODELS_DIR / name
            if fp.exists() and fp.stat().st_size == expect:
                continue
            try:
                print(f"[embedding] 下载 {name} ...", flush=True)
                tmp = fp.with_suffix(fp.suffix + ".part")
                with urllib.request.urlopen(url, timeout=120) as r, open(tmp, "wb") as f:
                    while True:
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                if tmp.stat().st_size != expect:
                    raise IOError(f"大小不符: {tmp.stat().st_size} != {expect}")
                os.replace(tmp, fp)
            except Exception as e:
                diag.warn_exc("embedding", f"下载模型 {name} 失败", e)
                return False
        return True

    def _load(self) -> None:
        try:
            import onnxruntime as ort

            if not self._download_missing():
                return
            # 分词器
            vocab = {}
            with open(VOCAB_FILE, "r", encoding="utf-8") as f:
                for i, line in enumerate(f):
                    vocab[line.rstrip("\n")] = i
            self._wp = _WordPiece(vocab)
            # 推理会话
            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 2
            opts.inter_op_num_threads = 1
            self._session = ort.InferenceSession(str(MODEL_FILE), sess_options=opts)
            self._input_names = [i.name for i in self._session.get_inputs()]
            self._ready = True
            print(f"[embedding] 就绪（输入: {self._input_names}）", flush=True)
        except Exception as e:
            diag.warn_exc("embedding", "模型加载失败，保持 NotReady", e)
            self._ready = False

    def is_ready(self) -> bool:
        return self._ready

    def embed(self, texts: list) -> np.ndarray:
        """返回 float32 (n, 512)，已 L2 归一化。未就绪抛 EmbeddingNotReady。"""
        if not self._ready:
            raise EmbeddingNotReady("模型未就绪")
        out = []
        for text in texts:
            toks = self._wp.tokenize(text or "")[: MAX_LEN - 2]
            ids = [self._wp.cls] + [self._wp.vocab.get(t, self._wp.unk) for t in toks] + [self._wp.sep]
            mask = [1] * len(ids)
            feed = {"input_ids": np.array([ids], dtype=np.int64),
                    "attention_mask": np.array([mask], dtype=np.int64)}
            if "token_type_ids" in self._input_names:
                feed["token_type_ids"] = np.zeros((1, len(ids)), dtype=np.int64)
            logits = self._session.run(None, feed)[0][0]  # (seq, dim)
            vec = logits[: len(ids)].mean(axis=0)  # 无 padding，直接全序列均值
            norm = np.linalg.norm(vec)
            out.append(vec / norm if norm > 0 else vec)
        return np.stack(out).astype(np.float32)


_embedder = _Embedder()


def warmup() -> None:
    """启动后台加载（幂等）。server 启动时调用一次。"""
    _embedder.warmup()


def is_ready() -> bool:
    return _embedder.is_ready()


def embed(texts: list) -> np.ndarray:
    return _embedder.embed(texts)
