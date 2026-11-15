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

TOOL_NAMES = {t['function']['name'] for t in TOOLS}


# ══════════ 工具执行 ══════════

def _resolve(path, base=None):
    """把相对路径解析到工作区或指定 base。"""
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
        'path': path,
        'totalLines': len(lines),
        'from': offset,
        'returned': len(sel),
        'content': '\n'.join(out),
    }


def t_fs_write(args):
    path = _resolve(args.get('path'))
    content = args.get('content')
    if content is None:
        return _err('content 不能为空')

    ok, reason = PERM.check_write(path)
    if not ok:
        return _err(reason, path=path, denied=True)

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
        'base': base,
        'pattern': pattern,
        'count': len(hits),
        'files': hits[:500],
        'truncated': len(hits) >= 500,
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
        'base': base,
        'pattern': pattern,
        'include': include,
        'filesScanned': scanned,
        'count': len(hits),
        'matches': hits,
        'truncated': len(hits) >= MAX_GREP,
    }


def t_fs_list(args):
    path = _resolve(args.get('path') or '')
    ok, reason = PERM.check_read(path)
    if not ok:
        return _err(reason, path=path, denied=True)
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

    return {'path': path, 'count': len(items), 'items': items}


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


HANDLERS = {
    'fs_read': t_fs_read,
    'fs_write': t_fs_write,
    'fs_edit': t_fs_edit,
    'fs_glob': t_fs_glob,
    'fs_grep': t_fs_grep,
    'fs_list': t_fs_list,
    'exec': t_exec,
}


def is_fs_tool(name):
    return name in TOOL_NAMES


def run(name, args):
    """执行工具。返回 dict。"""
    h = HANDLERS.get(name)
    if not h:
        return _err(f'未知工具: {name}')
    try:
        return h(args if isinstance(args, dict) else {})
    except Exception as e:
        return _err(f'{type(e).__name__}: {e}')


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
