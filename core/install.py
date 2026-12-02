#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GlassBox 环境安装器 —— 检查、下载、安装运行所需资源。

设计
====
把「运行所需」与「代码」分离：
  · 代码随仓库分发（几十 KB）
  · 模型与依赖按需下载（数百 MB）

面板可调用本模块的四个动作：
  check    检查环境状态（依赖 / 模型）
  install  安装 Python 依赖（pip）
  download 下载模型文件（支持自定义 URL）
  verify   验证安装结果（实际跑一次向量）

资源清单
========
依赖包：onnxruntime / tokenizers / numpy
模型文件：Qwen3-Embedding-0.6B-ONNX（约 596 MB）
  默认源可从环境变量 GLASSBOX_MODEL_URL 覆盖，或用面板填自定义 URL。

安装位置
========
<GLASSBOX_HOME>/models/qwen3-embedding/onnx-community/Qwen3-Embedding-0.6B-ONNX/master/
  ├── config.json
  ├── tokenizer.json
  ├── tokenizer_config.json
  └── onnx/model_quantized.onnx

状态文件
========
<GLASSBOX_HOME>/install-state.json
  { "depsCheckedAt": ..., "modelInstalledAt": ..., "modelSource": ... }

用法（CLI）
===========
  python install.py --check
  python install.py --install
  python install.py --download [--url <自定义URL>]
  python install.py --verify
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))

# 路径统一由 glassbox_paths 解析：模型装到 <项目>/models/
try:
    from core import paths as _GP
    GLASSBOX_HOME = _GP.data_dir()
    _MODEL_DIR = _GP.model_dir()
except ImportError:
    GLASSBOX_HOME = os.environ.get(
        'GLASSBOX_HOME',
        os.path.join(os.path.expanduser('~'), '.glassbox'))
    _MODEL_DIR = os.path.join(
        GLASSBOX_HOME, 'models', 'qwen3-embedding', 'onnx-community',
        'Qwen3-Embedding-0.6B-ONNX', 'master')

STATE_FILE = os.path.join(GLASSBOX_HOME, 'install-state.json')

# 依赖包（import 名 → pip 名）
DEPS = [
    ('onnxruntime', 'onnxruntime'),
    ('tokenizers', 'tokenizers'),
    ('numpy', 'numpy'),
]

# 模型文件清单（相对模型根目录）
MODEL_ROOT = _MODEL_DIR

MODEL_FILES = [
    ('config.json', 'config.json'),
    ('tokenizer.json', 'tokenizer.json'),
    ('tokenizer_config.json', 'tokenizer_config.json'),
    ('onnx/model_quantized.onnx', 'onnx/model_quantized.onnx'),
]

# ── 下载源 ───────────────────────────────────────────────
#
# 两种源，统一由 download_model 自动识别：
#
#   ① 官方源（HuggingFace 风格目录，base/<file>）
#      https://huggingface.co/onnx-community/Qwen3-Embedding-0.6B-ONNX/resolve/main
#      ⚠ 客户环境通常访问不到 HF —— 仅开发态可用
#
#   ② 自建源（GitHub 仓库目录，glassbox-lib）
#      https://github.com/aspnmy/glassbox-lib/raw/main/models/qwen3-embedding
#      ⚠ 需支持 GitHub raw / media 直链（LFS 文件自动走 media 端点）
#
# 默认指向自建源：客户环境访问不到 HF，开发态两者都通，
# 故统一以自建源为默认，官方源地址保留在 docstring 与 README 供核对。
HF_MODEL_URL = ('https://huggingface.co/onnx-community/'
                'Qwen3-Embedding-0.6B-ONNX/resolve/main')

GH_MODEL_URL = ('https://github.com/aspnmy/glassbox-lib/raw/main/'
                'models/qwen3-embedding')

DEFAULT_MODEL_URL = os.environ.get(
    'GLASSBOX_MODEL_URL',
    os.environ.get('GLASSBOX_MODEL_SOURCE') or GH_MODEL_URL)

# 下载源可切换：设置 GLASSBOX_MODEL_URL 覆盖，或用 admin 界面输入框
# 例：GLASSBOX_MODEL_URL=https://huggingface.co/.../resolve/main



# ── 状态读写 ─────────────────────────────────────────────
def load_state():
    try:
        with io.open(STATE_FILE, encoding='utf-8') as fh:
            return json.load(fh)
    except (OSError, json.JSONDecodeError):
        return {}


