"""RAG 记录自动评分：调评分模型按方法论价值打分。

评分标准（与面板说明一致）
==========================
  内容越接近方法论 → 分越高
  内容越无知识性   → 分越低

  90-100  可复用的方法论：原理、结论、参数、坑、设计决策
  70-89   有价值的经验：实测数据、方案对比、问题定位
  40-69   过程性内容：操作步骤、中间状态、临时结论
  10-39   低价值：寒暄、确认、无关闲聊
  0-9     无知识性：纯报错堆栈、空泛表述、重复啰嗦

实现要点
========
  · 分批提交（默认 8 条/批），每条给模型看摘要 + 正文前 600 字
  · 并行批次（复用配置里的 concurrency）
  · 已有评分可跳过（rescore=False 时只打未评的）
  · 评分写入 records_v2.human_note 标记来源为 auto，
    与人工评分（human_score 手工设定）区分
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import json
import math
import re
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

PROMPT = '''你是一个知识价值评估器。给下面的记录按「方法论价值」打分（0-100）。

评分标准：
90-100  可复用的方法论：原理机制、结论、关键参数、踩过的坑、设计决策
70-89   有价值的经验：实测数据、方案对比、问题定位过程
40-69   过程性内容：操作步骤、中间状态、临时性结论
10-39   低价值：寒暄、确认、无关闲聊、重复啰嗦
0-9     无知识性：纯报错堆栈、空泛表述、无法理解的内容

判断要点：
- 有具体数字/配置值/路径 + 解释为什么 → 高分
- 只说"已完成""好的""收到" → 低分
- 只有命令输出无分析 → 低分
- 有因果推理、可迁移的做法 → 高分

记录列表（编号: 内容）：
{records}

只输出 JSON 数组，不要任何解释：
[{{"id":1,"score":85,"why":"含关键配置值与设计理由"}}, ...]'''


def _call(model_cfg, prompt, timeout=300, max_tokens=800):
    """调评分模型，返回文本。"""
    url = str(model_cfg.get('url') or '').rstrip('/')
    if not url:
        raise ValueError('评分模型未配置 url')
    if not url.endswith('/v1'):
        url += '/v1'
    body = {
        'model': model_cfg.get('model'),
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': 0,
        'max_tokens': max_tokens,
        'stream': False,
    }
    headers = {'Content-Type': 'application/json'}
    if model_cfg.get('sk'):
        headers['Authorization'] = 'Bearer ' + model_cfg['sk']
    req = urllib.request.Request(
        url + '/chat/completions',
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers=headers, method='POST')
    with urllib.request.urlopen(req, timeout=timeout) as r:
        d = json.loads(r.read().decode('utf-8', 'replace'))
    return ((d.get('choices') or [{}])[0].get('message') or {}).get('content') or ''


def _parse(text, expected_ids):
    """从模型输出里解析 JSON 数组。"""
    if not text:
        return {}
    # 去掉 markdown 代码块
    t = re.sub(r'```(?:json)?', '', text).strip()
    # 找第一个 [ 到最后一个 ]
    i, j = t.find('['), t.rfind(']')
    if i < 0 or j <= i:
        return {}
    try:
        arr = json.loads(t[i:j + 1])
    except json.JSONDecodeError:
        return {}
    out = {}
    for item in arr:
        if not isinstance(item, dict):
            continue
        k = item.get('id')
        s = item.get('score')
        if k is None or s is None:
            continue
        try:
            k = int(k)
            s = int(float(s))
        except (ValueError, TypeError):
            continue
        if k in expected_ids:
            out[k] = (max(0, min(100, s)), str(item.get('why') or '')[:120])
    return out


def score_batch(model_cfg, items, timeout=300, retries=2):
    """给一批记录打分（失败自动重试）。

    items: [{'id': 1, 'kind': 'user', 'text': '...'}]
    返回 {id: (score, why)}

    实测评分模型延迟波动大（7~76s），单次超时就重试。
    """
    if not items:
        return {}
    lines = []
    for it in items:
        t = str(it.get('text') or '').replace('\n', ' ')[:600]
        lines.append(f"{it['id']}. [{it.get('kind', '?')}] {t}")
    prompt = PROMPT.format(records='\n'.join(lines))
    ids = {it['id'] for it in items}

    last_err = None
    for attempt in range(max(1, retries + 1)):
        try:
            text = _call(model_cfg, prompt, timeout)
            got = _parse(text, ids)
            if got:
                return got
            last_err = '解析为空'
        except (urllib.error.HTTPError, urllib.error.URLError,
                TimeoutError, OSError, ValueError) as e:
            last_err = f'{type(e).__name__}: {str(e)[:80]}'
        # 指数退避：2s, 4s
        if attempt < retries:
            import time as _t
            _t.sleep(2 * (attempt + 1))

    if last_err:
        import sys as _s
        print(f'  批次失败（{len(items)} 条）: {last_err}',
              file=_s.stderr)
    return {}


# ══════════ laya 后端：三档选择题 → 0-100 分 ══════════
# RAG 记录评分原本只走 OpenAI 兼容端点（score_batch）。
# 但 scoring.backend 允许配成 laua（本地 0.6B 决策模型，
# 无需 API key、无网络延迟），配置成 laya 后 RAG 评分必须也能用，
# 否则面板上「评分」按钮会卡在 openai 路径上反复超时。

LAYA_LANES = ['高价值', '一般', '低价值']
LAYA_MAP = {0: 90, 1: 50, 2: 10}

LAYA_PROMPT = (
    '记录内容：{text}\n\n'
    '判断这条记录对「后续复用」的价值：\n'
    '· 高价值 = 含可复用的结论、决策、方法或关键数据\n'
    '· 一般   = 有一定信息量，但比较零散或可从别处得到\n'
    '· 低价值 = 寒暄、重复、无信息量的过程性内容\n\n'
    '这条记录属于哪一类？')


def score_batch_laya(cfg, items, timeout=60):
    """用 laya 给一批记录打分。

    items: [{'id': 1, 'kind': 'user', 'text': '...'}]
    返回 {id: (score, why)}

    ★ 必须复用 llm/score_laya.py 的请求格式，不能自己拼：
      · 端点不是 base，而是 base + '/v1/systemone'
      · criteria 是 dict（选项名 → 说明），不是数组
    自己拼会得到 ConnectionResetError（实测踩过）。

    laya 是「选择题」模型：一次请求提交全部记录（每条一个 question），
    这是它的最优用法，比逐条快得多。
    """
    import urllib.error
    import urllib.request

    lay = (cfg.get('governance') or {}).get('laya') or {}
    url = lay.get('url') or ''
    if not url:
        raise ValueError('laya 未配置 url')

    sk = lay.get('sk') or ''
    to = int(lay.get('timeoutSec') or timeout or 60)

    qs = {}
    for it in items:
        text = str(it.get('text') or '').replace('\n', ' ')[:600]
        qs[f"r{it['id']}"] = {
            'type': 'choice',
            'instructions': LAYA_PROMPT.format(text=text),
            'criteria': {
                '高价值': '含可复用的结论、决策、方法或关键数据',
                '一般': '有一定信息量，但比较零散',
                '低价值': '寒暄、重复、无信息量的过程内容',
            },
        }

    def _do(base):
        req = urllib.request.Request(
            base.rstrip('/') + '/v1/systemone',
            data=json.dumps({'state': 'default', 'questions': qs},
                            ensure_ascii=False).encode('utf-8'),
            headers={'Content-Type': 'application/json',
                     'Authorization': 'Bearer ' + (sk or '')},
            method='POST')
        with urllib.request.urlopen(req, timeout=to) as r:
            return json.loads(r.read().decode('utf-8', 'replace'))

    try:
        d = _do(url)
    except (urllib.error.URLError, urllib.error.HTTPError,
            TimeoutError, OSError):
        fb = lay.get('fallbackUrl') or ''
        if not fb:
            raise
        d = _do(fb)

    answers = d.get('answers') or {}
    out = {}
    for it in items:
        a = answers.get(f"r{it['id']}") or {}
        ch = a.get('choice')
        idx = LAYA_LANES.index(ch) if ch in LAYA_LANES else 1
        out[it['id']] = (LAYA_MAP.get(idx, 50),
                         f'laya 判为「{ch or "一般"}」')
    return out



def score_records(conn, model_cfg, session_id=None, limit=0, batch=5,
                  concurrency=1, rescore=False, progress=None, dry=False,
                  timeout=300, retries=2):
    """批量给记录打分。

    rescore=False 只打未评分的（human_score IS NULL）
    limit=0 表示不限制

    返回统计 {total, scored, skipped, failed, batches}
    """
    w = []
    a = []
    if session_id:
        w.append('session_id=?')
        a.append(session_id)
    if not rescore:
        w.append('human_score IS NULL')
    where = (' WHERE ' + ' AND '.join(w)) if w else ''

    sql = (f'SELECT session_id, hash, kind, units, summary, body '
           f'FROM records_v2{where} ORDER BY units DESC')
    if limit:
        sql += f' LIMIT {int(limit)}'
    rows = conn.execute(sql, a).fetchall()

    total = len(rows)
    if not total:
        return {'total': 0, 'scored': 0, 'skipped': 0, 'failed': 0,
                'batches': 0, 'message': '没有需要评分的记录'}

    # 组装待评项
    items = []
    meta = {}
    for i, (sid, h, kind, units, summ, body) in enumerate(rows, 1):
        text = (summ or '') + '\n' + str(body or '')[:600]
        items.append({'id': i, 'kind': kind, 'text': text})
        meta[i] = (sid, h)

    # 分批
    chunks = [items[i:i + batch] for i in range(0, len(items), batch)]
    results = {}
    failed = 0

    # ── 后端分流 ──
    # model_cfg 里若带 cfg（完整配置），且 scoring.backend == 'laya'，
    # 走本地决策模型；否则走 OpenAI 兼容端点。
    _full = None
    _backend = 'openai'
    if isinstance(model_cfg, dict):
        _full = model_cfg.get('_fullCfg')
        _backend = str((model_cfg.get('backend') or 'openai')).lower()

    def work(chunk):
        if _backend == 'laya' and _full is not None:
            return score_batch_laya(_full, chunk, timeout=timeout)
        return score_batch(model_cfg, chunk, timeout=timeout,
                           retries=retries)

    done_batches = 0
    with ThreadPoolExecutor(max_workers=max(1, concurrency)) as ex:
        futs = {ex.submit(work, c): c for c in chunks}
        for fut in as_completed(futs):
            done_batches += 1
            try:
                r = fut.result()
            except Exception:
                r = {}
            if not r:
                failed += 1
            else:
                results.update(r)
            if progress:
                progress(done_batches, len(chunks), len(results))

    # 写库（dry=True 时只统计不写）
    now = int(time.time())
    scored = 0
    if dry:
        return {
            'total': total,
            'scored': len(results),
            'skipped': total - len(results),
            'failed': failed,
            'batches': len(chunks),
            'batchSize': batch,
            'concurrency': concurrency,
            'dry': True,
            'samples': [
                {'kind': None, 'score': v[0], 'why': v[1]}
                for _k, v in list(results.items())[:10]],
            'message': f'试评 {len(results)}/{total} 条（未写库）',
        }

    for i, (score, why) in results.items():
        sid, h = meta[i]
        try:
            conn.execute(
                'UPDATE records_v2 SET human_score=?, human_note=?, '
                'scored_at=? WHERE session_id=? AND hash=?',
                (score, f'[auto] {why}', now, sid, h))
            scored += 1
        except Exception:
            pass
    conn.commit()

    return {
        'total': total,
        'scored': scored,
        'skipped': total - scored,
        'failed': failed,
        'batches': len(chunks),
        'batchSize': batch,
        'concurrency': concurrency,
        'message': f'已评分 {scored}/{total} 条'
                   + (f'（{failed} 批失败）' if failed else ''),
    }
