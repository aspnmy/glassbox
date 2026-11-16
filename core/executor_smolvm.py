#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 executor 的 VM 后端从 SSH 换成 smolvm。

为什么换
========
  原 VMExecutor 走 SSH 连 QEMU 里的 Debian —— 那条路已废弃：
    · QEMU + WHPX 在 `-cpu max` 下崩溃
    · 装系统要手工 10 分钟
    · SSH 握手 +800ms

  smolvm 实测：
    · 冷启动 8s（rootfs 已备）
    · exec 中位 189ms
    · 无需 SSH、无需 WSL

  接口保持完全一致，上层零改动。

注意：不依赖 WSL
================
  本文件所有实现只用 Windows 原生能力 + smolvm.exe。
  镜像获取走 registry HTTP API 自己解 tar，不经 docker/WSL。
"""
import os
import sys

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core.executor import BaseExecutor, Result
from core import smolvm as SM


class SmolvmExecutor(BaseExecutor):
    """在 smolvm 轻量 VM 里执行（Linux 环境）。"""

    name = 'smolvm'

    def __init__(self, machine=None):
        self.machine = machine or SM.DEFAULT_NAME

    def available(self):
        ok, _why = SM.available()
        if not ok:
            return False
        # 有机器记录才算可用（未 create 时回退 native）
        return SM.find(self.machine) is not None

    def run(self, cmd, cwd=None, timeout=60, shell=True):
        if isinstance(cmd, str):
            r = SM.exec_cmd(cmd, name=self.machine,
                            timeout=timeout, cwd=cwd, shell=shell)
        else:
            r = SM.exec_cmd(list(cmd), name=self.machine,
                            timeout=timeout, cwd=cwd, shell=False)
        # SM 返回的 code 可能是 -1（超时）/-2/-3（内部错误）
        code = int(r.get('code', 0))
        if code == -2:
            code = -1          # 归一到超时码
        return Result(r.get('ok', False), code,
                      r.get('stdout', ''), r.get('stderr', ''),
                      r.get('ms', 0), self.name,
                      r.get('cmd', ''))

    def write_file(self, path, content):
        r = SM.write_file(path, content, name=self.machine)
        return Result(r.get('ok', False), int(r.get('code', 0)),
                      r.get('stdout', ''), r.get('stderr', ''),
                      r.get('ms', 0), self.name, f'write {path}')

    def read_file(self, path):
        r = SM.read_file(path, name=self.machine)
        return Result(r.get('ok', False), int(r.get('code', 0)),
                      r.get('stdout', ''), r.get('stderr', ''),
                      r.get('ms', 0), self.name, f'read {path}')

    def list_dir(self, path='.'):
        r = SM.list_dir(path, name=self.machine)
        return Result(r.get('ok', False), int(r.get('code', 0)),
                      r.get('stdout', ''), r.get('stderr', ''),
                      r.get('ms', 0), self.name, f'ls {path}')

    def info(self):
        d = SM.describe()
        return {
            'name': self.name,
            'available': self.available(),
            'machine': self.machine,
            'state': d.get('state', ''),
            'image': d.get('image', ''),
        }


# ══════════ 生命周期（供面板/端点调用） ══════════

def prepare(password=None, user=None):
    """首次准备：下载 rootfs（如果还没有）。

    不依赖 WSL / docker —— 直接走 registry v2 API。
    """
    if os.path.isdir(SM.rootfs_dir()) and \
            os.path.exists(os.path.join(SM.rootfs_dir(), 'usr')):
        return {'ok': True, 'skipped': True,
                'path': SM.rootfs_dir(), 'message': 'rootfs 已存在'}

    return SM.pull_rootfs(user=user, password=password)


def ensure_machine(cpus=None, mem=None, storage=None, timeout=900):
    """确保机器存在且在跑。"""
    name = SM.DEFAULT_NAME
    m = SM.find(name)
    if not m:
        r = SM.create(name, cpus=cpus or SM.DEFAULT_CPUS,
                      mem=mem or SM.DEFAULT_MEM,
                      storage=storage or SM.DEFAULT_STORAGE)
        if not r['ok']:
            return {'ok': False, 'step': 'create',
                    'output': r.get('output', '')}
    if SM.is_running(name):
        return {'ok': True, 'step': 'running', 'message': '已在运行'}

    r = SM.start(name, timeout=timeout)
    return {'ok': r['ok'], 'step': 'start',
            'output': r.get('output', ''),
            'ms': r.get('ms', 0)}


def describe_all():
    """面板用：VM 模式完整状态。"""
    ok, why = SM.available()
    rootfs = SM.rootfs_dir()
    has_rootfs = os.path.isdir(rootfs) and \
        os.path.exists(os.path.join(rootfs, 'usr'))
    m = SM.find(SM.DEFAULT_NAME)
    return {
        'available': ok,
        'reason': why,
        'home': SM.home(),
        'rootfsReady': has_rootfs,
        'rootfsPath': rootfs,
        'image': SM.image_ref(),
        'machineExists': m is not None,
        'state': SM.state_of(SM.DEFAULT_NAME),
        'running': SM.is_running(SM.DEFAULT_NAME),
        'registry': f'{SM.REGISTRY}/{SM.REGISTRY_REPO}:{SM.REGISTRY_TAG}',
        'resources': {
            'cpus': SM.DEFAULT_CPUS,
            'memMB': SM.DEFAULT_MEM,
            'storageGB': SM.DEFAULT_STORAGE,
        },
    }


if __name__ == '__main__':
    import json

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    print(json.dumps(describe_all(), ensure_ascii=False, indent=1))
    ex = SmolvmExecutor()
    print()
    print(f'available: {ex.available()}')
    if ex.available():
        r = ex.run('uname -a && python3 --version')
        print(f'run ok={r["ok"]} {r["ms"]}ms')
        print(r['stdout'].strip())
