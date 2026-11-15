#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rag.db 的检索层 —— 混合检索（BM25 + 向量 + RRF 融合）。

参考 dsh-kb-rag 的 kb_search 设计
=================================
  · BM25     关键词路：中文 bigram + 英文词，标准 BM25 公式
  · 向量路   Qwen3-Embedding 余弦相似度
  · RRF 融合 Reciprocal Rank Fusion，K=60（kb-rag 同值）
  · 会话隔离 强制带 session_id，防跨会话越权

两种检索模式
============
  search   返回最相关片段 + 精确来源（hash/类型/seq/摘要）
           对应 kb_search —— 事实性查询，直接给出片段

  rag      返回证据集合，供模型作答
           对应 kb_rag —— 带 evidence 结构化输出

用法（命令行）
==============
  python rag_search.py --session <sid> --query "数据库 端口"
  python rag_search.py --session <sid> --query "..." --mode keyword
  python rag_search.py --sessions                   # 列出所有会话

用法（作为模块）
================
  from rag.search import search, rag
  hits = search(conn, sid, "查询词", top_k=5)
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import json
import math
import os
import re
import sys
from collections import Counter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from rag import store as RS  # noqa: E402

RRF_K = 60                      # RRF 常数（与 dsh-kb-rag 一致）
DEFAULT_TOP_K = 5
DEFAULT_SNIPPET = 300

# 中文停用词（避免 bigram 噪音）
STOP_CN = set('的了和与或是在我你他它这那有无不会要可以请把给对从到就都也还又再然后如果因为所以但是而且或者'.split())
# 英文停用词
STOP_EN = set('''a an the and or of to in on for with is are be this that it
i you we they can will should would could do does did make get set from by as at'''.split())


# ── 分词 ─────────────────────────────────────────────────
def tokenize(text):
    """中文 bigram + 英文词（>2 字符）。"""
    s = str(text or '').lower()
    toks = []
    # 英文
    for w in re.findall(r'[a-z][a-z0-9_]{1,}', s):
        if w not in STOP_EN:
            toks.append(w)
    # 中文 bigram
    cn = ''.join(re.findall(r'[\u4e00-\u9fff]+', s))
    for i in range(len(cn) - 1):
        bg = cn[i:i + 2]
        if bg not in STOP_CN:
            toks.append(bg)
    return toks


# ── BM25 ─────────────────────────────────────────────────
def bm25_rank(query, docs, k1=1.5, b=0.75):
    """返回 [(index, score)]，按分数降序。"""
    q = tokenize(query)
    if not q or not docs:
        return []

    dt = [tokenize(d) for d in docs]
    N = len(docs)
    avgdl = sum(len(d) for d in dt) / max(N, 1)

    df = Counter()
    for d in dt:
        for t in set(d):
            df[t] += 1

    scored = []
    for i, d in enumerate(dt):
        if not d:
            continue
        tf = Counter(d)
        s = 0.0
        for t in q:
            if t not in tf:
                continue
            idf = math.log((N - df[t] + 0.5) / (df[t] + 0.5) + 1.0)
            denom = tf[t] + k1 * (1 - b + b * len(d) / max(avgdl, 1))
            s += idf * tf[t] * (k1 + 1) / denom
        if s > 0:
            scored.append((i, s))

    scored.sort(key=lambda x: -x[1])
    return scored


# ── 向量检索 ─────────────────────────────────────────────
_EMBEDDER = None


def _get_embedder():
    """懒加载向量后端（本地 ONNX 或外部 API，按配置决定）。"""
    global _EMBEDDER
    if _EMBEDDER is None:
        try:
            from llm import embedder as EMB
            from core import config as CFG
            cfg = CFG.load()
            _EMBEDDER = EMB.Embedder(cfg.get('embedding') or {})
            if not _EMBEDDER.available():
                _EMBEDDER = False
        except Exception:
            _EMBEDDER = False
    return _EMBEDDER or None


def reset_embedder():
    """配置变更后重置缓存，下次调用重新选择后端。"""
    global _EMBEDDER
    _EMBEDDER = None


def vector_rank(query, vectors, matrix):
    """返回 [(index, cosine)]，按分数降序。"""
    if matrix is None or len(vectors) == 0:
        return []
    emb = _get_embedder()
    if not emb:
        return []
    try:
        import numpy as np
        qv = emb.embed_query(query).astype(np.float32)
        sims = matrix @ qv
        order = np.argsort(-sims)
        return [(int(i), float(sims[i])) for i in order[:max(20, len(order))]]
    except Exception:
        return []


# ── RRF 融合 ─────────────────────────────────────────────
def rrf_fuse(kw_ranked, v_ranked, k=RRF_K):
    """Reciprocal Rank Fusion。与 dsh-kb-rag 同算法同常数。"""
    fused = {}
    for rank, (i, _s) in enumerate(kw_ranked):
        fused[i] = fused.get(i, 0.0) + 1.0 / (k + rank + 1)
    for rank, (i, _s) in enumerate(v_ranked):
        fused[i] = fused.get(i, 0.0) + 1.0 / (k + rank + 1)
    return sorted(fused.items(), key=lambda x: -x[1])


