#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""权限模式：普通（工作区）与专家（全系统）。

需求的本质
==========
  不是"给商业客户做两档产品"，而是**自己能用的工具**。

  商业客户端的商业模式是消耗越多收入越高，所以它们：
    · 把全量上下文反复发送
    · 不做历史压缩
    · 不关心 token 成本

  而 GlassBox 的核心价值恰恰是**杜绝这类智商税**：
    · 提示词治理省 99.9%
    · 历史 diff 保持恒定
    · 成本透明可见

  所以要区分两种权限：
    普通模式  工作区完全权限 —— 给外部客户端/他人用
    专家模式  全系统权限     —— 自己给自己写项目用

两档差异
========
  ┌──────────────┬──────────┬──────────┐
  │ 能力         │ 普通     │ 专家     │
  ├──────────────┼──────────┼──────────┤
  │ 读工作区内   │ ✓        │ ✓        │
  │ 写工作区内   │ ✓        │ ✓        │
  │ 执行命令     │ ✓ 受限   │ ✓ 不限   │
  │ 读系统任意   │ ✗        │ ✓        │
  │ 写系统任意   │ ✗        │ ✓        │
  │ 删除文件     │ ✗        │ ✓        │
  │ 访问 ~/.ssh  │ ✗        │ ✓        │
  │ 装依赖/包    │ ✗        │ ✓        │
  │ 改系统配置   │ ✗        │ ✓        │
  └──────────────┴──────────┴──────────┘

安全设计
========
  专家模式不是"关掉所有检查"，而是「授权范围扩大 + 危险操作仍要求确认」：
    · 删除系统路径仍拦截（/etc、C:\\Windows 等）
    · 强制要求显式写 config 才生效，不会误开
    · 每次专家模式操作记审计日志
