#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rag.db 数据清理器 —— 让 RAG 成为有价值的方法论量化库。

核心认知
========
实测 3,106 条记录中：
  · knowledge  275 条（210K 单位）  用户需求 + 助手结论  ← 真正的方法论
  · log       2,751 条（677K 单位）  操作记录 + 命令输出  ← 一次性日志
  · noise        78 条（61K 单位）  框架注入 + 空内容    ← 纯垃圾

RAG 的价值在于那 275 条，不是 3,106 条。

三种清理档位
============
  noise  只清噪音（框架注入、空内容）—— 最保守，无损失
  log    清噪音 + 操作日志 —— 推荐，保留全部知识
  all    只保留 knowledge —— 最激进，RAG 变成纯方法论库

保留规则（任何档位都不删）
  · config / decision / reference 类型
  · 人工评分 ≥ 70 的记录
  · 体积 ≥ keepLargeUnits 的知识型记录

用法
====
  python rag_clean.py --stats                  数据质量概览
  python rag_clean.py --level log --preview    预览 log 档清理
  python rag_clean.py --level log              执行清理
  python rag_clean.py --level all --vacuum     激进清理 + 压缩
  python rag_clean.py --by-score 20            按人工评分清理
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import io
import os
import re
import sqlite3
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from rag import store as RS  # noqa: E402

# ── 参数 ─────────────────────────────────────────────────
KEEP_LARGE_UNITS = 800       # 知识型记录达此体积必留
KEEP_SCORE_MIN = 70          # 人工评分达此值必留
NEVER_DELETE_KINDS = {'config', 'decision', 'reference'}

# 框架注入噪音（不是用户真实输入）
NOISE_PATTERNS = [
    (r'^<system-reminder>', '框架注入reminder'),
    (r'^This is an automatically generated checkpoint', '框架注入checkpoint'),
    (r'^\[Compacted\]|^## Compacted', '框架注入compact'),
    (r'^Current working directory:', '框架注入运行时'),
    (r'^Current DSH file policy:', '框架注入运行时'),
    (r'^Time sampled while preparing', '框架注入时间戳'),
    (r'^The available skill catalog changed', '框架注入技能目录'),
    (r'^Browser time zone for this request', '框架注入时区'),
    (r'^Elapsed since the preceding step', '框架注入耗时'),
]

# 测试残留特征：测试脚本用 rag_store 直接存的内容
TEST_RESIDUE_PATTERNS = [
    (r'^生产数据库配置：端口 \d+', '测试数据(数据库端口)'),
    (r'^缓存命中率 \d+%$', '测试数据(命中率)'),
    (r'^测试端口', '测试数据(端口)'),
    (r'^glassbox verify$', '测试数据(verify)'),
    (r'^dim probe$', '测试数据(dim)'),
    (r'^完全相同的内容$', '测试数据(隔离)'),
    (r'^alpha 端口', '测试数据(隔离A)'),
    (r'^beta 端口', '测试数据(隔离B)'),
    (r'^第\s*[nN\d]+\s*[-－]?\s*\d*\s*次\s*测试', '测试数据(编号)'),
]

# 短回复：无实质内容
JUNK_ASSISTANT = re.compile(
    r'^(好的|明白|收到|了解|是的|没错|ok|okay|好|嗯|'
    r'已(记住|完成|处理|保存|修改)|明白了|收到了|没问题|'
    r'继续|下面|接下来)[。！.,，、\s]*$', re.I)

# 路径/文件列表输出
PATH_LIST = re.compile(r'^[\s/\\]*([A-Z]:\\|/)[^\n]{0,200}$', re.M)

ERR_PATTERN = re.compile(
    r'traceback|file ".*", line \d+|exception in thread',
    re.I | re.M)