# ── 主检索 ───────────────────────────────────────────────
def search(conn, session_id, query, top_k=DEFAULT_TOP_K,
           mode='hybrid', snippet=DEFAULT_SNIPPET):
    """检索指定会话的历史（强制会话隔离）。

    mode: hybrid | keyword | vector

    返回：
      {
        'hits': [{hash, kind, seq, score, snippet, summary}],
        'scan': {total, kwHits, vecHits},
        'ms': 耗时毫秒
      }
    """
    import time
    t0 = time.time()

    if not session_id:
        return {'hits': [], 'error': 'missing session_id',
                'scan': {'total': 0}, 'ms': 0}

    # ① 取该会话全部记录（会话隔离）
    rows = conn.execute(
        'SELECT hash, kind, seq, summary, body, units FROM records_v2 '
        'WHERE session_id=? ORDER BY seq', (session_id,)).fetchall()
    if not rows:
        return {'hits': [], 'scan': {'total': 0}, 'ms': 0}

    hashes = [r[0] for r in rows]
    texts = [f'{r[3] or ""} {r[4] or ""}' for r in rows]

    # ② BM25 路
    kw_ranked = []
    if mode in ('hybrid', 'keyword'):
        kw_ranked = bm25_rank(query, texts)

    # ③ 向量路
    v_ranked = []
    if mode in ('hybrid', 'vector'):
        vs_hashes, matrix = RS.load_vectors(conn, session_id)
        if matrix is not None:
            # 向量表顺序与 records 可能不同，建索引映射
            h2i = {h: i for i, h in enumerate(hashes)}
            vec_rows = [(h2i[h], None) for h in vs_hashes if h in h2i]
            # 按 vs_hashes 顺序算相似度
            emb = _get_embedder()
            if emb and vec_rows:
                try:
                    import numpy as np
                    qv = emb.embed_query(query).astype(np.float32)
                    sims = matrix @ qv
                    pairs = []
                    for k, h in enumerate(vs_hashes):
                        if h in h2i:
                            pairs.append((h2i[h], float(sims[k])))
                    pairs.sort(key=lambda x: -x[1])
                    v_ranked = pairs
                except Exception:
                    pass

    # ④ 融合
    if mode == 'keyword':
        fused = kw_ranked
        score_map = dict(kw_ranked)
    elif mode == 'vector':
        fused = v_ranked
        score_map = dict(v_ranked)
    else:
        fused = rrf_fuse(kw_ranked, v_ranked)
        score_map = dict(fused)

    # ⑤ 组装命中
    hits = []
    for idx, score in fused[:top_k]:
        if idx < 0 or idx >= len(rows):
            continue
        h, kind, seq, summ, body, units = rows[idx]
        snip = str(body or '')[:snippet].replace('\n', ' ')
        hits.append({
            'hash': h,
            'kind': kind,
            'seq': seq,
            'score': round(float(score), 6),
            'summary': (summ or '')[:120],
            'snippet': snip,
            'units': units,
        })

    return {
        'hits': hits,
        'scan': {'total': len(rows),
                 'kwHits': len(kw_ranked),
                 'vecHits': len(v_ranked),
                 'mode': mode},
        'ms': int((time.time() - t0) * 1000),
    }


def rag(conn, session_id, question, top_k=3, mode='hybrid',
        snippet=400, strict=False):
    """RAG 问答式检索：返回 evidence 集合供模型作答。

    对应 dsh-kb-rag 的 kb_rag 工具。
    """
    r = search(conn, session_id, question, top_k=top_k,
               mode=mode, snippet=snippet)
    hits = r.get('hits') or []

    if not hits:
        return {
            'evidence': [],
            'answer_hint': '根据现有资料无法回答' if strict else '',
            'note': '该会话暂无匹配的历史记录',
            'scan': r.get('scan'),
            'ms': r.get('ms'),
        }

    evidence = []
    for i, h in enumerate(hits, 1):
        evidence.append({
            'ref': i,
            'hash': h['hash'],
            'kind': h['kind'],
            'seq': h['seq'],
            'score': h['score'],
            'summary': h['summary'],
            'snippet': h['snippet'],
            'retrieve': f'hash={h["hash"]}',
        })

    return {
        'evidence': evidence,
        'instruction': (
            '基于 evidence 作答。每个事实后标注来源 hash。'
            '若 evidence 不足以回答，明确说明「根据现有资料无法回答」。'
            if strict else
            '基于 evidence 作答；需要更多细节可凭 hash 回取原文。'),
        'scan': r.get('scan'),
        'ms': r.get('ms'),
    }


# ── CLI ──────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description='rag.db 混合检索')
    ap.add_argument('--session', default=None, help='会话指纹')
    ap.add_argument('--query', default=None, help='检索词')
    ap.add_argument('--top-k', type=int, default=DEFAULT_TOP_K)
    ap.add_argument('--mode', choices=['hybrid', 'keyword', 'vector'],
                    default='hybrid')
    ap.add_argument('--snippet', type=int, default=DEFAULT_SNIPPET)
    ap.add_argument('--rag', action='store_true', help='RAG 模式（evidence 输出）')
    ap.add_argument('--sessions', action='store_true', help='列出会话')
    ap.add_argument('--db', default=None)
    a = ap.parse_args()

    conn = RS.connect(a.db)

    if a.sessions:
        print('会话列表:')
        for r in RS.list_sessions(conn):
            print(f'  {r[0]:50} {r[5]:>4}记录 {r[6]:>4}向量')
        conn.close()
        return 0

    if not a.session or not a.query:
        ap.print_help()
        conn.close()
        return 1

    if a.rag:
        r = rag(conn, a.session, a.query, top_k=a.top_k,
                mode=a.mode, snippet=a.snippet)
        print(json.dumps(r, ensure_ascii=False, indent=1))
    else:
        r = search(conn, a.session, a.query, top_k=a.top_k,
                   mode=a.mode, snippet=a.snippet)
        print(f"检索: {a.query}")
        print(f"模式: {a.mode}  扫描: {r['scan']}  耗时: {r['ms']}ms")
        print()
        for h in r['hits']:
            print(f"  [{h['score']:.4f}] {h['kind']:<10} seq={h['seq']:<5}")
            print(f"      hash={h['hash']}  {h['snippet'][:100]}")
            print()

    conn.close()
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
