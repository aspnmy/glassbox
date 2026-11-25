#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GlassBox 重启管理器 —— 单窗口、显示进度、依次重启、完成即关。

为什么需要「管理器」而不是裸脚本
================================
  原来每个服务进程都用 DETACHED_PROCESS 启动，
  这个标志会**创建新控制台窗口** —— 每启一个就弹一个窗口，
  连续重启几次就攒出七八个黑框，既难看也没法看进度。

  正确做法分两层：
    · 服务进程：CREATE_NO_WINDOW（完全不创建窗口）
    · 管理器：一个可见窗口，显示「现在重启什么」、依次推进、完事关闭

进度显示
========
  ╔══════════════════════════════════════════╗
  ║  GlassBox 重启管理器                      ║
  ╚══════════════════════════════════════════╝
  [1/2] 停止 8788
        ✓ 已停止
  [1/2] 启动 8788
        ✓ 已启动 (PID 12345)
  [1/2] 健康检查 8788
        ✓ 200 OK (0.7s)
  ...

用法
====
  python restart.py                    重启主实例 8788（弹窗口显示进度）
  python restart.py --port 18788       重启指定端口
  python restart.py --also 54307       同时重启多个（依次进行）
  python restart.py --quiet            不弹窗口（供 AI/脚本调用）
  python restart.py --no-close         完成后不自动关窗口
  python restart.py --check            只做健康检查
  python restart.py --stop             只停止
  python restart.py --list             列出所有实例
