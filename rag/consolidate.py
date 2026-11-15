#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rag.db 数据整理器 —— 不是压缩，是结构化提炼。

与「上下文压缩」的区别
======================
  客户端上下文压缩：统计到 max_token 时被动截断，只求体积变小
  本工具的整理    ：主动分层提炼，产出可复用的结构化知识

  压缩是「丢了还是留着」的二选一
  整理是「原始 → 摘要 → 方法论」的三层沉淀

三层结构
========
  L0  records_v2    原始记录（完整留存，可回溯）
  L1  rag_groups    分组摘要（相关记录合并提炼）
  L2  rag_topics    主题方法论（同类分组再提炼）

整理动作
========
  ① 去重    同内容不同表述的合并（指纹 + 文本相似）
  ② 归类    按业务主题分组
  ③ 提炼    组内记录 → 一条摘要（调本地评分模型）
  ④ 固化    组摘要 → 主题方法论

用法
====
  python rag_consolidate.py --stats               # 看当前状态
  python rag_consolidate.py --session <sid>       # 整理指定会话
  python rag_consolidate.py --all                 # 整理全部会话
  python rag_consolidate.py --session <sid> --dry # 只演练不写库
  python rag_consolidate.py --session <sid> --no-llm  # 不用模型，纯规则提炼
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import hashlib
import io
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from rag import store as RS  # noqa: E402
from core import config as CFG  # noqa: E402

# ── 业务主题规则（与面板成本视图共用）────────────────────
BIZ_RULES = [
    ('编译构建', ('编译', '构建', 'cargo', 'build', 'compile', 'make', '链接', 'release')),
    ('数据库', ('数据库', 'sql', 'mysql', 'postgres', '迁移', 'migrate', '表结构', 'sqlite')),
    ('逆向分析', ('逆向', '脱壳', '反编译', 'apk', 'ida', 'frida', '加固', '二进制')),
    ('测试验证', ('测试', 'pytest', '单测', '覆盖率', 'test', '断言')),
    ('文档写作', ('文档', 'readme', '注释', '说明', 'markdown', '报告')),
    ('部署运维', ('部署', 'docker', 'k8s', '容器', '上线', '运维', 'systemd', '服务')),
    ('网络接口', ('接口', '网络', 'http', '端口', '网关', 'baseurl', 'api', '请求')),
    ('语音视觉', ('语音', 'tts', '播报', '视觉', '截图', '图像', '识别')),
    ('记忆检索', ('记忆', 'rag', '检索', '向量', '索引', '知识库', 'embedding')),
    ('提示词治理', ('提示词', '治理', 'token', '压缩', '上下文', '成本', '缓存')),
    ('插件开发', ('插件', 'plugin', '技能', 'skill', '扩展', 'bundle')),
    ('性能优化', ('性能', '优化', '加速', '命中率', '延迟', '并发')),
]

# 分组参数
GROUP_MAX_RECORDS = 12       # 每组最多记录数
GROUP_MAX_UNITS = 12000      # 每组最大单位数
MIN_GROUP_RECORDS = 2        # 少于这个数不成组

SCHEMA = '''
-- L1 分组摘要
CREATE TABLE IF NOT EXISTS rag_groups (
  id           INTEGER PRIMARY KEY AUTOINCREMENT,
  session_id   TEXT NOT NULL,
  biz          TEXT NOT NULL,
  seq_start    INTEGER,
  seq_end      INTEGER,
  n_records    INTEGER,
  units_before INTEGER,
  units_after  INTEGER,
  summary      TEXT,
  keywords     TEXT,
  hashes       TEXT,
  method       TEXT,
  created_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_grp_session ON rag_groups(session_id);
CREATE INDEX IF NOT EXISTS idx_grp_biz     ON rag_groups(biz);

-- L2 主题方法论
CREATE TABLE IF NOT EXISTS rag_topics (
  session_id   TEXT NOT NULL,
  biz          TEXT NOT NULL,
  n_groups     INTEGER,
  units_before INTEGER,
  units_after  INTEGER,
  methodology  TEXT,
  keywords     TEXT,
  updated_at   INTEGER NOT NULL,
  PRIMARY KEY (session_id, biz)
);
'''


