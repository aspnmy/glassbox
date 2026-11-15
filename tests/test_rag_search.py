#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""rag_search 与 HTTP 端点测试。

覆盖
====
  ① 分词与 BM25
  ② RRF 融合（与 dsh-kb-rag 同算法 K=60）
  ③ 会话隔离（跨会话不可见）
  ④ search / rag 两种模式
  ⑤ HTTP 端点 /v1/rag/search、/v1/rag/ask

用法
====
  python test-rag-search.py
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import io
import json
import os
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from rag import store as RS  # noqa: E402
from rag import search as RG  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=''):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f'  PASS  {name}')
    else:
        FAIL += 1
        print(f'  FAIL  {name}   {detail}')


def http_json(path, body=None, timeout=30):
    url = 'http://127.0.0.1:8788' + path
    data = json.dumps(body, ensure_ascii=False).encode() if body else None
    req = urllib.request.Request(
        url, data=data, method='POST' if body else 'GET',
        headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode('utf-8', 'replace'))
    except urllib.error.HTTPError as e:
        return e.code, {'error': e.read().decode('utf-8', 'replace')[:200]}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return 0, {'error': str(e)[:200]}


def main():
    print('[1] 分词')
    toks = RG.tokenize('数据库 端口 PostgreSQL')
    check('含中文 bigram "数据"', '数据' in toks, toks)
    check('含英文词 postgresql', 'postgresql' in toks, toks)
    check('过滤停用词', '的了' not in toks, toks)

    print('\n[2] BM25 排序')
    docs = [
        '数据库端口是 5433，库名 kvdb',
        '今天天气不错适合出门',
        '网关 baseURL 是 10.168.3.123:31400',
        'SSH 端口改为 22022',
    ]
    ranked = RG.bm25_rank('数据库端口', docs)
    check('有命中', len(ranked) > 0, ranked)
    check('数据库文档排第一', ranked and ranked[0][0] == 0,
          f'got index {ranked[0][0] if ranked else None}')

    print('\n[3] RRF 融合')
    kw = [(0, 10.0), (1, 5.0), (2, 1.0)]
    vc = [(2, 0.9), (0, 0.8), (3, 0.7)]
    fused = RG.rrf_fuse(kw, vc)
    idxs = [i for i, _ in fused]
    check('融合包含全部索引', set(idxs) == {0, 1, 2, 3}, idxs)
    check('索引 0 双路命中排最前', idxs[0] == 0, idxs)
    check('RRF_K 与 kb-rag 一致', RG.RRF_K == 60, RG.RRF_K)

    print('\n[4] 会话隔离')
    conn = RS.connect()
    try:
        RS.purge_expired(conn)
        # 造两个会话
        rec_a = [{'kind': 'user', 'seq': 1,
                  'body': '会话A的关键配置：alpha 端口 1111'}]
        rec_b = [{'kind': 'user', 'seq': 1,
                  'body': '会话B的关键配置：beta 端口 2222'}]
        RS.save_records(conn, 'test-iso-A', rec_a)
        RS.save_records(conn, 'test-iso-B', rec_b)

        ra = RG.search(conn, 'test-iso-A', '端口', top_k=5)
        rb = RG.search(conn, 'test-iso-B', '端口', top_k=5)

        a_text = ' '.join(h['snippet'] for h in ra['hits'])
        b_text = ' '.join(h['snippet'] for h in rb['hits'])
        check('会话A 能查到自己的', '1111' in a_text, a_text[:80])
        check('会话A 查不到会话B 的', '2222' not in a_text, a_text[:80])
        check('会话B 能查到自己的', '2222' in b_text, b_text[:80])
        check('会话B 查不到会话A 的', '1111' not in b_text, b_text[:80])

        print('\n[5] search / rag 两种模式')
        r1 = RG.search(conn, 'test-iso-A', '端口')
        check('search 返回 hits', 'hits' in r1, list(r1.keys()))
        check('search 带 scan 统计', 'scan' in r1, list(r1.keys()))

        r2 = RG.rag(conn, 'test-iso-A', '端口是多少')
        check('rag 返回 evidence', 'evidence' in r2, list(r2.keys()))
        check('evidence 含 ref', r2['evidence'] and 'ref' in r2['evidence'][0])
        check('evidence 含 hash', r2['evidence'] and 'hash' in r2['evidence'][0])

        # 清理
        for s in ('test-iso-A', 'test-iso-B'):
            conn.execute('DELETE FROM records_v2 WHERE session_id=?', (s,))
            conn.execute('DELETE FROM vectors_v2 WHERE session_id=?', (s,))
            conn.execute('DELETE FROM sessions_v2 WHERE session_id=?', (s,))
        conn.commit()
    finally:
        conn.close()

    print('\n[6] 空会话与无效参数')
    conn = RS.connect()
    try:
        r = RG.search(conn, 'no-such-session', 'x')
        check('不存在的会话返回空 hits', r['hits'] == [], r)
        r = RG.search(conn, '', 'x')
        check('空 session 报错', 'error' in r, r)
    finally:
        conn.close()

    print('\n[7] HTTP 端点')
    SID = 'session-c1fe9789-11b2-4706-88b5-85d7bd3b871a'
    st, d = http_json(f'/v1/rag/search?session={SID}&query=%E7%BD%91%E5%85%B3&top_k=2')
    check('GET /v1/rag/search 200', st == 200, st)
    check('返回 hits', isinstance(d.get('hits'), list), list(d.keys()))

    st, d = http_json('/v1/rag/ask',
                      {'session': SID, 'query': '数据库', 'top_k': 2})
    check('POST /v1/rag/ask 200', st == 200, st)
    check('返回 evidence', isinstance(d.get('evidence'), list), list(d.keys()))

    st, d = http_json('/v1/rag/search?query=x')
    check('缺 session 返回 400', st == 400, st)

    print('\n' + '=' * 50)
    print(f'PASS {PASS}   FAIL {FAIL}')
    print('=' * 50)
    return 1 if FAIL else 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