def save_state(st):
    os.makedirs(GLASSBOX_HOME, exist_ok=True)
    with io.open(STATE_FILE, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump(st, fh, ensure_ascii=False, indent=2)


# ── 检查 ─────────────────────────────────────────────────
def check_deps():
    """检查 Python 依赖，返回 [{name, ok, version}]。"""
    out = []
    for mod, pkg in DEPS:
        try:
            m = __import__(mod)
            ver = getattr(m, '__version__', '?')
            out.append({'name': pkg, 'module': mod, 'ok': True, 'version': ver})
        except ImportError:
            out.append({'name': pkg, 'module': mod, 'ok': False, 'version': ''})
    return out


def check_model(model_root=None):
    """检查模型文件完整性。"""
    root = model_root or MODEL_ROOT
    files = []
    total = 0
    missing = 0
    for _key, rel in MODEL_FILES:
        p = os.path.join(root, rel)
        if os.path.exists(p):
            sz = os.path.getsize(p)
            total += sz
            files.append({'file': rel, 'ok': True, 'size': sz})
        else:
            missing += 1
            files.append({'file': rel, 'ok': False, 'size': 0})
    return {
        'root': root,
        'files': files,
        'totalBytes': total,
        'missing': missing,
        'complete': missing == 0,
    }


def check_all():
    """综合状态。"""
    deps = check_deps()
    model = check_model()
    st = load_state()

    deps_ok = all(d['ok'] for d in deps)
    ready = deps_ok and model['complete']

    return {
        'ready': ready,
        'deps': deps,
        'depsOk': deps_ok,
        'model': model,
        'home': GLASSBOX_HOME,
        'modelRoot': model['root'],
        'defaultUrl': DEFAULT_MODEL_URL,
        'state': st,
        'nextActions': _next_actions(deps_ok, model['complete']),
    }


def _next_actions(deps_ok, model_ok):
    acts = []
    if not deps_ok:
        acts.append({'action': 'install', 'label': '安装 Python 依赖',
                     'hint': '执行 pip install onnxruntime tokenizers numpy'})
    if not model_ok:
        acts.append({'action': 'download', 'label': '下载向量模型',
                     'hint': '约 596 MB，可从面板填入自定义 URL 加速'})
    if not acts:
        acts.append({'action': 'verify', 'label': '验证安装',
                     'hint': '实际跑一次向量计算确认可用'})
    return acts


# ── 安装依赖 ─────────────────────────────────────────────
def install_deps(progress=None):
    """pip 安装缺失的依赖。返回 (ok, 日志行列表)。"""
    logs = []
    missing = [d['name'] for d in check_deps() if not d['ok']]
    if not missing:
        logs.append('依赖已齐全，无需安装')
        return True, logs

    cmd = [sys.executable, '-m', 'pip', 'install', '--quiet',
           '--disable-pip-version-check'] + missing
    logs.append('执行: ' + ' '.join(cmd))
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=900, encoding='utf-8', errors='replace')
        if r.stdout:
            logs.extend(r.stdout.strip().splitlines()[-10:])
        if r.stderr:
            logs.extend(r.stderr.strip().splitlines()[-10:])
        ok = r.returncode == 0
        logs.append('安装' + ('成功' if ok else f'失败（exit {r.returncode}）'))
    except (OSError, subprocess.SubprocessError) as e:
        logs.append(f'执行失败: {e}')
        return False, logs

    if ok:
        st = load_state()
        st['depsInstalledAt'] = int(time.time())
        save_state(st)
    return ok, logs


