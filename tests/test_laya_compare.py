#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""58181 vs 58182 重测对比（58182 已改为 MAX_LOADED=1）。

背景
====
  58181  cpu   三模型常驻（english/multilingual/typed-decisions）
  58182  原设  LAYA_MAX_LOADED=3 → 显存 OOM
         现设  LAYA_MAX_LOADED=1 → 只加载需要的模型

测试项
======
  ① 健康状态（device / loaded / fallbacks）
  ② 首次请求（模型加载开销）
  ③ 稳态延迟（同类型问题，10 次）
  ④ 多 question 单请求（8 问）
  ⑤ 模型切换开销（跨 checkpoint 请求）
  ⑥ 并发能力（8 并发）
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
    '58181(cpu-3模型)': 'http://10.168.3.123:58181',
    '58182(max1)': 'http://10.168.3.123:58182',
}
SK = 'sk-test'

QS = [
    '帮我改一下 py 项目的启动脚本',
    '查一下数据库里用户表的结构',
    '写一份 README 文档',
    '把这个应用窗口设置成无边框透明',
    '查询网关的 baseURL 配置',
    '逆向分析这个加密 APK',
    '编译这个 Rust 项目',
    '部署到 k8s 集群',
]

# 跨 checkpoint 类型的请求
# multilingual: 中文
# english: 纯英文
# typed-decisions: choice/score 类型
MULTI_Q = '帮我改一下 py 项目的启动脚本'
ENGLISH_Q = 'refactor the entry script'
CHOICE_SETUP = {
    'type': 'choice',
    'instructions': '这段话属于哪个领域？',
    'criteria': ['programming', 'documentation', 'devops'],
}


def post(base, payload, timeout=180):
    req = urllib.request.Request(
        base + '/v1/systemone',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Bearer ' + SK},
        method='POST')
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        return time.time() - t0, d, None
    except urllib.error.HTTPError as e:
        return time.time() - t0, None, f'HTTP {e.code}'
    except Exception as e:
        return time.time() - t0, None, f'{type(e).__name__}: {str(e)[:70]}'


def get_health(base):
    try:
        with urllib.request.urlopen(base + '/health', timeout=20) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))
    except Exception:
        return None


def noul_payload(text):
    return {'state': 'default',
            'questions': {'q1': {'type': 'noul', 'instructions': text}}}


