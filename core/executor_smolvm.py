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
    """首次准备：下载镜像（如果还没有）。

    不依赖 WSL / docker —— 直接走 registry v2 API，
    构造 docker-save 归档（文件名安全，由 guest 解压）。

    凭据来源优先级：
      user/password 参数 → 环境变量 → 内置默认（内网 robot 账号）
    """
    t = SM.image_tar()
    if os.path.exists(t) and os.path.getsize(t) > 1048576:
        return {'ok': True, 'skipped': True, 'path': t,
                'sizeMB': round(os.path.getsize(t) / 1048576, 1),
                'message': '镜像归档已存在'}

    u = (user or os.environ.get('GLASSBOX_REG_USER')
         or SM.DEFAULT_REG_USER)
    p = (password or os.environ.get('GLASSBOX_REG_PASS')
         or SM.DEFAULT_REG_PASS)
    return SM.pull_rootfs(user=u, password=p)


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
        SM.ensure_port(name)      # 老机器补端口
        return {'ok': True, 'step': 'running', 'message': '已在运行'}

    r = SM.start(name, timeout=timeout)
    if r['ok']:
        SM.ensure_port(name)
    return {'ok': r['ok'], 'step': 'start',
            'output': r.get('output', ''),
            'ms': r.get('ms', 0)}


def bootstrap(progress=None, user=None, password=None,
              install_jupyter=True, timeout=900):
    """一键准备 VM —— 幂等，可反复调用。

    完整流程（全部自动，无人工步骤）：
      1. rootfs 不存在 → 从内网 registry 下载层并拼装
      2. 机器不存在   → machine create
      3. 机器未运行   → machine start
      4. JupyterLab 缺失 → apt/pip 安装 + 后台启动
      5. 返回可直接访问的地址

    progress(dict) 回调用于面板显示进度。
    返回 {ok, steps:[{step, ok, ms, note}], url, vm:{...}}
    """
    steps = []

    def _emit(step, ok=True, ms=0, note=''):
        rec = {'step': step, 'ok': ok, 'ms': int(ms), 'note': note}
        steps.append(rec)
        if progress:
            try:
                progress(rec)
            except Exception:
                pass

    # ① rootfs
    r = prepare(user=user, password=password)
    if not r.get('ok'):
        _emit('rootfs', False, 0, r.get('error', '下载失败'))
        return {'ok': False, 'steps': steps,
                'error': r.get('error', 'rootfs 准备失败')}
    _emit('rootfs', True, 0,
          '已存在' if r.get('skipped')
          else f"下载 {r.get('files', 0)} 文件 / {r.get('sizeMB', 0)}MB"
               f" ({r.get('os', '')})")

    # ②③ 机器创建 + 启动
    m = ensure_machine(timeout=timeout)
    if not m.get('ok'):
        _emit('machine', False, m.get('ms', 0),
              (m.get('output') or '')[-200:])
        return {'ok': False, 'steps': steps,
                'error': m.get('output', '机器启动失败')[-300:]}
    _emit('machine', True, m.get('ms', 0), m.get('message', ''))

    # ④ JupyterLab
    jup = {'ok': True, 'note': '跳过'}
    if install_jupyter:
        jup = ensure_jupyter(timeout=timeout)
        _emit('jupyter', jup.get('ok', False), jup.get('ms', 0),
              jup.get('note', ''))

    vm = describe_all()
    return {
        'ok': True,
        'steps': steps,
        'url': vm.get('jupyterUrl', ''),
        'token': vm.get('jupyterToken', ''),
        'vm': vm,
    }


def jupyter_alive(timeout=30):
    """JupyterLab 是否在跑。

    最小镜像没有 ps / pgrep，所以用两条不依赖它们的路子：
      1. /proc/<pid>/comm 里有 jupyter 字样
      2. 直连 127.0.0.1:8888 看 HTTP 是否响应
    """
    # /proc 探测
    r = SM.exec_cmd(
        "grep -l jupyter /proc/*/comm 2>/dev/null | head -3", timeout=timeout)
    if (r.get('stdout') or '').strip():
        return True
    # HTTP 探测
    r = SM.exec_cmd(
        'curl -s -o /dev/null -w "%{http_code}" '
        'http://127.0.0.1:8888/lab 2>/dev/null || echo 000',
        timeout=timeout)
    code = (r.get('stdout') or '').strip()
    return code in ('200', '302', '401', '403')


