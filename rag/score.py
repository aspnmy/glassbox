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


# ══════════ 关于 laya 能否做 RAG 记录评分 ══════════
#
# 结论：不能。实测数据（2026-11-17，laya multilingual 0.6B）
#
#   ① 问主观评价「信息密度三档」
#        含完整技术结论的记录  高=0.015 一般=0.163 低=0.822
#        单字「嗯」的记录      高=0.019 一般=0.286 低=0.694
#      → 无区分度，且都判「低价值」
#
#   ② 问客观事实「是否包含具体数字」
#        内容含 "1GB / 33 秒 / 10 秒" 的记录 → 判 no（错误）
#        单字「嗯」                       → 判 no
#      → 连纯客观问题都判错
#
#   ③ 唯一可靠的是「是否含技术术语」
#        好记录 yes=0.666 / 废话 no=0.679
#
#   原因：laya 把中文误判为 latin script（detection.script=latin,
#   is_english=true），走了英文路由；且 output_tokens 恒为 0。
#
# 因此：laya 只用于**工具评分**（工具名与描述多为英文标识符，
# 且只需粗粒度三档匹配，实测 exec 得 90 / weather_query 得 10，可用）。
# RAG 记录评分必须用大模型 —— 它需要真正的语义理解。
#
# 若 scoring.backend = laya，RAG 评分会返回明确错误而不是给出
# 错误的分数（错分比不评更糟：会把有价值的记录标成低价值，
# 后续清理时误删）。


def score_batch_laya(cfg, items, timeout=90):
    """laya 无法胜任 RAG 记录评分，明确报错而不是给错分。

    见上方实测数据。错误信息指引用户改用大模型。
    """
    raise ValueError(
        'laya 不适合给 RAG 记录评分：实测对中文语义无区分度'
        '（把完整技术结论和单字「嗯」都判为低价值），'
        '且连「是否含数值」这类客观问题也判错。'
        '请在「① 评分模型」把 RAG 评分改为大模型（如 27B），'
        '或使用独立配置：工具评分用 laya，记录评分用大模型。')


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
    # 记录评分看 recordsBackend（不回退到 backend）：
    #   工具评分可以用 laya（轻量够用），
    #   记录评分必须用大模型（laya 对中文无语义区分度）。
    _full = None
    _rbe = 'openai'
    if isinstance(model_cfg, dict):
        _full = model_cfg.get('_fullCfg')
        _rbe = str(model_cfg.get('recordsBackend')
                   or model_cfg.get('backend') or 'openai').lower()

    def work(chunk):
        if _rbe == 'laya':
            # 明确拒绝，不给错分（错分会在后续清理时误删好记录）
            raise ValueError(
                'RAG 记录评分不能用 laya（实测对中文无语义区分度）。'
                '请把「评分模型 → 记录评分后端」改为 local 或 openai。')

        if _rbe == 'local':
            # 本地 ONNX 模型（VM 内，零 API 成本）
            # ⚠ 注意语义：Qwen3-Reranker 是检索相关度模型，
            #   这里用「主题筛选」方式打分 —— 与主题匹配的得高分。
            #   它不是质量评估模型，详见 rag/score_local.py 顶部说明。
            from rag import score_local as SL
            if _full is None:
                raise ValueError('local 后端需要完整配置')
            scored = SL.score_by_topics(_full, chunk)
            out = {}
            for it in chunk:
                v = scored.get(it['id'])
                if v is None:
                    continue
                raw, why = v
                # logit 差 → 0-100（区间由实测确定）
                out[it['id']] = (SL.logit_to_score(raw), why)
            return out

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
