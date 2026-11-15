#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""四象限测试：历史模式 × 工具模式 对正确率的影响。

问题
====
之前 30 例测试发现：diff 压缩历史会导致 3/30 答错（关键数字被摘要吃掉）。

假设：**历史用 full 保留原文，工具用 diff 压缩 schema**
      → 不丢历史事实，同时省工具 token
      → 正确率应恢复，token 仍省

四象限
======
  ┌─────────────┬─────────────┬─────────────┐
  │             │ 工具 full   │ 工具 diff   │
  ├─────────────┼─────────────┼─────────────┤
  │ 历史 full   │ ① 基准      │ ② 待验证★   │
  │ 历史 diff   │ ③ 纯历史diff│ ④ 双 diff   │
  └─────────────┴─────────────┴─────────────┘

工具 diff 的含义
================
  · schema 压缩：parameters.properties 只留字段名（去掉嵌套定义）
  · description 截断：首句 ≤180 字
  · 这正是端侧微型网关做的「关联工具级缩水」

用法
====
  python test-quadrant.py --limit 10
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, HERE)

from core import config as CFG  # noqa: E402
from importlib.util import spec_from_file_location, module_from_spec  # noqa: E402

spec = spec_from_file_location('tc', os.path.join(HERE, 'test-correctness.py'))
tc = module_from_spec(spec)
spec.loader.exec_module(tc)

THEMES = tc.THEMES
build_history = tc.build_history
call_model = tc.call_model
judge = tc.judge
units = tc.units
norm_hash = tc.norm_hash

KEEP_RECENT = 6
TOOL_FILE = os.path.join(SKILL, 'tools-full.json')


# ── 工具处理 ─────────────────────────────────────────────
def load_tools():
    """加载真实工具清单（OpenAI 格式）。"""
    if not os.path.exists(TOOL_FILE):
        return []
    raw = json.load(io.open(TOOL_FILE, encoding='utf-8'))
    return [{'type': 'function', 'function': t} for t in raw['tools']]


def first_sentence(desc, maxlen=180):
    if not desc:
        return ''
    parts = re.split(r'(?<=[。！？.!?])\s|\n', str(desc).strip(), maxsplit=1)
    s = (parts[0] if parts else '').strip()
    return s if len(s) <= maxlen else s[:maxlen] + '…'


def tools_full(tools):
    """工具原样。"""
    return tools


def tools_diff(tools, max_desc=180):
    """工具 diff：schema 压成字段名 + 描述截断。"""
    out = []
    for t in tools:
        fn = t.get('function') if isinstance(t.get('function'), dict) else t
        params = fn.get('parameters') or {}
        props = params.get('properties') or {}
        req = set(params.get('required') or [])
        new_fn = {
            'name': fn.get('name', ''),
            'description': first_sentence(fn.get('description'), max_desc),
        }
        if props:
            # 保留原始类型（read 工具 offset/limit 是 number，不能一律 string）
            slim = {}
            for k, v in props.items():
                pt = v.get('type') if isinstance(v, dict) else 'string'
                slim[k] = {'type': pt or 'string'}
            new_fn['parameters'] = {
                'type': 'object',
                'properties': slim,
                'required': [k for k in slim if k in req],
            }
        out.append({'type': 'function', 'function': new_fn})
    return out


# ── 历史处理 ─────────────────────────────────────────────
def hist_full(msgs):
    return msgs


def hist_diff(msgs, keep=KEEP_RECENT):
    """B 策略：user 全留 + assistant 压 40 字。"""
    if len(msgs) <= keep + 2:
        return msgs
    old, recent = msgs[:-keep], msgs[-keep:]
    sysm = [m for m in old if m.get('role') == 'system']
    users = [m for m in old if m.get('role') == 'user']
    asst = [m for m in old if m.get('role') == 'assistant']
    lines = []
    for m in asst:
        c = str(m.get('content') or '').replace('\n', ' ')
        if c:
            lines.append(f'{norm_hash(c)[:8]} {c[:40]}')
    out = list(sysm) + list(users)
    if lines:
        out.append({'role': 'system',
                    'content': '早期助手回复索引:\n' + '\n'.join(lines)})
    return out + recent


