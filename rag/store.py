#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""端侧历史量化存储 v2 —— 会话隔离 + TTL + 向量。

三项核心改造
============
① 会话隔离
   v1 问题：hash 是主键，不同会话的相同内容会互相覆盖。
   v2 方案：主键改为 (session_id, hash) 复合键。
   同一条内容在不同会话里 = 两条独立记录，互不干扰。

② TTL（吸收 headroom CCR 设计）
   v1 问题：历史无限增长。
   v2 方案：沿用 headroom 的「空闲窗口 + 绝对寿命」双限
     · ttl_seconds   空闲窗口，每次访问重置
     · max_lifetime  绝对寿命，从创建起算不可延长
     · 惰性清理：访问时顺手删过期行，无后台线程、无 cron

③ 向量接入
   v1 问题：向量在独立脚本里，代理未调用。
   v2 方案：入库时同步生成本机向量，同一事务提交。

表结构
======
  records   (session_id, hash) 复合主键 + TTL 字段
  vectors   (session_id, hash) 复合主键 + 1024 维向量
  sessions  会话元信息

与 headroom CCR 的对齐点
========================
  headroom: hash PK / original BLOB / created_at / ttl_seconds / last_accessed
  本实现  : (session_id,hash) PK / body TEXT / created_at / ttl_seconds /
            last_accessed / max_lifetime
  差异：多了 session_id 维度（端侧必需），body 用 TEXT 便于检索（CCR 用 BLOB）
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import hashlib
import io
import json
import os
import re
import sqlite3
import time

HERE = os.path.dirname(os.path.abspath(__file__))

# 数据目录统一由 glassbox_paths 解析：
#   GLASSBOX_HOME 环境变量 > <项目>/data > ~/.glassbox
try:
    from core import paths as _GP
    GLASSBOX_HOME = _GP.data_dir()
except ImportError:
    GLASSBOX_HOME = os.environ.get(
        'GLASSBOX_HOME',
        os.path.join(os.path.expanduser('~'), '.glassbox'))

DB_PATH = os.path.join(GLASSBOX_HOME, 'rag.db')

# 默认 TTL
DEFAULT_TTL_SEC = 24 * 3600          # 空闲 24 小时后过期
DEFAULT_MAX_LIFETIME_SEC = 30 * 86400  # 绝对寿命 30 天

SCHEMA = '''
-- 记录表：会话隔离 + TTL
CREATE TABLE IF NOT EXISTS records_v2 (
  session_id    TEXT NOT NULL,
  hash          TEXT NOT NULL,
  kind          TEXT NOT NULL,
  seq           INTEGER,
  units         INTEGER,
  tokens_est    INTEGER,
  summary       TEXT,
  keywords      TEXT,
  body          TEXT,
  created_at    INTEGER NOT NULL,
  ttl_seconds   INTEGER NOT NULL,
  last_accessed INTEGER NOT NULL,
  max_lifetime  INTEGER NOT NULL,
  PRIMARY KEY (session_id, hash)
);
CREATE INDEX IF NOT EXISTS idx_rec_v2_session ON records_v2(session_id);
CREATE INDEX IF NOT EXISTS idx_rec_v2_kind    ON records_v2(kind);
CREATE INDEX IF NOT EXISTS idx_rec_v2_access  ON records_v2(last_accessed);

-- 向量表：与记录同键
CREATE TABLE IF NOT EXISTS vectors_v2 (
  session_id  TEXT NOT NULL,
  hash        TEXT NOT NULL,
  dim         INTEGER NOT NULL,
  vec         BLOB NOT NULL,
  created_at  INTEGER NOT NULL,
  PRIMARY KEY (session_id, hash)
);
CREATE INDEX IF NOT EXISTS idx_vec_v2_session ON vectors_v2(session_id);

-- 会话元信息
CREATE TABLE IF NOT EXISTS sessions_v2 (
  session_id   TEXT PRIMARY KEY,
  workspace    TEXT,
  model        TEXT,
  first_seen   INTEGER NOT NULL,
  last_active  INTEGER NOT NULL,
  n_records    INTEGER DEFAULT 0,
  n_vectors    INTEGER DEFAULT 0,
  units        INTEGER DEFAULT 0,
  ttl_seconds  INTEGER NOT NULL
);

-- 评分缓存（持久化，重启不丢）
CREATE TABLE IF NOT EXISTS score_cache (
  cache_key     TEXT PRIMARY KEY,
  scores        TEXT NOT NULL,
  created_at    INTEGER NOT NULL,
  ttl_seconds   INTEGER NOT NULL,
  last_accessed INTEGER NOT NULL,
  max_lifetime  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_cache_access ON score_cache(last_accessed);

-- 工具索引：治理时去重合并用
CREATE TABLE IF NOT EXISTS tool_registry (
  tool_name     TEXT PRIMARY KEY,
  schema_hash   TEXT NOT NULL,
  summary       TEXT,
  biz_domain    TEXT,
  params        TEXT,             -- JSON: 参数名列表
  source        TEXT,             -- client | core | external
  first_seen    INTEGER NOT NULL,
  last_seen     INTEGER NOT NULL,
  seen_count    INTEGER DEFAULT 1,
  last_score    INTEGER,          -- 最近一次评分
  score_task    TEXT              -- 评分对应的任务特征
);
CREATE INDEX IF NOT EXISTS idx_tool_biz ON tool_registry(biz_domain);
CREATE INDEX IF NOT EXISTS idx_tool_seen ON tool_registry(last_seen);

-- 方法论（保留 v1 结构）
CREATE TABLE IF NOT EXISTS methodology (
  hash        TEXT PRIMARY KEY,
  title       TEXT NOT NULL,
  domain      TEXT,
  status      TEXT NOT NULL,
  confidence  TEXT,
  body        TEXT NOT NULL,
  summary     TEXT,
  keywords    TEXT,
  source      TEXT,
  occurrences INTEGER DEFAULT 1,
  promoted_to TEXT,
  created_at  TEXT,
  updated_at  TEXT
);

CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT
);
'''