"""
import argparse
import json
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# Windows 进程创建标志
CREATE_NO_WINDOW = 0x08000000       # 完全不创建控制台窗口
DETACHED_PROCESS = 0x00000008       # ⚠ 会创建新控制台，本文件不再使用

# ══════════ 主副本 / worktree 识别 ══════════
# 绝不能靠「调用方记得传 --port」来避免端口冲突 —— 那是低级错误的温床。
# 用 git 的物理事实判断：
#   · 主工作副本：.git 是**目录**
#   · git worktree：.git 是**文件**（内容含 "gitdir: ..."）
#
# worktree 模式下强制使用独立端口，且显式拒绝主实例端口。

MAIN_PORT = 8788        # 主实例端口，副本永远不能占用


def is_worktree():
    """当前代码是否在 git worktree 副本里（而非主工作副本）。"""
    gi = os.path.join(HERE, '.git')
    if os.path.isdir(gi):
        return False            # 主工作副本
    if os.path.isfile(gi):
        return True             # worktree（.git 是指针文件）
    # 没有 .git（例如被复制出去的裸副本）——保守视为「非主副本」
    return True


def pick_free_port(exclude=None):
    """选一个空闲端口，且排除主实例端口。"""
    import socket
    ex = set(exclude or ())
    ex.add(MAIN_PORT)           # 永远排除主实例端口
    for _ in range(40):
        s = socket.socket()
        try:
            s.bind(('127.0.0.1', 0))
            p = s.getsockname()[1]
        finally:
            s.close()
        if p not in ex and p > 1024:
            return p
    return 0


# ══════════ 窗口美化 ══════════

class UI:
    """控制台输出（带颜色与进度感）。"""

    def __init__(self, quiet=False):
        self.quiet = quiet
        self.width = 52
        try:
            import ctypes
            k = ctypes.windll.kernel32
            h = k.GetStdHandle(-11)
            mode = ctypes.c_uint32()
            if k.GetConsoleMode(h, ctypes.byref(mode)):
                k.SetConsoleMode(h, mode.value | 0x0004)   # ENABLE_VIRTUAL_TERMINAL
            self.ansi = True
        except Exception:
            self.ansi = False

    def _c(self, code, s):
        if self.ansi and not self.quiet:
            return f'\x1b[{code}m{s}\x1b[0m'
        return s

    def ok(self, s):
        return self._c('32', s)

    def err(self, s):
        return self._c('31', s)

    def warn(self, s):
        return self._c('33', s)

    def dim(self, s):
        return self._c('90', s)

    def cyan(self, s):
        return self._c('36', s)

    def banner(self, title):
        if self.quiet:
            return
        bar = '═' * (self.width - 4)
        print()
        print(self.cyan(f'╔{bar}╗'))
        pad = self.width - 4 - len(title)
        print(self.cyan('║ ') + self._c('1', title) + ' ' * max(0, pad - 1)
              + self.cyan('║'))
        print(self.cyan(f'╚{bar}╝'))

    def step(self, idx, total, text):
        if self.quiet:
            print(f'[{idx}/{total}] {text}')
            return
        print()
        print(self.cyan(f'[{idx}/{total}]') + ' ' + self._c('1', text))

    def result(self, ok, text, ms=None):
        mark = self.ok('✓') if ok else self.err('✗')
        tail = self.dim(f' ({ms}ms)') if ms else ''
        if self.quiet:
            print(f'      {"OK" if ok else "FAIL"} {text}')
        else:
            print(f'      {mark} {text}{tail}')

    def note(self, text):
        if self.quiet:
            return
        print('      ' + self.dim(text))


# ══════════ 进程与端口 ══════════

def find_pids(port):
    """按端口找进程 pid。"""
    pids = []
    if os.name == 'nt':
        try:
            r = subprocess.run(['netstat', '-ano'], capture_output=True,
                               text=True, timeout=15, encoding='utf-8',
                               errors='replace')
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
    return sorted(set(pids))


def port_free(port, timeout=1.0):
    s = socket.socket()
    try:
        s.bind(('127.0.0.1', port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def wait_port_free(port, timeout=20):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if port_free(port, 0.3):
            return True, time.time() - t0
        time.sleep(0.3)
    return False, time.time() - t0


def health(port, timeout=5):
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(
                f'http://127.0.0.1:{port}/health', timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def version_of(port, timeout=5):
    """取运行时版本（用于自证）。"""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(
                f'http://127.0.0.1:{port}/admin/version',
                timeout=timeout) as r:
            d = json.loads(r.read())
            return {'sha': d.get('gitShaFull') or d.get('gitSha', ''),
                    'short': d.get('gitSha', ''),
                    'branch': d.get('branch', ''),
                    'pid': d.get('pid')}
    except Exception:
        return {}


def discover_instances():
    """发现所有 glassbox 实例（按 python 命令行匹配）。"""
    out = []
    try:
        r = subprocess.run(
            ['wmic', 'process', 'where',
             "name='python.exe'", 'get',
             'ProcessId,CommandLine', '/format:csv'],
            capture_output=True, text=True, timeout=20,
            encoding='utf-8', errors='replace')
        for line in (r.stdout or '').split('\n'):
            if 'server' not in line or 'main.py' not in line:
                continue
            parts = line.rsplit(',', 1)
            if len(parts) != 2:
                continue
            cmd, pid = parts[0], parts[1].strip()
            port = ''
            if '--port' in cmd:
                try:
                    port = cmd.split('--port')[1].split()[0].strip('"')
                except IndexError:
                    pass
            cwd = ''
            for token in cmd.split('"'):
                if 'main.py' in token:
                    cwd = os.path.dirname(os.path.dirname(
                        token.strip()))
                    break
            out.append({'pid': pid, 'port': port, 'cwd': cwd,
                        'cmd': cmd[:120]})
    except Exception:
        pass
    return out


# ══════════ 停止与启动 ══════════

def stop_port(port, ui=None, graceful=6):
    """停服务：先温和，再强杀。返回 (ok, note, ms)。"""
    t0 = time.time()
    pids = find_pids(port)
    if not pids:
        return True, '端口未被占用', 0

    if ui:
        ui.note(f'发现进程 {", ".join(pids)}')

    for pid in pids:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/PID', pid], capture_output=True,
                           timeout=15)
        else:
            try:
                os.kill(int(pid), 15)
            except OSError:
                pass

    ok, _ = wait_port_free(port, graceful)
    if ok:
        return True, '已优雅退出', int((time.time() - t0) * 1000)

    if ui:
        ui.note('优雅退出超时，强制结束')
    for pid in find_pids(port):
        if os.name == 'nt':
            subprocess.run(['taskkill', '/F', '/T', '/PID', pid],
                           capture_output=True, timeout=15)
        else:
            try:
                os.kill(int(pid), 9)
            except OSError:
                pass

    ok, _ = wait_port_free(port, 8)
    return ok, ('已强制结束' if ok else '端口仍未释放'), \
        int((time.time() - t0) * 1000)


def start_service(port, cwd=None, ui=None):
    """启动服务。★ 用 CREATE_NO_WINDOW，绝不弹窗口。

    返回 (ok, note, pid)
    """
    root = cwd or HERE
    script = os.path.join(root, 'server', 'main.py')
    if not os.path.exists(script):
        return False, f'找不到 {script}', ''

    log_dir = os.path.join(root, '.glassbox')
    os.makedirs(log_dir, exist_ok=True)
    log = os.path.join(log_dir, f'server-{port}.log')
    err = os.path.join(log_dir, f'server-{port}.err')

    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'

    kwargs = {
        'args': [sys.executable, script, '--port', str(port)],
        'cwd': root,
        'stdin': subprocess.DEVNULL,
        'stdout': open(log, 'ab'),
        'stderr': open(err, 'ab'),
        'env': env,
    }
    if os.name == 'nt':
        # ★ 关键：CREATE_NO_WINDOW 而不是 DETACHED_PROCESS
        # DETACHED_PROCESS 会创建新控制台 → 每启动一次弹一个黑窗
        kwargs['creationflags'] = CREATE_NO_WINDOW
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0                     # SW_HIDE
        kwargs['startupinfo'] = si

    try:
        p = subprocess.Popen(**kwargs)
    except Exception as e:
        return False, f'{type(e).__name__}: {e}', ''

    return True, f'PID {p.pid}', str(p.pid)


def wait_healthy(port, timeout=60, want_sha=None):
    """等健康 + 可选版本自证。返回 (ok, secs, ver)。"""
    t0 = time.time()
    ver = {}
    while time.time() - t0 < timeout:
        if health(port, timeout=3):
            ver = version_of(port, timeout=5)
            if want_sha:
                got = ver.get('sha') or ''
                if got == want_sha:
                    return True, time.time() - t0, ver
                # 版本不符 → 继续等（可能还在初始化）
            else:
                return True, time.time() - t0, ver
        time.sleep(1)
    return False, time.time() - t0, ver


# ══════════ 主流程 ══════════

def restart_one(port, ui, idx, total, cwd=None, wait=60, want_sha=None):
    """重启一个实例，三步进度。返回 ok。"""
    ui.step(idx, total, f'停止 {port}')
    ok, note, ms = stop_port(port, ui)
    ui.result(ok, note, ms)
    if not ok:
        return False

    ui.step(idx, total, f'启动 {port}')
    ok, note, pid = start_service(port, cwd=cwd, ui=ui)
    ui.result(ok, note)
    if not ok:
        return False

    ui.step(idx, total, f'健康检查 {port}')
    ok, secs, ver = wait_healthy(port, timeout=wait, want_sha=want_sha)
    if ok:
        sha = ver.get('short') or '(未知)'
        ui.result(True, f'200 OK，gitSha={sha}', int(secs * 1000))
    else:
        ui.result(False, f'{wait}s 内未通过健康检查')
        # 打日志尾巴
        log = os.path.join(cwd or HERE, '.glassbox', f'server-{port}.err')
        try:
            with open(log, encoding='utf-8', errors='replace') as f:
                tail = f.read()[-600:]
            if tail.strip():
                ui.note('错误日志尾部：')
                for line in tail.strip().split('\n')[-8:]:
                    ui.note('  ' + line[:110])
        except OSError:
            pass
    return ok


def main():
    ap = argparse.ArgumentParser(description='GlassBox 重启管理器')
    # 默认 None：主副本用 8788，worktree 自动选空闲端口
    ap.add_argument('--port', type=int, default=None,
                    help='指定端口（worktree 下不允许 8788）')
    ap.add_argument('--also', type=int, action='append', default=[],
                    help='同时重启的其他端口（依次进行）')
    ap.add_argument('--cwd', default='', help='服务代码根目录')
    ap.add_argument('--wait', type=int, default=60, help='健康检查等待秒')
    ap.add_argument('--quiet', action='store_true', help='不弹窗口')
    ap.add_argument('--no-close', action='store_true', help='完成后不关窗')
    ap.add_argument('--close-delay', type=int, default=3,
                    help='完成后延迟几秒关窗')
    ap.add_argument('--check', action='store_true', help='只做健康检查')
    ap.add_argument('--stop', action='store_true', help='只停止')
    ap.add_argument('--list', action='store_true', help='列出所有实例')
    a = ap.parse_args()

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass

    ui = UI(quiet=a.quiet)

    # ══════════ 端口决策（防低级错误）══════════
    wt_mode = is_worktree()
    port = a.port

    if wt_mode:
        # worktree 副本：绝不允许用主实例端口
        if port == MAIN_PORT:
            print(ui.err(f'  ✗ 拒绝：这是 worktree 副本，'
                         f'不能用主实例端口 {MAIN_PORT}'))
            print(ui.dim('    副本必须用独立端口，'
                         '否则会与主实例冲突/误杀主实例。'))
            print(ui.dim('    省略 --port 即可自动选一个空闲端口。'))
            return 2
        if port is None:
            port = pick_free_port()
            if not port:
                print(ui.err('  ✗ 找不到可用端口'))
                return 2
    else:
        # 主工作副本：默认 8788
        if port is None:
            port = MAIN_PORT

    # also 里的端口同样要过滤
    also = []
    for p in a.also:
        if wt_mode and p == MAIN_PORT:
            print(ui.warn(f'  ⚠ 忽略 --also {p}：worktree 不能用主实例端口'))
            continue
        if p == port:
            continue
        also.append(p)

    # ── 列出实例 ──
    if a.list:
        ui.banner('GlassBox 实例列表')
        items = discover_instances()
        if not items:
            print('  （无运行中的实例）')
        for it in items:
            alive = health(int(it['port'])) if it['port'].isdigit() else False
            mark = ui.ok('●') if alive else ui.err('○')
            print(f"  {mark} 端口 {it['port']:<6} PID {it['pid']:<8} "
                  f"{it['cwd']}")
        print()
        return 0

    # ── 只检查 ──
    if a.check:
        ok = health(port)
        print(f'  {port}: {"OK" if ok else "FAIL"}')
        v = version_of(port) if ok else {}
        if v:
            print(f'    gitSha={v.get("short")} branch={v.get("branch")} '
                  f'pid={v.get("pid")}')
        return 0 if ok else 1

    # ── 只停止 ──
    if a.stop:
        ui.banner('GlassBox 停止')
        ok, note, ms = stop_port(port, ui)
        ui.result(ok, note, ms)
        return 0 if ok else 1

    # ── 完整重启 ──
    ports = [port] + also
    ui.banner('GlassBox 重启管理器')
    ui.note(f'待重启 {len(ports)} 个实例：'
            f'{", ".join(str(p) for p in ports)}')
    ui.note(f'服务进程以无窗口方式启动（CREATE_NO_WINDOW）')

    all_ok = True
    t0 = time.time()
    for i, p in enumerate(ports, 1):
        ok = restart_one(p, ui, i, len(ports), cwd=a.cwd or HERE,
                         wait=a.wait)
        all_ok = all_ok and ok
        if not ok:
            ui.note('中止后续重启')
            break

    # ── 汇总 ──
    print()
    total_sec = time.time() - t0
    if all_ok:
        print('  ' + ui.ok('全部重启成功')
              + ui.dim(f'  共 {total_sec:.1f}s'))
        ui.banner('完成')
        for p in ports:
            v = version_of(p)
            print(f"  {ui.ok('●')} http://127.0.0.1:{p}/admin  "
                  f"{ui.dim('gitSha=' + str(v.get('short', '?')))}")
    else:
        print('  ' + ui.err('重启失败'))

    # ── 自动关窗 ──
    if not a.quiet and not a.no_close:
        print()
        print(ui.dim(f'  {a.close_delay} 秒后关闭窗口…'))
        time.sleep(a.close_delay)

    return 0 if all_ok else 1


if __name__ == '__main__':
    sys.exit(main())
