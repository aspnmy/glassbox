#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""目录重构：把平铺脚本归入分层包结构。

目标结构
========
  glassbox/
  ├── app.py                 桌面窗口
  ├── setup.py               安装
  ├── ver / README.md / .gitignore
  ├── admin/                 前端
  ├── core/                  基础层
  │   ├── paths.py           路径解析
  │   ├── deps.py            依赖管理
  │   ├── config.py          配置
  │   └── install.py         模型安装
  ├── llm/                   模型后端
  │   ├── embedder.py        向量后端统一封装
  │   ├── local_embedder.py  本地 ONNX
  │   ├── laya_client.py     laya 决策
  │   └── score_laya.py      laya 打分适配
  ├── rag/                   RAG 子系统
  │   ├── store.py           存储
  │   ├── search.py          检索
  │   ├── consolidate.py     整理
  │   ├── score.py           评分
  │   ├── clean.py           清理
  │   └── compress.py        会话压缩
  ├── server/                服务层
  │   ├── main.py            HTTP 服务与治理
  │   └── tools.py           核心工具
  ├── tools/                 独立工具
  ├── tests/                 测试
  ├── docs/                  文档
  └── .glassbox/             运行时数据
"""
import os
import re
import shutil

ROOT = os.path.dirname(os.path.abspath(__file__))

MOVES = [
    ('glassbox_paths.py',   'core/paths.py'),
    ('glassbox_deps.py',    'core/deps.py'),
    ('proxy_config.py',     'core/config.py'),
    ('install.py',          'core/install.py'),
    ('embedder.py',         'llm/embedder.py'),
    ('local_embedder.py',   'llm/local_embedder.py'),
    ('laya_client.py',      'llm/laya_client.py'),
    ('score_laya.py',       'llm/score_laya.py'),
    ('rag_store.py',        'rag/store.py'),
    ('rag_search.py',       'rag/search.py'),
    ('rag_consolidate.py',  'rag/consolidate.py'),
    ('rag_score.py',        'rag/score.py'),
    ('rag_clean.py',        'rag/clean.py'),
    ('compress-context.py', 'rag/compress.py'),
    ('governance-proxy.py', 'server/main.py'),
    ('core_tools.py',       'server/tools.py'),
    ('check_contrast.py',   'tools/check_contrast.py'),
    ('test-correctness.py',    'tests/test_correctness.py'),
    ('test-modes.py',          'tests/test_modes.py'),
    ('test-quadrant.py',       'tests/test_quadrant.py'),
    ('test-diff-variants.py',  'tests/test_diff_variants.py'),
    ('test-rag-search.py',     'tests/test_rag_search.py'),
    ('test-int8.py',           'tests/test_int8.py'),
    ('test-embed-11888.py',    'tests/test_embed_11888.py'),
    ('test-laya-nodes.py',     'tests/test_laya_nodes.py'),
    ('test-laya-batch.py',     'tests/test_laya_batch.py'),
    ('test-laya-compare.py',   'tests/test_laya_compare.py'),
    ('test-laya-loadmode.py',  'tests/test_laya_loadmode.py'),
    ('test-laya-scoring.py',   'tests/test_laya_scoring.py'),
    ('test-laya-stability.py', 'tests/test_laya_stability.py'),
    ('ARCHIVE.md',          'docs/ARCHIVE.md'),
]

IMPORT_MAP = {
    'glassbox_paths':  'from core import paths',
    'glassbox_deps':   'from core import deps',
    'proxy_config':    'from core import config',
    'install':         'from core import install',
    'embedder':        'from llm import embedder',
    'local_embedder':  'from llm import local_embedder',
    'laya_client':     'from llm import laya_client',
    'score_laya':      'from llm import score_laya',
    'rag_store':       'from rag import store',
    'rag_search':      'from rag import search',
    'rag_consolidate': 'from rag import consolidate',
    'rag_score':       'from rag import score',
    'rag_clean':       'from rag import clean',
    'core_tools':      'from server import tools',
}

# 包级别名：原代码用 RS / RG / RC / CT 等简写，改成模块导入后需保留别名
# 已在 IMPORT_MAP 里用 "from X import Y"，调用点写 Y.xxx，需要改成别名形式
ALIAS_MAP = {
    'from core import paths':          None,
    'from core import deps':           None,
    'from core import config':         None,
    'from core import install':        None,
    'from llm import embedder':        None,
    'from llm import local_embedder':  None,
    'from llm import laya_client':     None,
    'from llm import score_laya':      None,
    'from rag import store':           None,
    'from rag import search':          None,
    'from rag import consolidate':     None,
    'from rag import score':           None,
    'from rag import clean':           None,
    'from server import tools':        None,
}


def ensure_dirs():
    for d in ('core', 'llm', 'rag', 'server', 'tools', 'tests', 'docs'):
        os.makedirs(os.path.join(ROOT, d), exist_ok=True)
    print('目录已创建')


def make_inits():
    titles = {
        'core':   '基础层：路径解析、依赖管理、配置、安装',
        'llm':    '模型后端：向量嵌入、laya 决策',
        'rag':    'RAG 子系统：存储、检索、整理、评分、清理',
        'server': '服务层：HTTP 服务与治理流程',
        'tools':  '独立工具脚本',
        'tests':  '测试脚本',
    }
    for pkg, desc in titles.items():
        p = os.path.join(ROOT, pkg, '__init__.py')
        if not os.path.exists(p):
            with open(p, 'w', encoding='utf-8', newline='\n') as f:
                f.write(f'# -*- coding: utf-8 -*-\n"""{desc}"""\n')
    print('__init__.py 已创建')


def rewrite_imports(text):
    """把旧的平铺导入改成包内导入，保留原别名。"""
    n = 0
    for old, new in IMPORT_MAP.items():
        # import X as Y  →  from pkg import mod as Y
        pat = rf'^(\s*)import\s+{re.escape(old)}\s+as\s+(\w+)'
        rep = rf'\1{new} as \2'
        text, k = re.subn(pat, rep, text, flags=re.M)
        n += k

        # import X  →  from pkg import mod
        pat = rf'^(\s*)import\s+{re.escape(old)}\s*$'
        text, k = re.subn(pat, rf'\1{new}', text, flags=re.M)
        n += k

        # from X import a  →  from pkg.mod import a
        pkg, mod = new.split(' import ')
        pat = rf'^(\s*)from\s+{re.escape(old)}\s+import\s+'
        text, k = re.subn(pat, rf'\1{pkg}.{mod} import ', text, flags=re.M)
        n += k

        # importlib.util.spec_from_file_location 方式引用的旧文件名
        text = text.replace(f"'{old}.py'", f"'{mod}.py'")
        text = text.replace(f'"{old}.py"', f'"{mod}.py"')

    return text, n


def fix_paths():
    """修正因移动而失效的路径常量。"""
    fixes = []

    # core/paths.py: PROJECT_DIR 上移两级
    p = os.path.join(ROOT, 'core', 'paths.py')
    if os.path.exists(p):
        t = open(p, encoding='utf-8').read()
        old = "PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))"
        new = ("# 本文件在 <项目>/core/ 下，项目根是上两级\n"
               "PROJECT_DIR = os.path.dirname(\n"
               "    os.path.dirname(os.path.abspath(__file__)))")
        if old in t:
            t = t.replace(old, new, 1)
            open(p, 'w', encoding='utf-8', newline='\n').write(t)
            fixes.append('core/paths.py')

    # core/deps.py: HERE 上移两级
    p = os.path.join(ROOT, 'core', 'deps.py')
    if os.path.exists(p):
        t = open(p, encoding='utf-8').read()
        old = "HERE = os.path.dirname(os.path.abspath(__file__))"
        new = ("# 本文件在 <项目>/core/ 下，项目根是上两级\n"
               "HERE = os.path.dirname(\n"
               "    os.path.dirname(os.path.abspath(__file__)))")
        if old in t:
            t = t.replace(old, new, 1)
            open(p, 'w', encoding='utf-8', newline='\n').write(t)
            fixes.append('core/deps.py')

    # llm/local_embedder.py: sys.path 指向项目根
    p = os.path.join(ROOT, 'llm', 'local_embedder.py')
    if os.path.exists(p):
        t = open(p, encoding='utf-8').read()
        old = ("_HERE = os.path.dirname(os.path.abspath(__file__))\n"
               "if _HERE not in sys.path:\n"
               "    sys.path.insert(0, _HERE)")
        new = ("_HERE = os.path.dirname(os.path.abspath(__file__))\n"
               "_ROOT = os.path.dirname(_HERE)   # 项目根\n"
               "if _ROOT not in sys.path:\n"
               "    sys.path.insert(0, _ROOT)")
        if old in t:
            t = t.replace(old, new, 1)
            open(p, 'w', encoding='utf-8', newline='\n').write(t)
            fixes.append('llm/local_embedder.py')

    # server/main.py: ADMIN_DIR 指向项目根下 admin/
    p = os.path.join(ROOT, 'server', 'main.py')
    if os.path.exists(p):
        t = open(p, encoding='utf-8').read()
        old = ("ADMIN_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'admin')")
        new = ("_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))\n"
               "ADMIN_DIR = os.path.join(_ROOT, 'admin')")
        if old in t:
            t = t.replace(old, new, 1)
            open(p, 'w', encoding='utf-8', newline='\n').write(t)
            fixes.append('server/main.py ADMIN_DIR')

    # server/main.py: 其它基于 __file__ 的相对引用
    if os.path.exists(p):
        t = open(p, encoding='utf-8').read()
        # 若有 HERE = os.path.dirname(...) 用于找 admin 等
        if 'HERE = os.path.dirname(os.path.abspath(__file__))' in t and '_ROOT' not in t:
            t = t.replace(
                'HERE = os.path.dirname(os.path.abspath(__file__))',
                'HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))',
                1)
            open(p, 'w', encoding='utf-8', newline='\n').write(t)
            fixes.append('server/main.py HERE')

    print(f'路径常量修正 {len(fixes)} 处: {fixes}')
    return fixes


def add_bootstrap():
    """每个包内模块加项目根 sys.path 引导，保证可直接运行。"""
    BOOT = '''import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)
'''
    count = 0
    for pkg in ('core', 'llm', 'rag', 'server', 'tools', 'tests'):
        d = os.path.join(ROOT, pkg)
        if not os.path.isdir(d):
            continue
        for f in os.listdir(d):
            if not f.endswith('.py') or f == '__init__.py':
                continue
            p = os.path.join(d, f)
            t = open(p, encoding='utf-8').read()
            if '_ROOT = _os.path.dirname' in t:
                continue
            # 插到第一个 import 之前
            lines = t.split('\n')
            idx = None
            for i, l in enumerate(lines):
                if re.match(r'^(import|from)\s', l):
                    idx = i
                    break
            if idx is None:
                continue
            lines[idx:idx] = BOOT.split('\n')
            open(p, 'w', encoding='utf-8', newline='\n').write('\n'.join(lines))
            count += 1
    print(f'已给 {count} 个模块加引导')


def move_files():
    moved = []
    for src, dst in MOVES:
        sp = os.path.join(ROOT, src)
        dp = os.path.join(ROOT, dst)
        if not os.path.exists(sp):
            continue
        os.makedirs(os.path.dirname(dp), exist_ok=True)
        if os.path.exists(dp):
            os.remove(dp)
        shutil.move(sp, dp)
        moved.append((src, dst))
    print(f'已移动 {len(moved)} 个文件')
    return moved


def rewrite_all(moved):
    total = 0
    files = [os.path.join(ROOT, d) for _s, d in moved]
    files += [os.path.join(ROOT, 'app.py'),
              os.path.join(ROOT, 'setup.py')]
    for p in files:
        if not os.path.exists(p):
            continue
        t = open(p, encoding='utf-8').read()
        nt, n = rewrite_imports(t)
        if n:
            open(p, 'w', encoding='utf-8', newline='\n').write(nt)
            print(f'  {os.path.relpath(p, ROOT)}: {n} 处')
            total += n
    print(f'共重写 {total} 处导入')


def main():
    print('=' * 62)
    print('GlassBox 目录重构')
    print('=' * 62)
    ensure_dirs()
    make_inits()
    moved = move_files()
    fix_paths()
    rewrite_all(moved)
    add_bootstrap()
    print()
    print('完成')


if __name__ == '__main__':
    main()