# 已初始化的库路径缓存（避免每次连接都执行建表与迁移）
_INITED = set()


def connect(path=None, init=None):
    """打开数据库连接。

    性能关键：executescript(SCHEMA) 与 _migrate 都是写操作，
    每次连接都执行会持续抢占写锁。实测面板多次点击后
    proxy 进程长期持有写锁，导致外部脚本 database is locked。

    现在只在该库首次连接时初始化一次（进程内缓存）。

    init=True  强制初始化
    init=False 跳过初始化（只读场景）
    """
    p = os.path.abspath(path or DB_PATH)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    conn = sqlite3.connect(p, timeout=30)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA synchronous=NORMAL')
    conn.execute('PRAGMA busy_timeout=60000')

    need_init = (init is True) or (init is None and p not in _INITED)
    if need_init:
        try:
            conn.executescript(SCHEMA)
            _migrate(conn)
            conn.commit()
            _INITED.add(p)
        except sqlite3.OperationalError:
            # 锁冲突时不阻断业务，下次连接再试
            pass
    return conn


def _migrate(conn):
    """增量迁移：给旧库补列。幂等。"""
    cols = {r[1] for r in conn.execute('PRAGMA table_info(records_v2)')}
    adds = [
        ('human_score', 'INTEGER'),
        ('human_note', 'TEXT'),
        ('scored_at', 'INTEGER'),
    ]
    for name, typ in adds:
        if name not in cols:
            try:
                conn.execute(f'ALTER TABLE records_v2 ADD COLUMN {name} {typ}')
            except sqlite3.OperationalError:
                pass
    # 评分索引
    try:
        conn.execute('CREATE INDEX IF NOT EXISTS idx_rec_hscore '
                     'ON records_v2(human_score)')
    except sqlite3.OperationalError:
        pass


def norm_hash(obj):
    """内容寻址：sha256 前 16 位。"""
    if isinstance(obj, (dict, list)):
        s = json.dumps(obj, ensure_ascii=False, sort_keys=True)
    else:
        s = str(obj)
    # 去易变字段，同内容同 hash
    s = re.sub(r'\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b',
               '<uuid>', s, flags=re.I)
    s = re.sub(r'\b1[6-9]\d{11}\b', '<ts>', s)
    s = re.sub(r'"time"\s*:\s*\d+', '"time":0', s)
    s = re.sub(r'"seq"\s*:\s*\d+', '"seq":0', s)
    return hashlib.sha256(s.encode('utf-8', 'replace')).hexdigest()[:16]


