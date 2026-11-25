#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""真实执行工具 —— fs / exec，接权限模式。

为什么需要
==========
  原来 server/tools.py 只有 rag_* 是真执行，read/write/exec 等
  只是给客户端看的 schema。Chat UI 拿不到真正能力。

  这里补齐 6 个真实工具：
    fs_read   读文件
    fs_write  写文件（覆盖）
    fs_edit   替换字符串
    fs_glob   按模式找文件
    fs_grep   按正则搜内容
    fs_list   列目录
    exec      执行命令

  全部经 core.permissions 检查，普通/专家模式自动生效。

工具命名
========
  用 fs_ 前缀而非 read/write，避免与客户端自带的同名工具冲突
  （客户端有自己的 read 时，我们合并进索引会去重，导致能力丢失）。
"""
import io
import json
import os
import re
import fnmatch
import sys

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import permissions as PERM

MAX_READ = 200_000      # 读文件单次最多 20 万字符
MAX_LIST = 2000         # 列目录最多 2000 项
MAX_GREP = 200          # grep 最多 200 条命中


# ══════════ 工具 schema ══════════

TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'fs_read',
            'description': (
                '读取文本文件内容，返回带行号的文本。'
                '路径可相对工作区。普通模式只能读工作区内，'
                '专家模式可读任意路径（敏感凭证除外）。'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': '文件路径'},
                    'offset': {'type': 'integer',
                               'description': '起始行号（从 1 开始，可选）'},
                    'limit': {'type': 'integer',
                              'description': '最多读多少行（可选）'},
                },
                'required': ['path'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'fs_write',
            'description': (
                '创建或完全覆盖一个文本文件。父目录不存在会自动创建。'
                '普通模式只能写工作区内，专家模式可写任意路径（系统关键路径除外）。'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': '文件路径'},
                    'content': {'type': 'string', 'description': '完整内容'},
                },
                'required': ['path', 'content'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'fs_edit',
            'description': (
                '在文件中把一段文本替换成另一段。匹配必须唯一，'
                '否则报错（避免误改）。用 fs_write 做整文件覆盖。'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string', 'description': '文件路径'},
                    'old': {'type': 'string', 'description': '被替换的原文'},
                    'new': {'type': 'string', 'description': '替换后的内容'},
                    'all': {'type': 'boolean',
                            'description': '是否替换所有匹配（默认只换唯一一处）'},
                },
                'required': ['path', 'old', 'new'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'fs_glob',
            'description': '按通配符模式查找文件（如 **/*.py），返回路径列表。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'pattern': {'type': 'string',
                                'description': '通配模式，支持 ** 递归'},
                    'base': {'type': 'string',
                             'description': '起始目录（默认工作区）'},
                },
                'required': ['pattern'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'fs_grep',
            'description': (
                '按正则表达式搜索文件内容，返回命中的文件:行号:内容。'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'pattern': {'type': 'string', 'description': '正则表达式'},
                    'path': {'type': 'string',
                             'description': '搜索目录（默认工作区）'},
                    'include': {'type': 'string',
                                'description': '文件名过滤（如 *.py）'},
                    'ignore_case': {'type': 'boolean'},
                },
                'required': ['pattern'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'fs_list',
            'description': '列出目录内容（名称/类型/大小/修改时间）。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string',
                             'description': '目录路径（默认工作区）'},
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'exec',
            'description': (
                '执行一条命令并返回 stdout/stderr/退出码。'
                '普通模式只能在工区内执行且禁止装包；'
                '专家模式可在任意目录执行、可装依赖。'
                '高危命令（rm -rf /、mkfs、dd 等）一律拦截。'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'command': {'type': 'string', 'description': '要执行的命令'},
                    'cwd': {'type': 'string',
                            'description': '工作目录（默认工作区）'},
                    'timeout': {'type': 'integer',
                                'description': '超时秒数（默认 60，最大 600）'},
                },
                'required': ['command'],
            },
        },
    },
]


# ══════════ 自更新工具（AI 改自己代码的唯一通道）══════════
SELF_TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'self_stage',
            'description': (
                '把新代码写入副本（不改线上）。这是修改本项目源码的第一步。'
                '源码文件禁止用 fs_write 直接改，必须走 stage→verify→apply。'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'path': {'type': 'string',
                             'description': '项目内相对路径，如 server/main.py'},
                    'content': {'type': 'string',
                                'description': '完整新内容'},
                },
                'required': ['path', 'content'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'self_verify',
            'description': (
                '校验已暂存的副本：Python 语法检查 + 子进程 import 测试。'
                '不通过则线上代码零影响。'),
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'self_apply',
            'description': (
                '应用暂存的改动：备份 → 原子替换 → 重启服务 → 健康检查。'
                '任一步失败自动回滚并重启，保证服务始终可用。'
                '这是让改动真正生效的唯一方式。'),
            'parameters': {
                'type': 'object',
                'properties': {
                    'restart': {'type': 'boolean',
                                'description': '是否重启服务（默认 true）'},
                    'wait': {'type': 'integer',
                             'description': '健康检查等待秒数，默认 45'},
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'self_rollback',
            'description': '回滚到指定备份版本（默认最新），并重启服务。',
            'parameters': {
                'type': 'object',
                'properties': {
                    'version': {'type': 'string',
                                'description': '备份版本号，如 20261116-114500'},
                },
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'self_status',
            'description': '查看自更新状态：待应用的副本、历史备份、服务健康。',
            'parameters': {'type': 'object', 'properties': {}},
        },
    },
]

TOOL_NAMES = {t['function']['name'] for t in TOOLS + SELF_TOOLS}


# ══════════ 源码保护闸门 ══════════
# AI 直接改项目源码 → 语法错/逻辑 bug → 重启即死，面板都打不开。
# 所以物理阻断：源码类文件禁止 fs_write / fs_edit，
# 必须走 self_stage → self_verify → self_apply 安全通道。
# 这不是靠提示词自觉，是代码层拦截。

SRC_EXT = ('.py', '.js', '.css', '.html')
SRC_DIRS = ('core/', 'llm/', 'rag/', 'server/', 'admin/')
SRC_ROOT_FILES = ('app.py', 'setup.py', 'reorg.py', 'check_contrast.py')


def is_source_file(path):
    """是否项目源码（需走安全通道）。"""
    p = str(path or '').replace('\\', '/')
    # 去掉工作区前缀
    for pre in ('/workspace/', 'I:/glassbox/', 'I:\\glassbox\\'):
        if p.startswith(pre) or p.startswith(pre.replace('/', '\\')):
            p = p[len(pre):]
            break
    p = p.lstrip('/')
    if not p.endswith(SRC_EXT):
        return False
    if p in SRC_ROOT_FILES:
        return True
    return any(p.startswith(d) for d in SRC_DIRS)


def _src_blocked(path):
    return _err(
        '禁止直接修改项目源码：' + str(path) + '。\n'
        '直接改会导致服务无法启动（当前进程仍跑旧代码，'
        '重启后起不来，面板都打不开）。\n'
        '正确做法：\n'
        '  1. self_stage(path, content)   写入副本\n'
        '  2. self_verify()               语法+import 校验\n'
        '  3. self_apply()                备份→替换→重启→健康检查\n'
        '     （失败会自动回滚）\n'
        '普通文件（日志、数据、笔记）仍可直接 fs_write。',
        path=str(path), needSelfUpdate=True)


# ══════════ 工具执行 ══════════

def _resolve(path, base=None):
    """把相对路径解析到工作区或指定 base。

    VM 模式（Linux）与本机模式（Windows）路径语义不同：
      VM    : /workspace 为根，相对路径拼成 /workspace/xxx
      本机  : 项目目录为根，abs 化
    """
    if PERM.is_vm_mode():
        ws = PERM.VM_WORKSPACE
        p = str(path or '').strip()
        if not p:
            return ws
        p = p.replace('\\', '/')
        if p.startswith(ws.rstrip('/')):
            return p                    # 已是工作区内绝对路径
        if p.startswith('/'):
            return p                    # 其他绝对路径（权限检查会拦）
        b = (base or ws).replace('\\', '/').rstrip('/')
        return f'{b}/{p}'

    if not path:
        return PERM.workspace()
    p = os.path.expanduser(str(path))
    if os.path.isabs(p):
        return os.path.abspath(p)
    root = base or PERM.workspace()
    return os.path.abspath(os.path.join(root, p))


def _err(msg, **kw):
    d = {'error': msg}
    d.update(kw)
    return d


def t_fs_read(args):
    path = _resolve(args.get('path'))
    ok, reason = PERM.check_read(path)
    if not ok:
        return _err(reason, path=path, denied=True)
    # VM 模式：走虚拟机
    if PERM.is_vm_mode():
        return _vm_read(path, args.get('offset') or 1,
                        args.get('limit') or 0)
    if not os.path.exists(path):
        return _err('文件不存在', path=path)
    if os.path.isdir(path):
        return _err('这是目录，用 fs_list', path=path)

    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except OSError as e:
        return _err(f'读取失败: {e}', path=path)

    offset = max(1, int(args.get('offset') or 1))
    limit = int(args.get('limit') or 0)
    sel = lines[offset - 1:]
    if limit > 0:
        sel = sel[:limit]

    out = []
    total_chars = 0
    for i, ln in enumerate(sel, offset):
        total_chars += len(ln)
        if total_chars > MAX_READ:
            out.append(f'... 已截断（超过 {MAX_READ} 字符）')
            break
        out.append(f'{i}: {ln.rstrip()}')

    return {
        'ok': True,
        'path': path,
        'totalLines': len(lines),
        'from': offset,
        'returned': len(sel),
        'content': '\n'.join(out),
        'backend': 'native',
    }


def t_fs_write(args):
    path = _resolve(args.get('path'))
    content = args.get('content')
    if content is None:
        return _err('content 不能为空')

    ok, reason = PERM.check_write(path)
    if not ok:
        return _err(reason, path=path, denied=True)

    # 源码文件：强制走安全通道（物理阻断，不靠自觉）
    if is_source_file(path):
        return _src_blocked(path)

    # VM 模式：写进虚拟机
    if PERM.is_vm_mode():
        SM = _vm()
        if not SM:
            return _err('smolvm 模块不可用')
        r = SM.write_file(path, content)
        if not r.get('ok'):
            return _err(f"写入失败: {(r.get('stderr') or '')[:200]}",
                        path=path)
        try:
            nb = int((r.get('stdout') or '0').strip())
        except ValueError:
            nb = len(content.encode('utf-8'))
        return {'path': path, 'bytes': nb, 'overwrote': False,
                'ok': True, 'backend': 'smolvm'}

    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        existed = os.path.exists(path)
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(content)
        return {
            'path': path,
            'bytes': len(content.encode('utf-8')),
            'overwrote': existed,
            'ok': True,
            'backend': 'native',
        }
    except OSError as e:
        return _err(f'写入失败: {e}', path=path)


def t_fs_edit(args):
    path = _resolve(args.get('path'))
    old = args.get('old')
    new = args.get('new')
    replace_all = bool(args.get('all'))

    if old is None or new is None:
        return _err('old 和 new 都必填')
    if old == new:
        return _err('old 与 new 相同，无需修改')

    ok, reason = PERM.check_write(path)
    if not ok:
        return _err(reason, path=path, denied=True)

    # 源码文件：强制走安全通道
    if is_source_file(path):
        return _src_blocked(path)

    # VM 模式：用 python 在 guest 内做替换（保证唯一性与计数）
    if PERM.is_vm_mode():
        import base64 as _b64
        b_old = _b64.b64encode(old.encode()).decode()
        b_new = _b64.b64encode(new.encode()).decode()
        py = (
            'import base64,io,sys\n'
            f'p={path!r}\n'
            f'o=base64.b64decode({b_old!r}).decode()\n'
            f'n=base64.b64decode({b_new!r}).decode()\n'
            't=open(p,encoding="utf-8",errors="replace").read()\n'
            'c=t.count(o)\n'
            'if c==0: print("NOMATCH"); sys.exit(2)\n'
            f'ra={bool(replace_all)!r}\n'
            'if c>1 and not ra: print(f"MULTI:{c}"); sys.exit(3)\n'
            't2=t.replace(o,n) if ra else t.replace(o,n,1)\n'
            'open(p,"w",encoding="utf-8",newline="\\n").write(t2)\n'
            'print("OK:"+(str(c) if ra else "1"))\n'
        )
        import shlex as _sh
        cmd = f'python3 -c {_sh.quote(py)}'
        r = _vm_exec(cmd, timeout=120)
        out = (r.get('stdout') or '').strip()
        err = (r.get('stderr') or '').strip()
        if 'NOMATCH' in out:
            return _err('未找到要替换的文本', path=path)
        if out.startswith('MULTI:'):
            return _err(f'匹配到 {out.split(":")[1]} 处，不唯一。'
                        '请提供更长的上下文，或传 all=true 全部替换',
                        path=path, matches=int(out.split(':')[1]))
        if not r.get('ok') or not out.startswith('OK:'):
            return _err(f'替换失败: {(err or out)[:200]}', path=path)
        try:
            n_rep = int(out.split(':')[1])
        except (ValueError, IndexError):
            n_rep = 1
        return {'path': path, 'replacements': n_rep, 'ok': True,
                'backend': 'smolvm'}

    if not os.path.exists(path):
        return _err('文件不存在', path=path)

    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            text = f.read()
    except OSError as e:
        return _err(f'读取失败: {e}', path=path)

    cnt = text.count(old)
    if cnt == 0:
        return _err('未找到要替换的文本', path=path)
    if cnt > 1 and not replace_all:
        return _err(f'匹配到 {cnt} 处，不唯一。'
                    '请提供更长的上下文，或传 all=true 全部替换',
                    path=path, matches=cnt)

    newtext = text.replace(old, new) if replace_all \
        else text.replace(old, new, 1)

    try:
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(newtext)
        return {
            'path': path,
            'replacements': cnt if replace_all else 1,
            'ok': True,
            'backend': 'native',
        }
    except OSError as e:
        return _err(f'写入失败: {e}', path=path)


def t_fs_glob(args):
    pattern = str(args.get('pattern') or '').strip()
    if not pattern:
        return _err('pattern 不能为空')

    base = _resolve(args.get('base') or '')
    ok, reason = PERM.check_read(base)
    if not ok:
        return _err(reason, base=base, denied=True)

    # VM 模式：用 find 找
    if PERM.is_vm_mode():
        # **/*.py → -name '*.py'
        nm = pattern.split('/')[-1] if '/' in pattern else pattern
        cmd = (f"find {_shq(base)} -type f -name {_shq(nm)} "
               f"-not -path '*/.git/*' -not -path '*/node_modules/*' "
               f"-not -path '*/__pycache__/*' 2>/dev/null | head -500")
        r = _vm_exec(cmd, timeout=90)
        files = []
        pre = base.rstrip('/') + '/'
        for ln in (r.get('stdout') or '').split('\n'):
            ln = ln.strip()
            if not ln:
                continue
            files.append(ln[len(pre):] if ln.startswith(pre) else ln)
        return {'ok': True, 'base': base, 'pattern': pattern,
                'count': len(files), 'files': files,
                'truncated': len(files) >= 500,
                'backend': 'smolvm'}

    if not os.path.isdir(base):
        return _err('base 不是目录', base=base)

    # 把 ** 模式转成逐层遍历
    hits = []
    depth = 0
    for root, dirs, files in os.walk(base):
        depth = root[len(base):].count(os.sep)
        if depth > 12:
            dirs[:] = []
            continue
        # 跳过常见大目录
        dirs[:] = [d for d in dirs if d not in (
            '.git', '__pycache__', 'node_modules', '.venv',
            '.glassbox', 'dist', 'build')]
        for fn in files:
            rel = os.path.relpath(os.path.join(root, fn), base)
            rel = rel.replace(os.sep, '/')
            if fnmatch.fnmatch(rel, pattern) or fnmatch.fnmatch(fn, pattern):
                hits.append(rel)
                if len(hits) >= 500:
                    break
        if len(hits) >= 500:
            break

    hits.sort()
    return {
        'ok': True,
        'base': base,
        'pattern': pattern,
        'count': len(hits),
        'files': hits[:500],
        'truncated': len(hits) >= 500,
        'backend': 'native',
    }


def t_fs_grep(args):
    pattern = str(args.get('pattern') or '').strip()
    if not pattern:
        return _err('pattern 不能为空')

    try:
        rx = re.compile(pattern,
                        0 if args.get('ignore_case') else re.I)
    except re.error as e:
        return _err(f'正则无效: {e}')

    base = _resolve(args.get('path') or '')
    ok, reason = PERM.check_read(base)
    if not ok:
        return _err(reason, base=base, denied=True)

    include = str(args.get('include') or '*')

    # VM 模式：用 grep -rn
    if PERM.is_vm_mode():
        flags = '-rniE' if args.get('ignore_case') else '-rnE'
        inc = f' --include={_shq(include)}' if include != '*' else ''
        cmd = (f'grep {flags}{inc} -- {_shq(pattern)} {_shq(base)} '
               f'2>/dev/null | head -{MAX_GREP}')
        r = _vm_exec(cmd, timeout=120)
        hits = []
        pre = base.rstrip('/') + '/'
        for ln in (r.get('stdout') or '').split('\n'):
            if not ln:
                continue
            hits.append(ln[len(pre):] if ln.startswith(pre) else ln)
        return {'ok': True, 'base': base, 'pattern': pattern,
                'include': include, 'filesScanned': 0,
                'count': len(hits), 'matches': hits,
                'truncated': len(hits) >= MAX_GREP,
                'backend': 'smolvm'}
    hits = []
    scanned = 0
    for root, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in (
            '.git', '__pycache__', 'node_modules', '.venv',
            '.glassbox', 'dist', 'build')]
        for fn in files:
            if not fnmatch.fnmatch(fn, include):
                continue
            p = os.path.join(root, fn)
            try:
                if os.path.getsize(p) > 2 * 1024 * 1024:
                    continue
                with open(p, 'r', encoding='utf-8',
                          errors='replace') as f:
                    for i, line in enumerate(f, 1):
                        if rx.search(line):
                            rel = os.path.relpath(p, base)
                            hits.append(f'{rel}:{i}: {line.rstrip()[:200]}')
                            if len(hits) >= MAX_GREP:
                                break
            except (OSError, UnicodeError):
                continue
            scanned += 1
            if len(hits) >= MAX_GREP:
                break
        if len(hits) >= MAX_GREP:
            break

    return {
        'ok': True,
        'base': base,
        'pattern': pattern,
        'include': include,
        'filesScanned': scanned,
        'count': len(hits),
        'matches': hits,
        'truncated': len(hits) >= MAX_GREP,
        'backend': 'native',
    }


def t_fs_list(args):
    path = _resolve(args.get('path') or '')
    ok, reason = PERM.check_read(path)
    if not ok:
        return _err(reason, path=path, denied=True)

    # VM 模式：用 ls 解析
    if PERM.is_vm_mode():
        r = _vm_exec(f'ls -la --time-style=+%s {_shq(path)} 2>/dev/null',
                     timeout=60)
        if not r.get('ok'):
            return _err('目录不存在或不可读', path=path)
        items = []
        for ln in (r.get('stdout') or '').split('\n'):
            parts = ln.split()
            if len(parts) < 7 or parts[0].startswith('total'):
                continue
            name = ' '.join(parts[6:])
            if name in ('.', '..'):
                continue
            try:
                items.append({
                    'name': name,
                    'dir': parts[0].startswith('d'),
                    'size': int(parts[4]) if parts[4].isdigit() else 0,
                    'mtime': int(parts[5]) if parts[5].isdigit() else 0,
                })
            except (ValueError, IndexError):
                continue
        return {'ok': True, 'path': path,
                'count': len(items[:MAX_LIST]),
                'items': items[:MAX_LIST], 'backend': 'smolvm'}

    if not os.path.isdir(path):
        return _err('不是目录', path=path)

    items = []
    try:
        for n in sorted(os.listdir(path))[:MAX_LIST]:
            p = os.path.join(path, n)
            try:
                st = os.stat(p)
                items.append({
                    'name': n,
                    'dir': os.path.isdir(p),
                    'size': st.st_size,
                    'mtime': int(st.st_mtime),
                })
            except OSError:
                items.append({'name': n, 'dir': False, 'size': 0, 'mtime': 0})
    except OSError as e:
        return _err(f'列目录失败: {e}', path=path)

    return {'ok': True, 'path': path, 'count': len(items),
            'items': items, 'backend': 'native'}


def t_exec(args):
    cmd = str(args.get('command') or '').strip()
    if not cmd:
        return _err('command 不能为空')

    cwd = _resolve(args.get('cwd') or '')
    ok, reason = PERM.check_exec(cmd, cwd)
    if not ok:
        return _err(reason, command=cmd, cwd=cwd, denied=True)

    timeout = min(max(1, int(args.get('timeout') or 60)), 600)

    from core import executor as EX
    ex, note = EX.get()
    r = ex.run(cmd, cwd=cwd, timeout=timeout)
    out = dict(r)
    if note:
        out['note'] = note
    return out


# ══════════ VM 后端 ══════════

def _vm():
    """取 smolvm 模块（惰性）。"""
    try:
        from core import smolvm as SM
        return SM
    except ImportError:
        try:
            import smolvm as SM
            return SM
        except ImportError:
            return None


def _vm_exec(cmd, timeout=60):
    """在 VM 里跑 shell 命令。"""
    SM = _vm()
    if not SM:
        return _err('smolvm 模块不可用')
    r = SM.exec_cmd(cmd, timeout=timeout)
    return r


def _vm_read(path, offset=1, limit=0):
    """VM 内读文件（带行号，与本地版格式一致）。"""
    # 用 sed 截取，避免整文件传输
    start = max(1, int(offset))
    if limit and int(limit) > 0:
        end = start + int(limit) - 1
        cmd = (f"wc -l < {_shq(path)} 2>/dev/null; "
               f"sed -n '{start},{end}p' {_shq(path)} | "
               f"awk -v s={start} '{{printf \"%d: %s\\n\", s+NR-1, $0}}'")
    else:
        cmd = (f"wc -l < {_shq(path)} 2>/dev/null; "
               f"awk '{{printf \"%d: %s\\n\", NR, $0}}' {_shq(path)}")
    r = _vm_exec(cmd, timeout=120)
    if not r.get('ok'):
        err = (r.get('stderr') or '').strip()
        if 'No such file' in err:
            return _err('文件不存在', path=path)
        return _err(f'读取失败: {err[:200]}', path=path)

    out = r.get('stdout') or ''
    lines = out.split('\n')
    total = 0
    try:
        total = int(lines[0].strip() or 0)
    except (ValueError, IndexError):
        pass
    body = '\n'.join(lines[1:]).rstrip('\n')
    if total == 0 and not body:
        return _err('文件为空或不存在', path=path)
    return {
        'ok': True,
        'path': path,
        'totalLines': total,
        'from': start,
        'content': body[:MAX_READ],
        'backend': 'smolvm',
    }


def _shq(s):
    """shell 单引号。"""
    return "'" + str(s).replace("'", "'\\''") + "'"


# ══════════ 自更新工具实现 ══════════

def _su():
    """惰性导入 selfupdate。"""
    try:
        from core import selfupdate as SU
        return SU
    except ImportError:
        try:
            import selfupdate as SU
            return SU
        except ImportError:
            return None


def t_self_stage(args):
    SU = _su()
    if not SU:
        return _err('selfupdate 模块不可用')
    rel = str(args.get('path') or '').strip()
    content = args.get('content')
    if not rel or content is None:
        return _err('path 与 content 都必填')
    r = SU.stage(rel, content)
    if r.get('ok'):
        r['next'] = '请调用 self_verify 校验'
    return r


def t_self_verify(args):
    SU = _su()
    if not SU:
        return _err('selfupdate 模块不可用')
    return SU.verify()


def t_self_apply(args):
    SU = _su()
    if not SU:
        return _err('selfupdate 模块不可用')
    do_restart = args.get('restart')
    if do_restart is None:
        do_restart = True
    wait = int(args.get('wait') or 45)
    return SU.self_apply(restart_service=bool(do_restart), wait=wait)


def t_self_rollback(args):
    SU = _su()
    if not SU:
        return _err('selfupdate 模块不可用')
    r = SU.rollback(args.get('version') or None)
    if r.get('ok'):
        rs = SU.restart(wait=45)
        r['restart'] = rs
    return r


def t_self_status(args):
    SU = _su()
    if not SU:
        return _err('selfupdate 模块不可用')
    return SU.status()


HANDLERS = {
    'fs_read': t_fs_read,
    'fs_write': t_fs_write,
    'fs_edit': t_fs_edit,
    'fs_glob': t_fs_glob,
    'fs_grep': t_fs_grep,
    'fs_list': t_fs_list,
    'exec': t_exec,
    'self_stage': t_self_stage,
    'self_verify': t_self_verify,
    'self_apply': t_self_apply,
    'self_rollback': t_self_rollback,
    'self_status': t_self_status,
}


def is_fs_tool(name):
    return name in TOOL_NAMES


def run(name, args):
    """执行工具。返回 dict。

    返回值里的 path 一律回显「调用方传入的原始路径」，
    实际解析后的绝对路径放在 resolvedPath。

    为什么：模型请求 fs_write('notes/a.md')，若返回
    '/workspace/notes/a.md'（VM 内绝对路径），模型会认为路径变了、
    可能没写成功，于是反复探查同一件事，永远写不下去。
    """
    h = HANDLERS.get(name)
    if not h:
        return _err(f'未知工具: {name}')
    a = args if isinstance(args, dict) else {}

    # 记住调用方传入的原始路径
    orig_path = a.get('path')
    orig_base = a.get('base')

    try:
        res = h(a)
    except Exception as e:
        return _err(f'{type(e).__name__}: {e}')

    # 路径回显修正
    if isinstance(res, dict) and res.get('ok'):
        rp = res.get('path')
        if orig_path and rp and rp != orig_path:
            res['resolvedPath'] = rp
            res['path'] = orig_path
        rb = res.get('base')
        if orig_base and rb and rb != orig_base:
            res['resolvedBase'] = rb
            res['base'] = orig_base
    return res


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    print('真实执行工具:')
    for t in TOOLS:
        fn = t['function']
        print(f'  {fn["name"]:<12} {fn["description"][:56]}')
    print()
    print('自测:')
    r = run('fs_list', {})
    print(f'  fs_list  工作区: {r.get("count", r.get("error"))} 项')
    r = run('fs_read', {'path': 'ver', 'limit': 3})
    print(f'  fs_read  ver: {r.get("content", r.get("error"))!r}')
    r = run('fs_glob', {'pattern': '*.py'})
    print(f'  fs_glob  *.py: {r.get("count")} 个')
    r = run('exec', {'command': 'echo hello'})
    print(f'  exec     echo: ok={r.get("ok")} out={r.get("stdout","").strip()!r}')