def main():
    print('=' * 74)
    print('58181 vs 58182 重测（58182 MAX_LOADED=1）')
    print('=' * 74)

    # ── ① 健康状态 ──
    print()
    print('[1] 健康状态')
    for name, base in NODES.items():
        h = get_health(base)
        if not h:
            print(f'  {name:<18} ✗ 无响应')
            continue
        loaded = h.get('loaded') or []
        print(f'  {name:<18} device={h.get("device"):<6} '
              f'loaded={len(loaded)} [{",".join(loaded)}]')

    # ── ② 首次请求（触发加载）──
    print()
    print('[2] 首次请求（含模型加载开销）')
    first = {}
    for name, base in NODES.items():
        el, d, err = post(base, noul_payload(MULTI_Q))
        first[name] = el
        if err:
            print(f'  {name:<18} ✗ {err}')
        else:
            v = (d.get('answers') or {}).get('q1', {}).get('noul')
            print(f'  {name:<18} {el*1000:>7.0f}ms  noul={v:.4f}')

    # ── ③ 稳态延迟（10 次同类型）──
    print()
    print('[3] 稳态延迟（同类型问题 10 次）')
    stable = {}
    for name, base in NODES.items():
        times = []
        fails = 0
        for i in range(10):
            el, d, err = post(base, noul_payload(f'{MULTI_Q}（第{i+1}次）'))
            if err:
                fails += 1
            else:
                times.append(el)
        if times:
            stable[name] = times
            print(f'  {name:<18} 中位 {statistics.median(times)*1000:>6.0f}ms  '
                  f'最快 {min(times)*1000:>6.0f}ms  '
                  f'最慢 {max(times)*1000:>6.0f}ms  '
                  f'σ={statistics.stdev(times)*1000:.0f}ms  '
                  f'成功 {len(times)}/10')
        else:
            print(f'  {name:<18} ✗ 全部失败')

    # ── ④ 多 question 单请求 ──
    print()
    print('[4] 单请求 8 个 question')
    multi = {}
    for name, base in NODES.items():
        qs = {f'q{i}': {'type': 'noul', 'instructions': t}
              for i, t in enumerate(QS, 1)}
        el, d, err = post(base, {'state': 'default', 'questions': qs})
        if err:
            print(f'  {name:<18} ✗ {err}')
        else:
            n = len((d.get('answers') or {}))
            multi[name] = el
            print(f'  {name:<18} {el*1000:>6.0f}ms  '
                  f'{n} 个答案  平均 {el/n*1000:.0f}ms/问')

    # ── ⑤ 模型切换开销 ──
    print()
    print('[5] 模型切换开销（multilingual → english → typed-decisions）')
    for name, base in NODES.items():
        seq = []

        # multilingual（中文）
        el, d, err = post(base, noul_payload(MULTI_Q))
        seq.append(('multilingual', el, err))

        # english（纯英文）
        el, d, err = post(base, noul_payload(ENGLISH_Q))
        seq.append(('english', el, err))

        # typed-decisions（choice）
        el, d, err = post(base, {
            'state': 'default',
            'questions': {'q1': CHOICE_SETUP}})
        seq.append(('typed-decisions', el, err))

        print(f'  {name}:')
        for label, el, err in seq:
            if err:
                print(f'    {label:<18} ✗ {err}')
            else:
                print(f'    {label:<18} {el*1000:>7.0f}ms')

    # ── ⑥ 并发 8 ──
    print()
    print('[6] 并发 8 个请求')
    conc = {}
    for name, base in NODES.items():
        results = []

        def worker(q):
            el, d, err = post(base, noul_payload(q))
            results.append((el, err))

        t0 = time.time()
        th = [threading.Thread(target=worker, args=(q,)) for q in QS]
        for t in th:
            t.start()
        for t in th:
            t.join()
        total = time.time() - t0
        ok = [e for e, err in results if not err]
        conc[name] = total
        if ok:
            print(f'  {name:<18} 总 {total*1000:>6.0f}ms  '
                  f'成功 {len(ok)}/8  单个中位 '
                  f'{statistics.median(ok)*1000:.0f}ms')
        else:
            print(f'  {name:<18} ✗ 全部失败')

    # ── 结论 ──
    print()
    print('=' * 74)
    print('结论')
    print('=' * 74)

    k1, k2 = list(NODES.keys())
    if k1 in stable and k2 in stable:
        m1 = statistics.median(stable[k1])
        m2 = statistics.median(stable[k2])
        print(f'  稳态延迟: 58181 {m1*1000:.0f}ms  vs  58182 {m2*1000:.0f}ms')
        if m2 < m1 * 0.95:
            print(f'  → 58182 快 {(1-m2/m1)*100:.0f}%，有收益')
        elif m2 > m1 * 1.05:
            print(f'  → 58182 慢 {(m2/m1-1)*100:.0f}%，无收益')
        else:
            print(f'  → 两者接近（差 {abs(m2-m1)/m1*100:.0f}%），收益不明显')

    if k1 in multi and k2 in multi:
        print(f'  单请求8问: 58181 {multi[k1]*1000:.0f}ms  vs  '
              f'58182 {multi[k2]*1000:.0f}ms')
    if k1 in conc and k2 in conc:
        print(f'  并发8个  : 58181 {conc[k1]*1000:.0f}ms  vs  '
              f'58182 {conc[k2]*1000:.0f}ms')

    # device 检查
    print()
    h2 = get_health(NODES[k2])
    if h2:
        dev = h2.get('device')
        loaded = h2.get('loaded') or []
        print(f'  58182 当前: device={dev}, loaded={len(loaded)} 个 {loaded}')
        if dev != 'cuda':
            print(f'  ⚠ GPU 未生效（device={dev}），58182 仍跑 CPU')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
