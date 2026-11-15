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

# 默认下载源（HuggingFace 镜像结构）
DEFAULT_MODEL_URL = os.environ.get(
    'GLASSBOX_MODEL_URL',
    'https://huggingface.co/onnx-community/Qwen3-Embedding-0.6B-ONNX/resolve/main')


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


def download_model(base_url=None, model_root=None, progress=None):
    """从 base_url 下载全部模型文件。

    base_url 可以是：
      · HuggingFace 风格目录（拼 /<file>）
      · 本地 file:// 路径
      · 内网镜像地址
    """
    root = model_root or MODEL_ROOT
    base = (base_url or DEFAULT_MODEL_URL).rstrip('/')
    logs = []
    ok_count = 0

    for rel_key, rel in MODEL_FILES:
        dst = os.path.join(root, rel)
        if os.path.exists(dst) and os.path.getsize(dst) > 0:
            logs.append(f'已存在，跳过: {rel}')
            ok_count += 1
            continue

        url = f'{base}/{rel_key}'
        logs.append(f'下载: {rel}')
        ok, err = _download_one(url, dst, rel, progress)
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
