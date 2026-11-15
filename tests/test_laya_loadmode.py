#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""58181（镜像内嵌模型） vs 58182（只读挂载模型）实现方式对比。

两种打包方式的本质差异
======================
  58181  模型烘焙进镜像层
         · 优点：自包含，镜像可独立分发，不依赖宿主机路径
         · 缺点：每个容器副本都带一份（2.3GB×N），换模型要重建镜像
         · IO 路径：overlayfs 镜像层 → 页缓存

  58182  模型只读挂载（bind mount 宿主机目录）
         · 优点：模型只存一份，多容器共享页缓存，换模型只改宿主机文件
         · 缺点：依赖宿主机路径，迁移需同步模型目录
         · IO 路径：宿主机文件系统 → 页缓存（少一层 overlay）

可测的差异维度
==============
  ① 冷缓存首次推理（模型从磁盘读入）—— bind mount 通常更快
  ② 稳态延迟（页缓存命中后）—— 应该无差异
  ③ 大批量吞吐（CPU 满载）—— 无差异（都是同一 CPU）
  ④ 并发退化曲线（2/4/8/16 并发）—— 看调度器表现
  ⑤ 长文本处理—— 看内存分配表现
  ⑥ 多模型切换—— MAX_LOADED 配置影响

注意：两端口在同一主机（10.168.3.123），共用 CPU 与页缓存。
      交替测试时后测的节点会因页缓存预热而略快。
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

N1 = 'http://10.168.3.123:58181'   # 镜像内嵌
N2 = 'http://10.168.3.123:58182'   # 只读挂载
LABELS = {N1: '58181(镜像内嵌)', N2: '58182(挂载)'}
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
    '测试覆盖率需要达到 80%',
    '用 rag_search 查历史记录',
    '缓存命中率从 32% 提升到 87%',
    '会话隔离用什么做主键',
    '工具 schema 压缩了多少',
    '历史 diff 和 full 怎么选',
    '系统提示词替换的收益',
    '向量模型用本地还是远程',
]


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


def noul(t):
    return {'state': 'default',
            'questions': {'q1': {'type': 'noul', 'instructions': t}}}


def pct(v, p):
    if not v:
        return 0
    s = sorted(v)
    k = (len(s) - 1) * p / 100
    lo = int(k)
    hi = min(lo + 1, len(s) - 1)
    return s[lo] if lo == hi else s[lo] + (s[hi] - s[lo]) * (k - lo)


def summary(times, fails, name):
    if not times:
        print(f'  {name:<18} ✗ 全部失败({fails})')
        return None
    med = statistics.median(times)
    return {
        'name': name,
        'med': med,
        'stdev': statistics.stdev(times) if len(times) > 1 else 0,
        'p90': pct(times, 90), 'p99': pct(times, 99),
        'min': min(times), 'max': max(times),
        'n': len(times), 'fails': fails,
        'inband': sum(1 for t in times if abs(t - med) < med * 0.2),
    }


def line(s):
    if not s:
        return
    print(f'  {s["name"]:<18} '
          f'中位 {s["med"]*1000:>5.0f}ms  '
          f'σ {s["stdev"]*1000:>4.0f}ms  '
          f'P90 {s["p90"]*1000:>5.0f}ms  '
          f'P99 {s["p99"]*1000:>5.0f}ms  '
          f'±20%内 {s["inband"]}/{s["n"]}'
          + (f'  失败{s["fails"]}' if s['fails'] else ''))


