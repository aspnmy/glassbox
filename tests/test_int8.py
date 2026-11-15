#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""INT8 vs quantized 最终判定 —— 用真实 rag.db 数据做检索测试。

已确认的事实
============
  1. tokenizer 完全相同（sha256 一致）
  2. 输入输出结构不同：
     quantized  需要 56 个 past_key_values 空张量
     int8       只需 input_ids / attention_mask / position_ids
  3. config.architectures 不同：
     quantized  Qwen3Model          （纯 embedding 导出）
     int8       Qwen3ForCausalLM    （带 lm_head 的 CausalLM 导出）
  4. 两模型向量几乎不相关（同文本 cos ≈ -0.014）
     → 输出空间完全不同，不能混用已有向量

判定标准
========
  检索任务真正关心的是「排序正确率」，不是「向量是否相同」。
  用真实文档 + 真实问题，看 Top5 命中率。
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import os
import sqlite3
import statistics
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from core import deps as _deps  # noqa: F401

import numpy as np
import onnxruntime as ort
from tokenizers import Tokenizer

CUR = os.path.join(HERE, '.glassbox', 'models', 'qwen3-embedding',
                   'onnx-community', 'Qwen3-Embedding-0.6B-ONNX', 'master')
I8 = r'X:\git_data\onnxruntime\model\Qwen3-Embedding-0.6B-INT8-ONNX'
DB = os.path.join(HERE, '.glassbox', 'rag.db')

QUERY_INSTRUCT = ('Instruct: Given a web search query, retrieve relevant '
                  'passages that answer the query\nQuery:')


def load(d, onnx):
    so = ort.SessionOptions()
    so.intra_op_num_threads = 4
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    path = os.path.join(d, 'onnx', onnx)
    t0 = time.time()
    s = ort.InferenceSession(path, so, providers=['CPUExecutionProvider'])
    load_ms = (time.time() - t0) * 1000
    t = Tokenizer.from_file(os.path.join(d, 'tokenizer.json'))
    t.enable_truncation(max_length=512)
    t.enable_padding(pad_id=0, pad_token='<|endoftext|>')
    return {
        'sess': s, 'tok': t, 'load_ms': load_ms,
        'size_mb': os.path.getsize(path) / 1048576,
        'inputs': {i.name for i in s.get_inputs()},
        'shapes': {i.name: i.shape for i in s.get_inputs()},
        'needs_past': any(n.startswith('past_key_values.')
                          for n in {i.name for i in s.get_inputs()}),
    }


def emb(M, texts, pool='last'):
    if isinstance(texts, str):
        texts = [texts]
    e = M['tok'].encode_batch(texts)
    ids = np.array([x.ids for x in e], dtype=np.int64)
    mask = np.array([x.attention_mask for x in e], dtype=np.int64)
    B = ids.shape[0]

    feed = {'input_ids': ids, 'attention_mask': mask}
    if 'position_ids' in M['inputs']:
        pos = np.cumsum(mask, 1) - 1
        feed['position_ids'] = np.where(mask == 0, 0, pos).astype(np.int64)

    if M['needs_past']:
        for n in M['inputs']:
            if not n.startswith('past_key_values.'):
                continue
            sh = M['shapes'].get(n) or []
            dims = [B if i == 0 else
                    (0 if (i == 2 or not isinstance(x, int)) else x)
                    for i, x in enumerate(sh)]
            feed[n] = np.zeros(dims, dtype=np.float32)

    h = M['sess'].run(['last_hidden_state'], feed)[0]

    if pool == 'mean':
        mm = mask[:, :, None].astype(np.float32)
        v = (h * mm).sum(1) / np.maximum(mm.sum(1), 1e-9)
    else:
        last = np.clip(mask.sum(1) - 1, 0, h.shape[1] - 1)
        v = h[np.arange(B), last]

    n = np.linalg.norm(v, axis=1, keepdims=True)
    return (v / np.maximum(n, 1e-12)).astype(np.float32)


