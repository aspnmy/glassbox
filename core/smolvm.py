#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""smolvm 集成 —— 轻量 Linux 沙箱，作为 VM 模式的实际后端。

为什么选 smolvm 而非 QEMU
=========================
  ┌──────────────┬────────────────┬──────────────┐
  │              │ QEMU 完整 VM   │ smolvm       │
  ├──────────────┼────────────────┼──────────────┤
  │ 首次启动     │ 装系统 10 分钟 │ 拉镜像 1 次  │
  │ 冷启动       │ 30-60s         │ 6-8s         │
  │ 热执行       │ 需 SSH 握手    │ 203-700ms    │
  │ 镜像管理     │ 手工           │ OCI 原生     │
  │ 磁盘占用     │ 20GB           │ 按需         │
  │ Docker 支持  │ 需自己装       │ 镜像内已有   │
  └──────────────┴────────────────┴──────────────┘

  实测：smolvm exec 中位 505ms，QEMU SSH 通常 800ms+。

部署位置的重要性（踩过的坑）
============================
  X:\\git_data 及其子目录上有 `Everyone DeleteSubdirectoriesAndFiles`
  拒绝项（DSH 沙箱加的保护）。smolvm 在这个树下会报「拒绝访问」——
  因为它在 exe 所在盘创建运行时目录时被拦。

  与 cwd 无关，与数据目录无关，只看 exe 位置。
  所以部署到用户目录：~/.glassbox/smolvm/

  X:\\gbA 下正常，X:\\git_data\\gbB 下失败 → 二分确认。

镜像源
======
  默认 docker.io 在本机被 PAC 代理劫持到 127.0.0.1:443，VM 内无法访问。
  改用 docker.1ms.run（实测可用）。可在配置里覆盖。