# ── 下载模型 ─────────────────────────────────────────────
def _download_one(url, dst, label, progress=None):
    """下载单个文件，返回 (ok, 错误)。"""
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    tmp = dst + '.part'

    def hook(blocks, bs, total):
        if progress and total > 0:
            got = min(blocks * bs, total)
            progress(label, got, total)

    try:
        req = urllib.request.Request(url, headers={'User-Agent': 'glassbox/1.0'})
        with urllib.request.urlopen(req, timeout=60) as r, \
                io.open(tmp, 'wb') as fh:
            total = int(r.headers.get('content-length') or 0)
            got = 0
            while True:
                chunk = r.read(256 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                if progress and total > 0:
                    progress(label, got, total)
        os.replace(tmp, dst)
        return True, None
    except urllib.error.HTTPError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, f'HTTP {e.code}'
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, str(e)[:200]


def _is_lfs_pointer(path):
    """判断本地文件是否是 LFS 指针（134 字节左右，含 version https://git-lfs）。"""
    try:
        if os.path.getsize(path) > 1024:
            return False
        with io.open(path, 'r', encoding='utf-8', errors='ignore') as fh:
            return 'version https://git-lfs' in fh.read(200)
    except OSError:
        return False


def _gh_media_url(url):
    """把 GitHub raw 直链转成 media 直链（普通大文件用；LFS 对象该端点不生效）。"""
    m = re.match(
        r'^https?://github\.com/([^/]+)/([^/]+)/raw/([^/]+)/(.+)$', url)
    if not m:
        return None
    o, r, ref, path = m.groups()
    return f'https://media.githubusercontent.com/media/{o}/{r}/{ref}/{path}'


def _gh_lfs_download(url, dst, progress=None):
    """从 GitHub 仓库按 LFS 协议下载单文件。

    为什么需要这个：GitHub 对 LFS 管理的文件，
    raw / media 端点都拿不到真实内容（raw 返回 134 字节指针，
    media 对 LFS 对象返回 404）。必须走 LFS batch API。

    流程：
      ① 先 GET raw 拿到指针，解析 oid 与 size
      ② POST <repo>.git/info/lfs/objects/batch 换真实下载地址
      ③ 从该地址下载（HTTP 200 + 正确 Content-Length）

    匿名可用 —— 公开仓库的 LFS 对象无需认证。
    """
    m = re.match(
        r'^https?://github\.com/([^/]+)/([^/]+)/raw/([^/]+)/(.+)$', url)
    if not m:
        return False, '不是 GitHub raw 链接，无法走 LFS 协议'
    owner, repo, ref, path = m.groups()

    # ① 读指针
    ptr_url = f'https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}'
    try:
        req = urllib.request.Request(ptr_url, headers={'User-Agent': 'glassbox'})
        with urllib.request.urlopen(req, timeout=60) as r:
            ptr = r.read(2048).decode('utf-8', errors='ignore')
    except Exception as e:  # noqa: BLE001
        return False, f'读指针失败: {str(e)[:120]}'

    if 'version https://git-lfs' not in ptr:
        return False, '该文件不是 LFS 指针'

    oid = size = None
    for line in ptr.splitlines():
        if line.startswith('oid sha256:'):
            oid = line.split(':', 1)[1].strip()
        elif line.startswith('size '):
            try:
                size = int(line.split()[1])
            except (IndexError, ValueError):
                pass
    if not oid:
        return False, '指针里没有 oid'

    # ② batch 换下载地址
    batch = (f'https://github.com/{owner}/{repo}.git/info/lfs/objects/batch')
    payload = json.dumps({
        'operation': 'download',
        'transfers': ['basic'],
        'objects': [{'oid': oid, 'size': size or 1}],
    }).encode('utf-8')
    try:
        req = urllib.request.Request(
            batch, data=payload,
            headers={'Accept': 'application/vnd.git-lfs+json',
                     'Content-Type': 'application/vnd.git-lfs+json',
                     'User-Agent': 'glassbox'})
        with urllib.request.urlopen(req, timeout=60) as r:
            res = json.loads(r.read().decode('utf-8', errors='replace'))
    except Exception as e:  # noqa: BLE001
        return False, f'LFS batch 失败: {str(e)[:120]}'

    objs = res.get('objects') or []
    if not objs:
        return False, 'LFS batch 无返回对象'
    obj = objs[0]
    if obj.get('error'):
        return False, f"LFS 服务端: {obj['error'].get('message', '未知')}"
    href = ((obj.get('actions') or {}).get('download') or {}).get('href')
    if not href:
        return False, 'LFS batch 未给出下载地址'

    # ③ 下载
    os.makedirs(os.path.dirname(dst) or '.', exist_ok=True)
    tmp = dst + '.part'
    try:
        req = urllib.request.Request(href, headers={'User-Agent': 'glassbox'})
        with urllib.request.urlopen(req, timeout=300) as r, io.open(tmp, 'wb') as fh:
            total = r.headers.get('Content-Length')
            total = int(total) if total else 0
            got = 0
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                fh.write(chunk)
                got += len(chunk)
                if progress and total:
                    try:
                        progress(rel=os.path.basename(dst), got=got, total=total)
                    except TypeError:
                        pass
        os.replace(tmp, dst)
        return True, f'LFS 下载完成 {os.path.getsize(dst)} B'
    except Exception as e:  # noqa: BLE001
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return False, f'LFS 下载失败: {str(e)[:120]}'


def _download_one_smart(url, dst, rel, progress=None):
    """下载单个文件，自动适配 HF 直链 / GitHub 普通文件 / GitHub LFS 对象。

    判定顺序：
      ① 直接下载；落地是真实内容 → 完成
      ② 落地是 LFS 指针 → 走 LFS batch 协议重下（GitHub 专属）
      ③ 直接下载失败且是 GitHub → 试 media 端点（普通大文件）
    """
    ok, err = _download_one(url, dst, rel, progress)

    if ok and _is_lfs_pointer(dst):
        try:
            os.unlink(dst)
        except OSError:
            pass
        return _gh_lfs_download(url, dst, progress)

    if not ok and 'github.com' in url:
        media = _gh_media_url(url)
        if media:
            ok2, err2 = _download_one(media, dst, rel, progress)
            if ok2 and not _is_lfs_pointer(dst):
                return True, 'media 直链成功'
            if ok2 and _is_lfs_pointer(dst):
                try:
                    os.unlink(dst)
                except OSError:
                    pass
                return _gh_lfs_download(url, dst, progress)
            return _gh_lfs_download(url, dst, progress)

    return ok, err


    # 成功但落地的是 LFS 指针 → 说明该文件在 git 里只是指针
    if ok and _is_lfs_pointer(dst):
        media = _gh_media_url(url)
        if media:
            try:
                os.unlink(dst)
            except OSError:
                pass
            ok2, err2 = _download_one(media, dst, rel, progress)
            if ok2:
                return True, f'LFS→media 直链成功'
            return False, f'LFS 指针且 media 直链失败: {err2}'
        return False, '拿到 LFS 指针但非 GitHub 源，无法转 media'

    return ok, err


def download_model(base_url=None, model_root=None, progress=None):
    """从 base_url 下载全部模型文件。

    base_url 支持三种风格，自动识别，无需调用方区分：

      ① HuggingFace 风格目录   base/<file>
         https://huggingface.co/<org>/<repo>/resolve/main
         ⚠ 客户环境通常访问不到

      ② GitHub 仓库目录风格     base/<file>，LFS 文件自动转 media 直链
         https://github.com/aspnmy/glassbox-lib/raw/main/models/qwen3-embedding
         ✅ 客户可用；默认源

      ③ 本地 file:// 或内网镜像目录

    判定依据：URL 里是否含 github.com —— 是则启用 LFS media 回退。
    """
    root = model_root or MODEL_ROOT
    base = (base_url or DEFAULT_MODEL_URL).rstrip('/')
    is_github = 'github.com' in base
    logs = []
    if is_github:
        logs.append('源: GitHub（LFS 文件自动走 media 直链）')
    ok_count = 0

    for rel_key, rel in MODEL_FILES:
        dst = os.path.join(root, rel)
        if os.path.exists(dst) and os.path.getsize(dst) > 0 \
                and not _is_lfs_pointer(dst):
            logs.append(f'已存在，跳过: {rel}')
            ok_count += 1
            continue

        url = f'{base}/{rel_key}'
        logs.append(f'下载: {rel}')
        ok, err = _download_one_smart(url, dst, rel, progress)
        if ok:
            ok_count += 1
            logs.append(f'  完成 {rel} ({os.path.getsize(dst)} B)')
        else:
            logs.append(f'  失败 {rel}: {err}')

    complete = ok_count == len(MODEL_FILES)
    if complete:
        st = load_state()
        st['modelInstalledAt'] = int(time.time())
        st['modelSource'] = base
        save_state(st)

    logs.append(f'下载结果: {ok_count}/{len(MODEL_FILES)} 个文件')
    return complete, logs



# ── 验证 ─────────────────────────────────────────────────
def verify():
    """实际跑一次向量计算，确认模型与依赖都可用。"""
    if not all(d['ok'] for d in check_deps()):
        return False, '依赖未装齐'
    if not check_model()['complete']:
        return False, '模型文件不完整'
    try:
        sys.path.insert(0, HERE)
        import importlib
        if 'local_embedder' in sys.modules:
            importlib.reload(sys.modules['local_embedder'])
        from llm import local_embedder
        e = local_embedder.Embedder()
        v = e.embed_documents(['glassbox verify'])[0]
        return True, f'向量维度 {len(v)}，模型可用'
    except Exception as e:
        return False, f'验证失败: {type(e).__name__}: {e}'


# ── CLI ──────────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description='GlassBox 环境安装器')
    ap.add_argument('--check', action='store_true', help='检查环境')
    ap.add_argument('--install', action='store_true', help='安装依赖')
    ap.add_argument('--download', action='store_true', help='下载模型')
    ap.add_argument('--verify', action='store_true', help='验证安装')
    ap.add_argument('--url', default=None, help='自定义模型下载地址')
    a = ap.parse_args()

    if a.check:
        r = check_all()
        print(json.dumps(r, ensure_ascii=False, indent=1))
        return 0

    if a.install:
        ok, logs = install_deps()
        for l in logs:
            print(l)
        return 0 if ok else 1

    if a.download:
        def prog(label, got, total):
            pct = got / total * 100 if total else 0
            print(f'\r  {label}: {got/1048576:.1f}/{total/1048576:.1f} MB '
                  f'({pct:.0f}%)', end='', flush=True)

        ok, logs = download_model(a.url, progress=prog)
        print()
        for l in logs:
            print(l)
        return 0 if ok else 1

    if a.verify:
        ok, msg = verify()
        print(msg)
        return 0 if ok else 1

    ap.print_help()
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