def ensure_schema(conn):
    conn.executescript(SCHEMA)
    conn.commit()


# ── 归类 ─────────────────────────────────────────────────
def classify(text):
    t = str(text or '').lower()
    for name, kws in BIZ_RULES:
        for k in kws:
            if k in t:
                return name
    return '其他'


# ── 文本相似（用于语义去重）──────────────────────────────
def _norm(s):
    """归一化：去空白、标点、小写。"""
    s = re.sub(r'\s+', '', str(s or '').lower())
    return re.sub(r'[\s\W_]+', '', s)


def _shingles(s, n=4):
    s = _norm(s)
    if len(s) <= n:
        return {s} if s else set()
    return {s[i:i + n] for i in range(len(s) - n + 1)}


def jaccard(a, b):
    A, B = _shingles(a), _shingles(b)
    if not A or not B:
        return 0.0
    return len(A & B) / len(A | B)


def jaccard_sets(A, B):
    """直接用已算好的 shingle 集合比，避免重复分词。"""
    if not A or not B:
        return 0.0
    inter = len(A & B)
    return inter / (len(A) + len(B) - inter)


def dedupe(records, threshold=0.85):
    """语义去重（性能优化版）。

    3597 条全量两两比对是 O(n²)（650 万次），不可接受。优化：
      ① 一次性预计算所有记录的 shingle 集合（避免重复分词）
      ② 精确 hash 先去掉完全重复
      ③ 只按前 3 个 gram 建倒排，候选集极小
      ④ 短文本（<40 字）跳过模糊比对

    返回 (保留列表, 被合并数量)
    """
    # ① 预计算
    prepared = []
    for r in records:
        body = r[5] or ''
        prepared.append((r, _shingles(body), len(_norm(body))))

    kept = []            # [(record, shingles)]
    merged = 0
    seen_hash = {}
    inverted = {}

    for r, grams, blen in prepared:
        h = r[0]
        body = r[5] or ''

        # ② 精确去重
        if h in seen_hash:
            merged += 1
            idx = seen_hash[h]
            # 合并时优先留高分记录，其次留更长的
            keep_score = r[6] if len(r) > 6 else None
            old_score = kept[idx][0][6] if len(kept[idx][0]) > 6 else None
            if (keep_score is not None and
                    (old_score is None or keep_score > old_score)):
                kept[idx] = (r, grams)
            elif keep_score == old_score and blen > len(_norm(kept[idx][0][5] or '')):
                kept[idx] = (r, grams)
            continue

        # ③ 短文本不过滤
        if blen < 40:
            seen_hash[h] = len(kept)
            kept.append((r, grams))
            continue

        # ④ 倒排找候选（只用 3 个 gram，候选很少）
        cand = set()
        for g in list(grams)[:3]:
            for idx in inverted.get(g, ()):
                cand.add(idx)

        dup_idx = None
        for idx in cand:
            if jaccard_sets(grams, kept[idx][1]) >= threshold:
                dup_idx = idx
                break

        if dup_idx is None:
            seen_hash[h] = len(kept)
            kept.append((r, grams))
            for g in list(grams)[:3]:
                inverted.setdefault(g, []).append(len(kept) - 1)
        else:
            merged += 1
            if blen > len(_norm(kept[dup_idx][0][5] or '')):
                kept[dup_idx] = (r, grams)
                seen_hash[h] = dup_idx

    return [k[0] for k in kept], merged


# ── 分组 ─────────────────────────────────────────────────
def group_records(records, max_n=GROUP_MAX_RECORDS, max_units=GROUP_MAX_UNITS):
    """按时间顺序 + 体积上限分组。

    组内排序：人工高分记录排前（提炼时先读到、权重更高）。
    """
    # 高分前置（stable sort 保持时间序）
    records = sorted(
        records,
        key=lambda r: -(r[6] if len(r) > 6 and r[6] is not None else -1))
    groups = []
    cur = []
    cur_u = 0
    for r in records:
        u = r[3]
        if cur and (len(cur) >= max_n or cur_u + u > max_units):
            groups.append(cur)
            cur, cur_u = [], 0
        cur.append(r)
        cur_u += u
    if cur:
        groups.append(cur)
    return [g for g in groups if len(g) >= MIN_GROUP_RECORDS] or groups