def u16(s):
    return len(s.encode('utf-16-le')) // 2


def est_tokens(s):
    if not s:
        return 0
    cn = sum(1 for ch in s if '\u4e00' <= ch <= '\u9fff')
    return int(cn + (len(s) - cn) / 3.5)


# ── 惰性清理（headroom 设计）──────────────────────────────
def purge_expired(conn, now=None):
    """删过期行：空闲超时 或 超过绝对寿命。

    每次访问时顺手执行，无后台线程。
    """
    now = now or int(time.time())

    n1 = conn.execute(
        'DELETE FROM records_v2 WHERE '
        'last_accessed + ttl_seconds < ? OR created_at + max_lifetime < ?',
        (now, now)).rowcount

    # 向量表跟随记录删除
    n2 = conn.execute(
        'DELETE FROM vectors_v2 WHERE NOT EXISTS ('
        '  SELECT 1 FROM records_v2 r WHERE '
        '  r.session_id = vectors_v2.session_id AND r.hash = vectors_v2.hash'
        ')').rowcount

    n3 = conn.execute(
        'DELETE FROM score_cache WHERE '
        'last_accessed + ttl_seconds < ? OR created_at + max_lifetime < ?',
        (now, now)).rowcount

    if n1 or n2 or n3:
        conn.commit()
    return {'records': n1, 'vectors': n2, 'cache': n3}


# ── 入库 ─────────────────────────────────────────────────
def save_records(conn, session_id, records,
                 ttl=DEFAULT_TTL_SEC, max_lifetime=DEFAULT_MAX_LIFETIME_SEC,
                 embedder=None, workspace='', model=''):
    """写入记录（会话隔离），可选同步向量化。

    records: [{kind, seq, body, summary, keywords}]
    返回 {saved, dup, vectors}
    """
    now = int(time.time())
    saved = dup = vec_ok = 0
    to_vec = []

    for r in records:
        body = r.get('body') or ''
        h = r.get('hash') or norm_hash({'kind': r.get('kind'), 'body': body})

        # 会话内去重
        cur = conn.execute(
            'SELECT 1 FROM records_v2 WHERE session_id=? AND hash=?',
            (session_id, h)).fetchone()
        if cur:
            # 已存在 → 刷新访问时间（TTL 重置，headroom 语义）
            conn.execute(
                'UPDATE records_v2 SET last_accessed=? '
                'WHERE session_id=? AND hash=?', (now, session_id, h))
            dup += 1
            continue

        conn.execute(
            'INSERT INTO records_v2(session_id,hash,kind,seq,units,tokens_est,'
            'summary,keywords,body,created_at,ttl_seconds,last_accessed,max_lifetime)'
            ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (session_id, h, r.get('kind', 'other'), r.get('seq'),
             u16(body), est_tokens(body), r.get('summary'),
             json.dumps(r.get('keywords') or [], ensure_ascii=False),
             body, now, ttl, now, max_lifetime))
        saved += 1
        to_vec.append((h, r.get('summary') or body[:400]))

    # 同步向量化
    if embedder and to_vec:
        try:
            texts = [t for _h, t in to_vec]
            vecs = embedder.embed_documents(texts)
            for (h, _t), v in zip(to_vec, vecs):
                import numpy as np
                arr = np.asarray(v, dtype=np.float32)
                conn.execute(
                    'INSERT OR REPLACE INTO vectors_v2'
                    '(session_id,hash,dim,vec,created_at) VALUES(?,?,?,?,?)',
                    (session_id, h, int(arr.shape[0]), arr.tobytes(), now))
                vec_ok += 1
        except Exception:
            pass

    # 更新会话元信息
    row = conn.execute(
        'SELECT n_records, units FROM sessions_v2 WHERE session_id=?',
        (session_id,)).fetchone()
    total_u = (row[1] if row else 0) + sum(u16(r.get('body') or '') for r in records)
    conn.execute(
        'INSERT INTO sessions_v2(session_id,workspace,model,first_seen,'
        'last_active,n_records,n_vectors,units,ttl_seconds)'
        ' VALUES(?,?,?,?,?,?,?,?,?)'
        ' ON CONFLICT(session_id) DO UPDATE SET'
        '  last_active=excluded.last_active,'
        '  n_records=(SELECT COUNT(*) FROM records_v2 WHERE session_id=excluded.session_id),'
        '  n_vectors=(SELECT COUNT(*) FROM vectors_v2 WHERE session_id=excluded.session_id),'
        '  units=excluded.units',
        (session_id, workspace, model, now, now, saved, vec_ok, total_u, ttl))

    conn.commit()
    return {'saved': saved, 'dup': dup, 'vectors': vec_ok}


