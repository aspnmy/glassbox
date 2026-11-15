#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GlassBox 虚拟机管理 —— Debian 沙箱（Docker + JupyterLab）。

为什么用完整虚拟机
==================
  Windows 上跑 Docker 需要 WSL2 或 Hyper-V，环境差异大、调试麻烦。
  用 QEMU 跑一个最小 Debian，里面装 Docker + JupyterLab + agent-sandbox，
  调试环境与生产一致，且整个 VM 目录可复制迁移。

目录
====
  .glassbox/vm/
  ├── qemu/                  QEMU 运行时（125MB，已部署）
  ├── disk.qcow2             Debian 系统盘（20GB 稀疏）
  ├── seed.iso               首次安装用的自动应答盘
  └── *.log

用法
====
  python vm/vm.py install         首次安装（用 DVD-1 ISO）
  python vm/vm.py start           启动（无图形，SSH 连接）
  python vm/vm.py start --gui     启动（带 VNC 图形）
  python vm/vm.py stop            关机
  python vm/vm.py status          查看状态
  python vm/vm.py ssh             连 SSH
  python vm/vm.py reset           删除磁盘重装

首次安装流程
============
  1. 启动 QEMU + DVD ISO
  2. 手动走 Debian 安装程序（约 10 分钟）
  3. 装完自动进系统，运行 vm/provision.sh 装 Docker 等

为什么首次要手动
================
  Debian netinst/DVD 的自动安装（preseed）需要额外搭建 HTTP 服务，
  且在 Windows 上调试响应文件成本高。首次装一次即可，
  之后用 provision.sh 自动配置。
