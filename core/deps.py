#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""依赖自检与安装 —— 让 GlassBox 做到"复制目录即用"。

设计目标
========
非安装版只需复制整个项目主目录即可迁移，因此：

  1. 所有依赖默认装在 <项目>/.glassbox/pkgs/，不污染系统 Python
  2. 启动时优先从 .glassbox/pkgs 导入，缺失时才用系统包
  3. 缺依赖时给出明确的安装指令，不静默失败

目录
====
  .glassbox/
  ├── pkgs/            pip --target 装在这里（约 270MB）
  ├── models/          向量模型（约 596MB）
  └── rag.db           数据库

为什么用 pkgs 而不是 venv
=========================
  venv 内部记录绝对路径，换个盘符或用户名就失效。
  pip --target 装的是纯目录，配合 sys.path 注入，复制即可用。

  唯一约束：目标机器 Python 主次版本需一致
  （onnxruntime 含原生扩展，如 cp313 需 Python 3.13）。
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import importlib
import os
import subprocess
import sys

# 本文件在 <项目>/core/ 下，项目根是上两级
HERE = os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))
PKGS_DIR = os.path.join(HERE, '.glassbox', 'pkgs')

# 依赖清单：(import 名, pip 名, 用途, 是否必需)
DEPS = [
    ('onnxruntime', 'onnxruntime', '本地向量模型推理', True),
    ('tokenizers', 'tokenizers', '文本分词', True),
    ('numpy', 'numpy', '向量运算', True),
]


def inject():
    """把 .glassbox/pkgs 插到 sys.path 最前，使其优先于系统包。"""
    if os.path.isdir(PKGS_DIR) and PKGS_DIR not in sys.path:
        sys.path.insert(0, PKGS_DIR)


# 导入本模块即生效（各模块 import glassbox_deps 后即可用本地包）
inject()


def _find(import_name):
    """查找模块位置。优先看它实际从哪加载。

    不用 importlib.import_module：安装后同一进程里旧模块仍在
    sys.modules，会误判成"项目外"。这里按 sys.path 顺序探测。
    """
    # 1) 已导入的模块：用其 __file__ 判断真实来源
    mod = sys.modules.get(import_name)
    if mod is not None:
        loc = getattr(mod, '__file__', '')
        if loc:
            return loc

    # 2) 未导入：按 sys.path 顺序找包目录或模块文件
    for base in sys.path:
        if not base or not os.path.isdir(base):
            continue
        pkg = os.path.join(base, import_name)
        if os.path.isdir(pkg) and os.path.exists(
                os.path.join(pkg, '__init__.py')):
            return os.path.join(pkg, '__init__.py')
        mod_file = os.path.join(base, import_name + '.py')
        if os.path.exists(mod_file):
            return mod_file
    return None


def check():
    """检查依赖状态。

    返回 [{import, pip, use, required, ok, location, inProject}]
    """
    out = []
    for imp, pip, use, req in DEPS:
        loc = _find(imp)
        in_proj = bool(loc) and os.path.abspath(
            loc).startswith(os.path.abspath(PKGS_DIR))
        out.append({
            'import': imp,
            'pip': pip,
            'use': use,
            'required': req,
            'ok': loc is not None,
            'location': loc or '',
            'inProject': in_proj,
        })
    return out


def missing():
    """返回缺失依赖的 pip 名列表。"""
    return [d['pip'] for d in check() if d['required'] and not d['ok']]


def external():
    """返回已安装但不在项目内的依赖（迁移时会丢）。"""
    return [d['pip'] for d in check()
            if d['required'] and d['ok'] and not d['inProject']]


