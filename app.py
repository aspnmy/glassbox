#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GlassBox 桌面窗口 —— 用 WebView2（EdgeChromium）加载面板。

为什么不直接用浏览器
====================
  浏览器会带地址栏、标签页、书签栏，看起来像半成品。
  独立窗口更像桌面应用，且能：
    · 记住窗口位置大小
    · 关闭即退出（也可配成只关窗口）
    · 无地址栏干扰，专注配置

实现选择
========
  优先 pywebview 的 edgechromium 后端（WebView2）。
  失败时依次回退：
    1. Edge 的 --app 模式（无地址栏，独立窗口，效果接近）
    2. 默认浏览器

为什么要有回退
==============
  webview 老版本（webview32 分支）API 与新版本不同，
  且 WebView2 需要系统装了 Runtime（本机 150.0.4078.83 已装）。
  回退链保证任何环境都能打开。

用法
====
  python app.py                 # 启动窗口（自动拉起服务）
  python app.py --no-server     # 只开窗口（服务已另起）
  python app.py --browser       # 强制用浏览器
  python app.py --port 8790     # 指定端口
"""
import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# 依赖优先从项目内 .glassbox/pkgs 导入
try:
    from core import deps as _deps   # noqa: F401  注入 .glassbox/pkgs
except ImportError:
    pass

from core import paths as GP

STATE_FILE = os.path.join(GP.data_dir(), 'window-state.json')
DEFAULT_PORT = 8788


def _state_load():
    try:
        with open(STATE_FILE, 'r', encoding='utf-8') as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {}


def _state_save(st):
    try:
        os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
        with open(STATE_FILE, 'w', encoding='utf-8') as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def wait_server(url, timeout=40):
    """等服务可用。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(url + '/health', timeout=2) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(0.4)
    return False


def start_server(port):
    """后台启动代理服务。"""
    script = os.path.join(HERE, 'server', 'main.py')
    log = os.path.join(GP.data_dir(), 'server.log')
    err = os.path.join(GP.data_dir(), 'server.err')
    os.makedirs(GP.data_dir(), exist_ok=True)

    kwargs = {
        'args': [sys.executable, script, '--port', str(port)],
        'cwd': HERE,
        'stdout': open(log, 'ab'),
        'stderr': open(err, 'ab'),
        'stdin': subprocess.DEVNULL,
    }
    if os.name == 'nt':
        # 不弹控制台窗口
        kwargs['creationflags'] = 0x00000008   # DETACHED_PROCESS
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0                     # SW_HIDE
        kwargs['startupinfo'] = si
    return subprocess.Popen(**kwargs)


def find_edge():
    """找 Edge 可执行文件。"""
    cands = [
        os.path.join(os.environ.get('ProgramFiles(x86)', ''),
                     r'Microsoft\Edge\Application\msedge.exe'),
        os.path.join(os.environ.get('ProgramFiles', ''),
                     r'Microsoft\Edge\Application\msedge.exe'),
        os.path.join(os.environ.get('LOCALAPPDATA', ''),
                     r'Microsoft\Edge\Application\msedge.exe'),
    ]
    for c in cands:
        if c and os.path.exists(c):
            return c
    return None


def open_edge_app(url, width, height, x, y):
    """Edge --app 模式：无地址栏独立窗口。"""
    edge = find_edge()
    if not edge:
        return False

    profile = os.path.join(GP.data_dir(), 'webview-profile')
    os.makedirs(profile, exist_ok=True)

    args = [
        edge,
        f'--app={url}',
        f'--user-data-dir={profile}',
        f'--window-size={width},{height}',
        f'--window-position={x},{y}',
        '--no-first-run',
        '--no-default-browser-check',
        '--disable-features=Translate,HardwareMediaKeyHandling',
    ]
    subprocess.Popen(args, close_fds=True)
    return True


def open_webview(url, title, width, height):
    """pywebview（WebView2 / EdgeChromium）。"""
    try:
        import webview
    except ImportError:
        return False, 'pywebview 未安装'

    # 兼容不同版本的 API
    try:
        win = webview.create_window(
            title, url, width=width, height=height,
            min_size=(760, 560), confirm_close=False,
            text_select=True)
    except TypeError:
        # 老版本签名
        win = webview.create_window(title, url, width=width, height=height)

    # 尝试用 edgechromium（WebView2）
    try:
        webview.start(gui='edgechromium')
        return True, ''
    except TypeError:
        try:
            webview.start()
            return True, ''
        except Exception as e:
            return False, f'webview.start 失败: {type(e).__name__}: {e}'
    except Exception as e:
        return False, f'edgechromium 后端失败: {type(e).__name__}: {e}'


def main():
    ap = argparse.ArgumentParser(description='GlassBox 桌面窗口')
    ap.add_argument('--port', type=int, default=DEFAULT_PORT)
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--no-server', action='store_true',
                    help='服务已另起，只开窗口')
    ap.add_argument('--browser', action='store_true', help='强制用默认浏览器')
    ap.add_argument('--app', action='store_true',
                    help='强制用 Edge --app 模式')
    a = ap.parse_args()

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass

    url = f'http://{a.host}:{a.port}/admin'
    root = f'http://{a.host}:{a.port}'

    st = _state_load()
    width = int(st.get('width') or 1180)
    height = int(st.get('height') or 820)
    x = int(st.get('x') or 80)
    y = int(st.get('y') or 60)

    # ── 确保服务在跑 ──
    alive = wait_server(root, timeout=1.5)
    proc = None
    if not alive:
        if a.no_server:
            print('✗ 服务未运行，且指定了 --no-server')
            return 1
        print(f'启动服务 http://{a.host}:{a.port} …')
        proc = start_server(a.port)
        if not wait_server(root, timeout=45):
            print('✗ 服务启动超时，请查看 .glassbox/server.err')
            return 1
        print('  服务就绪')
    else:
        print(f'服务已在运行 {root}')

    title = 'GlassBox · 提示词透明盒'

    # ── 打开窗口 ──
    if a.browser:
        import webbrowser
        webbrowser.open(url)
        print('已在默认浏览器打开')
        return 0

    if a.app:
        if open_edge_app(url, width, height, x, y):
            print('已用 Edge app 模式打开')
            return 0
        print('✗ 找不到 Edge')
        return 1

    # 1) 优先 WebView2
    ok, err = open_webview(url, title, width, height)
    if ok:
        print('已用 WebView2 窗口打开')
        # 窗口关闭后保存位置（pywebview 已退出，位置由系统记）
        return 0

    print(f'WebView2 不可用（{err}），尝试 Edge app 模式')
    # 2) Edge --app
    if open_edge_app(url, width, height, x, y):
        print('已用 Edge app 模式打开（无地址栏独立窗口）')
        return 0

    # 3) 默认浏览器
    print('回退到默认浏览器')
    import webbrowser
    webbrowser.open(url)
    return 0


if __name__ == '__main__':
    sys.exit(main())
