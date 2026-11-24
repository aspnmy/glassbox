#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ONNX 嵌入引擎 (Qwen3-Embedding-0.6B, CPU).

只依赖 onnxruntime + tokenizers + numpy，不需要 torch / transformers.

decoder-only 架构要点
=====================
Qwen3-Embedding 是 decoder-only, 导出成 ONNX 后:
  - 输入含 position_ids 与 past_key_values.{L}.{key,value}
  - KV cache 首次前向喂 0 长度张量 (等价于无历史)
  - 句向量取 attention_mask 指示的最后一个有效 token 的 last_hidden_state

池化与归一化
============
  - 池化: last-token (按 attention_mask 定位, 不按序列尾部)
  - 归一化: L2, 便于用点积当余弦
  - query 侧加官方指令前缀, document 侧不加
"""
import json
import os

import numpy as np

QUERY_INSTRUCT = (
    "Instruct: Given a web search query, retrieve relevant "
    "passages that answer the query\nQuery:"
)


class OnnxEmbedder:
    """Qwen3-Embedding (decoder-only) 的 CPU 推理封装."""

    def __init__(self, model_dir, max_len=512, num_threads=0):
        import onnxruntime as ort
        from tokenizers import Tokenizer

        self.model_dir = model_dir
        self.max_len = max_len

        onnx_path = self._find_onnx(model_dir)
        tok_path = os.path.join(model_dir, "tokenizer.json")
        if not os.path.exists(onnx_path):
            raise RuntimeError(f"找不到 ONNX 模型: {onnx_path}")
        if not os.path.exists(tok_path):
            raise RuntimeError(f"找不到 tokenizer: {tok_path}")

        so = ort.SessionOptions()
        if num_threads > 0:
            so.intra_op_num_threads = num_threads
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL

        self.sess = ort.InferenceSession(
            onnx_path, so, providers=["CPUExecutionProvider"]
        )
        self.tok = Tokenizer.from_file(tok_path)
        self.tok.enable_truncation(max_length=max_len)
        self.tok.enable_padding(
            pad_id=self._pad_id(model_dir), pad_token="<|endoftext|>"
        )

        self.inputs = {i.name: i.shape for i in self.sess.get_inputs()}
        self.outputs = [o.name for o in self.sess.get_outputs()]
        # 输出优先级: sentence_embedding (encoder 导出) > last_hidden_state
        self.out_name = (
            "sentence_embedding"
            if "sentence_embedding" in self.outputs
            else "last_hidden_state"
        )
        # KV cache 层名, 按层号排序保证构造顺序稳定
        self.kv_names = sorted(
            [n for n in self.inputs if n.startswith("past_key_values.")]
        )
        self._dim = None

    @staticmethod
    def _pad_id(model_dir):
        """从 tokenizer_config.json 读 pad_token_id, 回退 Qwen 默认值."""
        cfg_path = os.path.join(model_dir, "tokenizer_config.json")
        try:
            with open(cfg_path, encoding="utf-8") as f:
                cfg = json.load(f)
            for key in ("pad_token_id", "eos_token_id"):
                val = cfg.get(key)
                if isinstance(val, int):
                    return val
        except (OSError, ValueError):
            pass
        return 151643

    @staticmethod
    def _find_onnx(model_dir):
        """优先量化模型, 回退非量化; 支持 onnx/ 子目录与根目录."""
        cands = []
        for sub in ("onnx", "."):
            d = os.path.join(model_dir, sub)
            if not os.path.isdir(d):
                continue
            for f in sorted(os.listdir(d)):
                if f.endswith(".onnx"):
                    cands.append(os.path.join(d, f))
        if not cands:
            return os.path.join(model_dir, "onnx", "model.onnx")
        quant = [c for c in cands if "quant" in os.path.basename(c).lower()]
        if quant:
            return quant[0]
        return cands[0]

    def _kv_feed(self, batch):
        """按模型声明的形状构造 0 长度 KV cache.

        形状典型 [B, num_kv_heads, past_len, head_dim], 第 2 维压成 0
        表示无历史. 动态维用 1 占位, batch 维用实际 batch.
        """
        feed = {}
        for name in self.kv_names:
            shape = self.inputs.get(name) or []
            dims = []
            for i, d in enumerate(shape):
                if i == 0:
                    dims.append(batch)
                elif i == 2:
                    dims.append(0)
                elif isinstance(d, int):
                    dims.append(d)
                else:
                    dims.append(1)
            feed[name] = np.zeros(dims, dtype=np.float32)
        return feed

    def _encode(self, texts, is_query):
        if isinstance(texts, str):
            texts = [texts]
        texts = list(texts)
        if not texts:
            return np.zeros((0, self.dim()), dtype=np.float32)
        if is_query:
            texts = [f"{QUERY_INSTRUCT}{t}" for t in texts]

        encs = self.tok.encode_batch(texts)
        ids = np.array([e.ids for e in encs], dtype=np.int64)
        mask = np.array([e.attention_mask for e in encs], dtype=np.int64)
        batch, seq = ids.shape

        feed = {}
        if "input_ids" in self.inputs:
            feed["input_ids"] = ids
        if "attention_mask" in self.inputs:
            feed["attention_mask"] = mask
        if "position_ids" in self.inputs:
            pos = np.cumsum(mask, axis=1) - 1
            pos = np.where(mask == 0, 0, pos).astype(np.int64)
            feed["position_ids"] = pos
        if "token_type_ids" in self.inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        feed.update(self._kv_feed(batch))

        out = np.asarray(self.sess.run([self.out_name], feed)[0], dtype=np.float32)

        if out.ndim == 3:
            if "position_ids" in self.inputs:
                # decoder-only: 取每条最后一个有效位置
                last = mask.sum(axis=1) - 1
                last = np.clip(last, 0, out.shape[1] - 1)
                out = out[np.arange(out.shape[0]), last]
            else:
                # encoder-only (bge 等): 取 [CLS]
                out = out[:, 0, :]

        norms = np.linalg.norm(out, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (out / norms).astype(np.float32)

    def embed_documents(self, texts, batch_size=16):
        """文档侧向量 (不加指令前缀), 分批避免大文本 OOM."""
        if isinstance(texts, str):
            texts = [texts]
        texts = list(texts)
        if not texts:
            return np.zeros((0, self.dim()), dtype=np.float32)
        bs = max(1, min(int(batch_size or 16), 64))
        parts = [
            self._encode(texts[i : i + bs], is_query=False)
            for i in range(0, len(texts), bs)
        ]
        return np.vstack(parts) if len(parts) > 1 else parts[0]

    def embed_query(self, text):
        """查询侧向量 (加官方指令前缀)."""
        return self._encode([text], is_query=True)[0]

    def dim(self):
        if self._dim:
            return self._dim
        shape = self.sess.get_outputs()[0].shape
        last = shape[-1] if shape else None
        self._dim = int(last) if isinstance(last, int) else 1024
        return self._dim


def selftest(model_dir=None):
    """自检: 加载, 编码, 语义排序是否合理."""
    import time

    model_dir = model_dir or os.environ.get("MODEL_DIR", "/models")
    print(f"模型目录: {model_dir}")
    t0 = time.time()
    e = OnnxEmbedder(model_dir)
    print(f"加载耗时: {time.time() - t0:.2f}s")
    print(f"输入: {sorted(e.inputs)}")
    print(f"输出: {e.outputs}  (使用 {e.out_name})")
    print(f"KV 层数: {len(e.kv_names)}")

    docs = [
        "网关返回 400 UnsupportedParamsError reasoning_effort",
        "Docker 镜像推送到内网 registry 失败",
        "SSH 端口从 22 改到 22022 的操作步骤",
    ]
    t0 = time.time()
    dv = e.embed_documents(docs)
    dt = time.time() - t0
    print(f"文档向量: {dv.shape}  {dt:.2f}s ({dt / len(docs) * 1000:.0f}ms/条)")
    print(f"范数: {[round(float(np.linalg.norm(v)), 6) for v in dv]}")

    q = "网关报 400 参数不支持"
    qv = e.embed_query(q)
    print(f"查询向量: {qv.shape}")
    sims = dv @ qv
    for d, s in sorted(zip(docs, sims), key=lambda x: -x[1]):
        print(f"  {s:+.4f}  {d[:60]}")
    ok = sims[0] > sims[1] and sims[0] > sims[2]
    print("语义排序:", "OK" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    import sys

    sys.exit(selftest(sys.argv[1] if len(sys.argv) > 1 else None))