def install(pkgs=None, progress=None):
    """把依赖装到 .glassbox/pkgs。

    pkgs: pip 包名列表；省略则装 DEPS 里缺的 + external 里需要收进来的
    """
    os.makedirs(PKGS_DIR, exist_ok=True)

    if pkgs is None:
        pkgs = missing() or external()
    if not pkgs:
        return {'ok': True, 'installed': [], 'message': '依赖已齐备且都在项目内'}

    cmd = [sys.executable, '-m', 'pip', 'install',
           '--target', PKGS_DIR,
           '--upgrade', '--no-warn-script-location'] + list(pkgs)

    if progress:
        progress(f'执行: {" ".join(cmd)}')

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
    except subprocess.TimeoutExpired:
        return {'ok': False, 'installed': [], 'message': '安装超时（20 分钟）'}

    ok = (r.returncode == 0)
    # 安装后重新注入路径并验证
    if ok:
        importlib.invalidate_caches()
        inject()
        for imp, _pip, _use, _req in DEPS:
            sys.modules.pop(imp, None)

    left = missing()
    return {
        'ok': ok and not left,
        'installed': list(pkgs),
        'returncode': r.returncode,
        'missing': left,
        'tail': (r.stdout or '')[-1500:] + (r.stderr or '')[-800:],
        'message': ('安装成功' if ok and not left
                    else f'安装失败，仍缺: {left}'),
    }


def ensure():
    """确保依赖可用；缺失时抛错并给出安装指令。"""
    miss = missing()
    if miss:
        raise ImportError(
            'GlassBox 缺少依赖: ' + ', '.join(miss) + '\n'
            '安装命令:\n'
            f'  {sys.executable} -m pip install --target "{PKGS_DIR}" '
            + ' '.join(miss) + '\n'
            '或在面板点「安装依赖」')


def describe():
    """依赖状态概览，供面板显示。"""
    items = check()
    return {
        'pkgsDir': PKGS_DIR,
        'pkgsExists': os.path.isdir(PKGS_DIR),
        'python': sys.executable,
        'pythonVersion': '%d.%d' % sys.version_info[:2],
        'deps': items,
        'allOk': all(d['ok'] for d in items if d['required']),
        'allInProject': all(d['inProject'] for d in items if d['required']),
        'missing': [d['pip'] for d in items if d['required'] and not d['ok']],
        'external': [d['pip'] for d in items
                     if d['required'] and d['ok'] and not d['inProject']],
    }


if __name__ == '__main__':
    import argparse
    import json

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass

    ap = argparse.ArgumentParser(description='GlassBox 依赖自检与安装')
    ap.add_argument('--check', action='store_true', help='检查依赖状态')
    ap.add_argument('--install', action='store_true',
                    help='安装缺失/外部依赖到 .glassbox/pkgs')
    ap.add_argument('--json', action='store_true', help='输出 JSON')
    a = ap.parse_args()

    if a.install:
        d = describe()
        todo = d['missing'] or d['external']
        if not todo:
            print('依赖已齐备且都在项目内，无需安装')
            sys.exit(0)
        print(f'准备安装到 {PKGS_DIR}')
        print(f'待装: {todo}')
        r = install(todo, progress=print)
        print()
        print(r['message'])
        if not r['ok']:
            print(r.get('tail', ''))
            sys.exit(1)
        print()
        print(json.dumps(describe(), ensure_ascii=False, indent=1))
        sys.exit(0)

    d = describe()
    if a.json:
        print(json.dumps(d, ensure_ascii=False, indent=1))
    else:
        print('=' * 66)
        print('GlassBox 依赖状态')
        print('=' * 66)
        print(f'  Python  : {d["pythonVersion"]}  ({d["python"]})')
        print(f'  包目录  : {d["pkgsDir"]}')
        print(f'  已建    : {"是" if d["pkgsExists"] else "否"}')
        print()
        for it in d['deps']:
            mark = '✓' if it['ok'] else '✗'
            where = '项目内' if it['inProject'] else (
                '项目外' if it['ok'] else '缺失')
            print(f'  {mark} {it["pip"]:<14} {it["use"]:<20} [{where}]')
            if it['ok'] and not it['inProject']:
                print(f'      {it["location"]}')
        print()
        if d['missing']:
            print(f'  ⚠ 缺失: {d["missing"]}')
            print(f'    安装: python glassbox_deps.py --install')
        if d['external']:
            print(f'  ⚠ 在项目外（迁移会丢）: {d["external"]}')
            print(f'    收进项目: python glassbox_deps.py --install')
        if d['allOk'] and d['allInProject']:
            print('  ✓ 全部依赖都在项目内，可直接复制目录迁移')