def ensure_jupyter(timeout=900):
    """确保 VM 内 JupyterLab 可用并在跑。"""
    # 已装？
    r = SM.exec_cmd('command -v jupyter-lab || echo MISSING')
    out = (r.get('stdout') or '').strip()
    if 'MISSING' not in out and '/jupyter-lab' in out:
        if jupyter_alive():
            return {'ok': True, 'ms': 0, 'note': '已运行'}
    else:
        # 装（用 apt 装 pip 版更快，且自带依赖）
        cmd = ('apt-get update -qq && '
               'DEBIAN_FRONTEND=noninteractive apt-get install -y -qq '
               'python3-pip >/dev/null 2>&1; '
               'pip3 install --quiet --break-system-packages jupyterlab '
               '2>&1 | tail -2')
        r = SM.exec_cmd(cmd, timeout=timeout)
        if not r.get('ok'):
            return {'ok': False, 'ms': r.get('ms', 0),
                    'note': (r.get('stderr') or '')[-300:]}

    # 启动（后台，nohup）
    start = (
        'mkdir -p /workspace/notebooks && cd /workspace/notebooks && '
        '(nohup jupyter-lab --allow-root --no-browser '
        '--ip=0.0.0.0 --port=8888 '
        '--ServerApp.token=glassbox '
        '--ServerApp.password= '
        '--ServerApp.allow_origin=* >/workspace/jupyter.log 2>&1 &) ; '
        'sleep 8; '
        'grep -l jupyter /proc/*/comm 2>/dev/null | head -1 || tail -20 /workspace/jupyter.log'
    )
    r = SM.exec_cmd(start, timeout=180)
    ok = jupyter_alive(timeout=40)
    return {'ok': ok, 'ms': r.get('ms', 0),
            'note': '已启动' if ok else (r.get('stdout') or '')[-300:]}


def stop_jupyter():
    r = SM.exec_cmd('for p in $(grep -l jupyter /proc/*/comm 2>/dev/null | cut -d/ -f3); do kill $p 2>/dev/null; done; echo done')
    return {'ok': r.get('ok', False),
            'note': (r.get('stdout') or '').strip()[:80]}


def describe_all():
    """面板用：VM 模式完整状态。"""
    ok, why = SM.available()
    # 镜像已从「解压目录」改为「docker-save tar」（Windows 无法解含冒号路径）
    tar = SM.image_tar()
    has_rootfs = os.path.exists(tar) and os.path.getsize(tar) > 1048576
    rootfs = tar
    m = SM.find(SM.DEFAULT_NAME)
    running = SM.is_running(SM.DEFAULT_NAME)

    # JupyterLab 状态（只在 VM 跑时才探测，避免每次等待）
    jup_up = False
    if running:
        jup_up = jupyter_alive(timeout=25)

    return {
        'available': ok,
        'reason': why,
        'home': SM.home(),
        'rootfsReady': has_rootfs,
        'rootfsPath': rootfs,
        'image': SM.image_ref(),
        'machineExists': m is not None,
        'state': SM.state_of(SM.DEFAULT_NAME),
        'running': running,
        'registry': f'{SM.REGISTRY}/{SM.REGISTRY_REPO}:{SM.REGISTRY_TAG}',
        'resources': {
            'cpus': SM.DEFAULT_CPUS,
            'memMB': SM.DEFAULT_MEM,
            'storageGB': SM.DEFAULT_STORAGE,
        },
        'jupyterReady': jup_up,
        'jupyterPort': SM.JUPYTER_PORT,
        'jupyterToken': SM.JUPYTER_TOKEN,
        'jupyterUrl': (f'http://127.0.0.1:{SM.JUPYTER_PORT}/lab'
                       f'?token={SM.JUPYTER_TOKEN}') if jup_up else '',
        'ready': running,      # 是否已就绪可用
        'needsSetup': (not has_rootfs) or (m is None),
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
