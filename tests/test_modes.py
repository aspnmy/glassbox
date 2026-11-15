#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""diff vs full 模式对比测试（用真实历史数据）。

目的
====
验证两种历史治理模式在不同类型会话下的 token 差异：

  full  每轮全量发送历史原文
        · 优点：无信息损失，防幻觉
        · 缺点：token 随轮次线性增长

  diff  基准索引表 + 本轮增量
        · 优点：token 恒定，前缀稳定
        · 缺点：需 hash 回取补全

测试维度
========
  ① mixed     混合主题历史（本会话真实数据，108 条需求跨多个主题）
  ② focused   单一主题历史（只取技能/DSh 相关，模拟专项会话）
  ③ 窗口效应  不同历史长度下的节省率

用法
====
  python test-modes.py
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import io
import json
import os
import sys

LOCAL = os.environ.get('LOCALAPPDATA', os.path.expanduser('~/AppData/Local'))
REQ_FILE = os.path.join(LOCAL, 'Temp', 'real_reqs.json')


def load_reqs():
    if not os.path.exists(REQ_FILE):
        print(f'找不到 {REQ_FILE}')
        return []
    return json.load(io.open(REQ_FILE, encoding='utf-8'))


def units(msgs):
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in msgs)


def build(scenario, base, n_hist, n_recent=5):
    """构造会话消息。"""
    msgs = [{'role': 'system',
             'content': 'You are a coding agent. ' + ('rules ' * 200)}]
    for i in range(min(n_hist, len(base))):
        msgs.append({'role': 'user', 'content': base[i]})
        msgs.append({'role': 'assistant',
                     'content': '回答: ' + ('处理完成的内容 ' * 50)})
    for i in range(n_recent):
        msgs.append({'role': 'user', 'content': f'最近追问 {i}: 继续'})
        msgs.append({'role': 'assistant',
                     'content': '继续回答: ' + ('细节 ' * 80)})
    msgs.append({'role': 'user', 'content': '现在总结一下'})
    return msgs


def diff_version(msgs, keep=8):
    """diff 模式：system 骨架 + 索引占位 + 最近 keep 条。"""
    sys_msgs = [m for m in msgs if m.get('role') == 'system']
    recent = msgs[-keep:]
    return sys_msgs + [
        {'role': 'system', 'content': '[历史摘要 + hash 索引表占位]'},
    ] + recent


def main():
    reqs = load_reqs()
    if not reqs:
        return 1
    print(f'真实用户需求: {len(reqs)} 条')
    print()

    focused = [r for r in reqs
               if any(k in r for k in ['技能', 'dsh', '插件', '工具', 'DSH'])]
    print(f'  混合主题（mixed）  : 全部 {len(reqs)} 条')
    print(f'  单一主题（focused）: 技能/DSH 相关 {len(focused)} 条')
    print()

    # ── 测试 1：40 轮历史下两模式对比 ──
    print('=' * 66)
    print('测试 1：40 轮历史，两模式对比')
    print('=' * 66)
    print(f'{"场景":<12} {"消息数":>6} {"full":>10} {"diff":>10} {"节省":>8}')
    print('-' * 66)

    for name, base in (('mixed', reqs), ('focused', focused)):
        msgs = build(name, base, 40)
        full_u = units(msgs)
        diff_u = units(diff_version(msgs))
        save = (1 - diff_u / full_u) * 100
        print(f'{name:<12} {len(msgs):>6} {full_u:>10,} {diff_u:>10,} {save:>7.1f}%')

    print()

    # ── 测试 2：不同历史长度的窗口效应 ──
    print('=' * 66)
    print('测试 2：历史长度对节省率的影响（mixed）')
    print('=' * 66)
    print(f'{"历史轮次":>8} {"消息数":>7} {"full":>11} {"diff":>10} {"节省":>8}')
    print('-' * 66)

    for n in (5, 10, 20, 40, 80):
        msgs = build('mixed', reqs, n)
        full_u = units(msgs)
        diff_u = units(diff_version(msgs))
        save = (1 - diff_u / full_u) * 100
        print(f'{n:>8} {len(msgs):>7} {full_u:>11,} {diff_u:>10,} {save:>7.1f}%')

    print()

    # ── 测试 3：diff 模式的 token 恒定特性 ──
    print('=' * 66)
    print('测试 3：diff 模式 token 是否恒定（关键优势）')
    print('=' * 66)
    print(f'{"历史轮次":>8} {"full token估":>14} {"diff token估":>13}')
    print('-' * 66)
    for n in (10, 40, 80):
        msgs = build('mixed', reqs, n)
        print(f'{n:>8} {units(msgs)//3.5:>14,.0f} '
              f'{units(diff_version(msgs))//3.5:>13,.0f}')
    print()
    print('结论：full 随轮次线性增长，diff 恒定（只与 recentKeep 有关）')

    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