def main():
    print('=' * 74)
    print('INT8 vs quantized 最终判定（真实 rag.db 数据）')
    print('=' * 74)

    # 读真实文档
    c = sqlite3.connect(DB)
    rows = c.execute(
        "SELECT summary, body, kind FROM records_v2 "
        "WHERE units >= 120 ORDER BY units DESC LIMIT 200").fetchall()
    c.close()
    docs = []
    for sm, body, kind in rows:
        txt = (sm or '') + ' ' + (body or '')
        docs.append(txt[:300].replace('\n', ' '))
    print(f'真实文档: {len(docs)} 条（从 rag.db 读取）')
    if not docs:
        print('✗ 无数据，退出')
        return 1
    print()

    # 加载
    print('[1] 加载模型')
    MQ = load(CUR, 'model_quantized.onnx')
    MI = load(I8, 'model_int8.onnx')
    print(f'  quantized  {MQ["size_mb"]:>7.2f} MB  加载 {MQ["load_ms"]:>6.0f}ms  '
          f'past_kv={"是" if MQ["needs_past"] else "否"}')
    print(f'  int8       {MI["size_mb"]:>7.2f} MB  加载 {MI["load_ms"]:>6.0f}ms  '
          f'past_kv={"是" if MI["needs_past"] else "否"}')
    print()

    # 性能
    print('[2] 性能（编码 20 条文档）')
    perf = {}
    for name, M in [('quantized', MQ), ('int8', MI)]:
        emb(M, ['预热'], 'last')
        t0 = time.time()
        for _i in range(0, 20, 8):
            emb(M, docs[_i:_i + 8], 'last')
        el = time.time() - t0
        perf[name] = el
        print(f'  {name:<10} 20 条 {el*1000:>6.0f}ms  ({el/20*1000:.0f}ms/条)')
    print(f'  int8 相对 quantized: {(perf["quantized"]-perf["int8"])/perf["quantized"]*100:+.1f}%')
    print()

    # 检索质量
    QUERIES = [
        ('系统提示词治理', ['提示词', 'system', 'prompt', '治理']),
        ('diff 模式 token', ['diff', 'token', '历史', '模式']),
        ('工具 schema 压缩', ['工具', 'schema', '压缩', '摘要']),
        ('会话隔离 session', ['会话', 'session', '隔离']),
        ('向量模型 embedding', ['向量', 'embedding', '模型']),
        ('评分模型打分', ['评分', '打分', '模型']),
        ('RAG 检索', ['rag', '检索', '向量', 'bm25']),
        ('缓存命中率', ['缓存', '命中', 'cache']),
    ]

    def emb_batched(M, texts, pool, bs=16):
        """分批编码，避免大批量 OOM。"""
        out = []
        for i in range(0, len(texts), bs):
            out.append(emb(M, texts[i:i + bs], pool))
        return np.vstack(out)

    print('[3] 检索质量（Top5 命中期望关键词）')
    for pool in ('last', 'mean'):
        print(f'\n  池化: {pool}')
        for name, M in [('quantized', MQ), ('int8', MI)]:
            dv = emb_batched(M, docs, pool)
            hit = 0
            tot = 0
            detail = []
            for q, kws in QUERIES:
                qv = emb(M, [QUERY_INSTRUCT + q], pool)[0]
                sc = dv @ qv
                top = np.argsort(-sc)[:5]
                f = sum(1 for i in top
                        if any(k.lower() in docs[i].lower() for k in kws))
                hit += f
                tot += 5
                detail.append(f'{f}/5')
            acc = hit / tot * 100
            print(f'    {name:<10} {hit:>2}/{tot} = {acc:>5.1f}%   '
                  + ' '.join(detail))

    # 结论
    print()
    print('=' * 74)
    print('判定')
    print('=' * 74)
    print(f'  体积:   quantized {MQ["size_mb"]:.1f}MB → int8 {MI["size_mb"]:.1f}MB'
          f'  ({(MI["size_mb"]-MQ["size_mb"])/MQ["size_mb"]*100:+.1f}%)')
    print(f'  加载:   quantized {MQ["load_ms"]:.0f}ms → int8 {MI["load_ms"]:.0f}ms')
    print(f'  编码:   quantized {perf["quantized"]/20*1000:.0f}ms/条 → '
          f'int8 {perf["int8"]/20*1000:.0f}ms/条 '
          f'({(perf["quantized"]-perf["int8"])/perf["quantized"]*100:+.0f}%)')
    print()
    print('  重要：两模型向量空间不同（同文本 cos≈-0.014）')
    print('  → 切换模型后必须重建全部向量，不能混用')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
