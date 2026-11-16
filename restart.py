#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""重启 GlassBox 服务（自更新闭环的最后一环）。

为什么需要独立脚本
==================
  自更新时，服务进程要替换自己的源码然后重启自己。
  如果直接在进程内 kill + 启动，会连带杀掉新起的进程，
  且 HTTP 响应发不出去。

  所以流程是：
    服务进程 → 写标记 → 启动本脚本（独立进程）→ 自己退出
    本脚本   → 等旧进程死透 → 启动新进程 → 等健康检查

用法
====
  python restart.py              重启（默认端口 8788）
  python restart.py --port 8790  指定端口
  python restart.py --check      只做健康检查
  python restart.py --stop       只停止
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def wait_port_free(port, timeout=20):
    """等端口释放（旧进程退出）。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = socket.socket()
        try:
            s.bind(('127.0.0.1', port))
            return True
        except OSError:
            time.sleep(0.3)
        finally:
            s.close()
    return False


def health(port, timeout=5):
    """健康检查。"""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(
                f'http://127.0.0.1:{port}/health', timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def find_pids(port):
    """找占用端口的进程（Windows / Linux）。"""
    pids = []
    if os.name == 'nt':
        try:
            r = subprocess.run(
                ['netstat', '-ano'], capture_output=True, text=True,
                timeout=15)
            for line in (r.stdout or '').split('\n'):
                if f':{port} ' in line and 'LISTENING' in line.upper():
                    parts = line.split()
                    if parts and parts[-1].isdigit():
                        pids.append(parts[-1])
        except (OSError, subprocess.TimeoutExpired):
            pass
    else:
        try:
            r = subprocess.run(['lsof', '-ti', f':{port}'],
                               capture_output=True, text=True, timeout=15)
            pids = [x.strip() for x in (r.stdout or '').split('\n')
                    if x.strip().isdigit()]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return list(set(pids))


def stop_service(port, graceful=6):
    """停服务：先温和，再强杀。"""
    pids = find_pids(port)
    if not pids:
        print(f'  端口 {port} 无进程占用')
        return True

    print(f'  停止进程 {pids}')
    if os.name == 'nt':
        for pid in pids:
            subprocess.run(['taskkill', '/PID', pid],
                           capture_output=True, timeout=10)
    else:
        for pid in pids:
            try:
                os.kill(int(pid), 15)
            except OSError:
                pass

    # 等它自己退
    t0 = time.time()
    while time.time() - t0 < graceful:
        if wait_port_free(port, timeout=0.5):
            print('  已优雅退出')
            return True
        time.sleep(0.4)

    # 强杀
    print('  强制结束')
    pids = find_pids(port)
    if os.name == 'nt':
        for pid in pids:
            subprocess.run(['taskkill', '/F', '/PID', pid],
                           capture_output=True, timeout=10)
    else:
        for pid in pids:
            try:
                os.kill(int(pid), 9)
            except OSError:
                pass
    return wait_port_free(port, timeout=8)


def start_service(port):
    """启动服务（脱离父进程）。"""
    script = os.path.join(HERE, 'server', 'main.py')
    if not os.path.exists(script):
        return False, f'找不到 {script}'

    log = os.path.join(HERE, '.glassbox', 'server.log')
    err = os.path.join(HERE, '.glassbox', 'server.err')
    os.makedirs(os.path.dirname(log), exist_ok=True)

    kwargs = {
        'args': [sys.executable, script, '--port', str(port)],
        'cwd': HERE,
        'stdin': subprocess.DEVNULL,
        'stdout': open(log, 'ab'),
        'stderr': open(err, 'ab'),
    }
    if os.name == 'nt':
        kwargs['creationflags'] = 0x00000008   # DETACHED_PROCESS
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kwargs['startupinfo'] = si

    try:
        p = subprocess.Popen(**kwargs)
        return True, f'PID {p.pid}'
    except Exception as e:
        return False, f'{type(e).__name__}: {e}'


def main():
    ap = argparse.ArgumentParser(description='重启 GlassBox 服务')
    ap.add_argument('--port', type=int, default=8788)
    ap.add_argument('--check', action='store_true', help='只做健康检查')
    ap.add_argument('--stop', action='store_true', help='只停止')
    ap.add_argument('--wait', type=int, default=45,
                    help='启动后等待健康的秒数')
    a = ap.parse_args()

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass

    ts = time.strftime('%H:%M:%S')
    print(f'[{ts}] restart.py  port={a.port}')

    if a.check:
        ok = health(a.port)
        print(f'  健康: {"OK" if ok else "FAIL"}')
        return 0 if ok else 1

    if a.stop:
        stop_service(a.port)
        return 0

    # ① 停
    ok = stop_service(a.port)
    if not ok:
        print('  ⚠ 端口未释放，仍尝试启动')

    # ② 起
    ok2, note = start_service(a.port)
    print(f'  启动: {note}')
    if not ok2:
        return 1

    # ③ 等健康
    t0 = time.time()
    while time.time() - t0 < a.wait:
        if health(a.port, timeout=3):
            print(f'  ✓ 健康（{time.time()-t0:.1f}s）')
            return 0
        time.sleep(1)

    print(f'  ✗ {a.wait}s 内未通过健康检查')
    print('    尾部日志:')
    try:
        with open(os.path.join(HERE, '.glassbox', 'server.err'),
                  encoding='utf-8', errors='replace') as f:
            for line in f.readlines()[-15:]:
                print('     ', line.rstrip())
    except OSError:
        pass
    return 1


if __name__ == '__main__':
    sys.exit(main())