# ── 提炼 ─────────────────────────────────────────────────
def rule_summary(group):
    """规则提炼（不调模型）：提取关键句 + 编号。"""
    lines = []
    for i, r in enumerate(group, 1):
        kind, seq, units, summ, body = r[1], r[2], r[3], r[4], r[5]
        s = (summ or '').strip() or (body or '').strip()[:120]
        s = re.sub(r'\s+', ' ', s)[:110]
        if s:
            lines.append(f'{i}. [{kind}] {s}')
    return '\n'.join(lines)


PROMPT_GROUP = '''把下面一组对话记录提炼成一段简洁摘要。

要求：
1. 只保留事实、结论、配置值、决策，去掉过程与寒暄
2. 按"做了什么 → 得到什么 → 关键值"组织，不要逐条复述
3. 保留具体的数字、路径、版本号、端口等硬信息
4. 控制在 300 字以内，用中文

记录：
{records}

只输出摘要正文，不要任何前缀或解释。'''

PROMPT_TOPIC = '''把下面同一业务主题的多段摘要提炼成方法论。

要求：
1. 归纳出这个主题下反复出现的做法、坑、结论
2. 按"核心做法 / 关键参数 / 常见问题"三块组织
3. 保留具体数字与配置值
4. 控制在 500 字以内，用中文

主题：{biz}

各段摘要：
{summaries}

只输出方法论正文，不要任何前缀或解释。'''

# 增量融合：旧方法论 + 新分组摘要 → 更新后的方法论
# 关键要求：不能丢失旧方法论里的任何结论，只能补充、合并、去重
PROMPT_TOPIC_MERGE = '''把一段已有的方法论与新增的摘要**融合**成更新后的方法论。

严格要求：
1. **绝不能丢失旧方法论里已有的结论、数字、配置值、坑**
2. 新的摘要如果提供了新结论，补充进去
3. 如果新旧重复，合并成一条（不要重复列出）
4. 如果新旧冲突，保留两者并标注「另有说法」
5. 按"核心做法 / 关键参数 / 常见问题"三块组织
6. 控制在 700 字以内，用中文

主题：{biz}

===== 已有方法论 =====
{old}

===== 新增摘要 =====
{new}
'''


def llm_summarize(prompt, model_cfg, timeout=120):
    """调本地模型做提炼。失败返回 None。"""
    url = model_cfg['url'].rstrip('/')
    if not url.endswith('/v1'):
        url += '/v1'
    body = {
        'model': model_cfg['model'],
        'messages': [{'role': 'user', 'content': prompt}],
        'temperature': 0.2,
        'max_tokens': 800,
        'stream': False,
    }
    req = urllib.request.Request(
        url + '/chat/completions',
        data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 **({'Authorization': 'Bearer ' + model_cfg['sk']}
                    if model_cfg.get('sk') else {})},
        method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        text = ((d.get('choices') or [{}])[0].get('message') or {}).get('content')
        return (text or '').strip() or None
    except (urllib.error.HTTPError, urllib.error.URLError,
            TimeoutError, OSError, json.JSONDecodeError):
        return None


# ── 主整理流程 ───────────────────────────────────────────
def _artifact_stats(conn, session_id):
    """读取已有整理产物的规模，用于保护判断。"""
    try:
        r = conn.execute(
            'SELECT COUNT(*), COALESCE(SUM(units_after),0), '
            'COALESCE(SUM(n_records),0) FROM rag_groups WHERE session_id=?',
            (session_id,)).fetchone()
        t = conn.execute(
            'SELECT COUNT(*), COALESCE(SUM(units_after),0) '
            'FROM rag_topics WHERE session_id=?', (session_id,)).fetchone()
        return {
            'groups': r[0] or 0,
            'groupUnits': r[1] or 0,
            'sources': r[2] or 0,
            'biz': t[0] or 0,
            'units': t[1] or 0,
        }
    except Exception:
        return {'groups': 0, 'groupUnits': 0, 'sources': 0,
                'biz': 0, 'units': 0}