"""
import argparse
import os
import shutil
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
PROJ = os.path.dirname(HERE)
VM_DIR = os.path.join(PROJ, '.glassbox', 'vm')
QEMU = os.path.join(VM_DIR, 'qemu', 'qemu-system-x86_64.exe')
QEMU_IMG = os.path.join(VM_DIR, 'qemu', 'qemu-img.exe')
DISK = os.path.join(VM_DIR, 'disk.qcow2')
ISO_DVD = r'O:\aria2DL\debian-13.7.0-amd64-DVD-1.iso'

# 默认参数
DEFAULT_MEM = 4096        # MB
DEFAULT_CPUS = 4

# ── 固定账号（安装时使用，勿改）──
VM_USER = 'glassbox'
VM_PASS = 'glassbox'
VM_ROOT_PASS = 'aspnmyglassbox'
SSH_PORT = 2222           # 宿主机 → VM 的 SSH 转发
JUPYTER_PORT = 28888      # 宿主机 → VM 的 JupyterLab
VNC_DISPLAY = 1           # VNC :1 → 5901


def hr(t=''):
    print()
    print('=' * 62)
    if t:
        print(t)
        print('=' * 62)


def check_env():
    """检查 QEMU 与 ISO。"""
    ok = True
    if not os.path.exists(QEMU):
        print(f'✗ QEMU 未部署，请先运行: python vm/qemu_setup.py')
        ok = False
    if not os.path.exists(DISK):
        print(f'· 磁盘尚未创建: {DISK}')
    return ok


def make_disk(size='20G'):
    """创建 qcow2 磁盘。"""
    if os.path.exists(DISK):
        print(f'  磁盘已存在: {DISK}')
        return True
    os.makedirs(VM_DIR, exist_ok=True)
    print(f'  创建稀疏磁盘 {size} …')
    r = subprocess.run([QEMU_IMG, 'create', '-f', 'qcow2', DISK, size],
                       capture_output=True, text=True)
    if r.returncode != 0:
        print(f'  ✗ 失败: {r.stderr}')
        return False
    print(f'  ✓ {DISK}（实际占用 {os.path.getsize(DISK)/1048576:.1f} MB）')
    return True


def build_cmd(iso=None, gui=False, mem=DEFAULT_MEM, cpus=DEFAULT_CPUS,
              ssh_port=SSH_PORT, jup_port=JUPYTER_PORT):
    """构造 QEMU 命令行。"""
    args = [
        QEMU,
        '-name', 'glassbox-debian',
        '-machine', 'q35,accel=whpx',
        '-cpu', 'max',
        '-smp', str(cpus),
        '-m', str(mem),
        # 磁盘（virtio 最快）
        '-drive', f'file={DISK},if=virtio,format=qcow2,cache=writeback',
        # 网络：user 模式，端口转发
        '-netdev',
        f'user,id=net0,hostfwd=tcp::{ssh_port}-:22,'
        f'hostfwd=tcp::{jup_port}-:8888',
        '-device', 'virtio-net-pci,netdev=net0',
        # 显示
        '-vga', 'std',
    ]

    if iso:
        args += ['-drive', f'file={iso},media=cdrom,readonly=on',
                 '-boot', 'order=d']
    else:
        args += ['-boot', 'order=c']

    if gui:
        # VNC 供 Windows 端用 VNC Viewer 连接 127.0.0.1:5901
        args += ['-vnc', f'127.0.0.1:{VNC_DISPLAY}',
                 '-monitor', 'stdio']
    else:
        args += ['-display', 'none',
                 '-serial', 'mon:stdio',
                 '-monitor', 'none']

    return args


def is_running():
    """检查 VM 是否在跑。

    用 tasklist 而非 wmic —— Win11 已移除 wmic。
    """
    try:
        r = subprocess.run(
            ['tasklist', '/FI', 'IMAGENAME eq qemu-system-x86_64.exe',
             '/FO', 'CSV', '/NH'],
            capture_output=True, text=True, timeout=10)
        out = (r.stdout or '')
    except (OSError, subprocess.TimeoutExpired):
        return False, []

    pids = []
    for line in out.split('\n'):
        line = line.strip()
        if not line.startswith('"'):
            continue
        cols = [c.strip('"') for c in line.split('","')]
        if len(cols) >= 2 and cols[0].lower().startswith('qemu-system'):
            pid = cols[1].strip('"')
            if pid.isdigit():
                pids.append(pid)
    return len(pids) > 0, pids


def port_open(port, host='127.0.0.1', timeout=0.4):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def cmd_install(a):
    hr('首次安装 Debian')
    if not check_env():
        return 1
    if not os.path.exists(ISO_DVD):
        print(f'✗ ISO 不存在: {ISO_DVD}')
        return 1
    iso_size = os.path.getsize(ISO_DVD) / 1073741824
    print(f'  ISO: {os.path.basename(ISO_DVD)}  {iso_size:.2f} GB')

    if not make_disk():
        return 1

    run, pids = is_running()
    if run:
        print(f'✗ VM 已在运行（PID {pids}），请先 stop')
        return 1

    print()
    print('启动安装程序（VNC 图形）…')
    print(f'  用 VNC Viewer 连 127.0.0.1:590{VNC_DISPLAY} 操作安装')
    print('  或用 TightVNC / RealVNC / TigerVNC')
    print()
    print('安装要点：')
    print('  · 语言：English（避免中文 TTY 乱码）')
    print('  · 主机名：glassbox')
    print('  · 用户：glassbox / 密码自设')
    print('  · 分区：全部使用磁盘（LVM 可选）')
    print('  · 软件源：选 China (mirrors.ustc.edu.cn 或阿里云)')
    print('  · 软件选择：只勾 SSH server + standard system')
    print('  · GRUB：装到 /dev/vda')
    print()
    print('安装完成后，在 VM 里执行：')
    print('  sudo apt update && sudo apt install -y git curl')
    print('  然后从宿主机把 vm/provision.sh 拷进去运行')
    print()
    input('按回车启动 QEMU…')

    args = build_cmd(iso=ISO_DVD, gui=True, mem=a.mem, cpus=a.cpus)
    print('命令:', ' '.join(args[:8]), '…')
    subprocess.Popen(args, cwd=VM_DIR)
    return 0


def cmd_start(a):
    hr('启动 VM')
    if not check_env():
        return 1
    if not os.path.exists(DISK):
        print('✗ 磁盘不存在，请先 install')
        return 1

    run, pids = is_running()
    if run:
        print(f'· VM 已在运行（PID {pids}）')
        return 0

    args = build_cmd(gui=a.gui, mem=a.mem, cpus=a.cpus)
    print(f'  内存 {a.mem}MB / CPU {a.cpus} 核')
    print(f'  SSH   → 127.0.0.1:{SSH_PORT}')
    print(f'  Jupyter → 127.0.0.1:{JUPYTER_PORT}')

    log = os.path.join(VM_DIR, 'vm.log')
    out = open(log, 'ab')
    p = subprocess.Popen(args, cwd=VM_DIR, stdout=out, stderr=out,
                         stdin=subprocess.DEVNULL)
    print(f'  PID {p.pid}，日志 {log}')

    if a.gui:
        print(f'  VNC: 127.0.0.1:590{VNC_DISPLAY}')

    print()
    print('等待 SSH 就绪…')
    t0 = time.time()
    while time.time() - t0 < 120:
        if port_open(SSH_PORT):
            print(f'  ✓ SSH 就绪（{time.time()-t0:.0f}s）')
            return 0
        time.sleep(2)
    print('  ⚠ SSH 未在 120s 内就绪，查看 vm.log')
    return 0


def cmd_stop(a):
    hr('关闭 VM')
    run, pids = is_running()
    if not run:
        print('· VM 未运行')
        return 0

    for pid in pids:
        # 先温和关闭（ACPI）
        subprocess.run(['taskkill', '/PID', pid], capture_output=True)
    time.sleep(3)
    run, pids = is_running()
    if run:
        for pid in pids:
            subprocess.run(['taskkill', '/F', '/PID', pid],
                           capture_output=True)
    print('  ✓ 已关闭')
    return 0


def cmd_status(a):
    hr('VM 状态')
    run, pids = is_running()
    print(f'  进程: {"运行中 PID " + ",".join(pids) if run else "未运行"}')

    if os.path.exists(DISK):
        sz = os.path.getsize(DISK) / 1073741824
        print(f'  磁盘: {DISK}')
        print(f'        实际占用 {sz:.2f} GB')
        r = subprocess.run([QEMU_IMG, 'info', DISK],
                           capture_output=True, text=True)
        for line in (r.stdout or '').split('\n'):
            if 'virtual size' in line.lower():
                print(f'        {line.strip()}')
    else:
        print('  磁盘: 未创建')

    print(f'  SSH  127.0.0.1:{SSH_PORT}  '
          f'{"✓ 可连" if port_open(SSH_PORT) else "✗ 不通"}')
    print(f'  Jupyter 127.0.0.1:{JUPYTER_PORT}  '
          f'{"✓ 可连" if port_open(JUPYTER_PORT) else "✗ 不通"}')
    return 0


def cmd_ssh(a):
    hr('SSH 连接')
    if not port_open(SSH_PORT):
        print(f'✗ SSH 端口 {SSH_PORT} 不通，VM 是否已启动？')
        return 1
    user = a.user or VM_USER
    print(f'  连接 {user}@127.0.0.1:{SSH_PORT}')
    os.execvp('ssh', ['ssh', '-p', str(SSH_PORT),
                      f'{user}@127.0.0.1'])


def cmd_reset(a):
    hr('重置 VM')
    run, pids = is_running()
    if run:
        print('  先关闭 VM…')
        cmd_stop(a)
    if os.path.exists(DISK):
        if not a.yes:
            ans = input(f'确认删除 {DISK}？(yes/no) ')
            if ans.strip().lower() != 'yes':
                print('  已取消')
                return 0
        os.remove(DISK)
        print('  ✓ 磁盘已删除')
    return 0


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass

    ap = argparse.ArgumentParser(description='GlassBox 虚拟机管理')
    sub = ap.add_subparsers(dest='cmd')

    p = sub.add_parser('install', help='首次安装 Debian')
    p.add_argument('--mem', type=int, default=DEFAULT_MEM)
    p.add_argument('--cpus', type=int, default=DEFAULT_CPUS)

    p = sub.add_parser('start', help='启动 VM')
    p.add_argument('--gui', action='store_true', help='带 VNC 图形')
    p.add_argument('--mem', type=int, default=DEFAULT_MEM)
    p.add_argument('--cpus', type=int, default=DEFAULT_CPUS)

    sub.add_parser('stop', help='关闭 VM')
    sub.add_parser('status', help='查看状态')

    p = sub.add_parser('ssh', help='SSH 连接')
    p.add_argument('--user', default=VM_USER)

    p = sub.add_parser('reset', help='删除磁盘重装')
    p.add_argument('--yes', action='store_true')

    a = ap.parse_args()
    if not a.cmd:
        ap.print_help()
        return 0

    # stop/reset 不需要 mem/cpus
    if a.cmd in ('stop', 'status', 'ssh', 'reset'):
        for attr, val in (('mem', DEFAULT_MEM), ('cpus', DEFAULT_CPUS)):
            if not hasattr(a, attr):
                setattr(a, attr, val)

    return {
        'install': cmd_install,
        'start': cmd_start,
        'stop': cmd_stop,
        'status': cmd_status,
        'ssh': cmd_ssh,
        'reset': cmd_reset,
    }[a.cmd](a)


if __name__ == '__main__':
    sys.exit(main())
