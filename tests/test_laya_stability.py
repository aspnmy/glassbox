#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""58181 vs 58182 CPU 模式稳定性对比。

稳定性维度
==========
  ① 长时间连续请求（50 次）—— 看是否有渐进退化
  ② 多轮并发（8 并发 × 5 轮）—— 看抖动与偶发退化
  ③ 尾延迟（P90 / P95 / P99）—— 比中位数更能反映"最差体验"
  ④ 失败率
  ⑤ 长文本压力（1000 字）—— 看内存/缓存压力
  ⑥ 混合负载（noul + choice + score）—— 看模型切换稳定性

判定稳定性的关键指标
====================
  · 标准差 σ：越小越稳
  · P99 延迟：最差情况
  · 偶发尖峰：是否有 >3σ 的异常值
  · 多轮一致性：并发各轮耗时是否接近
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
    '58181': 'http://10.168.3.123:58181',
    '58182': 'http://10.168.3.123:58182',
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

LONG_TEXT = ('请分析下面这段代码的问题并给出优化建议。' +
             '系统需要处理大量并发请求，当前每个请求都会重新读取配置文件，'
             '导致 IO 压力很大。建议引入本地缓存并设置合理的过期策略。' * 15)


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
            json.loads(r.read().decode('utf-8', 'replace'))
        return time.time() - t0, None
    except urllib.error.HTTPError as e:
        return time.time() - t0, f'HTTP {e.code}'
    except Exception as e:
        return time.time() - t0, f'{type(e).__name__}'


def noul(text):
    return {'state': 'default',
            'questions': {'q1': {'type': 'noul', 'instructions': text}}}


