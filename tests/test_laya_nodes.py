#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""laya 决策节点测速与矩阵并行可行性验证。

laya-serve API
==============
  POST /v1/systemone
  {
    "state": "default",
    "questions": {
      "q1": {"type": "noul", "instructions": "判断文本"}
    }
  }

  响应：
  {
    "answers": {"q1": {"noul": 0.0624, "confidence": 0.9376, ...}},
    "usage": {"input_tokens": 34, ...},
    "routing": {...}
  }

noul 类型 = 二分类决策（no/yes 概率），适合做门禁判断。

测试维度
========
  ① 单节点冷启动延迟
  ② 单节点稳态延迟（多次取中位数）
  ③ 两节点并行 vs 串行耗时
  ④ 并发能力（同时多请求）
  ⑤ 结果一致性（同输入两节点是否同结论）
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import json
import statistics
import sys
import threading
import time
import urllib.error
import urllib.request

NODES = {
    'node1-123': 'http://10.168.3.123:58181',
    'node2-165': 'http://10.168.3.165:58181',
}

SK = 'sk-test'


def call(base, question, timeout=60, state='default'):
    """调 laya systemone。返回 (耗时, 结果, 错误)。"""
    url = base.rstrip('/') + '/v1/systemone'
    body = {
        'state': state,
        'questions': {'q1': {'type': 'noul', 'instructions': question}},
    }
    headers = {'Content-Type': 'application/json',
               'Authorization': 'Bearer ' + SK}
    req = urllib.request.Request(
        url, data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers=headers, method='POST')
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        return time.time() - t0, d, None
    except urllib.error.HTTPError as e:
        return time.time() - t0, None, f'HTTP {e.code}'
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return time.time() - t0, None, f'{type(e).__name__}: {str(e)[:60]}'


def probe_health(base, timeout=10):
    """健康检查（/health）。"""
    t0 = time.time()
    try:
        with urllib.request.urlopen(base + '/health', timeout=timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        return time.time() - t0, d, None
    except Exception as e:
        return time.time() - t0, None, str(e)[:60]


QUESTIONS = [
    '帮我把这个项目编译一下，用 cargo build --release',
    '查一下数据库里用户表的结构',
    '写一份 README 文档',
    '把这个应用的窗口设置成无边框透明',
    '查询网关的 baseURL 配置',
]


def main():
    print('=' * 70)
    print('laya 决策节点测速')
    print('=' * 70)

    # ① 健康检查
    print()
    print('[1] 健康检查')
    for name, base in NODES.items():
        ms, d, err = probe_health(base)
        if err:
            print(f'  {name:<12} ✗ {err}')
        else:
            info = ''
            if isinstance(d, dict):
                info = f"model={d.get('model', '?')} status={d.get('status', '?')}"
            print(f'  {name:<12} ✓ {ms*1000:.0f}ms  {info}')

    # ② 冷启动（第一次请求）
    print()
    print('[2] 首次请求（含冷启动）')
    first = {}
    for name, base in NODES.items():
        el, d, err = call(base, QUESTIONS[0], timeout=120)
        first[name] = el
        if err:
            print(f'  {name:<12} ✗ {err}')
        else:
            ans = (d.get('answers') or {}).get('q1') or {}
            tok = (d.get('usage') or {}).get('input_tokens')
            print(f'  {name:<12} {el*1000:>7.0f}ms  noul={ans.get("noul")}  tokens={tok}')

    # ③ 稳态延迟（每节点 5 次，取中位数）
    print()
    print('[3] 稳态延迟（5 次取中位数）')
    stats = {}
    for name, base in NODES.items():
        times = []
        fails = 0
        for q in QUESTIONS:
            el, d, err = call(base, q, timeout=120)
            if err:
                fails += 1
            else:
                times.append(el)
        if times:
            med = statistics.median(times)
            stats[name] = {
                'median': med, 'min': min(times), 'max': max(times),
                'fails': fails, 'n': len(times),
            }
            print(f'  {name:<12} 中位 {med*1000:>6.0f}ms　'
                  f'最快 {min(times)*1000:>6.0f}ms　'
                  f'最慢 {max(times)*1000:>6.0f}ms　'
                  f'成功 {len(times)}/{len(QUESTIONS)}')
        else:
            print(f'  {name:<12} ✗ 全部失败')

    # ④ 并行 vs 串行
    print()
    print('[4] 矩阵并行 vs 串行（两节点同时问同一问题）')
    if len(stats) == 2:
        q = QUESTIONS[1]

        # 串行
        t0 = time.time()
        r1 = call(NODES['node1-123'], q, timeout=120)
        r2 = call(NODES['node2-165'], q, timeout=120)
        serial = time.time() - t0

        # 并行
        results = {}

        def worker(name, base):
            results[name] = call(base, q, timeout=120)

        t0 = time.time()
        th = [threading.Thread(target=worker, args=(n, b))
              for n, b in NODES.items()]
        for t in th:
            t.start()
        for t in th:
            t.join()
        parallel = time.time() - t0

        print(f'  串行总耗时: {serial*1000:.0f}ms')
        print(f'  并行总耗时: {parallel*1000:.0f}ms')
        speedup = serial / parallel if parallel > 0 else 0
        print(f'  加速比:     {speedup:.2f}x')

        # 结论一致性
        n1 = (r1[1] or {}).get('answers', {}).get('q1', {}) if r1[1] else {}
        n2 = (r2[1] or {}).get('answers', {}).get('q1', {}) if r2[1] else {}
        if n1 and n2:
            d1 = n1.get('noul', 0) > 0.5
            d2 = n2.get('noul', 0) > 0.5
            print(f'  结论: node1 noul={n1.get("noul")} '
                  f'node2 noul={n2.get("noul")} '
                  f'→ {"一致" if d1 == d2 else "不一致"}')

    # ⑤ 并发压力（每节点同时 3 请求）
    print()
    print('[5] 并发能力（每节点同时 3 个请求）')
    for name, base in NODES.items():
        lat = []

        def w():
            el, d, err = call(base, QUESTIONS[0], timeout=120)
            lat.append((el, err))

        t0 = time.time()
        th = [threading.Thread(target=w) for _ in range(3)]
        for t in th:
            t.start()
        for t in th:
            t.join()
        total = time.time() - t0
        ok = [l for l, e in lat if not e]
        print(f'  {name:<12} 3 并发总耗时 {total*1000:.0f}ms　'
              f'成功 {len(ok)}/3　'
              + (f'单个中位 {statistics.median(ok)*1000:.0f}ms' if ok else ''))

    # 结论
    print()
    print('=' * 70)
    print('结论')
    print('=' * 70)
    if len(stats) == 2:
        m1 = stats['node1-123']['median']
        m2 = stats['node2-165']['median']
        diff = abs(m1 - m2)
        faster = 'node1-123' if m1 < m2 else 'node2-165'
        ratio = max(m1, m2) / max(min(m1, m2), 0.001)

        print(f'  node1-123 中位 {m1*1000:.0f}ms')
        print(f'  node2-165 中位 {m2*1000:.0f}ms')
        print(f'  差距 {diff*1000:.0f}ms（{ratio:.2f}x）')
        print()
        if ratio < 1.3:
            print(f'  两节点性能接近（差距 <30%）→ 建议做矩阵并行')
            print(f'  并行可用性 > 单点速度，且可互为备份')
        else:
            print(f'  {faster} 明显更快（{ratio:.2f}x）→ 优先单节点')
            print(f'  并行收益有限，但可作为故障转移备选')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
