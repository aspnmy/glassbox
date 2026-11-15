#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""laya 版工具打分器 —— 供评分环节选择 fastapi/laya 后端时使用。

与 OpenAI 版 score_chunk 的区别
===============================
  OpenAI 版：一次请求多个工具，返回逗号分隔的数字
  laya 版  ：一次请求多个 question，返回类型化决策

laya 最优用法是"一次请求多个 question"（实测 47ms/个 vs 逐条 176ms/个）。

映射策略
========
  用 choice 三分类而非 score：
    score 返回连续浮点数（0.9-2.1），区间狭窄难以映射 0-100
    choice 返回标签，映射明确

  三档映射：
    直接需要 → 95   （保留）
    可能有用 → 60   （接近阈值，视配置决定）
    完全无关 → 10   （剔除）

已知局限（实测）
================
laya 是轻量决策模型（0.6B），在开放式"任务-工具语义匹配"上精度不足：
  · 倾向高召回：29/32 个工具被判"需要"（90%）
  · 对问法敏感：同一工具换 prompt 可能翻转
  · 准确率约 48-75%，远低于 27b 模型

因此该后端默认标注为"实验性"，建议：
  · 作为大模型评分的兜底（大模型不可用时）
  · 或用于粗筛（宁可多留，后续再精筛）
  · 不建议独自承担工具缩水职责
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import json
import time
import urllib.error
import urllib.request

# 三档分类，映射到 0-100。
# laya 倾向高召回（实测 90% 判"需要"），所以"可能有用"映射到低分，
# 只有明确"直接需要"才给高分，避免无关工具混进来。
LANES = ['直接需要', '可能有用', '完全无关']
MAP = {0: 90, 1: 30, 2: 0}
DEFAULT_IDX = 2          # 解析失败按"完全无关"处理

# 更严格的 prompt：要求模型只在"必须用到"时判直接需要
PROMPT_TMPL = (
    '用户任务：{task}\n\n'
    '工具 {name}：{desc}\n\n'
    '判断标准：\n'
    '· 直接需要 = 不用这个工具就完不成任务\n'
    '· 可能有用 = 只是可能相关，但不是必需\n'
    '· 完全无关 = 与该任务没有关系\n\n'
    '这个工具属于哪一类？')


def _post(url, sk, payload, timeout=60):
    req = urllib.request.Request(
        url.rstrip('/') + '/v1/systemone',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Bearer ' + (sk or '')},
        method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))


def score_chunk_laya(cfg, task, chunk):
    """用 laya 给一片工具打分。chunk = [(name, desc)]，返回 {name: score}。

    一次请求提交全部工具（每个工具一个 question），这是 laya 的最优用法。
    """
    lay = (cfg.get('governance') or {}).get('laya') or {}
    url = lay.get('url') or ''
    if not url:
        raise ValueError('laya 未配置 url')

    sk = lay.get('sk') or ''
    timeout = int(lay.get('timeoutSec') or 60)

    qs = {}
    for i, (name, desc) in enumerate(chunk):
        qs[f't{i}'] = {
            'type': 'choice',
            'instructions': PROMPT_TMPL.format(
                task=task[:800], name=name, desc=desc),
            'criteria': {
                '直接需要': '完成该任务必须用到这个工具',
                '可能有用': '可能相关但并非必需',
                '完全无关': '与任务无关',
            },
        }

    try:
        d = _post(url, sk, {'state': 'default', 'questions': qs}, timeout)
    except (urllib.error.URLError, urllib.error.HTTPError,
            TimeoutError, OSError) as e:
        # 失败回退备用节点
        fb = lay.get('fallbackUrl') or ''
        if fb:
            d = _post(fb, sk, {'state': 'default', 'questions': qs}, timeout)
        else:
            raise

    answers = d.get('answers') or {}
    out = {}
    for i, (name, _d) in enumerate(chunk):
        a = answers.get(f't{i}') or {}
        ch = a.get('choice')
        idx = LANES.index(ch) if ch in LANES else DEFAULT_IDX
        out[name] = MAP.get(idx, 10)
    return out


def probe(cfg):
    """探测 laya 是否可用于打分。"""
    lay = (cfg.get('governance') or {}).get('laya') or {}
    url = lay.get('url') or ''
    if not url:
        return {'ok': False, 'error': '未配置 url'}

    try:
        t0 = time.time()
        d = _post(url, lay.get('sk') or '', {
            'state': 'default',
            'questions': {'q': {'type': 'choice',
                                'instructions': '测试判断：需要还是不需要？',
                                'criteria': ['需要', '不需要']}},
        }, int(lay.get('timeoutSec') or 20))
        ms = int((time.time() - t0) * 1000)
        ans = (d.get('answers') or {}).get('q') or {}
        return {
            'ok': True, 'ms': ms,
            'choice': ans.get('choice'),
            'url': url,
            'fallback': lay.get('fallbackUrl') or '',
        }
    except Exception as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {str(e)[:100]}'}
