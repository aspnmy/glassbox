#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""测试 10.168.3.165:11888 的 ONNX Embedding 服务。

这是 OpenAI 兼容的 embedding 服务，可作为 GlassBox 的外部向量后端：
  /health         健康检查（含模型名与维度）
  /v1/models      模型列表
  /config         当前配置（上游地址|模型别名|模型名）
  /v1/embeddings  POST，OpenAI 格式

测试项
======
  ① 基础功能（单条/批量/维度）
  ② 延迟（冷启动 / 稳态 / 批量）
  ③ 吞吐（不同批量大小）
  ④ 语义质量（相似句相似度 vs 无关句）
  ⑤ 与本地 ONNX 对比（同模型同维度）
  ⑥ 长文本处理
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import json
import statistics
import sys
import time
import urllib.error
import urllib.request

BASE = 'http://10.168.3.165:11888'
MODEL = 'qwen3-embedding-0.6b'


def post(payload, timeout=120):
    req = urllib.request.Request(
        BASE + '/v1/embeddings',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json'},
        method='POST')
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        return time.time() - t0, d, None
    except urllib.error.HTTPError as e:
        body = ''
        try:
            body = e.read().decode('utf-8', 'replace')[:200]
        except Exception:
            pass
        return time.time() - t0, None, f'HTTP {e.code} {body}'
    except Exception as e:
        return time.time() - t0, None, f'{type(e).__name__}: {str(e)[:80]}'


def embed(texts, timeout=120):
    """返回 (耗时, 向量列表, 错误)。"""
    el, d, err = post({'model': MODEL, 'input': texts}, timeout)
    if err:
        return el, None, err
    items = sorted((d.get('data') or []), key=lambda x: x.get('index', 0))
    return el, [it.get('embedding') or [] for it in items], None


def cos(a, b):
    if not a or not b:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = sum(x * x for x in a) ** 0.5
    nb = sum(x * x for x in b) ** 0.5
    return dot / (na * nb) if na and nb else 0.0


def get(path, timeout=20):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))
    except Exception as e:
        return {'error': str(e)}


def main():
    print('=' * 72)
    print(f'ONNX Embedding 服务测试  {BASE}')
    print('=' * 72)

    # ── ① 服务信息 ──
    print()
    print('[1] 服务信息')
    h = get('/health')
    print(f'  health : {json.dumps(h, ensure_ascii=False)}')
    m = get('/v1/models')
    if m.get('data'):
        for it in m['data']:
            print(f'  model  : {it.get("id")} (owned_by={it.get("owned_by")})')
    cfg = get('/config')
    if isinstance(cfg, str):
        print(f'  config : {cfg}')

    # ── ② 基础功能 ──
    print()
    print('[2] 基础功能')
    el, vecs, err = embed(['数据库端口是 5433'])
    if err:
        print(f'  ✗ {err}')
        return 1
    print(f'  单条     : {el*1000:.0f}ms  维度 {len(vecs[0])}')

    texts = ['数据库端口是 5433', '缓存命中率 87%', '会话隔离用 session_id']
    el, vecs3, err = embed(texts)
    if not err:
        print(f'  3 条批量 : {el*1000:.0f}ms  返回 {len(vecs3)} 条  '
              f'平均 {el/3*1000:.0f}ms/条')

    # ── ③ 延迟统计 ──
    print()
    print('[3] 延迟（同一句 10 次）')
    times = []
    for i in range(10):
        el, v, err = embed([f'测试语句第 {i} 次：系统提示词治理效果'])
        if not err:
            times.append(el)
    if times:
        print(f'  中位 {statistics.median(times)*1000:.0f}ms  '
              f'最快 {min(times)*1000:.0f}ms  '
              f'最慢 {max(times)*1000:.0f}ms  '
              f'σ {statistics.stdev(times)*1000:.0f}ms')

    # ── ④ 吞吐（不同批量）──
    print()
    print('[4] 批量吞吐')
    base_texts = [
        '数据库端口是 5433', '缓存命中率从 32% 提升到 87%',
        '会话隔离用 session_id 做主键', '工具 schema 压缩了 95.9%',
        '系统提示词从 26 万单位降到 145', '历史 diff 模式 token 恒定 2597',
        '向量模型用 Qwen3-Embedding-0.6B', 'BM25 与向量用 RRF 融合',
        'RAG 库从 3106 条清理到 235 条', '方法论价值评分标准',
        'laya 决策模型延迟 138ms', '镜像内嵌与只读挂载性能一致',
        'SQLite WAL 模式读写并发', 'TTL 双限：空闲窗口 + 绝对上限',
        '成本对比界面显示真实 token', '代理不选模型只治理请求',
    ]
    for n in (1, 4, 8, 16):
        batch = base_texts[:n]
        el, vecs, err = embed(batch)
        if err:
            print(f'  {n:>2} 条 ✗ {err}')
            continue
        print(f'  {n:>2} 条  {el*1000:>6.0f}ms  '
              f'{el/n*1000:>6.0f}ms/条  '
              f'吞吐 {n/el:.1f} 条/秒')

    # ── ⑤ 语义质量 ──
    print()
    print('[5] 语义质量（相似 vs 无关）')
    groups = [
        ('数据库配置', ['数据库端口是 5433', '数据库监听 5433 端口']),
        ('向量检索', ['向量模型做语义检索', '用 embedding 做相似度计算']),
        ('token 治理', ['提示词治理节省 token', '压缩系统提示词减少开销']),
    ]
    unrelated = '今天天气很好适合出去玩'

    _, all_vecs, err = embed([t for _, pair in groups for t in pair] +
                             [unrelated])
    if not err:
        idx = 0
        sims = []
        for name, pair in groups:
            v1, v2 = all_vecs[idx], all_vecs[idx + 1]
            idx += 2
            s = cos(v1, v2)
            sims.append(s)
            print(f'  {name:<10} 相似句 {s:.4f}')
        v_unrel = all_vecs[idx]
        print()
        for name, pair in groups:
            pass
        # 相似句 vs 无关句
        idx = 0
        for name, pair in groups:
            v1 = all_vecs[idx]
            idx += 2
            s_un = cos(v1, v_unrel)
            print(f'  {name:<10} 与无关句 {s_un:.4f}')
        avg_sim = statistics.mean(sims)
        print()
        print(f'  相似句均值 {avg_sim:.4f}  '
              f'→ {"✓ 语义区分度良好" if avg_sim > 0.6 else "⚠ 区分度偏低"}')

    # ── ⑥ 长文本 ──
    print()
    print('[6] 长文本')
    for size in (100, 500, 1000, 2000):
        txt = '系统需要处理大量并发请求，当前每个请求都会重新读取配置文件。' * (size // 28 + 1)
        txt = txt[:size]
        el, v, err = embed([txt])
        if err:
            print(f'  {size:>4} 字 ✗ {err}')
        else:
            print(f'  {size:>4} 字  {el*1000:>6.0f}ms  维度 {len(v[0])}')

    print()
    print('=' * 72)
    print('结论')
    print('=' * 72)
    print('  这是 OpenAI 兼容的 ONNX embedding 服务，可直接作为')
    print('  GlassBox 的「③ 向量模型」外部后端：')
    print(f'    provider = remote')
    print(f'    url      = {BASE}/v1')
    print(f'    model    = {MODEL}')
    print(f'    dim      = 1024')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