def pct(values, p):
    """计算百分位。"""
    if not values:
        return 0
    s = sorted(values)
    k = (len(s) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    if lo == hi:
        return s[lo]
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def analyze(times, fails, label, indent='  '):
    """输出统计行。"""
    if not times:
        print(f'{indent}{label:<22} ✗ 全部失败（{fails}）')
        return None
    med = statistics.median(times)
    st = statistics.stdev(times) if len(times) > 1 else 0
    # 尖峰判定：超过中位数 3 倍算异常
    spikes = [t for t in times if t > med * 3]
    print(f'{indent}{label:<22} '
          f'中位 {med*1000:>6.0f}ms  '
          f'σ {st*1000:>5.0f}ms  '
          f'P90 {pct(times,90)*1000:>6.0f}ms  '
          f'P99 {pct(times,99)*1000:>6.0f}ms  '
          f'最慢 {max(times)*1000:>6.0f}ms  '
          f'尖峰 {len(spikes)}'
          + (f'  失败 {fails}' if fails else ''))
    return {'med': med, 'stdev': st, 'p90': pct(times, 90),
            'p99': pct(times, 99), 'max': max(times),
            'spikes': len(spikes), 'fails': fails, 'n': len(times)}


def main():
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 50

    print('=' * 78)
    print(f'58181 vs 58182 CPU 模式稳定性对比（连续 {rounds} 次）')
    print('=' * 78)

    # 健康状态
    print()
    print('[0] 初始状态')
    for name, base in NODES.items():
        try:
            with urllib.request.urlopen(base + '/health', timeout=15) as r:
                h = json.loads(r.read().decode('utf-8', 'replace'))
            print(f'  {name}  device={h.get("device")}  '
                  f'loaded={h.get("loaded")}  '
                  f'fallbacks={sum((v.get("count") or 0) for v in (h.get("cpu_fallbacks") or {}).values())}')
        except Exception as e:
            print(f'  {name}  ✗ {e}')

    # 预热
    print()
    print('[1] 预热（每节点 3 次）')
    for name, base in NODES.items():
        for _ in range(3):
            post(base, noul('预热请求'))
        print(f'  {name} 完成')

    # ── ② 连续请求 ──
    print()
    print(f'[2] 连续 {rounds} 次请求（同一问题）')
    seq_stats = {}
    for name, base in NODES.items():
        times, fails = [], 0
        seg_times = []      # 分 5 段看是否渐进退化
        seg = max(1, rounds // 5)
        cur_seg = []
        for i in range(rounds):
            el, err = post(base, noul('帮我改一下这个 py 项目的启动脚本'))
            if err:
                fails += 1
            else:
                times.append(el)
                cur_seg.append(el)
            if (i + 1) % seg == 0 and cur_seg:
                seg_times.append(statistics.median(cur_seg))
                cur_seg = []
        r = analyze(times, fails, name)
        seq_stats[name] = r
        if seg_times:
            print(f'{"":>22}  分段中位: '
                  + ' → '.join(f'{t*1000:.0f}ms' for t in seg_times))

    # ── ③ 多轮并发 ──
    print()
    print('[3] 8 并发 × 5 轮（看偶发退化）')
    conc_stats = {}
    for name, base in NODES.items():
        all_times = []
        round_totals = []
        fails = 0
        for rnd in range(5):
            results = []

            def worker(q):
                el, err = post(base, noul(q))
                results.append((el, err))

            t0 = time.time()
            th = [threading.Thread(target=worker, args=(q,)) for q in QS]
            for t in th:
                t.start()
            for t in th:
                t.join()
            tot = time.time() - t0
            round_totals.append(tot)
            for el, err in results:
                if err:
                    fails += 1
                else:
                    all_times.append(el)
        r = analyze(all_times, fails, name)
        conc_stats[name] = r
        print(f'{"":>22}  各轮总耗时: '
              + ' / '.join(f'{t*1000:.0f}ms' for t in round_totals))

    # ── ④ 长文本 ──
    print()
    print('[4] 长文本压力（约 1000 字，5 次）')
    long_stats = {}
    for name, base in NODES.items():
        times, fails = [], 0
        for _ in range(5):
            el, err = post(base, noul(LONG_TEXT))
            if err:
                fails += 1
            else:
                times.append(el)
        r = analyze(times, fails, name)
        long_stats[name] = r

    # ── ⑤ 混合负载 ──
    print()
    print('[5] 混合负载（noul + choice + score 交替 9 次）')
    mix_stats = {}
    for name, base in NODES.items():
        times, fails = [], 0
        for _ in range(3):
            # noul
            el, err = post(base, noul('帮我改 py 项目'))
            if not err:
                times.append(el)
            else:
                fails += 1
            # choice
            el, err = post(base, {'state': 'default', 'questions': {
                'q1': {'type': 'choice',
                       'instructions': '这段话属于哪个领域？',
                       'criteria': ['编程', '文档', '运维']}}})
            if not err:
                times.append(el)
            else:
                fails += 1
            # score
            el, err = post(base, {'state': 'default', 'questions': {
                'q1': {'type': 'score',
                       'instructions': '这个任务有多复杂？',
                       'criteria': ['简单', '中等', '复杂']}}})
            if not err:
                times.append(el)
            else:
                fails += 1
        r = analyze(times, fails, name)
        mix_stats[name] = r

    # ── 最终判定 ──
    print()
    print('=' * 78)
    print('稳定性评分')
    print('=' * 78)
    print(f'  {"维度":<20} {"58181":>14} {"58182":>14} {"更稳":>8}')
    print('  ' + '-' * 60)

    def cmp_row(label, s1, s2, key, lower_better=True):
        if not s1 or not s2:
            print(f'  {label:<20} {"-":>14} {"-":>14} {"-":>8}')
            return
        v1, v2 = s1[key], s2[key]
        if lower_better:
            better = '58181' if v1 < v2 else ('58182' if v2 < v1 else '相同')
        else:
            better = '58181' if v1 > v2 else ('58182' if v2 > v1 else '相同')
        unit = 'ms' if key != 'spikes' and key != 'fails' else ''
        f1 = f'{v1*1000:.0f}{unit}' if unit else f'{v1}'
        f2 = f'{v2*1000:.0f}{unit}' if unit else f'{v2}'
        print(f'  {label:<20} {f1:>14} {f2:>14} {better:>8}')

    k1, k2 = list(NODES.keys())
    cmp_row('连续 σ（抖动）', seq_stats.get(k1), seq_stats.get(k2), 'stdev')
    cmp_row('连续 P99', seq_stats.get(k1), seq_stats.get(k2), 'p99')
    cmp_row('连续尖峰数', seq_stats.get(k1), seq_stats.get(k2), 'spikes')
    cmp_row('并发 σ', conc_stats.get(k1), conc_stats.get(k2), 'stdev')
    cmp_row('并发 P99', conc_stats.get(k1), conc_stats.get(k2), 'p99')
    cmp_row('长文本 P99', long_stats.get(k1), long_stats.get(k2), 'p99')
    cmp_row('混合 P99', mix_stats.get(k1), mix_stats.get(k2), 'p99')
    cmp_row('失败数', seq_stats.get(k1), seq_stats.get(k2), 'fails')

    # 综合
    print()
    def score(s):
        if not s:
            return 999
        # 归一化评分：σ 与 P99 越小越好
        return s['stdev'] * 2 + s['p99'] + s['spikes'] * 0.1 + s['fails']

    total1 = sum(score(x) for x in (seq_stats.get(k1), conc_stats.get(k1),
                                    long_stats.get(k1), mix_stats.get(k1)))
    total2 = sum(score(x) for x in (seq_stats.get(k2), conc_stats.get(k2),
                                    long_stats.get(k2), mix_stats.get(k2)))
    print(f'  综合评分（越低越稳）: 58181={total1:.2f}  58182={total2:.2f}')
    if total1 < total2 * 0.95:
        print(f'  → 58181 更稳定（优 {(1-total1/total2)*100:.0f}%）')
    elif total2 < total1 * 0.95:
        print(f'  → 58182 更稳定（优 {(1-total2/total1)*100:.0f}%）')
    else:
        print(f'  → 两者稳定性接近（差 {abs(total1-total2)/max(total1,total2)*100:.0f}%）')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
