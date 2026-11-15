#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""laya batch 端点测速对比。

batch 协议
==========
  POST /v1/systemone/batch
  {
    "states": ["default", "default", ...],   # 非空列表，每项一个独立 state
    "questions": {
      "q1": {"type":"noul","instructions":"..."},
      ...
    }
  }

  响应 {"results": [ {answers:{...}, usage:{...}}, ... ]}
  results 长度 = len(states)，每个 state 独立跑一遍全部 questions。

  用途：同一批问题用不同 state 并行推理（如多套提示词对比）。

对比维度
========
  ① 单请求多 question    一次 HTTP，内部串行处理多个问题
  ② batch 多 state       一次 HTTP，多个 state 并行
  ③ 多次单请求           串行发 N 个 HTTP
  ④ 并发单请求           并行发 N 个 HTTP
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

BASE = 'http://10.168.3.123:58182'
SK = 'sk-test'

QUESTIONS = {
    'q1': {'type': 'noul', 'instructions': '帮我改一下 py 项目的启动脚本'},
    'q2': {'type': 'noul', 'instructions': '查一下数据库里用户表的结构'},
    'q3': {'type': 'noul', 'instructions': '写一份 README 文档'},
    'q4': {'type': 'noul', 'instructions': '把这个应用窗口设置成无边框透明'},
    'q5': {'type': 'noul', 'instructions': '查询网关的 baseURL 配置'},
    'q6': {'type': 'noul', 'instructions': '逆向分析这个加密 APK'},
    'q7': {'type': 'noul', 'instructions': '编译这个 Rust 项目'},
    'q8': {'type': 'noul', 'instructions': '部署到 k8s 集群'},
}


def post(ep, payload, timeout=120):
    req = urllib.request.Request(
        BASE + ep,
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Bearer ' + SK},
        method='POST')
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return time.time() - t0, json.loads(r.read().decode('utf-8')), None
    except urllib.error.HTTPError as e:
        return time.time() - t0, None, f'HTTP {e.code}'
    except Exception as e:
        return time.time() - t0, None, f'{type(e).__name__}: {str(e)[:80]}'


def main():
    print('=' * 70)
    print(f'laya batch 端点测速  {BASE}')
    print('=' * 70)

    # 预热
    el, d, err = post('/v1/systemone', {
        'state': 'default',
        'questions': {'q1': {'type': 'noul', 'instructions': '预热'}},
    })
    print(f'预热: {el*1000:.0f}ms' + (f' ERR {err}' if err else ''))
    print()

    # ① 单请求多 question
    print(f'[1] 单请求 /v1/systemone（{len(QUESTIONS)} 个 question，内部串行）')
    el, d, err = post('/v1/systemone', {
        'state': 'default', 'questions': QUESTIONS})
    if err:
        print(f'  ✗ {err}')
        single_multi = 0
    else:
        single_multi = el
        ans = d.get('answers') or {}
        tok = (d.get('usage') or {}).get('input_tokens')
        print(f'  {el*1000:.0f}ms  返回 {len(ans)} 个答案  tokens={tok}')
        print(f'  平均每个: {el/len(QUESTIONS)*1000:.0f}ms')
    print()

    # ② batch 多 state
    print('[2] batch /v1/systemone/batch（多 state 并行）')
    for n in (2, 4, 8):
        states = ['default'] * n
        el, d, err = post('/v1/systemone/batch', {
            'states': states, 'questions': QUESTIONS})
        if err:
            print(f'  state={n:<2} ✗ {err}')
            continue
        res = d.get('results') or []
        # 校验每个 state 都返回完整答案
        ok_cnt = sum(1 for r in res if len(r.get('answers') or {}) == len(QUESTIONS))
        print(f'  state={n:<2} {el*1000:>6.0f}ms  '
              f'results={len(res)} 完整={ok_cnt}/{len(res)}  '
              f'等效吞吐 {n*len(QUESTIONS)/el:.0f} 问/秒')
    print()

    # ③ 串行单请求
    print('[3] 串行单请求（8 次 HTTP）')
    times = []
    for qid, q in QUESTIONS.items():
        el, d, err = post('/v1/systemone',
                          {'state': 'default', 'questions': {qid: q}})
        if not err:
            times.append(el)
    if times:
        tot = sum(times)
        print(f'  总 {tot*1000:.0f}ms  单个中位 {statistics.median(times)*1000:.0f}ms')
        print(f'  平均每个: {statistics.mean(times)*1000:.0f}ms')
    print()

    # ④ 并发单请求
    print('[4] 并发单请求（8 个 HTTP 同时）')
    results = []

    def worker(qid, q):
        el, d, err = post('/v1/systemone',
                          {'state': 'default', 'questions': {qid: q}})
        results.append((el, err))

    t0 = time.time()
    th = [threading.Thread(target=worker, args=it) for it in QUESTIONS.items()]
    for t in th:
        t.start()
    for t in th:
        t.join()
    total = time.time() - t0
    ok = [e for e, err in results if not err]
    print(f'  总 {total*1000:.0f}ms  成功 {len(ok)}/{len(QUESTIONS)}')
    if ok:
        print(f'  单个中位 {statistics.median(ok)*1000:.0f}ms  '
              f'最慢 {max(ok)*1000:.0f}ms')
    print()

    # 结论
    print('=' * 70)
    print('对比结论')
    print('=' * 70)
    if single_multi:
        print(f'  单请求多问（{len(QUESTIONS)}问）: {single_multi*1000:.0f}ms'
              f'  → 平均 {single_multi/len(QUESTIONS)*1000:.0f}ms/问')
    if times:
        print(f'  串行单请求（8 次）      : {sum(times)*1000:.0f}ms'
              f'  → 平均 {statistics.mean(times)*1000:.0f}ms/问')
    if ok:
        print(f'  并发单请求（8 并发）    : {total*1000:.0f}ms'
              f'  → 平均 {total/len(ok)*1000:.0f}ms/问')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