def _known_hashes(conn, session_id):
    """读取已有整理产物覆盖的全部记录 hash。"""
    known = set()
    try:
        for (h,) in conn.execute(
                'SELECT hashes FROM rag_groups WHERE session_id=?',
                (session_id,)):
            if not h:
                continue
            try:
                arr = json.loads(h)
                if isinstance(arr, list):
                    known.update(str(x) for x in arr)
            except (json.JSONDecodeError, TypeError):
                # 兼容逗号分隔的旧格式
                known.update(x.strip() for x in str(h).split(',') if x.strip())
    except Exception:
        pass
    return known


def _existing_groups(conn, session_id, biz):
    """取某 biz 下已有的分组摘要（用于合并主题方法论）。"""
    out = []
    try:
        for (sm, ua) in conn.execute(
                'SELECT summary, units_after FROM rag_groups '
                'WHERE session_id=? AND biz=? ORDER BY id', (session_id, biz)):
            out.append({'summary': sm or '', 'units': int(ua or 0)})
    except Exception:
        pass
    return out


def _existing_topic(conn, session_id, biz):
    """取某 biz 已有主题方法论。"""
    try:
        r = conn.execute(
            'SELECT methodology, units_after, n_groups FROM rag_topics '
            'WHERE session_id=? AND biz=?', (session_id, biz)).fetchone()
        if r:
            return {'methodology': r[0] or '', 'units': int(r[1] or 0),
                    'groups': int(r[2] or 0)}
    except Exception:
        pass
    return None