# ── 检索（会话隔离）──────────────────────────────────────
def load_vectors(conn, session_id):
    """只加载指定会话的向量。返回 (hashes, matrix)。"""
    import numpy as np
    rows = conn.execute(
        'SELECT hash, dim, vec FROM vectors_v2 WHERE session_id=?',
        (session_id,)).fetchall()
    if not rows:
        return [], None
    hashes, mats = [], []
    dim = rows[0][1]
    for h, d, blob in rows:
        if d != dim:
            continue
        hashes.append(h)
        mats.append(np.frombuffer(blob, dtype=np.float32))
    if not mats:
        return [], None
    return hashes, np.vstack(mats)


def build_index_table(conn, session_id, limit=None):
    """生成该会话的摘要 + hash 索引表（Markdown）。"""
    sql = ('SELECT hash,kind,seq,units,summary FROM records_v2 '
           'WHERE session_id=? ORDER BY seq')
    rows = conn.execute(sql, (session_id,)).fetchall()
    if limit:
        rows = rows[:limit]
    if not rows:
        return '', 0, 0

    tot_u = sum(r[3] or 0 for r in rows)
    lines = [
        '# 历史摘要 + hash 索引表',
        '',
        f'> 会话：`{session_id}`',
        f'> 记录数：{len(rows)}　原始体积：{tot_u:,} 单位',
        '> 完整原文保存在端侧。**若摘要不足，凭 hash 回取原文。**',
        '',
        '| hash | 类型 | seq | 体积 | 摘要 |',
        '|---|---|---|---|---|',
    ]
    for h, kind, seq, units, summ in rows:
        s = (summ or '').replace('|', '\\|').replace('\n', ' ')
        lines.append(f'| `{h}` | {kind} | {seq} | {units} | {s} |')
    text = '\n'.join(lines) + '\n'
    return text, len(rows), tot_u


def get_by_hash(conn, session_id, h):
    """凭 hash 回取原文（限定会话，防跨会话越权）。"""
    return conn.execute(
        'SELECT hash,kind,seq,units,summary,body FROM records_v2 '
        'WHERE session_id=? AND hash=?', (session_id, h)).fetchone()


def list_sessions(conn):
    return conn.execute(
        'SELECT session_id,workspace,model,first_seen,last_active,'
        'n_records,n_vectors,units FROM sessions_v2 ORDER BY last_active DESC'
    ).fetchall()


# ── 人工评分 ─────────────────────────────────────────────
def set_human_score(conn, session_id, h, score, note=''):
    """设置单条记录的人工评分。

    score: 0-100，None 表示清除评分
    """
    now = int(time.time())
    if score is None:
        conn.execute(
            'UPDATE records_v2 SET human_score=NULL, human_note=NULL, '
            'scored_at=? WHERE session_id=? AND hash=?',
            (now, session_id, h))
    else:
        sc = max(0, min(100, int(score)))
        conn.execute(
            'UPDATE records_v2 SET human_score=?, human_note=?, scored_at=? '
            'WHERE session_id=? AND hash=?',
            (sc, str(note or '')[:500], now, session_id, h))
    conn.commit()
    return True


def batch_score(conn, session_id, items):
    """批量评分。items: [{hash, score, note}]"""
    now = int(time.time())
    n = 0
    for it in items or []:
        h = it.get('hash')
        if not h:
            continue
        sc = it.get('score')
        if sc is None:
            conn.execute(
                'UPDATE records_v2 SET human_score=NULL, human_note=NULL, '
                'scored_at=? WHERE session_id=? AND hash=?',
                (now, session_id, h))
        else:
            conn.execute(
                'UPDATE records_v2 SET human_score=?, human_note=?, '
                'scored_at=? WHERE session_id=? AND hash=?',
                (max(0, min(100, int(sc))), str(it.get('note') or '')[:500],
                 now, session_id, h))
        n += 1
    conn.commit()
    return n


