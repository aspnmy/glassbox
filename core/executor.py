#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""执行后端抽象 —— 本机与虚拟机共用同一接口。

设计要点
========
  上层业务代码只调 execute()，不关心在哪执行。
  切换模式只换后端实现，业务逻辑零改动。

  NativeExecutor  在 Windows 本机跑（subprocess）
  VMExecutor      在 VM 内跑（SSH 远程执行）

  两者接口完全一致：
    run(cmd, cwd=None, timeout=30) -> {ok, code, stdout, stderr, ms}

为什么用 SSH 而非共享目录 + 本地执行
====================================
  共享目录（virtiofs/9p）在 Windows 上配置复杂且性能不稳。
  SSH 是 VM 自带能力，无需额外配置，且顺带获得：
    · 文件传输（scp）
    · 端口转发
    · 交互式调试
"""
import json
import os
import shlex
import subprocess
import sys
import time

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import mode as MODE


class Result(dict):
    """执行结果。用 dict 便于直接 JSON 返回。"""

    def __init__(self, ok, code=0, stdout='', stderr='', ms=0,
                 backend='', cmd=''):
        super().__init__(ok=ok, code=code, stdout=stdout, stderr=stderr,
                         ms=int(ms), backend=backend, cmd=cmd)


class BaseExecutor:
    name = 'base'

    def available(self):
        return False

    def run(self, cmd, cwd=None, timeout=30, shell=True):
        raise NotImplementedError

    def write_file(self, path, content):
        raise NotImplementedError

    def read_file(self, path):
        raise NotImplementedError

    def list_dir(self, path='.'):
        raise NotImplementedError

    def info(self):
        return {'name': self.name, 'available': self.available()}


class NativeExecutor(BaseExecutor):
    """本机执行（Windows）。"""

    name = 'native'

    def available(self):
        return True

    def run(self, cmd, cwd=None, timeout=30, shell=True):
        t0 = time.time()
        try:
            if shell and isinstance(cmd, str):
                if os.name == 'nt':
                    argv = ['powershell', '-NoProfile', '-Command', cmd]
                else:
                    argv = ['/bin/sh', '-c', cmd]
            else:
                argv = cmd
            r = subprocess.run(
                argv, cwd=cwd, timeout=timeout,
                capture_output=True, text=True,
                encoding='utf-8', errors='replace',
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            return Result(r.returncode == 0, r.returncode,
                          r.stdout or '', r.stderr or '',
                          (time.time() - t0) * 1000, self.name,
                          cmd if isinstance(cmd, str) else ' '.join(cmd))
        except subprocess.TimeoutExpired:
            return Result(False, -1, '', f'超时 {timeout}s',
                          (time.time() - t0) * 1000, self.name, str(cmd))
        except OSError as e:
            return Result(False, -1, '', f'{type(e).__name__}: {e}',
                          (time.time() - t0) * 1000, self.name, str(cmd))

    def write_file(self, path, content):
        try:
            os.makedirs(os.path.dirname(path) or '.', exist_ok=True)
            with open(path, 'w', encoding='utf-8', newline='\n') as f:
                f.write(content)
            return Result(True, 0, f'已写入 {len(content)} 字符',
                          '', 0, self.name, f'write {path}')
        except OSError as e:
            return Result(False, -1, '', f'{type(e).__name__}: {e}',
                          0, self.name, f'write {path}')

    def read_file(self, path):
        try:
            with open(path, 'r', encoding='utf-8', errors='replace') as f:
                return Result(True, 0, f.read(), '', 0, self.name,
                              f'read {path}')
        except OSError as e:
            return Result(False, -1, '', f'{type(e).__name__}: {e}',
                          0, self.name, f'read {path}')

    def list_dir(self, path='.'):
        try:
            items = []
            for n in sorted(os.listdir(path)):
                p = os.path.join(path, n)
                items.append({
                    'name': n,
                    'dir': os.path.isdir(p),
                    'size': os.path.getsize(p) if os.path.isfile(p) else 0,
                })
            return Result(True, 0, json.dumps(items, ensure_ascii=False),
                          '', 0, self.name, f'ls {path}')
        except OSError as e:
            return Result(False, -1, '', f'{type(e).__name__}: {e}',
                          0, self.name, f'ls {path}')


class VMExecutor(BaseExecutor):
    """VM 内执行（SSH）。

    依赖：
      · VM 已启动且 SSH 通（vm/vm.py start）
      · Windows 有内置 ssh 客户端（Win10+ 自带）

    认证：
      用密码不太方便（需 sshpass）。改用密钥：
      init_key() 生成密钥对并写入 VM 的 authorized_keys。
      首次需要密码，用 ssh_copy_id() 辅助。
    """

    name = 'vm'

    def __init__(self, host='127.0.0.1', port=None, user=None,
                 key_path=None, workdir='/home/{user}/work'):
        self.host = host
        self.port = port or MODE.VM_SSH_PORT
        self.user = user or 'glassbox'
        self.workdir = workdir.format(user=self.user)
        self.key_path = key_path or os.path.join(
            MODE.GP.data_dir(), 'vm', 'id_ed25519')

    def available(self):
        if not MODE._port_open(self.port, self.host):
            return False
        return os.path.exists(self.key_path)

    def _ssh_base(self):
        return [
            'ssh',
            '-p', str(self.port),
            '-i', self.key_path,
            '-o', 'StrictHostKeyChecking=no',
            '-o', 'UserKnownHostsFile=/dev/null',
            '-o', 'LogLevel=ERROR',
            '-o', 'BatchMode=yes',
            '-o', 'ConnectTimeout=6',
            f'{self.user}@{self.host}',
        ]

    def run(self, cmd, cwd=None, timeout=30, shell=True):
        t0 = time.time()
        if not self.available():
            return Result(False, -1, '', 'VM 不可达或密钥未配置',
                          (time.time() - t0) * 1000, self.name, str(cmd))
        wd = cwd or self.workdir
        # 用 bash -lc 保证环境变量（PATH 含 /usr/local/bin）
        remote = f'cd {shlex.quote(wd)} 2>/dev/null; bash -lc {shlex.quote(cmd)}'
        argv = self._ssh_base() + [remote]
        try:
            r = subprocess.run(argv, timeout=timeout,
                               capture_output=True, text=True,
                               encoding='utf-8', errors='replace',
                               creationflags=getattr(
                                   subprocess, 'CREATE_NO_WINDOW', 0))
            return Result(r.returncode == 0, r.returncode,
                          r.stdout or '', r.stderr or '',
                          (time.time() - t0) * 1000, self.name, cmd)
        except subprocess.TimeoutExpired:
            return Result(False, -1, '', f'超时 {timeout}s',
                          (time.time() - t0) * 1000, self.name, cmd)
        except OSError as e:
            return Result(False, -1, '', f'{type(e).__name__}: {e}',
                          (time.time() - t0) * 1000, self.name, cmd)

    def _remote_path(self, path):
        """把 Windows 路径映射到 VM 内路径。

        约定：项目里的 .glassbox/vm/share/ 挂载到 VM 的 /mnt/share
        其余路径按原样传（用户明确要给 VM 路径时）。
        """
        return path

    def write_file(self, path, content):
        # 用 base64 传输，避免引号/换行问题
        import base64
        b64 = base64.b64encode(content.encode('utf-8')).decode('ascii')
        cmd = (f'mkdir -p $(dirname {shlex.quote(path)}) && '
               f'echo {b64} | base64 -d > {shlex.quote(path)} && '
               f'wc -c < {shlex.quote(path)}')
        return self.run(cmd, timeout=60)

    def read_file(self, path):
        return self.run(f'cat {shlex.quote(path)}', timeout=60)

    def list_dir(self, path='.'):
        return self.run(
            f'ls -la --time-style=+ {shlex.quote(path)} 2>/dev/null',
            timeout=30)


# ══════════ 工厂 ══════════

def _load_smolvm():
    """惰性加载 smolvm 执行器（避免未部署时报错）。"""
    try:
        from core.executor_smolvm import SmolvmExecutor
        return SmolvmExecutor
    except ImportError:
        try:
            from executor_smolvm import SmolvmExecutor
            return SmolvmExecutor
        except ImportError:
            return None


def _executors():
    """可用的执行器表。vm 后端优先 smolvm，SSH 版留作兼容。"""
    t = {'native': NativeExecutor}
    sm = _load_smolvm()
    if sm is not None:
        t['vm'] = sm
    else:
        t['vm'] = VMExecutor
    return t


_EXECUTORS = {}


def get(mode=None):
    """按模式取执行器。mode 省略则读当前配置。"""
    mode = mode or MODE.current()
    if not _EXECUTORS:
        _EXECUTORS.update(_executors())

    cls = _EXECUTORS.get(mode, NativeExecutor)
    ex = cls()
    # VM 不可用时自动回退 native，保证业务不中断
    if mode == 'vm' and not ex.available():
        return NativeExecutor(), 'vm 不可用，已回退 native'
    return ex, ''


def describe():
    """诊断信息。"""
    cur = MODE.current()
    ex, note = get(cur)
    out = {
        'mode': cur,
        'backend': ex.name,
        'note': note,
        'executors': {},
    }
    if not _EXECUTORS:
        _EXECUTORS.update(_executors())
    for name, cls in _EXECUTORS.items():
        try:
            e = cls()
            out['executors'][name] = {
                'available': e.available(),
            }
        except Exception as ex2:
            out['executors'][name] = {'available': False,
                                      'error': str(ex2)[:80]}
    return out


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    print(json.dumps(describe(), ensure_ascii=False, indent=1))
    print()
    ex, note = get()
    print(f'当前执行器: {ex.name}' + (f'（{note}）' if note else ''))
    r = ex.run('echo hello from ' + ex.name)
    print(f'测试命令: ok={r["ok"]} out={r["stdout"].strip()!r} {r["ms"]}ms')