def consolidate(conn, session_id, use_llm=True, dry=False, progress=None,
                force=False):
    """整理指定会话。返回统计。

    保护机制
    ========
    整理产物（rag_groups / rag_topics）是知识精华，没有 TTL，永久保留。
    但 TTL 会清理原始记录，如果原始记录被清掉大半后再点「整理」，
    旧方法 论会被 DELETE 后重建成残缺版本 —— 那是知识倒退。

    因此：若当前原始记录数显著少于上次整理时的数量（<60%），
    默认拒绝整理并提示，需要 force=True 才强制覆盖。
    """
    ensure_schema(conn)

    # 列顺序：0=hash 1=kind 2=seq 3=units 4=summary 5=body 6=human_score
    rows = conn.execute(
        'SELECT hash,kind,seq,units,summary,body,human_score FROM records_v2 '
        'WHERE session_id=? ORDER BY seq', (session_id,)).fetchall()
    rows = [(r[0], r[1], r[2], int(r[3] or 0), r[4], r[5],
             r[6] if r[6] is None else int(r[6])) for r in rows]
    if not rows:
        return {
            'error': '该会话无原始记录，无法整理。'
                     '已有整理产物会原样保留（不会被删除）。',
            'protected': True,
            'keptArtifacts': _artifact_stats(conn, session_id),
        }

    # ══════════ 增量 diff ══════════
    # 已有产物覆盖的 hash（这些记录已经提炼过，不再重复处理）
    known = _known_hashes(conn, session_id)

    cur_hashes = {r[0] for r in rows}
    new_rows = [r for r in rows if r[0] not in known]
    gone = known - cur_hashes          # 已被 TTL 清掉的原始记录

    st_old = _artifact_stats(conn, session_id)

    # 没有新记录 → 无事可做（秒级返回，不是错误）
    if not new_rows:
        # 字段需与正常路径完全一致，否则调用方 KeyError
        return {
            'session': session_id,
            'incremental': True,
            'noChange': True,
            'origRecords': len(rows),
            'origUnits': sum(r[3] for r in rows),
            'deduped': 0,
            'keptRecords': len(rows),
            'scoredHigh': 0, 'scoredMid': 0, 'scoredLow': 0, 'unscored': 0,
            'droppedByScore': 0,
            'knownRecords': len(known),
            'newRecords': 0,
            'goneRecords': len(gone),
            'keptArtifacts': st_old,
            'groups': 0,
            'topics': [],
            'groupUnits': 0,
            'topicUnits': 0,
            'ratioGroup': 0, 'ratioTopic': 0,
            'method': 'llm' if use_llm else 'rule',
            'message': (f'没有新增记录（当前 {len(rows)} 条，'
                        f'已整理 {len(known)} 条）。已有方法论保持不变。'),
        }

    orig_n = len(rows)
    orig_u = sum(r[3] for r in rows)

    # ① 只对新增记录去重
    kept, merged = dedupe(new_rows)

    # ② 按人工评分过滤（规则不变）
    high = [r for r in kept if len(r) > 6 and r[6] is not None and r[6] >= 70]
    mid = [r for r in kept if len(r) > 6 and r[6] is not None and 40 <= r[6] < 70]
    low = [r for r in kept if len(r) > 6 and r[6] is not None and r[6] < 40]
    unscored = [r for r in kept if len(r) <= 6 or r[6] is None]

    usable = high + mid + unscored
    if not usable:
        usable = low

    # ③ 归类
    by_biz = {}
    for r in usable:
        biz = classify((r[4] or '') + ' ' + (r[5] or '')[:500])
        by_biz.setdefault(biz, []).append(r)

    cfg = CFG.load()
    llm_cfg = cfg['scoring'] if use_llm else None

    stats = {
        'session': session_id,
        'origRecords': orig_n,
        'origUnits': orig_u,
        'deduped': merged,
        'keptRecords': len(kept),
        'scoredHigh': len(high),
        'scoredMid': len(mid),
        'scoredLow': len(low),
        'unscored': len(unscored),
        'droppedByScore': len(low) if usable is not low else 0,
        'topics': [],
        'groups': 0,
        'groupUnits': 0,
        'topicUnits': 0,
        'method': 'llm' if use_llm else 'rule',
        'incremental': True,
        'newRecords': len(new_rows),
        'knownRecords': len(known),
        'goneRecords': len(gone),
    }

    # 增量模式：不删除任何已有产物。
    # 新分组追加进去，主题方法论用「旧 + 新」融合。
    # 原始记录被 TTL 清掉也不影响已有方法论（那正是知识固化）。

    now = int(time.time())

    for biz, recs in sorted(by_biz.items(), key=lambda x: -len(x[1])):
        groups = group_records(recs)
        biz_groups = []

        for gi, g in enumerate(groups):
            if progress:
                progress(f'{biz} 第 {gi+1}/{len(groups)} 组提炼中…')

            def _tag(r):
                sc = r[6] if len(r) > 6 else None
                if sc is None:
                    return ''
                if sc >= 70:
                    return '[重要]'
                if sc < 40:
                    return '[次要]'
                return ''

            raw = '\n'.join(
                f'{_tag(r)}[{r[1]}] {(r[5] or "")[:600]}' for r in g)
            summary = None
            method = 'rule'

            if use_llm and llm_cfg:
                summary = llm_summarize(
                    PROMPT_GROUP.format(records=raw), llm_cfg)
                if summary:
                    method = 'llm'
            if not summary:
                summary = rule_summary(g)

            g_u = sum(r[3] for r in g)
            s_u = RS.u16(summary)
            hashes = [r[0] for r in g]
            kw = _keywords(summary)

            biz_groups.append({'summary': summary, 'units': s_u})

            if not dry:
                conn.execute(
                    'INSERT INTO rag_groups(session_id,biz,seq_start,seq_end,'
                    'n_records,units_before,units_after,summary,keywords,'
                    'hashes,method,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                    (session_id, biz,
                     min(r[2] or 0 for r in g), max(r[2] or 0 for r in g),
                     len(g), g_u, s_u, summary,
                     json.dumps(kw, ensure_ascii=False),
                     json.dumps(hashes), method, now))

            stats['groups'] += 1
            stats['groupUnits'] += s_u

        # L2 主题方法论：增量融合（旧方法论 + 新分组摘要）
        if biz_groups:
            old_topic = _existing_topic(conn, session_id, biz)
            old_groups = _existing_groups(conn, session_id, biz)

            joined_new = '\n\n'.join(
                f'（新增{i+1}）{b["summary"]}' for i, b in enumerate(biz_groups))

            method_text = None
            if use_llm and llm_cfg:
                if progress:
                    progress(f'{biz} 主题方法论融合中…')
                if old_topic and old_topic.get('methodology'):
                    # 有旧方法论 → 融合，不丢已有知识
                    method_text = llm_summarize(
                        PROMPT_TOPIC_MERGE.format(
                            biz=biz,
                            old=old_topic['methodology'][:3000],
                            new=joined_new),
                        llm_cfg)
                elif len(biz_groups) >= 2:
                    method_text = llm_summarize(
                        PROMPT_TOPIC.format(biz=biz, summaries=joined_new),
                        llm_cfg)

            if not method_text:
                # 规则模式：旧要点 + 新要点拼接（保留旧内容）
                lines = []
                n0 = 0
                if old_topic and old_topic.get('methodology'):
                    for ln in old_topic['methodology'].split('\n'):
                        ln = ln.strip()
                        if ln and not ln.startswith('【'):
                            lines.append(ln)
                            n0 += 1
                for b in biz_groups:
                    first = (b['summary'] or '').split('\n')[0].strip()
                    if first:
                        lines.append(f'{len(lines)+1}. {first[:150]}')
                total_g = (old_topic['groups'] if old_topic else 0) + len(biz_groups)
                method_text = (f'【{biz}】共 {total_g} 个分组（累计）\n'
                               + '\n'.join(lines))

            t_u = RS.u16(method_text)
            # units_before 用新分组的原始体积
            g_u_total = sum(b['units'] for b in biz_groups)
            total_groups = (old_topic['groups'] if old_topic else 0) + len(biz_groups)

            if not dry:
                conn.execute(
                    'INSERT OR REPLACE INTO rag_topics(session_id,biz,'
                    'n_groups,units_before,units_after,methodology,keywords,'
                    'updated_at) VALUES(?,?,?,?,?,?,?,?)',
                    (session_id, biz, total_groups, g_u_total, t_u,
                     method_text, json.dumps(_keywords(method_text),
                                             ensure_ascii=False), now))

            stats['topicUnits'] += t_u
            stats['topics'].append({
                'biz': biz, 'groups': total_groups,
                'newGroups': len(biz_groups),
                'records': len(recs),
                'unitsBefore': g_u_total, 'unitsAfter': t_u,
                'ratio': round(g_u_total / max(t_u, 1), 1),
            })

    if not dry:
        conn.commit()

    stats['ratioGroup'] = round(orig_u / max(stats['groupUnits'], 1), 1)
    stats['ratioTopic'] = round(orig_u / max(stats['topicUnits'], 1), 1)
    return stats