"""
import os
import re
import sys

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP

MODE_NORMAL = 'normal'
MODE_EXPERT = 'expert'
CONFIG_KEY = 'permissionMode'

# VM 模式下的工作区（Linux 路径，在虚拟机内）
VM_WORKSPACE = '/workspace'

# ── 普通模式：工作区完全权限 ──
# 相对路径按工作区解析；绝对路径必须在工作区内
NORMAL_RULES = {
    'readAnywhere': False,      # 只能读工作区
    'writeAnywhere': False,     # 只能写工作区
    'delete': False,            # 不能删
    'execCommands': True,       # 可执行命令（受 cwd 限制）
    'execAnyCwd': False,        # 只能在工作区内执行
    'installPackages': False,   # 不能装包
    'networkAccess': True,      # 可联网（调模型需要）
    'maxFileBytes': 8 * 1024 * 1024,   # 单文件读上限 8MB
}

# ── 专家模式：全系统 ──
EXPERT_RULES = {
    'readAnywhere': True,
    'writeAnywhere': True,
    'delete': True,
    'execCommands': True,
    'execAnyCwd': True,
    'installPackages': True,
    'networkAccess': True,
    'maxFileBytes': 64 * 1024 * 1024,
}

# 即使专家模式也禁止的危险目标（防手滑毁系统）
DANGER_PATHS = [
    r'^[A-Za-z]:\\Windows',
    r'^[A-Za-z]:\\Program Files',
    r'^[A-Za-z]:\\Program Files \(x86\)',
    r'^/etc/(passwd|shadow|sudoers)',
    r'^/boot',
    r'^/sys',
    r'^/proc/sys',
    r'^[A-Za-z]:\\(\$Recycle|System Volume Information)',
]

# 即使专家模式也禁止的危险命令（只防最危险的）
DANGER_CMDS = [
    r'\brm\s+-rf\s+/\s*$',
    r'\bformat\s+[A-Za-z]:',
    r'\bmkfs\.',
    r'\bdd\s+if=.*of=/dev/[sh]d',
    r'Remove-Item.*-Recurse.*-Force.*[A-Za-z]:\\(\s|$)',
    r'\bdel\s+/[fs].*[A-Za-z]:\\\*',
]


def current(cfg=None):
    """读取当前权限模式。"""
    if cfg is None:
        try:
            from core import config
            cfg = config.load()
        except Exception:
            cfg = {}
    gov = cfg.get('governance') or {}
    m = str(gov.get(CONFIG_KEY) or MODE_NORMAL).lower()
    return m if m in (MODE_NORMAL, MODE_EXPERT) else MODE_NORMAL


def rules_for(mode):
    """返回该模式的权限规则。"""
    return dict(EXPERT_RULES if mode == MODE_EXPERT else NORMAL_RULES)


def workspace():
    """工作区根目录。

    VM 模式下返回 Linux 路径（如 /workspace），
    因为那时所有文件操作都发生在虚拟机里。
    """
    try:
        from core import mode as MODE
        if MODE.current() == MODE.MODE_VM:
            return VM_WORKSPACE
    except Exception:
        pass
    return os.path.abspath(GP.PROJECT_DIR)


def is_vm_mode():
    """当前是否 VM 模式（决定路径语义）。"""
    try:
        from core import mode as MODE
        return MODE.current() == MODE.MODE_VM
    except Exception:
        return False


def _is_dangerous_path(path):
    """是否为禁改路径（专家模式也拦）。"""
    p = os.path.abspath(path).replace('/', '\\') if os.name == 'nt' \
        else os.path.abspath(path)
    for pat in DANGER_PATHS:
        if os.name == 'nt':
            if re.match(pat.replace('/', '\\\\'), p, re.I):
                return True
        else:
            if re.match(pat, p):
                return True
    return False


def _inside_workspace(path):
    """路径是否在工作区内。

    VM 模式用 POSIX 语义（纯字符串前缀比较），
    本机模式用 os.path.commonpath（含盘符判断）。

    注意：VM 模式下绝不能调 os.path.abspath ——
    Windows 上它会把 '/workspace/x' 变成 'I:\\workspace\\x'，
    导致前缀比较必然失败。
    """
    try:
        if is_vm_mode():
            ws = VM_WORKSPACE.rstrip('/')
            p = str(path).replace('\\', '/').rstrip('/') or '/'
            if not p.startswith('/'):
                return False
            return p == ws or p.startswith(ws + '/')

        ws = workspace()
        p = os.path.abspath(path)
        if os.name == 'nt':
            if os.path.splitdrive(p)[0].lower() != \
                    os.path.splitdrive(ws)[0].lower():
                return False
        return os.path.commonpath([ws, p]) == ws
    except (ValueError, OSError):
        return False


def check_read(path, mode=None):
    """检查能否读某路径。返回 (ok, reason)。"""
    mode = mode or current()
    r = rules_for(mode)
    vm = is_vm_mode()
    # VM 模式用 POSIX 路径，绝不做 abspath（Windows 会加盘符）
    p = str(path).replace('\\', '/') if vm else os.path.abspath(path)

    if not r['readAnywhere'] and not _inside_workspace(p):
        return False, (f'普通模式只能读工作区内文件。'
                       f'工作区: {workspace()}')

    if not vm and _is_dangerous_path(p) and mode != MODE_EXPERT:
        return False, '该路径不在允许范围内'

    # 敏感路径：普通模式一律禁止（即使在工作区内）
    if mode == MODE_NORMAL:
        for frag in ('.ssh', '.aws', '.kube', 'id_rsa', 'credentials'):
            if frag in p.lower():
                return False, f'普通模式禁止读取敏感路径（含 {frag}）'

    if not vm:
        try:
            if os.path.getsize(p) > r['maxFileBytes']:
                return False, f'文件超过 {r["maxFileBytes"]//1048576}MB 上限'
        except OSError:
            pass

    return True, ''


def check_write(path, mode=None):
    """检查能否写某路径。返回 (ok, reason)。"""
    mode = mode or current()
    r = rules_for(mode)
    vm = is_vm_mode()
    p = str(path).replace('\\', '/') if vm else os.path.abspath(path)

    if not r['writeAnywhere'] and not _inside_workspace(p):
        return False, (f'普通模式只能写工作区内文件。'
                       f'工作区: {workspace()}')

    if not vm and _is_dangerous_path(p):
        return False, '禁止写入系统关键路径'

    # VM 模式：即使专家模式也保护 / 关键系统目录
    if vm and mode == MODE_EXPERT:
        for d in ('/etc', '/boot', '/sys', '/proc'):
            if p == d or p.startswith(d + '/'):
                return False, f'禁止写入系统目录 {d}'

    return True, ''


def check_delete(path, mode=None):
    """检查能否删某路径。普通模式直接禁止。"""
    mode = mode or current()
    r = rules_for(mode)
    if not r['delete']:
        return False, '普通模式禁止删除文件'
    vm = is_vm_mode()
    p = str(path).replace('\\', '/') if vm else os.path.abspath(path)
    if not vm and _is_dangerous_path(p):
        return False, '禁止删除系统关键路径'
    if p.rstrip('/') == workspace().rstrip('/'):
        return False, '禁止删除工作区根目录'
    return True, ''


def check_exec(cmd, cwd=None, mode=None):
    """检查能否执行命令。返回 (ok, reason)。"""
    mode = mode or current()
    r = rules_for(mode)

    if not r['execCommands']:
        return False, '该模式禁止执行命令'

    # 危险命令：任何模式都拦
    low = (cmd or '').lower()
    for pat in DANGER_CMDS:
        if re.search(pat, low, re.I):
            return False, '检测到高危命令，已拦截'

    # 普通模式：cwd 必须在工作区内
    if not r['execAnyCwd']:
        vm = is_vm_mode()
        cw = (str(cwd or workspace()).replace('\\', '/')
              if vm else os.path.abspath(cwd or workspace()))
        if not _inside_workspace(cw):
            return False, (f'普通模式只能在以下目录执行: {workspace()}')

    return True, ''


def check_install(pkg, mode=None):
    """检查能否安装依赖。"""
    mode = mode or current()
    if not rules_for(mode)['installPackages']:
        return False, '普通模式禁止安装依赖'
    return True, ''


def describe(mode=None):
    """诊断信息，供面板显示。"""
    mode = mode or current()
    r = rules_for(mode)
    ws = workspace()
    return {
        'mode': mode,
        'isExpert': mode == MODE_EXPERT,
        'workspace': ws,
        'rules': r,
        'allowed': {
            'readWorkspace': True,
            'writeWorkspace': True,
            'readSystem': r['readAnywhere'],
            'writeSystem': r['writeAnywhere'],
            'delete': r['delete'],
            'execInWorkspace': r['execCommands'],
            'execAnywhere': r['execAnyCwd'],
            'installPackages': r['installPackages'],
            'network': r['networkAccess'],
        },
        'blocked': {
            'dangerPaths': DANGER_PATHS,
            'dangerCmds': DANGER_CMDS,
        },
    }


if __name__ == '__main__':
    import json

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    for m in (MODE_NORMAL, MODE_EXPERT):
        print('=' * 60)
        print(f'{m} 模式')
        print('=' * 60)
        d = describe(m)
        for k, v in d['allowed'].items():
            print(f'  {k:<20} {"✓" if v else "✗"}')
        print()

    # 自测
    print('=' * 60)
    print('权限检查自测')
    print('=' * 60)
    ws = workspace()
    cases = [
        ('read  工作区内', check_read(os.path.join(ws, 'README.md'), MODE_NORMAL)),
        ('write 工作区内', check_write(os.path.join(ws, 'x.txt'), MODE_NORMAL)),
        ('read  系统路径', check_read('C:\\Windows\\win.ini', MODE_NORMAL)),
        ('read  系统路径(专家)', check_read('C:\\Windows\\win.ini', MODE_EXPERT)),
        ('write 系统路径', check_write('C:\\Windows\\x.txt', MODE_EXPERT)),
        ('delete 任意', check_delete(os.path.join(ws, 'x.txt'), MODE_NORMAL)),
        ('exec  正常', check_exec('echo hi', ws, MODE_NORMAL)),
        ('exec  危险', check_exec('rm -rf /', ws, MODE_EXPERT)),
        ('install', check_install('requests', MODE_NORMAL)),
    ]
    for name, (ok, reason) in cases:
        print(f'  {name:<24} {"✓ 允许" if ok else "✗ " + reason[:40]}')