def classify(kind, units, body, score=None):
    """判定记录价值。

    返回 (分类, 原因)
      分类：'knowledge' | 'log' | 'noise'
    """
    body = str(body or '')
    units = int(units or 0)
    stripped = body.strip()

    # ① 人工高分永不删（尊重人的判断，优先级最高）
    if score is not None and score >= KEEP_SCORE_MIN:
        return 'knowledge', f'人工高分({score})'

    # ② 测试残留（优先于"核心类型"判断）
    #    测试脚本也会用 config 类型存数据，不能因为类型就保留
    for pat, name in TEST_RESIDUE_PATTERNS:
        if re.match(pat, stripped):
            return 'noise', name

    # ③ 核心类型永不删
    if kind in NEVER_DELETE_KINDS:
        return 'knowledge', '核心类型'

    # ③ 空内容
    if not stripped:
        return 'noise', '空内容'

    # ③ 框架注入
    for pat, name in NOISE_PATTERNS:
        if re.match(pat, stripped):
            return 'noise', name

    # ④ tool_call 是操作记录（不删但不算知识）
    if kind == 'tool_call':
        return 'log', '操作记录'

    # ⑤ tool_result 是命令输出
    if kind == 'tool_result':
        if ERR_PATTERN.search(body[:1500]):
            return 'log', '错误输出'
        if PATH_LIST.search(body[:300]):
            return 'log', '路径列表'
        if units < 200:
            return 'log', '短输出'
        return 'log', '命令输出'

    # ⑥ user 消息
    if kind == 'user':
        # 短且是操作指令（如 "继续"）
        if units < 30:
            return 'log', '短指令'
        return 'knowledge', '用户需求'

    # ⑦ assistant 消息
    if kind == 'assistant':
        if JUNK_ASSISTANT.match(stripped[:30]):
            return 'noise', '寒暄无实质'
        if units < 150:
            return 'log', '短回复'
        if units >= KEEP_LARGE_UNITS:
            return 'knowledge', '长结论'
        return 'knowledge', '助手结论'

    return 'log', kind


def scan(conn):
    """扫描全部记录，返回分类统计与明细。"""
    rows = conn.execute(
        'SELECT session_id, hash, kind, units, body, human_score '
        'FROM records_v2').fetchall()

    out = []
    agg = {'knowledge': [0, 0], 'log': [0, 0], 'noise': [0, 0]}
    reasons = {}

    for sid, h, kind, units, body, score in rows:
        cat, reason = classify(kind, units, body, score)
        agg[cat][0] += 1
        agg[cat][1] += int(units or 0)
        reasons[(cat, reason)] = reasons.get((cat, reason), 0) + 1
        out.append({
            'session': sid, 'hash': h, 'kind': kind,
            'units': int(units or 0), 'cat': cat, 'reason': reason,
            'preview': str(body or '')[:70].replace('\n', ' '),
        })
    return out, agg, reasons


def show_stats(conn):
    records, agg, reasons = scan(conn)
    total = len(records)
    total_u = sum(r['units'] for r in records)

    print('=' * 68)
    print('RAG 数据质量概览')
    print('=' * 68)
    print(f'  总记录: {total:,} 条 / {total_u:,} 单位')
    print()
    print('  按价值分类:')
    for cat, label in (('knowledge', '知识（方法论价值）'),
                       ('log', '日志（操作记录）'),
                       ('noise', '噪音（框架注入）')):
        n, u = agg[cat]
        pct = n / max(total, 1) * 100
        print(f'    {label:<20} {n:>5} 条 ({pct:>4.1f}%) {u:>9,} 单位')
    print()

    scored = conn.execute(
        'SELECT COUNT(*), AVG(human_score) FROM records_v2 '
        'WHERE human_score IS NOT NULL').fetchone()
    if scored[0]:
        print(f'  人工评分: {scored[0]} 条，均值 {scored[1]:.1f}')
        print()

    print('  分类明细:')
    for (cat, reason), n in sorted(reasons.items(),
                                   key=lambda x: (-x[1])):
        if n >= 2:
            print(f'    [{cat:<9}] {reason:<24} {n:>5}')

    print()
    print('  清理后预估:')
    for level, keep in (('noise', ('knowledge', 'log')),
                        ('log', ('knowledge',)),
                        ('all', ('knowledge',))):
        kept = [r for r in records if r['cat'] in keep]
        ku = sum(r['units'] for r in kept)
        print(f'    --level {level:<6} 保留 {len(kept):>5} 条 / {ku:>9,} 单位')
    return records, agg