def list_records(conn, session_id=None, kind=None, biz='', scored=None,
                 min_score=None, max_score=None, q='', limit=50, offset=0,
                 order='seq'):
    """分页查记录，支持多维过滤。

    scored: None=全部, True=已评, False=未评
    biz: 业务主题（在 Python 侧归类过滤）
    q: 关键词搜索（summary/body）
    """
    where = ['1=1']
    args = []
    if session_id:
        where.append('session_id=?')
        args.append(session_id)
    if kind:
        where.append('kind=?')
        args.append(kind)
    if scored is True:
        where.append('human_score IS NOT NULL')
    elif scored is False:
        where.append('human_score IS NULL')
    if min_score is not None:
        where.append('human_score >= ?')
        args.append(int(min_score))
    if max_score is not None:
        where.append('human_score <= ?')
        args.append(int(max_score))
    if q:
        where.append('(summary LIKE ? OR body LIKE ?)')
        args += [f'%{q}%', f'%{q}%']

    ob = {'seq': 'seq ASC, hash', 'units': 'units DESC',
          'score': 'COALESCE(human_score,-1) DESC, units DESC',
          'recent': 'created_at DESC'}.get(order, 'seq ASC, hash')

    w = ' AND '.join(where)
    total = conn.execute(
        f'SELECT COUNT(*) FROM records_v2 WHERE {w}', args).fetchone()[0]

    rows = conn.execute(
        f'SELECT session_id,hash,kind,seq,units,summary,keywords,'
        f'human_score,human_note,scored_at '
        f'FROM records_v2 WHERE {w} ORDER BY {ob} LIMIT ? OFFSET ?',
        args + [limit, offset]).fetchall()

    # 需要按业务主题过滤时，先取出来再在 Python 侧筛
    from importlib import util as _u
    out = []
    for r in rows:
        out.append({
            'session': r[0], 'hash': r[1], 'kind': r[2], 'seq': r[3],
            'units': r[4], 'summary': r[5] or '',
            'keywords': json.loads(r[6]) if r[6] else [],
            'score': r[7], 'note': r[8] or '', 'scoredAt': r[9],
        })

    return {'total': total, 'items': out, 'limit': limit, 'offset': offset}


def score_stats(conn, session_id=None):
    """评分进度统计。"""
    w = ' WHERE session_id=?' if session_id else ''
    a = (session_id,) if session_id else ()
    row = conn.execute(
        f'SELECT COUNT(*), '
        f'SUM(CASE WHEN human_score IS NOT NULL THEN 1 ELSE 0 END), '
        f'AVG(human_score) FROM records_v2{w}', a).fetchone()
    total, scored, avg = row[0], row[1] or 0, row[2]

    dist = {}
    if scored:
        for lo, hi, label in ((80, 100, '高(80-100)'), (60, 79, '较高(60-79)'),
                              (40, 59, '中(40-59)'), (20, 39, '低(20-39)'),
                              (0, 19, '噪音(0-19)')):
            n = conn.execute(
                f'SELECT COUNT(*) FROM records_v2{w} '
                + (' AND' if w else ' WHERE')
                + ' human_score >= ? AND human_score <= ?',
                a + (lo, hi)).fetchone()[0]
            if n:
                dist[label] = n

    return {
        'total': total,
        'scored': scored,
        'unscored': total - scored,
        'progress': round(scored / max(total, 1) * 100, 1),
        # 注意：avg 为 0 是有效值（全是 0 分），不能用 if avg 判断
        'avgScore': round(avg, 1) if avg is not None else None,
        'dist': dist,
    }


