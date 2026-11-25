#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""运行模式：本机（native）或虚拟机（vm）。

为什么需要两种模式
==================
  虚拟机不是万能的。需要分清哪些任务放 VM 真有收益：

  ┌────────────────┬──────────┬─────────────────────────────┐
  │ 任务           │ 放 VM    │ 原因                        │
  ├────────────────┼──────────┼─────────────────────────────┤
  │ 代码执行       │ ✓✓ 快    │ Linux fork 远快于 Windows   │
  │ Docker 容器    │ ✓✓ 必须  │ 只能 Linux                  │
  │ JupyterLab     │ ✓✓ 必须  │ Linux 下体验最好            │
  │ 批量文件操作   │ ✓ 略快   │ ext4+virtio vs NTFS         │
  │ Python 批量    │ ✓ 略快   │ 进程启动开销低              │
  ├────────────────┼──────────┼─────────────────────────────┤
  │ ONNX 推理      │ ✗ 不会快 │ 纯 CPU 计算，VM 无加成      │
  │ SQLite 随机读  │ ✗ 更慢   │ 多一层网络/虚拟化           │
  │ 提示词治理     │ ✗ 更慢   │ 字符串处理，本机最快        │
  │ HTTP 服务      │ ✗ 更慢   │ 延迟敏感                    │
  └────────────────┴──────────┴─────────────────────────────┘

  所以两种模式不是"哪个更快"，而是"任务放对位置"。

模式定义
========
  native  全部本机跑。适用于：
          · 硬件不支持虚拟化（VT-x 未开 / 老 CPU）
          · 只想用治理能力，不需要执行环境

  vm      执行类任务外包给 VM，推理与服务仍在本机。适用于：
          · 需要跑 Docker / JupyterLab / Linux 工具链
          · 需要干净的 Linux 调试环境

  auto    按硬件能力自动选（默认）

代码复用
========
  两种模式共享同一套业务代码，差异只在"执行后端"：
    · 向量推理：embedder 的 provider=local（本机）或 remote（VM 内的 HTTP 服务）
    · 代码执行：core/executor.py 的 NativeExecutor 或 VMExecutor
    · 面板与治理流程：完全一致，不做分支