QUADRANTS = [
    ('① 历史full/工具full', hist_full, tools_full),
    ('② 历史full/工具diff', hist_full, tools_diff),
    ('③ 历史diff/工具full', hist_diff, tools_full),
    ('④ 历史diff/工具diff', hist_diff, tools_diff),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=10)
    ap.add_argument('--filler', type=int, default=20)
    ap.add_argument('--tools-limit', type=int, default=40,
                    help='用多少个真实工具（全 305 会太慢）')
    ap.add_argument('--out', default=os.path.join(HERE, 'quadrant-result.json'))
    a = ap.parse_args()

    cfg = CFG.load()
    wk = cfg['working']
    model = wk['model']
    endpoint = wk['url']
    sk = wk.get('sk') or ''

    all_tools = load_tools()[:a.tools_limit]
    if not all_tools:
        print('!! 没有工具清单，将不测工具维度')
    themes = THEMES[:a.limit] if a.limit else THEMES

    print('=' * 80)
    print(f'四象限测试 —— {len(themes)} 主题 × 4 组合')
    print('=' * 80)
    print(f'工作模型 : {model}')
    print(f'历史长度 : {a.filler} 轮填充')
    print(f'工具数   : {len(all_tools)}')
    print()

    stats = {n: {'ok': 0, 'tok': 0} for n, _h, _t in QUADRANTS}
    results = []

    print(f'{"主题":<8} ' + ' '.join(f'{n.split()[0]:>13}' for n, _h, _t in QUADRANTS))
    print('-' * 80)

    for theme in themes:
        base = build_history(theme, theme[1], a.filler)
        row = {'theme': theme[0], 'cells': {}}
        cells = []

        for name, hfn, tfn in QUADRANTS:
            msgs = hfn(base)
            tools = tfn(all_tools) if all_tools else None
            r = call_model(model, msgs, endpoint, sk, tools=tools)
            ok, hits = judge(r.get('text'), theme[3])
            tok = (r.get('usage') or {}).get('prompt_tokens') or 0
            stats[name]['ok'] += 1 if ok else 0
            stats[name]['tok'] += tok
            row['cells'][name] = {
                'ok': ok, 'hits': hits, 'tokens': tok,
                'units': units(msgs),
                'answer': (r.get('text') or '')[:120]}
            cells.append(f'{"✓" if ok else "✗"}{tok:>11}')

        results.append(row)
        print(f'{theme[0]:<8} ' + ' '.join(cells))

    n = len(themes)
    print()
    print('=' * 80)
    print('汇总')
    print('=' * 80)
    print(f'{"组合":<24} {"答对":>8} {"准确率":>9} {"token合计":>12} {"平均":>9}')
    print('-' * 80)
    base_tok = stats[QUADRANTS[0][0]]['tok']
    for name, _h, _t in QUADRANTS:
        s = stats[name]
        save = (1 - s['tok'] / base_tok) * 100 if base_tok else 0
        print(f'{name:<24} {s["ok"]:>4}/{n:<3} {s["ok"]/n*100:>8.1f}% '
              f'{s["tok"]:>12,} {s["tok"]//n:>9,}  {save:+.1f}%')

    print()
    print('关键对比：')
    q2 = stats['② 历史full/工具diff']
    q4 = stats['④ 历史diff/工具diff']
    q1 = stats['① 历史full/工具full']
    print(f'  ② 相对 ①  : 准确率 {q2["ok"]/n*100:.1f}% vs {q1["ok"]/n*100:.1f}%, '
          f'token 省 {(1-q2["tok"]/max(q1["tok"],1))*100:.1f}%')
    print(f'  ② 相对 ④  : 准确率 {q2["ok"]/n*100:.1f}% vs {q4["ok"]/n*100:.1f}%, '
          f'token 多 {(q2["tok"]/max(q4["tok"],1)-1)*100:.1f}%')

    # 失败明细
    print()
    print('失败明细（仅full也失败的说明是判定问题）:')
    for r in results:
        fails = [(k, v) for k, v in r['cells'].items() if not v['ok']]
        for k, v in fails:
            print(f'  {r["theme"]:<8} {k.split()[0]:<4} '
                  f'答案: {(v["answer"] or "")[:60]}')

    with io.open(a.out, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump({'model': model, 'n': n, 'stats': stats,
                   'results': results}, fh, ensure_ascii=False, indent=1)
    print()
    print(f'详细: {a.out}')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
