#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地向量引擎：用技能目录内的 Qwen3-Embedding-0.6B(ONNX) 做 embedding。

定位
====
**完全本机推理，不访问网关、不走后端 API。**
模型随技能一起放在 models/qwen3-embedding/ 下。

  models/qwen3-embedding/onnx-community/Qwen3-Embedding-0.6B-ONNX/master/
      ├── onnx/model_quantized.onnx   (613 MB, 量化)
      ├── tokenizer.json
      ├── tokenizer_config.json
      └── config.json

依赖
====
  onnxruntime  —— ONNX 推理（已装 1.32.0）
  tokenizers   —— 分词（已装 0.22.2）
  numpy        —— 向量运算（已装 2.4.6）

不需要 transformers / torch / faiss / sentence-transformers。

向量化策略
==========
Qwen3-Embedding 是 decoder-only 架构，做 embedding 取 last-token hidden state。
- 指令前缀：Qwen3-Embedding 建议 query 侧加任务指令，document 侧不加
- 归一化：L2 normalize，便于用点积当余弦
- 池化：取最后一个 token（padding 右侧时需按 attention_mask 定位）

用法（作为库）
==============
    from llm.local_embedder import Embedder
    e = Embedder()
    v = e.embed_query('网关 400 错误')      # list[float]，已归一化
    vs = e.embed_documents(['文本1', '文本2'])

用法（命令行自检）
==================
    python local_embedder.py --selftest
    python local_embedder.py --text "测试文本"
    python local_embedder.py --similarity "网关400" "网关报错"
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import json
import os
import sys

# 依赖优先从 .glassbox/pkgs 导入（复制目录即用）
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)   # 项目根
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
try:
    from core import deps as _DEPS      # noqa: F401  (导入即注入 pkgs 路径)
except ImportError:
    pass

HERE = os.path.dirname(os.path.abspath(__file__))

# 路径解析统一交给 glassbox_paths：
#   优先 <项目>/models/...，回退 ~/.glassbox/models/...
try:
    from core import paths as _GP
    MODEL_DIR = _GP.model_dir()
    GLASSBOX_HOME = _GP.data_dir()
except ImportError:
    GLASSBOX_HOME = os.environ.get(
        'GLASSBOX_HOME',
        os.path.join(os.path.expanduser('~'), '.glassbox'))
    MODEL_DIR = os.environ.get(
        'GLASSBOX_MODEL_DIR',
        os.path.join(GLASSBOX_HOME, 'models', 'qwen3-embedding',
                     'onnx-community', 'Qwen3-Embedding-0.6B-ONNX', 'master'))

# Qwen3-Embedding 官方建议的 query 指令前缀
QUERY_INSTRUCT = ('Instruct: Given a web search query, retrieve relevant '
                  'passages that answer the query\nQuery:')

MAX_LEN = 512          # 截断长度（token）；历史摘要通常远小于此
DIM_EXPECT = 1024      # Qwen3-Embedding-0.6B 输出维度