def main():
    ap = argparse.ArgumentParser(description='RAG 数据清理器')
    ap.add_argument('--stats', action='store_true', help='质量概览')
    ap.add_argument('--level', choices=['noise', 'log', 'all'],
                    help='清理档位：noise/log/all')
    ap.add_argument('--by-score', type=int, default=None,
                    help='清理人工评分 ≤ N 的记录')
    ap.add_argument('--preview', action='store_true', help='只预览')
    ap.add_argument('--session', default=None, help='限定会话')
    ap.add_argument('--vacuum', action='store_true', help='清理后 VACUUM')
    ap.add_argument('--orphan-sessions', action='store_true',
                    help='清理只有 1-2 条记录的孤立会话（测试残留特征）')
    a = ap.parse_args()

    conn = RS.connect()
    try:
        if a.stats or (not a.level and a.by_score is None):
            show_stats(conn)
            return 0

        records, _agg, _r = scan(conn)
        if a.session:
            records = [r for r in records if r['session'] == a.session]

        # 决定删哪些
        targets = []
        if a.level:
            if a.level == 'noise':
                targets += [r for r in records if r['cat'] == 'noise']
            elif a.level == 'log':
                targets += [r for r in records
                            if r['cat'] in ('noise', 'log')]
            elif a.level == 'all':
                targets += [r for r in records if r['cat'] != 'knowledge']

        if a.by_score is not None:
            rows = conn.execute(
                'SELECT session_id, hash, kind, units, human_score, '
                'substr(COALESCE(summary,body),1,70) FROM records_v2 '
                'WHERE human_score IS NOT NULL AND human_score <= ?',
                (int(a.by_score),)).fetchall()
            for sid, h, kind, units, sc, prev in rows:
                targets.append({'session': sid, 'hash': h, 'kind': kind,
                                'units': int(units or 0),
                                'cat': 'scored', 'reason': f'评分{sc}',
                                'preview': prev or ''})

        # 去重
        seen = set()
        uniq = []
        for t in targets:
            k = (t['session'], t['hash'])
            if k in seen:
                continue
            seen.add(k)
            uniq.append(t)
        targets = uniq

        if not targets:
            print('没有需要清理的记录')
            return 0

        # 汇总
        by_reason = {}
        for t in targets:
            by_reason[t['reason']] = by_reason.get(t['reason'], 0) + 1
        total_u = sum(t['units'] for t in targets)

        print(f'待清理 {len(targets)} 条 / {total_u:,} 单位')
        print()
        print('构成：')
        for reason, n in sorted(by_reason.items(), key=lambda x: -x[1]):
            print(f'  {reason:<26} {n:>5}')
        print()
        print('样本（前 12 条）：')
        for t in targets[:12]:
            print(f"  [{t['cat']:<9}] {t['units']:>5}字 "
                  f"{t['reason']:<18} {t['preview'][:44]}")

        if a.preview:
            print()
            print('（preview 模式，未删除）')
            return 0

        n = 0
        for t in targets:
            try:
                conn.execute(
                    'DELETE FROM records_v2 WHERE session_id=? AND hash=?',
                    (t['session'], t['hash']))
                conn.execute(
                    'DELETE FROM vectors_v2 WHERE session_id=? AND hash=?',
                    (t['session'], t['hash']))
                n += 1
            except sqlite3.Error:
                pass
        conn.commit()

        # 同步会话计数（sessions_v2 是缓存，删除后必须更新）
        for sid, cnt, u in conn.execute(
                'SELECT session_id, COUNT(*), COALESCE(SUM(units),0) '
                'FROM records_v2 GROUP BY session_id').fetchall():
            nv = conn.execute(
                'SELECT COUNT(*) FROM vectors_v2 WHERE session_id=?',
                (sid,)).fetchone()[0]
            conn.execute(
                'UPDATE sessions_v2 SET n_records=?, n_vectors=?, units=? '
                'WHERE session_id=?', (cnt, nv, u, sid))
        # 清理孤儿向量与空会话
        conn.execute(
            'DELETE FROM vectors_v2 WHERE NOT EXISTS ('
            ' SELECT 1 FROM records_v2 r WHERE '
            ' r.session_id = vectors_v2.session_id '
            ' AND r.hash = vectors_v2.hash)')
        conn.execute(
            'DELETE FROM sessions_v2 WHERE session_id NOT IN ('
            ' SELECT DISTINCT session_id FROM records_v2)')
        conn.commit()

        print()
        print(f'已删除 {n} 条（已同步会话计数、清理孤儿向量与空会话）')
        left = conn.execute('SELECT COUNT(*) FROM records_v2').fetchone()[0]
        left_u = conn.execute(
            'SELECT COALESCE(SUM(units),0) FROM records_v2').fetchone()[0]
        vec = conn.execute('SELECT COUNT(*) FROM vectors_v2').fetchone()[0]
        print(f'剩余: {left:,} 条 / {left_u:,} 单位，{vec:,} 条向量')

        if a.vacuum:
            print('VACUUM 压缩数据库…')
            conn.execute('VACUUM')
            print('完成')
        return 0
    finally:
        conn.close()


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
