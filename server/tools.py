#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本组件自身暴露的核心工具（OpenAI function calling 格式）。

设计原则
========
这些工具**由代理自己执行**，不发给客户端：
  · 代理把工具 schema 注入到 work model 的 tools 里
  · work model 返回 tool_calls
  · 代理识别出是本组件工具 → 自己执行 → 结果回灌 → 继续对话
  · 客户端完全无感知

工具清单
========
  rag_search   混合检索历史（BM25 + 向量 + RRF），返回片段与来源
  rag_ask      RAG 问答检索，返回 evidence 集合
  rag_get      凭 hash 回取原文
  rag_store    把内容存入本会话历史（去重）
  rag_stats    查看当前会话的历史库统计

去重规则
========
  注入前先查 tool_registry：
    · 客户端已有同名工具 → 不注入（避免冲突）
    · 索引里已登记且 schema_hash 未变 → 直接复用，不重复解析
"""

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import hashlib
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))

# 工具名前缀，用于识别"这是本组件的工具"
TOOL_PREFIX = 'rag_'

CORE_TOOLS = [
    {
        'type': 'function',
        'function': {
            'name': 'rag_search',
            'description': (
                '在**当前会话**的历史中做混合检索（关键词 BM25 + 向量余弦，'
                'RRF 融合）。返回最相关的片段及其来源 hash。'
                '用于回忆早期对话中提到的配置值、路径、决策等细节。'
                '只检索本会话，不跨会话。'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'query': {
                        'type': 'string',
                        'description': (
                            '检索词：3-12 个术语，用名词短语而非整句。'
                            '如 "数据库 端口 配置" 而不是 "数据库的端口是多少"。'
                        ),
                    },
                    'top_k': {
                        'type': 'integer',
                        'description': '返回条数，默认 5，上限 20。',
                    },
                    'mode': {
                        'type': 'string',
                        'enum': ['hybrid', 'keyword', 'vector'],
                        'description': (
                            'hybrid=混合（默认，最准）；'
                            'keyword=仅关键词（最快）；'
                            'vector=仅语义（跨语言）。'
                        ),
                    },
                },
                'required': ['query'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'rag_ask',
            'description': (
                '针对**当前会话**历史做 RAG 检索，返回 evidence 集合供你作答。'
                '每条 evidence 带 ref 编号、hash、摘要与片段。'
                '当需要引用早期对话内容作答时用这个。'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'question': {
                        'type': 'string',
                        'description': '要回答的问题，先转写成 3-12 个检索词。',
                    },
                    'top_k': {
                        'type': 'integer',
                        'description': '证据条数，默认 3，上限 10。',
                    },
                    'strict': {
                        'type': 'boolean',
                        'description': (
                            '严格模式：true 时仅基于 evidence 作答，'
                            '证据不足明确说「根据现有资料无法回答」。'
                        ),
                    },
                },
                'required': ['question'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'rag_get',
            'description': (
                '凭 hash 从**当前会话**历史中取回完整原文。'
                '当 rag_search / rag_ask 返回的片段不足以判断时用。'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'hash': {
                        'type': 'string',
                        'description': '记录的 hash 值（16 位十六进制）',
                    },
                },
                'required': ['hash'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'rag_store',
            'description': (
                '把一段重要内容存入**当前会话**历史库，供后续检索。'
                '相同内容自动去重（同 hash 不重复存）。'
                '用于主动记住关键配置、决策、结论。'
            ),
            'parameters': {
                'type': 'object',
                'properties': {
                    'content': {
                        'type': 'string',
                        'description': '要保存的内容（配置值、决策、结论等）',
                    },
                    'kind': {
                        'type': 'string',
                        'enum': ['note', 'config', 'decision', 'reference'],
                        'description': '内容类型，默认 note',
                    },
                },
                'required': ['content'],
            },
        },
    },
    {
        'type': 'function',
        'function': {
            'name': 'rag_stats',
            'description': '查看当前会话历史库的统计：记录数、向量数、总单位、最近活动时间。',
            'parameters': {
                'type': 'object',
                'properties': {},
                'required': [],
            },
        },
    },
]


def tool_names():
    return [t['function']['name'] for t in _all_tools()]


def is_core_tool(name):
    """判断是否为本组件自己执行的工具。

    两类：
      · rag_*            知识库检索与沉淀
      · fs_*/exec        文件与命令执行（经 permissions 检查后真实执行）

    客户端（含轻量 Chat UI）传来的同名工具会在 merge_into 里被去重，
    所以能力重叠不会让提示词膨胀；而这几个名字由服务端自己执行，
    不转交客户端 —— 否则轻量客户端拿不到执行能力。
    """
    n = str(name or '')
    if n.startswith(TOOL_PREFIX):
        return True
    return n in ('fs_read', 'fs_write', 'fs_edit', 'fs_glob',
                 'fs_grep', 'fs_list', 'exec',
                 'self_stage', 'self_verify', 'self_apply',
                 'self_rollback', 'self_status')


def schema_hash(tool):
    """工具 schema 指纹，用于索引去重。"""
    fn = tool.get('function') if isinstance(tool, dict) else {}
    payload = json.dumps(fn, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode('utf-8', 'replace')).hexdigest()[:16]


def _all_tools():
    """全部可注入工具：内置 rag_* + 真实执行 fs_*/exec。

    fs_* 与 exec 会经 core.permissions 检查权限模式，
    普通模式限工作区，专家模式全系统。
    """
    out = list(CORE_TOOLS)
    try:
        from server import fs_tools
        out.extend(fs_tools.TOOLS)
        out.extend(fs_tools.SELF_TOOLS)
    except ImportError:
        try:
            import fs_tools
            out.extend(fs_tools.TOOLS)
            out.extend(fs_tools.SELF_TOOLS)
        except ImportError:
            pass
    return out


def merge_into(tools, existing_names=None, return_names=False):
    """把本组件工具合并进工具清单，自动去重。

    去重规则：
      · 客户端已有同名工具 → 跳过（客户端优先，不覆盖）
      · 已有同名但不同 schema → 跳过（避免冲突）

    ★ 返回值里的「注入名集合」是执行权归属的依据：
      只有这里返回的名字，才允许服务端自己执行；
      客户端传来的同名工具，一律转交客户端。
      否则会出现「服务端抢走客户端的 fs_write」，
      导致客户端收不到 tool_calls（Chat UI 无法自进化）。

    @param tools          客户端的工具清单
    @param existing_names 已知工具名集合（None 则从 tools 里提取）
    @param return_names   True 时返回 (清单, 注入名集合)
    @returns (合并后清单, 新增数量) 或 (清单, 注入名集合)
    """
    if existing_names is None:
        names = set()
        for t in (tools or []):
            fn = t.get('function') if isinstance(t, dict) else {}
            n = fn.get('name')
            if n:
                names.add(n)
    else:
        names = set(existing_names)

    merged = list(tools or [])
    added = 0
    injected = set()
    for ct in _all_tools():
        n = ct['function']['name']
        if n in names:
            continue
        merged.append(ct)
        names.add(n)
        injected.add(n)
        added += 1
    if return_names:
        return merged, injected
    return merged, added


# ── 执行器：代理自己跑这些工具 ───────────────────────────
def execute(name, args, session_id, db_path=None):
    """执行本组件的工具，返回 (结果对象, 是否JSON)。

    在代理进程内直接跑，不走 work model。
    """
    import sys
    sys.path.insert(0, HERE)
    from rag import store as RS
    from rag import search as RG

    args = args if isinstance(args, dict) else {}

    # 真实执行工具（fs_* / exec）走 fs_tools，权限检查在内
    try:
        from server import fs_tools as FS
    except ImportError:
        try:
            import fs_tools as FS
        except ImportError:
            FS = None
    if FS and FS.is_fs_tool(name):
        return FS.run(name, args), True

    conn = RS.connect(db_path)
    try:
        RS.purge_expired(conn)

        if name == 'rag_search':
            q = str(args.get('query') or '').strip()
            if not q:
                return {'error': 'query 不能为空'}, True
            r = RG.search(
                conn, session_id, q,
                top_k=min(int(args.get('top_k') or 5), 20),
                mode=args.get('mode') or 'hybrid')
            return r, True

        if name == 'rag_ask':
            q = str(args.get('question') or args.get('query') or '').strip()
            if not q:
                return {'error': 'question 不能为空'}, True
            r = RG.rag(
                conn, session_id, q,
                top_k=min(int(args.get('top_k') or 3), 10),
                strict=bool(args.get('strict')))
            return r, True

        if name == 'rag_get':
            h = str(args.get('hash') or '').strip()
            if not h:
                return {'error': 'hash 不能为空'}, True
            row = RS.get_by_hash(conn, session_id, h)
            if not row:
                return {'error': f'当前会话找不到 hash={h}'}, True
            _h, kind, seq, units, summ, body = row
            return {
                'hash': _h, 'kind': kind, 'seq': seq,
                'units': units, 'summary': summ, 'body': body,
            }, True

        if name == 'rag_store':
            content = str(args.get('content') or '').strip()
            if not content:
                return {'error': 'content 不能为空'}, True
            kind = args.get('kind') or 'note'
            saved = RS.save_records(conn, session_id, [{
                'kind': kind, 'seq': 0, 'body': content,
                'summary': content[:200], 'keywords': [],
            }])
            return {
                'saved': saved.get('saved'),
                'dup': saved.get('dup'),
                'hash': RS.norm_hash({'kind': kind, 'body': content}),
                'message': ('已保存' if saved.get('saved') else '内容已存在，未重复保存'),
            }, True

        if name == 'rag_stats':
            rows = conn.execute(
                'SELECT COUNT(*), COALESCE(SUM(units),0) FROM records_v2 '
                'WHERE session_id=?', (session_id,)).fetchone()
            nv = conn.execute(
                'SELECT COUNT(*) FROM vectors_v2 WHERE session_id=?',
                (session_id,)).fetchone()[0]
            meta = conn.execute(
                'SELECT last_active FROM sessions_v2 WHERE session_id=?',
                (session_id,)).fetchone()
            return {
                'sessionId': session_id,
                'records': rows[0],
                'vectors': nv,
                'units': rows[1],
                'lastActive': meta[0] if meta else None,
            }, True

        return {'error': f'未知工具 {name}'}, True
    finally:
        conn.close()


if __name__ == '__main__':
    import sys
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    print('本组件核心工具:')
    for t in _all_tools():
        fn = t['function']
        print(f"  {fn['name']:<14} {schema_hash(t)}  {fn['description'][:50]}...")
    print()
    print('去重测试:')
    client_tools = [
        {'type': 'function', 'function': {'name': 'read', 'description': '读文件'}},
        {'type': 'function', 'function': {'name': 'rag_search', 'description': '客户端自带版本'}},
    ]
    merged, added = merge_into(client_tools)
    print(f'  客户端 {len(client_tools)} 个 → 合并后 {len(merged)} 个（新增 {added}）')
    print(f'  新增工具: {[t["function"]["name"] for t in merged[len(client_tools):]]}')
    print(f'  rag_search 未被覆盖: '
          f'{[t for t in merged if t["function"]["name"]=="rag_search"][0]["function"]["description"]}')
