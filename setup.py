#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GlassBox 一键安装 —— 所有依赖装进项目主目录，复制即可迁移。

用法
====
  python setup.py              # 检查并安装缺少的部分
  python setup.py --check      # 只检查不安装
  python setup.py --deps       # 只装 Python 依赖
  python setup.py --model      # 只下模型
  python setup.py --force      # 全部重装

安装完成后项目结构：
  glassbox/
  ├── .glassbox/
  │   ├── pkgs/             Python 依赖（约 150MB）
  │   ├── models/           向量模型（约 596MB）
  │   └── rag.db            数据库（首次启动创建）
  └── *.py

迁移到另一台机器
================
直接复制整个 glassbox 目录即可，无需重新安装。
唯一要求：目标机器 Python 主次版本相同（如 3.13），
因为 onnxruntime 含原生扩展。
"""
import argparse
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from core import deps as DEPS      # noqa: E402
from core import paths as GP       # noqa: E402


def hr(t=''):
    print()
    print('=' * 68)
    if t:
        print(t)
        print('=' * 68)


def step_deps(force=False):
    hr('① Python 依赖')
    d = DEPS.describe()
    print(f'  包目录 : {d["pkgsDir"]}')
    print(f'  Python : {d["pythonVersion"]} ({d["python"]})')
    print()

    for it in d['deps']:
        mark = '✓' if it['ok'] else '✗'
        where = '项目内' if it['inProject'] else (
            '项目外' if it['ok'] else '缺失')
        print(f'  {mark} {it["pip"]:<14} {it["use"]:<20} [{where}]')

    todo = d['missing'] or ([] if not force else [x['pip'] for x in d['deps']])
    if not force and not todo and d['external']:
        todo = d['external']
        print(f'\n  ⚠ 依赖在项目外，迁移动会丢，需要收进项目')

    if not todo:
        print('\n  ✓ 依赖齐备且都在项目内')
        return True

    print(f'\n  待安装: {todo}')
    print('  这可能需要几分钟…')
    r = DEPS.install(todo, progress=lambda m: print(f'    {m}'))
    print()
    print(f'  {r["message"]}')
    if not r['ok']:
        print('\n  失败输出（末尾）:')
        print(r.get('tail', '')[-800:])
        return False

    d2 = DEPS.describe()
    print(f'  ✓ 安装完成，全部在项目内: {d2["allInProject"]}')
    return d2['allOk'] and d2['allInProject']


def step_model(force=False):
    hr('② 向量模型')
    md = GP.model_dir()
    print(f'  模型目录 : {md}')

    if GP._has_model(md) and not force:
        sz = 0
        for root, _d, files in os.walk(md):
            for f in files:
                sz += os.path.getsize(os.path.join(root, f))
        print(f'  ✓ 已就绪（{sz / 1048576:.0f} MB）')
        print(f'  来源     : {GP.model_source()}')
        return True

    print('  未就绪，开始下载…')
    try:
        from core import install as INST
    except ImportError as e:
        print(f'  ✗ 无法加载 install.py: {e}')
        return False

    try:
        INST.download_model()
    except Exception as e:
        print(f'  ✗ 下载失败: {type(e).__name__}: {e}')
        return False

    ok = GP._has_model(md)
    print(f'  {"✓ 完成" if ok else "✗ 仍未就绪"}: {md}')
    return ok


def step_data():
    hr('③ 数据目录')
    dd = GP.data_dir()
    os.makedirs(dd, exist_ok=True)
    print(f'  数据目录 : {dd}')
    dbp = os.path.join(dd, 'rag.db')
    if os.path.exists(dbp):
        sz = os.path.getsize(dbp) / 1048576
        try:
            import sqlite3
            c = sqlite3.connect(dbp)
            n = c.execute('SELECT COUNT(*) FROM records_v2').fetchone()[0]
            c.close()
            print(f'  ✓ 数据库已存在（{sz:.1f} MB，{n} 条记录）')
        except Exception:
            print(f'  ✓ 数据库已存在（{sz:.1f} MB）')
    else:
        print('  · 数据库将在首次启动时创建')
    return True


def summary():
    hr('迁移检查')
    d = GP.describe()
    dep = DEPS.describe()
    md = d['modelDir']
    msz = 0
    if os.path.isdir(md):
        for root, _dd, files in os.walk(md):
            for f in files:
                msz += os.path.getsize(os.path.join(root, f))
    psz = 0
    if os.path.isdir(dep['pkgsDir']):
        for root, _dd, files in os.walk(dep['pkgsDir']):
            for f in files:
                psz += os.path.getsize(os.path.join(root, f))

    checks = [
        ('数据在项目内', d['dataInProject']),
        ('模型在项目内', d['modelSource'] == 'project'),
        ('依赖在项目内', dep['allInProject']),
        ('依赖齐全', dep['allOk']),
        ('模型文件就绪', d['modelReady']),
    ]
    for name, ok in checks:
        print(f'  {"✓" if ok else "✗"} {name}')

    print()
    print(f'  项目目录 : {d["projectDir"]}')
    print(f'  依赖体积 : {psz / 1048576:.0f} MB')
    print(f'  模型体积 : {msz / 1048576:.0f} MB')
    print(f'  合计     : {(psz + msz) / 1048576:.0f} MB')
    print()

    if all(ok for _n, ok in checks):
        print('  ✓ 全部就绪，可复制整个目录迁移到其他机器')
        print(f'    目标机需 Python {dep["pythonVersion"]}')
        return True
    print('  ✗ 有项目未就绪，请重新运行 python setup.py')
    return False


def main():
    ap = argparse.ArgumentParser(description='GlassBox 一键安装')
    ap.add_argument('--check', action='store_true', help='只检查')
    ap.add_argument('--deps', action='store_true', help='只装依赖')
    ap.add_argument('--model', action='store_true', help='只下模型')
    ap.add_argument('--force', action='store_true', help='强制重装')
    a = ap.parse_args()

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass

    print('GlassBox 安装')
    print(f'项目目录: {GP.PROJECT_DIR}')

    if a.check:
        return 0 if summary() else 1

    ok = True
    if a.deps:
        ok = step_deps(a.force) and ok
    elif a.model:
        ok = step_model(a.force) and ok
    else:
        ok = step_deps(a.force) and ok
        if ok:
            ok = step_model(a.force) and ok
        if ok:
            step_data()

    print()
    summary()
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
