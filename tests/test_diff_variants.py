#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""diff 策略对比：全局摘要 vs 选择性压缩。

问题（30 例测试暴露）
====================
基础 diff（全部旧消息压成 40 字摘要）导致 3/30 答错：
  · 数据库：5433 被答成 5432
  · 编译  ：release 被答成 tar
  · 接口  ：31400 被答成 3.1

根因：**摘要截断吃掉了关键数字/配置值**。

假设
====
user 消息短且含关键事实 → 应完整保留
assistant 消息长且是过程内容 → 才该压缩

三种策略对比：
  A. global   全部旧消息压 40 字（当前，丢关键事实）
  B. userfull user 全留 + assistant 压 40 字（推荐）
  C. entity   user 全留 + 提取实体（数字/路径）+ assistant 压

用法
====
  python test-diff-variants.py --limit 10
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import hashlib
import io
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from core import config as CFG  # noqa: E402
from importlib.util import spec_from_file_location, module_from_spec  # noqa: E402

# 复用 test-correctness 的主题与构造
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


def _index_line(m, cap):
    c = str(m.get('content', '')).replace('\n', ' ')
    h = norm_hash(c)
    role = 'U' if m.get('role') == 'user' else 'A'
    return f'{role}{h[:8]} {c[:cap]}'


def variant_global(msgs, keep=KEEP_RECENT):
    """A：全部旧消息压 40 字。"""
    old, recent = msgs[:-keep], msgs[-keep:]
    lines = [_index_line(m, 40) for m in old if m.get('role') != 'system']
    sysm = [m for m in old if m.get('role') == 'system']
    return sysm + [{'role': 'system',
                    'content': '早期历史索引:\n' + '\n'.join(lines)}] + recent


def variant_userfull(msgs, keep=KEEP_RECENT):
    """B：user 全留 + assistant 压 40 字。"""
    old, recent = msgs[:-keep], msgs[-keep:]
    sysm = [m for m in old if m.get('role') == 'system']
    users = [m for m in old if m.get('role') == 'user']
    asst = [m for m in old if m.get('role') == 'assistant']
    lines = [_index_line(m, 40) for m in asst]
    out = sysm + users
    if lines:
        out.append({'role': 'system',
                    'content': '早期助手回复索引:\n' + '\n'.join(lines)})
    return out + recent


ENTITY_PAT = re.compile(
    r'(\b\d{2,6}\b|[A-Za-z]:\\[^\s，。]+|/[a-z][\w/.-]+'
    r'|[a-zA-Z][\w.-]*\.(?:py|js|md|yml|yaml|json|toml|rs)|'
    r'[a-z]+_[a-z_]+|\b\d+\.\d+\.\d+\.\d+\b)')


def variant_entity(msgs, keep=KEEP_RECENT):
    """C：user 全留 + 提取实体 + assistant 压。"""
    old, recent = msgs[:-keep], msgs[-keep:]
    sysm = [m for m in old if m.get('role') == 'system']
    users = [m for m in old if m.get('role') == 'user']
    asst = [m for m in old if m.get('role') == 'assistant']

    ents = []
    for m in users:
        c = str(m.get('content', ''))
        found = ENTITY_PAT.findall(c)
        if found:
            ents.append(f'{norm_hash(c)[:8]}: ' + ' '.join(dict.fromkeys(found)))

    lines = [_index_line(m, 40) for m in asst]
    out = sysm + users
    if lines:
        out.append({'role': 'system',
                    'content': '早期助手回复索引:\n' + '\n'.join(lines)})
    if ents:
        out.append({'role': 'system',
                    'content': '关键实体:\n' + '\n'.join(ents)})
    return out + recent


VARIANTS = [
    ('A-global', variant_global),
    ('B-userfull', variant_userfull),
    ('C-entity', variant_entity),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--limit', type=int, default=10)
    ap.add_argument('--filler', type=int, default=20)
    ap.add_argument('--out', default=os.path.join(HERE, 'diff-variants-result.json'))
    a = ap.parse_args()

    cfg = CFG.load()
    wk = cfg['working']
    model = wk['model']
    endpoint = wk['url']
    sk = wk.get('sk') or ''

    themes = THEMES[:a.limit] if a.limit else THEMES
    print('=' * 78)
    print(f'diff 策略对比 —— {len(themes)} 主题 × {len(VARIANTS)} 策略')
    print('=' * 78)
    print(f'工作模型: {model}   填充轮: {a.filler}   保留最近: {KEEP_RECENT} 条')
    print()
    print(f'{"主题":<8} {"full":>5} ' +
          ' '.join(f'{n:>11}' for n, _ in VARIANTS))
    print('-' * 78)

    stats = {n: {'ok': 0, 'tok': 0, 'units': 0} for n, _ in VARIANTS}
    full_ok = 0
    results = []

    for i, theme in enumerate(themes, 1):
        msgs = build_history(theme, theme[1], a.filler)

        # full 基准
        rf = call_model(model, msgs, endpoint, sk)
        okf, _ = judge(rf.get('text'), theme[3])
        if okf:
            full_ok += 1

        row = {'theme': theme[0], 'full': okf, 'variants': {}}
        cells = []

        for name, fn in VARIANTS:
            vm = fn(msgs)
            r = call_model(model, vm, endpoint, sk)
            ok, hits = judge(r.get('text'), theme[3])
            tok = (r.get('usage') or {}).get('prompt_tokens') or 0
            stats[name]['ok'] += 1 if ok else 0
            stats[name]['tok'] += tok
            stats[name]['units'] += units(vm)
            row['variants'][name] = {
                'ok': ok, 'hits': hits, 'tokens': tok,
                'answer': (r.get('text') or '')[:150]}
            cells.append(f'{"✓" if ok else "✗"}{tok:>10}')

        results.append(row)
        print(f'{theme[0]:<8} {"✓" if okf else "✗":>5} ' +
              ' '.join(f'{c:>11}' for c in cells))

    n = len(themes)
    print()
    print('=' * 78)
    print('汇总')
    print('=' * 78)
    print(f'full 答对: {full_ok}/{n} ({full_ok/n*100:.1f}%)')
    print()
    print(f'{"策略":<14} {"答对":>8} {"准确率":>8} {"token合计":>12} {"vs full":>10}')
    print('-' * 60)
    full_tok = sum(r['variants'][VARIANTS[0][0]]['tokens'] for r in results
                   if r['variants'][VARIANTS[0][0]]['tokens'])
    # 用 full 的实际 token 需要单独记；这里用 A 作参照
    for name, _ in VARIANTS:
        s = stats[name]
        print(f'{name:<14} {s["ok"]:>4}/{n:<3} {s["ok"]/n*100:>7.1f}% '
              f'{s["tok"]:>12,} {"":>10}')

    print()
    print('失败明细:')
    for r in results:
        for name, _ in VARIANTS:
            v = r['variants'][name]
            if not r['full'] or not v['ok']:
                mark = 'full✗' if not r['full'] else f'{name}✗'
                print(f'  {r["theme"]:<8} {mark:<12} '
                      f'答案: {(v["answer"] or "")[:60]}')

    with io.open(a.out, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump({'model': model, 'n': n, 'fullOk': full_ok,
                   'stats': stats, 'results': results},
                  fh, ensure_ascii=False, indent=1)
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