class Embedder:
    def __init__(self, model_dir=None, max_len=MAX_LEN, quantized=True,
                 batch_size=16):
        self.model_dir = model_dir or MODEL_DIR
        self.max_len = max_len
        self.batch_size = max(1, int(batch_size or 16))

        onnx_path = self._find_onnx(quantized)
        tok_path = os.path.join(self.model_dir, 'tokenizer.json')
        if not os.path.exists(onnx_path):
            raise RuntimeError(f'找不到 ONNX 模型：{onnx_path}')
        if not os.path.exists(tok_path):
            raise RuntimeError(f'找不到 tokenizer：{tok_path}')

        import onnxruntime as ort
        from tokenizers import Tokenizer

        # CPU 推理；单线程足够（历史条数不多）
        so = ort.SessionOptions()
        so.intra_op_num_threads = max(1, min(4, (os.cpu_count() or 4) // 2))
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.sess = ort.InferenceSession(onnx_path, so,
                                         providers=['CPUExecutionProvider'])
        self.tok = Tokenizer.from_file(tok_path)
        self.tok.enable_truncation(max_length=self.max_len)
        self.tok.enable_padding(pad_id=0, pad_token='<|endoftext|>')

        self.input_names = {i.name for i in self.sess.get_inputs()}
        self.output_names = [o.name for o in self.sess.get_outputs()]

    def _find_onnx(self, quantized):
        cands = []
        for sub in ('onnx', '.'):
            d = os.path.join(self.model_dir, sub)
            if not os.path.isdir(d):
                continue
            for f in os.listdir(d):
                if f.endswith('.onnx'):
                    cands.append(os.path.join(d, f))
        if not cands:
            return os.path.join(self.model_dir, 'onnx', 'model.onnx')
        if quantized:
            q = [c for c in cands if 'quant' in os.path.basename(c).lower()]
            if q:
                return q[0]
        # 优先非量化的精确模型
        full = [c for c in cands if 'quant' not in os.path.basename(c).lower()]
        return full[0] if full else cands[0]

    def _encode(self, texts, is_query):
        import numpy as np

        if isinstance(texts, str):
            texts = [texts]
        if is_query:
            texts = [f'{QUERY_INSTRUCT}{t}' for t in texts]

        encs = self.tok.encode_batch(texts)
        ids = np.array([e.ids for e in encs], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
        B = ids.shape[0]

        feed = {}
        if 'input_ids' in self.input_names:
            feed['input_ids'] = ids
        if 'attention_mask' in self.input_names:
            feed['attention_mask'] = mask
        if 'position_ids' in self.input_names:
            pos = np.cumsum(mask, axis=1) - 1
            pos = np.where(mask == 0, 0, pos).astype(np.int64)
            feed['position_ids'] = pos
        if 'token_type_ids' in self.input_names:
            feed['token_type_ids'] = np.zeros_like(ids)

        # decoder-only 模型把 KV-cache 也声明为必需输入：
        # 首次前向时喂「长度为 0」的空张量即可（等价于没有历史）。
        for name in self.input_names:
            if not name.startswith('past_key_values.'):
                continue
            # 典型形状 [B, num_heads, seq_len, head_dim]；按模型声明的维数取 0 长度
            shape = None
            for inp in self.sess.get_inputs():
                if inp.name == name:
                    shape = inp.shape
                    break
            dims = []
            for i, d in enumerate(shape or []):
                if i == 0:
                    dims.append(B)
                elif isinstance(d, int):
                    # 第 3 维是 seq_len，压成 0
                    dims.append(0 if i == 2 else d)
                else:
                    dims.append(0 if i == 2 else 1)
            feed[name] = np.zeros(dims, dtype=np.float32)

        outs = self.sess.run(['last_hidden_state'], feed)
        h = outs[0]                      # [B, T, D]

        # last-token 池化：按 attention_mask 取每行最后一个有效位置
        last = mask.sum(axis=1) - 1
        last = np.clip(last, 0, h.shape[1] - 1)
        emb = h[np.arange(h.shape[0]), last]

        # L2 归一化
        norm = np.linalg.norm(emb, axis=1, keepdims=True)
        norm[norm == 0] = 1.0
        return emb / norm

    def embed_documents(self, texts, batch_size=None):
        """文档侧向量（不加指令前缀）。返回 numpy [N, D]。

        必须分批：一次性编码大量文本会 OOM。
        实测 170 条 × 512 token 需要单次分配 312MB，
        超出可用内存直接崩（Failed to allocate memory for
        requested buffer of size 311951360）。

        默认每批 16 条，峰值内存约 40MB。
        """
        import numpy as np

        if isinstance(texts, str):
            texts = [texts]
        texts = list(texts)
        if not texts:
            return np.zeros((0, self.dim()), dtype=np.float32)

        bs = int(batch_size or self.batch_size or 16)
        bs = max(1, min(bs, 64))

        if len(texts) <= bs:
            return self._encode(texts, is_query=False)

        parts = []
        for i in range(0, len(texts), bs):
            parts.append(self._encode(texts[i:i + bs], is_query=False))
        return np.vstack(parts)

    def embed_query(self, text):
        """查询侧向量（加指令前缀）。返回 numpy [D]。"""
        return self._encode([text], is_query=True)[0]

    def dim(self):
        return self.sess.get_outputs()[0].shape[-1] or DIM_EXPECT


def selftest():
    print('=' * 70)
    print('本地向量引擎自检（Qwen3-Embedding-0.6B ONNX，本机推理）')
    print('=' * 70)
    print(f'模型目录: {MODEL_DIR}')
    if not os.path.isdir(MODEL_DIR):
        print('!! 模型目录不存在')
        return 1

    import time
    t0 = time.time()
    e = Embedder()
    print(f'加载耗时: {time.time()-t0:.2f}s')
    print(f'输入名  : {sorted(e.input_names)}')
    print(f'输出名  : {e.output_names}')
    print()

    docs = [
        'LiteLLM 网关返回 400 UnsupportedParamsError reasoning_effort',
        'Docker 镜像推送到内网 registry 失败',
        'SSH 端口从 22 改到 22022 的操作步骤',
    ]
    t0 = time.time()
    dv = e.embed_documents(docs)
    dt = time.time() - t0
    print(f'文档向量: shape={dv.shape}  耗时={dt:.2f}s  '
          f'（{dt/len(docs)*1000:.0f}ms/条）')
    print(f'样例前5维: {[round(float(x),4) for x in dv[0][:5]]}')
    import numpy as np
    print(f'范数检查: {[round(float(np.linalg.norm(v)),6) for v in dv]}')
    print()

    # 相似度检验：语义相近的应该分更高
    q = '网关报 400 参数不支持'
    t0 = time.time()
    qv = e.embed_query(q)
    print(f'查询向量: shape={qv.shape}  耗时={time.time()-t0:.2f}s')
    sims = dv @ qv
    print()
    print(f'查询: {q}')
    for doc, s in sorted(zip(docs, sims), key=lambda x: -x[1]):
        print(f'  {s:+.4f}  {doc[:60]}')
    print()
    ok = sims[0] > sims[1] and sims[0] > sims[2]
    print('语义排序:', 'OK（网关400排第一）' if ok else '!! 排序异常')
    return 0 if ok else 1


def main():
    ap = argparse.ArgumentParser(description='本地向量引擎（Qwen3-Embedding ONNX）')
    ap.add_argument('--selftest', action='store_true', help='自检')
    ap.add_argument('--text', help='输出单条文本的向量摘要')
    ap.add_argument('--similarity', nargs=2, metavar=('A', 'B'),
                    help='计算两段文本的余弦相似度')
    a = ap.parse_args()

    if a.selftest:
        return selftest()

    e = Embedder()

    if a.text:
        import numpy as np
        v = e.embed_documents([a.text])[0]
        print(f'维度: {len(v)}')
        print(f'前10维: {[round(float(x), 5) for x in v[:10]]}')
        print(f'范数: {float(np.linalg.norm(v)):.6f}')
        return 0

    if a.similarity:
        import numpy as np
        v1 = e.embed_documents([a.similarity[0]])[0]
        v2 = e.embed_documents([a.similarity[1]])[0]
        print(f'余弦相似度: {float(v1 @ v2):+.4f}')
        return 0

    ap.print_help()
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
            sys.stderr.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