def _keywords(text, top=8):
    """简易关键词提取（中文 bigram 频次 + 英文词）。"""
    s = str(text or '').lower()
    cnt = {}
    for w in re.findall(r'[a-z][a-z0-9_]{2,}', s):
        cnt[w] = cnt.get(w, 0) + 1
    cn = ''.join(re.findall(r'[\u4e00-\u9fff]+', s))
    for i in range(len(cn) - 1):
        bg = cn[i:i + 2]
        cnt[bg] = cnt.get(bg, 0) + 1
    stop = set('的了和与或是在我你他它这那有无不会要可以请把给对从到就都也还又再然后'
               '如果因为所以但是而且或者一个什么怎么这样那样现在已经'.split())
    items = [(k, v) for k, v in cnt.items() if k not in stop and len(k) > 1]
    items.sort(key=lambda x: -x[1])
    return [k for k, _ in items[:top]]


# ── 状态查看 ─────────────────────────────────────────────
def show_stats(conn):
    ensure_schema(conn)
    print('=' * 68)
    print('rag.db 整理状态')
    print('=' * 68)

    for k, v in RS.stats(conn).items():
        print(f'  {k:16} {v}')
    ng = conn.execute('SELECT COUNT(*) FROM rag_groups').fetchone()[0]
    nt = conn.execute('SELECT COUNT(*) FROM rag_topics').fetchone()[0]
    print(f'  {"rag_groups":16} {ng}')
    print(f'  {"rag_topics":16} {nt}')

    print()
    print('各会话整理情况:')
    for r in RS.list_sessions(conn):
        sid = r[0]
        n_rec, u_rec = conn.execute(
            'SELECT COUNT(*), COALESCE(SUM(units),0) FROM records_v2 '
            'WHERE session_id=?', (sid,)).fetchone()
        g = conn.execute(
            'SELECT COUNT(*), COALESCE(SUM(units_after),0) FROM rag_groups '
            'WHERE session_id=?', (sid,)).fetchone()
        t = conn.execute(
            'SELECT COUNT(*), COALESCE(SUM(units_after),0) FROM rag_topics '
            'WHERE session_id=?', (sid,)).fetchone()
        print(f'  {sid[:38]:40}')
        print(f'    L0 原始  {n_rec:>5} 条  {u_rec:>10,} 单位')
        print(f'    L1 分组  {g[0]:>5} 条  {g[1]:>10,} 单位'
              + (f'  ({u_rec/max(g[1],1):.1f}x)' if g[1] else ''))
        print(f'    L2 主题  {t[0]:>5} 条  {t[1]:>10,} 单位'
              + (f'  ({u_rec/max(t[1],1):.1f}x)' if t[1] else ''))

    if nt:
        print()
        print('主题方法论清单:')
        for biz, ng2, ub, ua, meth in conn.execute(
                'SELECT biz,n_groups,units_before,units_after,methodology '
                'FROM rag_topics ORDER BY units_after DESC LIMIT 15'):
            head = (meth or '').split('\n')[0][:60]
            print(f'  {biz:<12} {ng2:>2}组  {ub:>8,} → {ua:>6,} 单位  {head}')


