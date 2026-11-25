#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-O0 全量读取闸门 —— 自我进化协议的第一道硬门禁。

协议依据
========
  「先把整个项目完整读一遍（不要只 grep 片段），再动手。
    视野不足导致的判断失误，由你承担代价。」

  三条验收问题：
    ① 这个改动会影响到哪些文件？分别是什么影响？
    ② 有没有更简单、影响面更小的做法？
    ③ 如果改错了，怎么退回去？

  答不全 = 视野不足 = 禁止动手。

为什么必须在代码层挡
====================
  提示词约束不可靠。AI 很可能「读了 3 个文件觉得懂了就开改」。
  所以把「读没读完」变成可检查的状态，由 worktree 创建时强制校验。

分类
====
  按「改动时是否必须理解」分五类，各有不同覆盖要求：

    source   源码        必须 100%（改动对象与依赖）
    test     测试        必须 100%（保证不改坏既有行为）
    build    构建/启动   必须 100%（保证能起来）
    config   配置        必须 100%（保证配置项对得上）
    doc      文档        不强制（可选择性读）
"""
import json
import os
import re
import subprocess
import sys

import os as _os
import sys as _sys
# 本文件在 <项目>/core/selfevo/ 下，项目根是上三级
_ROOT = _os.path.dirname(_os.path.dirname(
    _os.path.dirname(_os.path.abspath(__file__))))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP

STATE_FILE = os.path.join(GP.data_dir(), 'selfevo', 'readall.json')

# 分类规则（按优先级匹配）
CATEGORY_RULES = [
    ('test',   r'(^|/)tests?/', r'_test\.py$', r'^test_.*\.py$'),
    ('build',  r'(^|/)(Dockerfile|Makefile|setup\.py|pyproject\.toml|'
               r'restart\.py|install\.py|reorg\.py)$'),
    ('config', r'\.(json|yml|yaml|ini|cfg|toml|env)$',
               r'(^|/)ver$', r'(^|/)\.gitignore$'),
    ('doc',    r'\.(md|txt|rst)$'),
    ('source', r'\.(py|js|css|html)$'),
]

# 必须全覆盖的类别
MUST_FULL = ('source', 'test', 'build', 'config')

# 跳过的路径（大目录/生成物）
SKIP_PAT = re.compile(
    r'(^|/)(\.git|\.glassbox|__pycache__|node_modules|smolvm|'
    r'\.venv|venv|dist|build|\.pytest_cache|\.mypy_cache)(/|$)')


def _proj():
    return os.path.abspath(GP.PROJECT_DIR)


def _git(*args, timeout=30):
    try:
        r = subprocess.run(['git'] + list(args), cwd=_proj(),
                           capture_output=True, text=True, timeout=timeout,
                           encoding='utf-8', errors='replace')
        return (r.stdout or '') if r.returncode == 0 else ''
    except (OSError, subprocess.TimeoutExpired):
        return ''


def classify(path):
    """给一个路径归类。"""
    p = str(path).replace('\\', '/')
    for cat, *pats in CATEGORY_RULES:
        for pat in pats:
            if re.search(pat, p, re.I):
                return cat
    return 'other'


def read_manifest():
    """全量清单：git ls-files，按类归组。

    返回 {category: [path, ...], ...}
    """
    raw = _git('ls-files')
    files = [x.strip() for x in raw.split('\n') if x.strip()]
    out = {}
    for f in files:
        f = f.replace('\\', '/')
        if SKIP_PAT.search(f):
            continue
        cat = classify(f)
        out.setdefault(cat, []).append(f)
    for k in out:
        out[k].sort()
    return out


def _state_load():
    try:
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {'read': [], 'plan': '', 'answers': {}, 'at': 0}


def _state_save(st):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def reset():
    """重置读取记录（新一轮进化开始前调）。"""
    _state_save({'read': [], 'plan': '', 'answers': {}, 'at': 0})
    return {'ok': True, 'note': '读取记录已重置'}


def record_read(path, note=''):
    """记录读了一个文件。note 是该文件的一句话职责。"""
    p = str(path).replace('\\', '/').lstrip('./')
    full = os.path.join(_proj(), p)
    if not os.path.exists(full):
        return {'ok': False, 'error': f'文件不存在: {p}'}

    st = _state_load()
    entry = {'path': p, 'note': str(note or '')[:300]}
    # 覆盖式更新
    for i, e in enumerate(st['read']):
        if e.get('path') == p:
            st['read'][i] = entry
            break
    else:
        st['read'].append(entry)
    _state_save(st)
    return {'ok': True, 'path': p, 'totalRead': len(st['read'])}


def record_plan(plan):
    """记录改动方案（改什么/为什么/怎么验证/怎么回退）。"""
    st = _state_load()
    st['plan'] = str(plan or '')[:8000]
    _state_save(st)
    return {'ok': True, 'planLen': len(st['plan'])}


def record_answers(a1, a2, a3):
    """记录三条验收问题的答案。"""
    st = _state_load()
    st['answers'] = {
        'impact': str(a1 or '')[:4000],
        'simpler': str(a2 or '')[:2000],
        'rollback': str(a3 or '')[:2000],
    }
    _state_save(st)
    return {'ok': True, 'answers': st['answers']}


def read_status():
    """当前读取覆盖度。"""
    manifest = read_manifest()
    st = _state_load()
    read_set = {e['path'] for e in st.get('read', [])}

    out = {
        'categories': {},
        'planRecorded': bool(st.get('plan')),
        'answersRecorded': bool(st.get('answers')),
        'answers': st.get('answers') or {},
    }
    total_all = 0
    covered_all = 0
    for cat, files in sorted(manifest.items()):
        hit = [f for f in files if f in read_set]
        total_all += len(files)
        covered_all += len(hit)
        miss = [f for f in files if f not in read_set]
        out['categories'][cat] = {
            'total': len(files),
            'read': len(hit),
            'missing': miss[:200],
            'missingCount': len(miss),
            'percent': round(len(hit) / max(len(files), 1) * 100, 1),
        }
    out['total'] = total_all
    out['read'] = covered_all
    out['percent'] = round(covered_all / max(total_all, 1) * 100, 1)
    return out


def guard_read_all(strict=True):
    """硬门禁：读全了吗？方案与三问写了吗？

    返回 {ok, blockers:[...]}
    strict=True 时，source/test/build/config 必须 100%。
    """
    st_status = read_status()
    blockers = []

    if strict:
        for cat in MUST_FULL:
            info = st_status['categories'].get(cat)
            if not info:
                continue
            if info['missingCount'] > 0:
                sample = ', '.join(info['missing'][:6])
                blockers.append(
                    f'{cat} 未读完：缺 {info["missingCount"]}/{info["total"]}'
                    f'（如 {sample}）')

    if not st_status['planRecorded']:
        blockers.append('未记录改动方案（用什么工具改、改哪些、怎么验证）')

    ans = st_status.get('answers') or {}
    for key, label in (('impact', '影响面'),
                       ('simpler', '更简单做法'),
                       ('rollback', '回退方式')):
        if not (ans.get(key) or '').strip():
            blockers.append(f'未回答验收问题：{label}')

    return {
        'ok': not blockers,
        'blockers': blockers,
        'coverage': st_status['percent'],
        'detail': st_status,
    }


def manifest_text(limit_per_cat=200, only=None):
    """给 AI 看的清单文本（用于提示该读什么）。"""
    m = read_manifest()
    lines = []
    for cat in ('source', 'test', 'build', 'config', 'doc', 'other'):
        files = m.get(cat) or []
        if not files:
            continue
        if only and cat not in only:
            continue
        lines.append(f'## {cat}（{len(files)} 个）')
        for f in files[:limit_per_cat]:
            lines.append('  ' + f)
        if len(files) > limit_per_cat:
            lines.append(f'  …还有 {len(files)-limit_per_cat} 个')
        lines.append('')
    return '\n'.join(lines)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'

    if cmd == 'manifest':
        print(manifest_text())
    elif cmd == 'status':
        print(json.dumps(read_status(), ensure_ascii=False, indent=1))
    elif cmd == 'guard':
        r = guard_read_all()
        print(json.dumps({'ok': r['ok'], 'blockers': r['blockers'],
                          'coverage': r['coverage']},
                         ensure_ascii=False, indent=1))
    elif cmd == 'reset':
        print(json.dumps(reset(), ensure_ascii=False))
    else:
        print('用法: python core/selfevo/readall.py '
              '[manifest|status|guard|reset]')