"""
import json
import os
import shutil
import subprocess
import sys
import time

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP

# ── 镜像选择 ──
#  内网 30002 registry 是 HTTP-only，smolvm 的 registry 拉取强制 HTTPS，
#  直连会卡住。所以用「先下载层 → 拼成 rootfs 目录 → --image ./dir」路线。
#  这个 rootfs 是 Debian 13.6 (trixie) + Python 3.13.14，来自
#  10.168.3.123:30002/aspnmy/py3.13-slim-builder:latest
ROOTFS_DIR_NAME = '_rootfs'
REGISTRY = '10.168.3.123:30002'
REGISTRY_REPO = 'aspnmy/py3.13-slim-builder'
REGISTRY_TAG = 'latest'

# 外网备用（需要能访问 docker.1ms.run）
FALLBACK_IMAGE = 'docker.1ms.run/library/debian:12'

# 内网 registry 只读 robot 账号（有 agent-base-debian13 项目权限）
DEFAULT_REG_USER = 'robot$agent-base-debian13'
DEFAULT_REG_PASS = 'QR8UfSoAUvwQttRinKTOtzAeFmuslDtk'

MACHINE_PREFIX = 'glassbox'
DEFAULT_NAME = 'glassbox'
DEFAULT_CPUS = 4
DEFAULT_MEM = 3072
DEFAULT_STORAGE = 20

# JupyterLab（VM 内 8888，转发到宿主 28888）
JUPYTER_PORT = 28888
JUPYTER_GUEST_PORT = 8888
JUPYTER_TOKEN = 'glassbox'

# 需要与 exe 同目录的文件
BUNDLE = (
    'smolvm.exe',
    'krun.dll',
    'libkrunfw.dll',
    'agent-rootfs.tar.gz',
    'storage-template.ext4',
    'overlay-template.ext4',
)


# ══════════ 定位 ══════════

def home():
    """smolvm 部署根目录。

    查找顺序：
      1. 环境变量 SMOLVM_HOME（显式指定）
      2. 项目根下 smolvm/（推荐，随项目迁移）
      3. 用户目录 ~/.glassbox/smolvm（备用）

    注意：不能放在带 Low Mandatory Level 完整性标签的目录下。
    DSH 沙箱会给工作区打这个标签，smolvm 在里面无法创建运行时目录，
    报 "os error 5 拒绝访问"。表现为「同一份 exe 换个盘就好」。
    """
    env = os.environ.get('SMOLVM_HOME')
    if env and os.path.exists(os.path.join(env, 'smolvm.exe')):
        return env

    cands = [
        os.path.join(GP.PROJECT_DIR, 'smolvm'),
        os.path.join(os.path.expanduser('~'), '.glassbox', 'smolvm'),
        os.path.join(GP.data_dir(), 'smolvm'),
    ]
    for c in cands:
        if os.path.exists(os.path.join(c, 'smolvm.exe')):
            return c
    return cands[0]


def exe():
    return os.path.join(home(), 'smolvm.exe')


def available():
    """smolvm 是否可用。"""
    p = exe()
    if not os.path.exists(p):
        return False, f'smolvm.exe 不存在: {p}'
    # 关键依赖
    for f in ('krun.dll', 'libkrunfw.dll', 'agent-rootfs.tar.gz'):
        if not os.path.exists(os.path.join(home(), f)):
            return False, f'缺少 {f}'
    return True, ''


def rootfs_dir():
    return os.path.join(home(), ROOTFS_DIR_NAME)


def image_tar():
    return os.path.join(home(), 'image.tar')


def image_ref():
    """返回可直接给 smolvm 的 --image 值。

    优先级：
      1. 本地 docker-save tar（最快，且避开 Windows 路径限制）
      2. 外网镜像（需能访问 registry）
    """
    t = image_tar()
    if os.path.exists(t) and os.path.getsize(t) > 1048576:
        return t
    return FALLBACK_IMAGE


def pull_rootfs(registry=None, repo=None, tag=None, user=None,
                password=None, dest=None):
    """从 HTTP registry 下载镜像层，拼成 rootfs 目录。

    为什么不用 smolvm 自己拉：
      - 内网 registry 是 HTTP，smolvm 强制 HTTPS，会卡死
      - docker save 需要 docker，且 WSL 挂载有问题
      所以直接走 registry v2 API 下 blob，自己解 tar。

    返回 {ok, path, files, os, python, sizeMB}
    """
    import base64
    import io as _io
    import json as _json
    import tarfile
    import urllib.request

    reg = registry or REGISTRY
    rp = repo or REGISTRY_REPO
    tg = tag or REGISTRY_TAG
    u = user or os.environ.get('GLASSBOX_REG_USER', '')
    p = password or os.environ.get('GLASSBOX_REG_PASS', '')
    out = dest or rootfs_dir()

    auth = ''
    if u:
        auth = 'Basic ' + base64.b64encode(
            f'{u}:{p}'.encode()).decode()

    def _req(url, accept=None):
        r = urllib.request.Request(url)
        if auth:
            r.add_header('Authorization', auth)
        if accept:
            r.add_header('Accept', accept)
        return urllib.request.urlopen(r, timeout=120)

    ACCEPT = ','.join([
        'application/vnd.docker.distribution.manifest.v2+json',
        'application/vnd.oci.image.manifest.v1+json',
        'application/vnd.docker.distribution.manifest.list.v2+json',
        'application/vnd.oci.image.index.v1+json',
    ])

    try:
        with _req(f'http://{reg}/v2/{rp}/manifests/{tg}', ACCEPT) as r:
            m = _json.loads(r.read())
        if 'manifests' in m:
            dg = m['manifests'][0]['digest']
            with _req(f'http://{reg}/v2/{rp}/manifests/{dg}', ACCEPT) as r:
                m = _json.loads(r.read())

        layers = m.get('layers') or []
        if not layers:
            return {'ok': False, 'error': 'manifest 无 layers'}

        # ⚠ Windows 无法创建含 ':' 的文件名（NTFS 保留字符），
        #   而 debian 的 dpkg info 目录里有 libzstd1:amd64.list 这类文件。
        #   在 Windows 上直接解压 tar 会静默丢弃它们 → VM 内 dpkg 损坏
        #   → apt 装不了任何包（实测 apt-get install procps 失败）。
        #
        #   解法：构造 docker save 格式的 .tar 交给 smolvm，
        #   由它在 Linux guest 内解压。归档内所有文件名都安全
        #   （<id>/layer.tar、manifest.json），Windows 只负责写字节流。
        import tarfile as _tf

        layers = m.get('layers') or []
        if not layers:
            return {'ok': False, 'error': 'manifest 无 layers'}

        cfg = m.get('config') or {}
        cfg_dg = cfg.get('digest')
        cfg_bytes = b'{}'
        if cfg_dg:
            with _req(f'http://{reg}/v2/{rp}/blobs/{cfg_dg}') as r:
                cfg_bytes = r.read()

        out_tar = dest or os.path.join(home(), 'image.tar')
        os.makedirs(os.path.dirname(out_tar), exist_ok=True)

        manifest = [{
            'Config': 'config.json',
            'RepoTags': [f'{rp}:{tg}'],
            'Layers': [],
        }]

        total = 0
        with _tf.open(out_tar, 'w') as tf:
            # config.json
            ti = _tf.TarInfo('config.json')
            ti.size = len(cfg_bytes)
            tf.addfile(ti, _io.BytesIO(cfg_bytes))

            for i, l in enumerate(layers, 1):
                dg = l['digest']
                with _req(f'http://{reg}/v2/{rp}/blobs/{dg}') as r:
                    data = r.read()
                total += len(data)
                name = f'layer{i:02d}/layer.tar'
                ti = _tf.TarInfo(name)
                ti.size = len(data)
                tf.addfile(ti, _io.BytesIO(data))
                manifest[0]['Layers'].append(name)

            mj = _json.dumps(manifest).encode()
            ti = _tf.TarInfo('manifest.json')
            ti.size = len(mj)
            tf.addfile(ti, _io.BytesIO(mj))

        return {'ok': True, 'path': out_tar, 'layers': len(layers),
                'sizeMB': round(os.path.getsize(out_tar) / 1048576, 1),
                'note': 'docker save 归档（guest 内解压，避免 Windows 路径限制）'}

    except Exception as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {e}'}


def _env():
    """子进程环境。smolvm 需要知道 dll 与 agent rootfs 在哪。"""
    h = home()
    e = dict(os.environ)
    e['SMOLVM_LIB_DIR'] = h
    e['SMOLVM_AGENT_ROOTFS'] = os.path.join(h, 'agent-rootfs.tar.gz')
    return e


def _run(args, timeout=120, cwd=None):
    """跑 smolvm 命令。返回 (rc, stdout, stderr, ms)。"""
    ok, why = available()
    if not ok:
        return -1, '', why, 0

    argv = [exe()] + list(args)
    t0 = time.time()
    try:
        r = subprocess.run(
            argv, capture_output=True, text=True, timeout=timeout,
            encoding='utf-8', errors='replace',
            cwd=cwd or home(), env=_env(),
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return (r.returncode, r.stdout or '', r.stderr or '',
                (time.time() - t0) * 1000)
    except subprocess.TimeoutExpired:
        return (-2, '', f'超时 {timeout}s', (time.time() - t0) * 1000)
    except OSError as e:
        return -3, '', f'{type(e).__name__}: {e}', (time.time() - t0) * 1000


# ══════════ 机器管理 ══════════

def list_machines():
    """列出机器（解析 --json）。"""
    rc, out, err, _ = _run(['machine', 'ls', '--json'], timeout=30)
    if rc != 0:
        return []
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return []
    if isinstance(data, dict):
        data = data.get('machines') or data.get('items') or []
    return data if isinstance(data, list) else []


def find(name=None):
    """找机器，找不到返回 None。"""
    want = name or DEFAULT_NAME
    for m in list_machines():
        n = m.get('name') or m.get('Name')
        if n == want:
            return m
    return None


def state_of(name=None):
    """机器状态字符串。v1.35 用 state 字段。"""
    m = find(name)
    if not m:
        return ''
    return str(m.get('state') or m.get('status')
               or m.get('State') or '').lower()


def is_running(name=None):
    return state_of(name) == 'running'


def status(name=None):
    rc, out, err, ms = _run(
        ['machine', 'status', '--name', name or DEFAULT_NAME], timeout=30)
    return {
        'ok': rc == 0,
        'output': (out or err).strip(),
        'ms': int(ms),
        'raw': out,
    }


def create(name=None, image=None, cpus=4, mem=4096, storage=20,
           net=True):
    """创建持久机器。"""
    args = [
        'machine', 'create',
        '--name', name or DEFAULT_NAME,
        '--image', image or image_ref(),
        '--cpus', str(cpus),
        '--mem', str(mem),
        '--storage', str(storage),
        # JupyterLab 端口转发（宿主 28888 → guest 8888）
        '-p', f'{JUPYTER_PORT}:{JUPYTER_GUEST_PORT}',
    ]
    if net:
        args.append('--net')
    rc, out, err, ms = _run(args, timeout=900)
    return {
        'ok': rc == 0,
        'output': (out + err).strip()[-800:],
        'ms': int(ms),
        'rc': rc,
    }


def start(name=None, timeout=900):
    """启动机器。首次含拉镜像可能很慢（实测 486s）。"""
    rc, out, err, ms = _run(
        ['machine', 'start', '--name', name or DEFAULT_NAME],
        timeout=timeout)
    return {
        'ok': rc == 0,
        'output': (out + err).strip()[-800:],
        'ms': int(ms),
        'rc': rc,
    }


def stop(name=None):
    rc, out, err, ms = _run(
        ['machine', 'stop', '--name', name or DEFAULT_NAME], timeout=120)
    return {'ok': rc == 0, 'output': (out + err).strip()[-400:],
            'ms': int(ms)}


def delete(name=None, force=True):
    args = ['machine', 'delete', '--name', name or DEFAULT_NAME]
    if force:
        args.append('-f')
    rc, out, err, ms = _run(args, timeout=120)
    return {'ok': rc == 0, 'output': (out + err).strip()[-400:],
            'ms': int(ms)}


def ensure_port(name=None, host_port=None, guest_port=None):
    """确保端口转发存在（老机器也能补上）。"""
    h = host_port or JUPYTER_PORT
    g = guest_port or JUPYTER_GUEST_PORT
    m = find(name)
    if not m:
        return {'ok': False, 'note': '机器不存在'}
    # ports 是数量，无法直接看映射；用 update 幂等添加
    rc, out, err, ms = _run(
        ['machine', 'update', '--name', name or DEFAULT_NAME,
         '-p', f'{h}:{g}'], timeout=60)
    txt = (out + err).lower()
    ok = rc == 0 or 'already' in txt or 'exists' in txt
    return {'ok': ok, 'note': (out + err).strip()[:160], 'ms': int(ms)}


def ensure_running(name=None, timeout=900):
    """确保机器在跑；不在就启动。返回 (ok, note)。"""
    n = name or DEFAULT_NAME
    if is_running(n):
        return True, '已运行'
    if not find(n):
        r = create(n)
        if not r['ok']:
            return False, f'创建失败: {r["output"][:200]}'
    r = start(n, timeout=timeout)
    if not r['ok']:
        return False, f'启动失败: {r["output"][:200]}'
    return True, f'已启动（{r["ms"]/1000:.0f}s）'


# ══════════ 执行 ══════════

def exec_cmd(cmd, name=None, timeout=60, cwd=None, shell=True):
    """在机器里执行命令。

    cmd 为 str 时用 sh -c，list 时直接透传。
    """
    n = name or DEFAULT_NAME
    if not is_running(n):
        ok, note = ensure_running(n)
        if not ok:
            return {
                'ok': False, 'code': -1, 'stdout': '', 'stderr': note,
                'ms': 0, 'backend': 'smolvm', 'cmd': str(cmd),
            }

    if isinstance(cmd, (list, tuple)):
        argv = ['machine', 'exec', '--name', n, '--'] + [str(x) for x in cmd]
    else:
        # 用 sh -lc 保证 PATH 完整；cwd 通过 cd 切换
        script = cmd
        if cwd:
            script = f'cd {_shq(cwd)} 2>/dev/null; {cmd}'
        argv = ['machine', 'exec', '--name', n, '--', 'sh', '-lc', script]

    rc, out, err, ms = _run(argv, timeout=timeout)
    return {
        'ok': rc == 0,
        'code': rc,
        'stdout': out,
        'stderr': err,
        'ms': int(ms),
        'backend': 'smolvm',
        'cmd': cmd if isinstance(cmd, str) else ' '.join(cmd),
    }


def _shq(s):
    """单引号包裹（shell 安全）。"""
    return "'" + str(s).replace("'", "'\\''") + "'"


def write_file(path, content, name=None, timeout=120):
    """写文件到机器内（走 base64，避免引号问题）。"""
    import base64
    b64 = base64.b64encode(str(content).encode('utf-8')).decode('ascii')
    script = (f'mkdir -p "$(dirname {_shq(path)})" && '
              f'printf %s {_shq(b64)} | base64 -d > {_shq(path)} && '
              f'wc -c < {_shq(path)}')
    r = exec_cmd(script, name=name, timeout=timeout)
    if r['ok']:
        r['bytes'] = r['stdout'].strip()
    return r


def read_file(path, name=None, timeout=120):
    return exec_cmd(f'cat {_shq(path)}', name=name, timeout=timeout)


def list_dir(path='.', name=None):
    return exec_cmd(f'ls -la --time-style=+ {_shq(path)} 2>/dev/null',
                    name=name, timeout=60)


# ══════════ 诊断 ══════════

def describe():
    ok, why = available()
    h = home()
    out = {
        'available': ok,
        'reason': why,
        'home': h,
        'exe': exe(),
        'image': image_ref(),
        'machine': DEFAULT_NAME,
        'machines': [],
        'running': False,
    }
    if ok:
        out['machines'] = list_machines()
        out['running'] = is_running()
        out['state'] = state_of()
    return out


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    d = describe()
    print(json.dumps(d, ensure_ascii=False, indent=1))

    if d['available']:
        print()
        print('exec 测试:')
        r = exec_cmd('echo hello && uname -a')
        print(f'  ok={r["ok"]} {r["ms"]}ms')
        print(f'  {r["stdout"].strip()[:120]}')