def main():
    ap = argparse.ArgumentParser(description='rag.db 数据整理器')
    ap.add_argument('--session', default=None, help='会话 id')
    ap.add_argument('--all', action='store_true', help='整理全部会话')
    ap.add_argument('--stats', action='store_true', help='查看整理状态')
    ap.add_argument('--dry', action='store_true', help='演练不写库')
    ap.add_argument('--no-llm', action='store_true', help='不用模型，纯规则')
    a = ap.parse_args()

    conn = RS.connect()
    try:
        if a.stats:
            show_stats(conn)
            return 0

        sids = []
        if a.all:
            sids = [r[0] for r in RS.list_sessions(conn)]
        elif a.session:
            sids = [a.session]
        else:
            ap.print_help()
            return 1

        for sid in sids:
            print('=' * 68)
            print(f'整理: {sid}')
            print('=' * 68)

            def prog(msg):
                print(f'\r  {msg}', end='', flush=True)

            st = consolidate(conn, sid, use_llm=not a.no_llm,
                             dry=a.dry, progress=prog)
            print('\r' + ' ' * 70 + '\r', end='')

            if 'error' in st:
                print(f'  跳过: {st["error"]}')
                continue

            print(f'  原始    : {st["origRecords"]:>5} 条 / '
                  f'{st["origUnits"]:>10,} 单位')
            print(f'  去重后  : {st["keptRecords"]:>5} 条 '
                  f'（合并 {st["deduped"]} 条）')
            print(f'  L1 分组 : {st["groups"]:>5} 组 / '
                  f'{st["groupUnits"]:>10,} 单位  ({st["ratioGroup"]}x)')
            print(f'  L2 主题 : {len(st["topics"]):>5} 类 / '
                  f'{st["topicUnits"]:>10,} 单位  ({st["ratioTopic"]}x)')
            print(f'  提炼方式: {st["method"]}')
            print()
            for t in st['topics']:
                print(f'    {t["biz"]:<12} {t["records"]:>4}条 → '
                      f'{t["groups"]:>2}组 → {t["unitsAfter"]:>6} 单位 '
                      f'({t["ratio"]}x)')
            print()

        if a.dry:
            print('（dry-run，未写入）')
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
