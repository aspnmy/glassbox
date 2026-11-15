#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GlassBox 路径解析 —— 所有依赖都在项目主目录的 .glassbox/ 下。

设计原则
========
本组件是独立项目，为方便用户使用，关键依赖（模型、数据库、配置、日志）
全部收在项目主目录下的 .glassbox/，整个文件夹可随项目一起迁移或打包：

  glassbox/
  ├── governance-proxy.py
  ├── .glassbox/                     ← 全部运行时依赖（git 忽略）
  │   ├── models/                    ← 向量模型（596MB，按需下载）
  │   │   └── qwen3-embedding/onnx-community/
  │   │       └── Qwen3-Embedding-0.6B-ONNX/master/
  │   ├── rag.db                     ← RAG 数据库
  │   ├── proxy-config.json          ← 面板配置
  │   ├── proxy-events.jsonl         ← 审计日志
  │   └── install-state.json         ← 安装状态
  └── data/                          ← 旧位置（兼容保留）

覆盖顺序
========
  环境变量（显式指定，最高优先）
    GLASSBOX_HOME        数据目录
    GLASSBOX_MODEL_DIR   模型目录

  否则用项目内 .glassbox/，旧位置仅作回退兼容。
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import os

# 项目根目录（本文件所在目录）
# 本文件在 <项目>/core/ 下，项目根是上两级
PROJECT_DIR = os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))

# 项目内的数据根目录（名字与旧位置一致，减少认知负担）
PROJECT_HOME = os.path.join(PROJECT_DIR, '.glassbox')

# 模型在数据根目录下的相对路径
MODEL_REL = os.path.join(
    'models', 'qwen3-embedding', 'onnx-community',
    'Qwen3-Embedding-0.6B-ONNX', 'master')


def _has_model(path):
    """判断目录是否是完整的模型目录。"""
    if not path or not os.path.isdir(path):
        return False
    if not os.path.exists(os.path.join(path, 'tokenizer.json')):
        return False
    onnx_dir = os.path.join(path, 'onnx')
    if not os.path.isdir(onnx_dir):
        return False
    try:
        return any(f.endswith('.onnx') for f in os.listdir(onnx_dir))
    except OSError:
        return False


def project_model_dir():
    """项目内的模型目录（无论是否存在）。"""
    return os.path.join(PROJECT_HOME, MODEL_REL)


def legacy_model_dirs():
    """旧位置候选（兼容早期版本）。"""
    home = os.path.expanduser('~')
    return [
        os.path.join(home, '.glassbox', MODEL_REL),
        os.path.join(PROJECT_DIR, 'models', MODEL_REL),
    ]


def model_dir():
    """解析当前应使用的模型目录。

    优先用项目内 .glassbox/models/；不存在时回退旧位置；
    都没有则返回项目内路径（作为下载目标）。
    """
    env = os.environ.get('GLASSBOX_MODEL_DIR')
    if env and _has_model(env):
        return env

    proj = project_model_dir()
    if _has_model(proj):
        return proj

    for cand in legacy_model_dirs():
        if _has_model(cand):
            return cand

    return proj


def data_dir():
    """解析数据目录（rag.db / 配置 / 日志）。

    优先 GLASSBOX_HOME 环境变量，否则项目内 .glassbox/。
    若旧位置 <项目>/data 有数据库而 .glassbox 没有，回退到 data
    （避免升级后读到空库）。
    """
    env = os.environ.get('GLASSBOX_HOME')
    if env:
        return env

    home = PROJECT_HOME
    legacy_data = os.path.join(PROJECT_DIR, 'data')

    # 项目内 .glassbox 已有库 → 用它
    if os.path.exists(os.path.join(home, 'rag.db')):
        return home
    # .glassbox 还没建，但旧 data/ 有库 → 继续用 data（避免读空库）
    if os.path.exists(os.path.join(legacy_data, 'rag.db')) \
            and not os.path.exists(os.path.join(home, 'rag.db')):
        return legacy_data

    return home


def model_source():
    """当前模型是从哪个位置找到的（诊断用）。"""
    cur = model_dir()
    if os.path.abspath(cur) == os.path.abspath(project_model_dir()):
        return 'project'
    for cand in legacy_model_dirs():
        if os.path.abspath(cur) == os.path.abspath(cand):
            return 'legacy:' + cand
    return 'none'


def describe():
    """返回路径状态，供面板/诊断显示。"""
    cur_model = model_dir()
    cur_data = data_dir()
    proj_model = project_model_dir()
    return {
        'projectDir': PROJECT_DIR,
        'projectHome': PROJECT_HOME,
        'dataDir': cur_data,
        'dataInProject': os.path.abspath(cur_data).startswith(
            os.path.abspath(PROJECT_DIR)),
        'dbPath': os.path.join(cur_data, 'rag.db'),
        'dbExists': os.path.exists(os.path.join(cur_data, 'rag.db')),
        'modelDir': cur_model,
        'modelSource': model_source(),
        'modelReady': _has_model(cur_model),
        'projectModelPath': proj_model,
        'projectModelReady': _has_model(proj_model),
    }


if __name__ == '__main__':
    import json
    import sys

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    print(json.dumps(describe(), ensure_ascii=False, indent=1))