# ── 工具索引（治理时去重合并）────────────────────────────
def sync_tool_registry(conn, tools, source='client'):
    """把工具清单同步进索引，返回统计。

    去重语义：
      · 同 tool_name 已存在 → 更新 last_seen / seen_count
      · schema_hash 变化   → 更新 schema_hash（客户端升级了工具定义）
      · 新增工具           → 插入

    @returns {'new': n, 'updated': n, 'unchanged': n}
    """
    import re as _re
    now = int(time.time())
    new = updated = unchanged = 0

    for t in (tools or []):
        fn = t.get('function') if isinstance(t, dict) else t
        if not isinstance(fn, dict):
            continue
        name = fn.get('name')
        if not name:
            continue

        # schema 指纹
        import hashlib as _hl
        payload = json.dumps(fn, ensure_ascii=False, sort_keys=True)
        sh = _hl.sha256(payload.encode('utf-8', 'replace')).hexdigest()[:16]

        # 摘要（首句）
        desc = str(fn.get('description') or '').strip()
        parts = _re.split(r'(?<=[。！？.!?])\s|\n', desc, maxsplit=1)
        summary = (parts[0] if parts else '')[:180]

        # 参数名
        params = fn.get('parameters') or {}
        props = list((params.get('properties') or {}).keys())

        # 业务域（简化判断）
        low = name.lower()
        biz = 'core'
        for prefix, domain in (
            ('mcp__rea__', 'reverse'), ('mcp__voice__', 'voice'),
            ('desktop_', 'desktop'), ('kb_', 'memory'),
            ('rag_', 'self'), ('mcp__misakanet__', 'gis'),
        ):
            if low.startswith(prefix):
                biz = domain
                break

        row = conn.execute(
            'SELECT schema_hash FROM tool_registry WHERE tool_name=?',
            (name,)).fetchone()

        if row is None:
            conn.execute(
                'INSERT INTO tool_registry(tool_name,schema_hash,summary,'
                'biz_domain,params,source,first_seen,last_seen,seen_count)'
                ' VALUES(?,?,?,?,?,?,?,?,1)',
                (name, sh, summary, biz, json.dumps(props, ensure_ascii=False),
                 source, now, now))
            new += 1
        elif row[0] != sh:
            conn.execute(
                'UPDATE tool_registry SET schema_hash=?, summary=?, '
                'biz_domain=?, params=?, source=?, last_seen=?, '
                'seen_count=seen_count+1 WHERE tool_name=?',
                (sh, summary, biz, json.dumps(props, ensure_ascii=False),
                 source, now, name))
            updated += 1
        else:
            conn.execute(
                'UPDATE tool_registry SET last_seen=?, seen_count=seen_count+1 '
                'WHERE tool_name=?', (now, name))
            unchanged += 1

    conn.commit()
    return {'new': new, 'updated': updated, 'unchanged': unchanged}


def lookup_tools(conn, names):
    """查索引，返回 {name: {summary, biz, params, schema_hash}}。"""
    if not names:
        return {}
    marks = ','.join('?' * len(names))
    rows = conn.execute(
        f'SELECT tool_name,schema_hash,summary,biz_domain,params '
        f'FROM tool_registry WHERE tool_name IN ({marks})',
        tuple(names)).fetchall()
    out = {}
    for n, sh, summ, biz, prm in rows:
        out[n] = {
            'schema_hash': sh, 'summary': summ, 'biz': biz,
            'params': json.loads(prm) if prm else [],
        }
    return out


def save_tool_scores(conn, scores, task):
    """把评分结果写回索引，便于下次参考。"""
    now = int(time.time())
    task_sig = str(task or '')[:200]
    for name, sc in (scores or {}).items():
        if sc is None or sc < 0:
            continue
        conn.execute(
            'UPDATE tool_registry SET last_score=?, score_task=?, last_seen=? '
            'WHERE tool_name=?', (int(sc), task_sig, now, name))
    conn.commit()


def tool_stats(conn):
    """工具索引统计。"""
    rows = conn.execute(
        'SELECT source, COUNT(*) FROM tool_registry GROUP BY source').fetchall()
    total = conn.execute('SELECT COUNT(*) FROM tool_registry').fetchone()[0]
    return {'total': total, 'bySource': dict(rows)}


def stats(conn):
    out = {}
    for t in ('records_v2', 'vectors_v2', 'sessions_v2', 'score_cache'):
        try:
            out[t] = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except sqlite3.Error:
            out[t] = -1
    return out


if __name__ == '__main__':
    import sys
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    c = connect()
    st = stats(c)
    print('数据库:', DB_PATH)
    for k, v in st.items():
        print(f'  {k:14} {v}')
    print()
    print('会话列表:')
    for r in list_sessions(c):
        sid, ws, mdl, fs, la, nr, nv, u = r
        print(f'  {sid[:40]:42} {nr:>4}记录 {nv:>4}向量 {u:>8}单位')
    c.close()