"""
import json
import os
import socket
import subprocess
import sys

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP

MODE_NATIVE = 'native'
MODE_VM = 'vm'
MODE_AUTO = 'auto'

CONFIG_KEY = 'runtimeMode'

# VM 端口（与 vm/vm.py 一致）
VM_SSH_PORT = 2222
VM_JUPYTER_PORT = 28888
VM_EMBED_PORT = 28899      # VM 内可选的 embedding 服务


# ══════════ 硬件与 VM 状态探测 ══════════

def _port_open(port, host='127.0.0.1', timeout=0.35):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _vm_pids():
    """返回 QEMU 进程 PID 列表。"""
    try:
        r = subprocess.run(
            ['tasklist', '/FI', 'IMAGENAME eq qemu-system-x86_64.exe',
             '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=8)
        out = r.stdout or ''
    except (OSError, subprocess.TimeoutExpired):
        return []
    pids = []
    for line in out.split('\n'):
        line = line.strip()
        if not line.startswith('"'):
            continue
        cols = [c.strip('"') for c in line.split('","')]
        if len(cols) >= 2 and cols[0].lower().startswith('qemu-system'):
            if cols[1].strip('"').isdigit():
                pids.append(cols[1].strip('"'))
    return pids


def _whpx_available():
    """WHPX（Windows Hypervisor Platform）是否可用。

    注意：VirtualizationFirmwareEnabled=False 不代表不可用 ——
    只要 Hyper-V/WSL2 在跑，WHPX 就能用。所以实际启动 QEMU 探测。
    """
    qemu = os.path.join(GP.PROJECT_DIR, '.glassbox', 'vm', 'qemu',
                        'qemu-system-x86_64.exe')
    if not os.path.exists(qemu):
        return False, 'QEMU 未部署'

    import tempfile
    log = os.path.join(tempfile.gettempdir(), 'glassbox_whpx_probe.log')
    try:
        with open(log, 'wb') as f:
            p = subprocess.Popen(
                [qemu, '-accel', 'whpx', '-M', 'q35', '-m', '256',
                 '-display', 'none', '-monitor', 'none',
                 '-serial', 'none', '-S'],
                stdout=subprocess.DEVNULL, stderr=f,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        import time
        time.sleep(2.5)
        alive = (p.poll() is None)
        try:
            p.kill()
        except OSError:
            pass
        if alive:
            return True, ''
        try:
            with open(log, 'r', encoding='utf-8', errors='replace') as f:
                txt = f.read()[:400]
        except OSError:
            txt = ''
        if 'operational' in txt.lower():
            # 加速器没问题，是别的参数错（如缺 romfile）
            return True, 'WHPX 可用（探测时另有参数错误）'
        return False, txt.split('\n')[0][:120] if txt else '未知原因'
    except OSError as e:
        return False, f'{type(e).__name__}: {e}'


def detect():
    """探测当前环境能力，供面板显示与模式决策。

    检测对象是 smolvm（当前实现），不是 QEMU 时代的 disk.qcow2。
    """
    out = {
        'vmDeployed': False,
        'vmDiskExists': False,
        'vmDiskSizeGB': 0.0,
        'whpx': False,
        'whpxNote': '',
        'vmPids': [],
        'vmRunning': False,
        'sshReady': False,
        'jupyterReady': False,
        'vmEmbedReady': False,
        'ports': {'ssh': VM_SSH_PORT, 'jupyter': VM_JUPYTER_PORT,
                  'embed': VM_EMBED_PORT},
        'host': sys.platform,
        'backend': 'smolvm',
    }

    # smolvm 是否部署 + 状态
    try:
        from core import smolvm as SM
        out['vmDeployed'] = bool(SM.available())
        out['vmDiskExists'] = os.path.exists(SM.image_tar())
        if out['vmDiskExists']:
            out['vmDiskSizeGB'] = round(
                os.path.getsize(SM.image_tar()) / 1073741824, 2)
        # is_running() 是可靠的结构化判断；
        # status() 只返回原始文本，从中提取状态词
        out['vmRunning'] = bool(SM.is_running())
        st = SM.status()
        raw = str(st.get('raw') or '')
        for word in ('running', 'stopped', 'created', 'unreachable'):
            if f': {word}' in raw:
                out['vmState'] = word
                break
        import re as _re
        m2 = _re.search(r'\(PID: (\d+)\)', raw)
        out['vmPid'] = m2.group(1) if m2 else ''
        out['machineName'] = SM.DEFAULT_NAME
    except Exception as e:
        out['smolvmError'] = f'{type(e).__name__}: {e}'

    # Jupyter 端口
    try:
        out['jupyterReady'] = _port_open(VM_JUPYTER_PORT)
    except Exception:
        pass

    # 硬件虚拟化能力
    whpx_ok, whpx_note = _whpx_available()
    out['whpx'] = whpx_ok
    out['whpxNote'] = whpx_note

    return out


def recommend(cap=None):
    """推荐模式。返回 (mode, reason)。"""
    cap = cap or detect()
    if not cap['vmDiskExists']:
        return MODE_NATIVE, 'VM 尚未安装（运行 vm/vm.py install）'
    if not cap['whpx']:
        return MODE_NATIVE, f'硬件虚拟化不可用（{cap["whpxNote"]}）'
    if not cap['vmRunning']:
        return MODE_VM, 'VM 已安装但未启动（可用 vm/vm.py start 启动）'
    return MODE_VM, 'VM 运行中，执行类任务交给 VM'


def current(cfg=None):
    """读取当前模式。auto 会解析成具体值。"""
    if cfg is None:
        try:
            from core import config
            cfg = config.load()
        except Exception:
            cfg = {}
    gov = cfg.get('governance') or {}
    raw = str(gov.get(CONFIG_KEY) or MODE_AUTO).lower()
    if raw in (MODE_NATIVE, MODE_VM):
        return raw
    mode, _reason = recommend()
    return mode


# ══════════ 任务分工 ══════════

def capabilities_for(mode):
    """某模式下各类任务在哪跑。供面板显示。"""
    vm = (mode == MODE_VM)
    return {
        'httpService': {'where': 'native', 'reason': '延迟敏感，必须本机'},
        'promptGovernance': {'where': 'native', 'reason': '字符串处理，本机最快'},
        'ragStorage': {'where': 'native', 'reason': 'SQLite 随机读，避免网络'},
        'vectorInference': {
            'where': 'vm' if vm else 'native',
            'reason': ('VM 内跑 embedding 服务，本机调 HTTP'
                       if vm else '本机 ONNX，无网络开销'),
        },
        'codeExec': {
            'where': 'vm' if vm else 'native',
            'reason': ('Linux fork 快、工具链全' if vm
                       else '本机 subprocess（Windows）'),
        },
        'docker': {
            'where': 'vm' if vm else 'unavailable',
            'reason': ('VM 内原生 docker' if vm else 'Windows 无原生 Docker'),
        },
        'jupyter': {
            'where': 'vm' if vm else 'unavailable',
            'reason': 'VM 内 JupyterLab' if vm else '需 VM',
        },
        'batchFiles': {
            'where': 'vm' if vm else 'native',
            'reason': 'ext4+virtio' if vm else 'NTFS',
        },
    }


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    cap = detect()
    mode, reason = recommend(cap)
    print('=' * 66)
    print('GlassBox 运行环境')
    print('=' * 66)
    print(json.dumps(cap, ensure_ascii=False, indent=1))
    print()
    print(f'推荐模式: {mode}')
    print(f'原因:     {reason}')
    print()
    print('任务分工:')
    for name, info in capabilities_for(mode).items():
        print(f'  {name:<18} {info["where"]:<12} {info["reason"]}')