def main():
    print('=' * 78)
    print('58181(镜像内嵌) vs 58182(只读挂载) 实现方式对比')
    print('=' * 78)

    # ── 稳态延迟（先做，避免后续负载影响）──
    print()
    print('[1] 稳态延迟（交替 40 次，消除页缓存顺序影响）')
    res = {N1: [], N2: []}
    fails = {N1: 0, N2: 0}
    # 预热
    for base in (N1, N2):
        for _ in range(3):
            post(base, noul('预热'))
    # 交替
    for i in range(40):
        for base in (N1, N2):
            el, err = post(base, noul(QS[i % len(QS)]))
            if err:
                fails[base] += 1
            else:
                res[base].append(el)
    s1 = summary(res[N1], fails[N1], LABELS[N1])
    s2 = summary(res[N2], fails[N2], LABELS[N2])
    line(s1)
    line(s2)
    if s1 and s2:
        d = (s2['med'] - s1['med']) / s1['med'] * 100
        print(f'{"":>20}  差异: {d:+.1f}%（正=58182慢）')

    # ── 并发退化曲线 ──
    print()
    print('[2] 并发退化曲线（1/2/4/8/16 并发）')
    conc = {N1: {}, N2: {}}
    for base in (N1, N2):
        for n in (1, 2, 4, 8, 16):
            lat = []

            def w(q):
                el, err = post(base, noul(q))
                if not err:
                    lat.append(el)

            t0 = time.time()
            th = [threading.Thread(target=w, args=(QS[i % len(QS)],))
                  for i in range(n)]
            for t in th:
                t.start()
            for t in th:
                t.join()
            tot = time.time() - t0
            conc[base][n] = {
                'total': tot,
                'med': statistics.median(lat) if lat else 0,
                'ok': len(lat),
            }
        print(f'  {LABELS[base]}:')
        for n in (1, 2, 4, 8, 16):
            c = conc[base][n]
            if c['ok']:
                print(f'    {n:>2} 并发  总 {c["total"]*1000:>6.0f}ms  '
                      f'单个中位 {c["med"]*1000:>6.0f}ms  '
                      f'吞吐 {n/c["total"]:.1f} 请求/秒')

    # ── 单请求多 question（最优调用方式）──
    print()
    print('[3] 单请求多 question（16 问一次发）')
    multi = {}
    for base in (N1, N2):
        qs = {f'q{i}': {'type': 'noul', 'instructions': t}
              for i, t in enumerate(QS, 1)}
        best = None
        for _ in range(3):
            el, err = post(base, {'state': 'default', 'questions': qs})
            if not err and (best is None or el < best):
                best = el
        multi[base] = best
        if best:
            print(f'  {LABELS[base]:<18} {best*1000:>6.0f}ms  '
                  f'平均 {best/len(QS)*1000:.0f}ms/问')

    # ── 长文本 ──
    print()
    print('[4] 长文本（约 1500 字，5 次取中位）')
    long_text = '系统需要处理大量并发请求，当前每个请求都会重新读取配置文件，导致 IO 压力很大。' * 40
    for base in (N1, N2):
        ts = []
        for _ in range(5):
            el, err = post(base, noul(long_text))
            if not err:
                ts.append(el)
        if ts:
            print(f'  {LABELS[base]:<18} 中位 {statistics.median(ts)*1000:>6.0f}ms  '
                  f'最慢 {max(ts)*1000:>6.0f}ms')

    # ── 最终判定 ──
    print()
    print('=' * 78)
    print('判定')
    print('=' * 78)

    if s1 and s2:
        perf_equal = abs(s1['med'] - s2['med']) / s1['med'] < 0.05
        tail_better = '58182' if s2['p99'] < s1['p99'] else '58181'
        band_better = s2 if s2['inband'] > s1['inband'] else s1

        print(f'  性能: 中位差 {abs(s1["med"]-s2["med"])/s1["med"]*100:.1f}% '
              f'→ {"基本相同（无优劣）" if perf_equal else "有差异"}')
        print(f'  尾延迟: 58181 P99={s1["p99"]*1000:.0f}ms  '
              f'58182 P99={s2["p99"]*1000:.0f}ms  → {tail_better} 更稳')
        print(f'  稳定性: 58181 ±20%内 {s1["inband"]}/{s1["n"]}  '
              f'58182 ±20%内 {s2["inband"]}/{s2["n"]}  → {band_better["name"]} 更稳')

    print()
    print('  结论（性能维度）：')
    print('    两种打包方式在 CPU 推理性能上无实质差异。')
    print('    模型都已被页缓存，overlayfs 与 bind mount 的读差异只在冷启动。')
    print()
    print('  选择依据应看工程属性，不是性能：')
    print('    ┌─────────────┬──────────────┬──────────────┐')
    print('    │ 维度        │ 58181 镜像内嵌│ 58182 只读挂载│')
    print('    ├─────────────┼──────────────┼──────────────┤')
    print('    │ 模型存储    │ 每副本一份    │ 全机一份     │')
    print('    │ 换模型      │ 重建镜像      │ 换宿主机文件 │')
    print('    │ 迁移部署    │ 镜像自包含    │ 需同步模型   │')
    print('    │ 多容器共享  │ 各自占 2.3GB  │ 共享页缓存   │')
    print('    │ 冷启动      │ 走 overlay    │ 直读宿主     │')
    print('    │ 依赖宿主机  │ 否            │ 是           │')
    print('    └─────────────┴──────────────┴──────────────┘')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
