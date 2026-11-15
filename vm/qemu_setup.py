#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 QEMU 精简版部署到项目内，实现自包含。

目标
====
  .glassbox/vm/qemu/            QEMU 运行时（约 130MB）
  .glassbox/vm/disk.qcow2       Debian 系统盘
  .glassbox/vm/*.log            日志

  Windows 不再依赖 E:\\qemu，整个项目目录复制即可迁移。

为什么只复制这些
================
  QEMU 完整包 13.24GB，因为含全平台固件（arm/riscv/s390/ppc…）。
  我们只需要 x86_64 + BIOS 启动，精简后约 130MB：
    · qemu-system-x86_64.exe / qemu-img.exe
    · 根目录全部 DLL（约 100MB，交叉依赖复杂，全拷最稳）
    · share/ 里仅 BIOS、VGA、PXE、keymaps
"""
import os
import shutil
import sys

SRC = r'E:\qemu'
PROJ = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
VM_DIR = os.path.join(PROJ, '.glassbox', 'vm')
QEMU_DIR = os.path.join(VM_DIR, 'qemu')
SHARE_DIR = os.path.join(QEMU_DIR, 'share')

# 必需的可执行文件
EXES = ['qemu-system-x86_64.exe', 'qemu-img.exe']

# share/ 里 x86_64 BIOS 启动必需的
SHARE_NEEDED = [
    'bios-256k.bin',
    'bios.bin',
    'kvmvapic.bin',
    'vgabios-stdvga.bin',
    'vgabios.bin',
    'pxe-e1000.rom',
    'pxe-virtio.rom',
    'efi-e1000.rom',
    'linuxboot.bin',
    'multiboot.bin',
    'qboot.rom',
    # UEFI（可选，virtio 启动用）
    'edk2-x86_64-code.fd',
    'edk2-i386-vars.fd',
]

SHARE_DIRS = ['keymaps']


def hr(t=''):
    print()
    print('=' * 62)
    if t:
        print(t)
        print('=' * 62)


def check_src():
    if not os.path.isdir(SRC):
        print(f'✗ 源目录不存在: {SRC}')
        return False
    for f in EXES:
        if not os.path.exists(os.path.join(SRC, f)):
            print(f'✗ 缺少 {f}')
            return False
    return True


def deploy():
    hr('部署 QEMU 到项目')
    os.makedirs(QEMU_DIR, exist_ok=True)
    os.makedirs(SHARE_DIR, exist_ok=True)

    total = 0

    # ① 可执行文件
    for f in EXES:
        s = os.path.join(SRC, f)
        d = os.path.join(QEMU_DIR, f)
        if os.path.exists(d):
            total += os.path.getsize(d)
            continue
        shutil.copy2(s, d)
        sz = os.path.getsize(d)
        total += sz
        print(f'  ✓ {f:<28} {sz/1048576:>7.1f} MB')

    # ② DLL（全部拷贝，交叉依赖太复杂）
    dlls = [f for f in os.listdir(SRC)
            if f.lower().endswith('.dll')]
    dll_size = 0
    copied = 0
    for f in dlls:
        s = os.path.join(SRC, f)
        d = os.path.join(QEMU_DIR, f)
        if not os.path.exists(d):
            shutil.copy2(s, d)
            copied += 1
        dll_size += os.path.getsize(d)
    total += dll_size
    print(f'  ✓ DLL × {len(dlls):<24} {dll_size/1048576:>7.1f} MB'
          + (f'（新拷 {copied}）' if copied else '（已存在）'))

    # ③ share/ 固件
    share_size = 0
    miss = []
    for f in SHARE_NEEDED:
        s = os.path.join(SRC, 'share', f)
        d = os.path.join(SHARE_DIR, f)
        if not os.path.exists(s):
            miss.append(f)
            continue
        if not os.path.exists(d):
            shutil.copy2(s, d)
        share_size += os.path.getsize(d)
    print(f'  ✓ share 固件 {len(SHARE_NEEDED)-len(miss)}/{len(SHARE_NEEDED)}'
          f'  {share_size/1048576:>7.1f} MB')
    if miss:
        print(f'    缺失（非致命）: {miss}')

    # ④ share/ 子目录
    for dname in SHARE_DIRS:
        s = os.path.join(SRC, 'share', dname)
        d = os.path.join(SHARE_DIR, dname)
        if os.path.isdir(s) and not os.path.isdir(d):
            shutil.copytree(s, d)
            sz = sum(os.path.getsize(os.path.join(r, f))
                     for r, _x, fs in os.walk(d) for f in fs)
            share_size += sz
            print(f'  ✓ share/{dname}/  {sz/1048576:>7.1f} MB')
        elif os.path.isdir(d):
            sz = sum(os.path.getsize(os.path.join(r, f))
                     for r, _x, fs in os.walk(d) for f in fs)
            share_size += sz

    total += share_size
    print()
    print(f'  合计 {total/1048576:.1f} MB')
    return total


def verify():
    hr('验证')
    exe = os.path.join(QEMU_DIR, 'qemu-system-x86_64.exe')
    img = os.path.join(QEMU_DIR, 'qemu-img.exe')

    import subprocess
    for name, p in (('qemu-system-x86_64', exe), ('qemu-img', img)):
        if not os.path.exists(p):
            print(f'  ✗ {name} 不存在')
            continue
        try:
            r = subprocess.run([p, '--version'], capture_output=True,
                               text=True, timeout=15)
            line = (r.stdout or '').split('\n')[0]
            print(f'  ✓ {name}: {line[:60]}')
        except Exception as e:
            print(f'  ✗ {name}: {type(e).__name__}: {e}')

    # 加速器检测
    try:
        r = subprocess.run([exe, '-accel', 'help'], capture_output=True,
                           text=True, timeout=15)
        text = (r.stdout or '') + (r.stderr or '')
        supported = [x for x in ('whpx', 'tcg', 'hax', 'wHPX')
                     if x.lower() in text.lower()]
        print(f'  加速器: {supported or "未识别"}')
        return 'whpx' in [s.lower() for s in supported]
    except Exception as e:
        print(f'  ✗ 加速器检测失败: {e}')
        return False


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass

    if not check_src():
        return 1

    deploy()
    whpx = verify()

    hr('完成')
    print(f'  QEMU 目录: {QEMU_DIR}')
    print(f'  WHPX 可用: {"是（硬件加速）" if whpx else "否（将用 TCG 软件模拟，较慢）"}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
