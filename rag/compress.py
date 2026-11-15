#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""会话上下文压缩工具 —— 把会话日志量化入库并生成摘要索引表。

用途
====
当会话历史过长（几十万到上千万单位）时，用这个工具压缩：
  ① 解析会话 .zstd（多帧拼接）
  ② 按 hash 去重入库（会话隔离）
  ③ 生成摘要 + hash 索引表（Markdown / JSON）
  ④ 可选：本机向量化（慢，可后台）

输出
====
  <输出目录>/index-<sessionId前8位>.md    人类可读索引表
  <输出目录>/index-<sessionId前8位>.json  结构化数据

用法
====
  # 只入库 + 生成索引（快，推荐先做）
  python compress-context.py --session <会话目录或.zstd>

  # 同时向量化（慢，3229 条约需 13 分钟）
  python compress-context.py --session <...> --embed

  # 只读统计，不入库
  python compress-context.py --session <...> --dry-run

  # 指定会话 id（默认从会话文件读取）
  python compress-context.py --session <...> --session-id custom-id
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
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from rag import store as RS  # noqa: E402


# ── 会话解压（多帧 zstd）─────────────────────────────────
def _find_node():
    import shutil
    c = shutil.which('node')
    if c:
        return c
    base = os.path.join(os.environ.get('LOCALAPPDATA', ''), 'fnm_multishells')
    if os.path.isdir(base):
        for d in os.listdir(base):
            p = os.path.join(base, d, 'node.exe')
            if os.path.exists(p):
                return p
    return None


def load_events(path):
    """读取会话日志，返回 (事件列表, 实际路径)。"""
    if os.path.isdir(path):
        cands = [os.path.join(path, f) for f in os.listdir(path)
                 if f.endswith('.zstd')]
        if not cands:
            raise SystemExit(f'目录里没有 .zstd：{path}')
        path = cands[0]

    text = None
    # 优先用 zstandard
    try:
        import zstandard
        with open(path, 'rb') as fh:
            text = zstandard.ZstdDecompressor().stream_reader(fh).read().decode(
                'utf-8', 'replace')
    except ImportError:
        pass
    except Exception:
        text = None

    # 回退：Node 解多帧
    if text is None:
        node = _find_node()
        if not node:
            raise SystemExit('需要 zstandard 库或 Node >= 22')
        js = r'''
const fs=require('fs'),zlib=require('zlib');
const buf=fs.readFileSync(process.argv[2]);
const M=Buffer.from([0x28,0xB5,0x2F,0xFD]);const pos=[];let c=0;
while(true){const a=buf.indexOf(M,c);if(a<0)break;pos.push(a);c=a+4;}
pos.push(buf.length);const p=[];
for(let k=0;k<pos.length-1;k++){try{p.push(zlib.zstdDecompressSync(buf.subarray(pos[k],pos[k+1])));}catch(e){}}
process.stdout.write(Buffer.concat(p));
'''
        with tempfile.NamedTemporaryFile('w', suffix='.js', delete=False,
                                         encoding='utf-8') as fh:
            fh.write(js)
            jsp = fh.name
        try:
            r = subprocess.run([node, jsp, path], capture_output=True,
                               timeout=300)
            text = r.stdout.decode('utf-8', 'replace')
        finally:
            try:
                os.unlink(jsp)
            except OSError:
                pass

    events = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events, path


def session_id_of(events, path):
    for e in events:
        if e.get('type') == 'session':
            sid = e.get('id')
            if sid:
                return sid
    return os.path.basename(os.path.dirname(path))


# ── 事件 → 记录 ──────────────────────────────────────────
def first_line(s, maxlen=120):
    for line in str(s or '').splitlines():
        line = line.strip()
        if line:
            return line[:maxlen]
    return ''


def clip(s, n):
    s = str(s or '').replace('\n', ' ').strip()
    return s if len(s) <= n else s[:n] + '…'


def _blocks_text(content, want=("text",)):
    """从 content 数组提取指定类型的文本。"""
    if isinstance(content, str):
        return content if "text" in want else ""
    if not isinstance(content, list):
        return ""
    out = []
    for b in content:
        if isinstance(b, dict) and b.get("type") in want:
            t = b.get("text")
            if t:
                out.append(t)
    return "\n".join(out)


def _trim_result(name, body, maxlen=1500):
    """长工具结果留头尾，中间标注省略量。"""
    s2 = str(body or "")
    if len(s2) <= maxlen:
        return s2
    head = maxlen * 2 // 3
    tail = maxlen - head
    return (s2[:head] + "\n...[" + str(len(s2) - maxlen) + " 字符省略]...\n"
            + s2[-tail:])


def _brief_args(name, args, maxlen=240):
    """把工具参数压成一行摘要，只留关键字段。

    实测依据：3147 条记录中 tool_call 原占 162 万单位，
    其中 write/edit 的整文件内容、pwsh 的长脚本是主因（中位数仅 761 单位）。
    这些属于操作过程而非待记事实，压成摘要后可省 90%+。
    """
    try:
        obj = json.loads(args) if isinstance(args, str) else args
    except (json.JSONDecodeError, TypeError):
        return clip(args, maxlen)

    if not isinstance(obj, dict):
        return clip(str(obj), maxlen)

    keys = {
        "write": ("file_path", "content"),
        "edit": ("file_path", "old_string", "new_string"),
        "read": ("file_path", "offset", "limit"),
        "pwsh": ("command", "description"),
        "grep": ("pattern", "path", "include"),
        "glob": ("pattern", "path"),
        "kb_rag": ("query", "depth"),
        "kb_search": ("query", "depth"),
        "web_fetch": ("url",),
        "rag_search": ("query", "top_k"),
        "rag_ask": ("question", "top_k"),
        "rag_store": ("content", "kind"),
        "rag_get": ("hash",),
    }.get(name)

    parts = []
    if keys:
        for k in keys:
            if k not in obj:
                continue
            v = obj[k]
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            else:
                v = str(v)
            if k in ("content", "old_string", "new_string"):
                parts.append(f"{k}=<{len(v)}char>")
            else:
                parts.append(f"{k}={clip(v, 80)}")
    else:
        for k, v in list(obj.items())[:5]:
            if isinstance(v, (dict, list)):
                v = json.dumps(v, ensure_ascii=False)
            else:
                v = str(v)
            parts.append(f"{k}={clip(v, 60)}")

    out = ", ".join(parts)
    return out if len(out) <= maxlen else out[:maxlen] + "..."


def events_to_records(events, keep_reasoning=False):
    """把事件流转成待入库记录。

    策略（基于实测压缩比）：
      · user 消息     全文保留（含关键事实/配置值）
      · assistant 正文 全文保留，摘要取首句
      · assistant 思考 默认丢弃（ephemeral，非事实）；--reasoning 可保留片段
      · tool/call     保留 name + arguments，长参数截断
      · tool/result   保留正文，长结果截断（头部 + 尾部）
    """
    recs = []
    for e in events:
        t = e.get("type")
        seq = e.get("seq")
        d = e.get("data") or {}

        if t == "user/message":
            text = _blocks_text(d.get("content"), ("text",))
            text = (text or str(d.get("text") or "")).strip()
            if not text:
                continue
            recs.append({
                "kind": "user", "seq": seq, "body": text,
                "summary": clip(text, 240),
                "keywords": [],
            })

        elif t == "assistant/message":
            msg = d.get("message") or {}
            body = _blocks_text(msg.get("content"), ("text",)).strip()
            reasoning = _blocks_text(msg.get("content"), ("reasoning",)).strip()
            if not body and not reasoning:
                continue
            if keep_reasoning and not body:
                body = "[思考] " + reasoning
            recs.append({
                "kind": "assistant", "seq": seq, "body": body,
                "summary": clip(body, 240) or ("[思考] " + clip(reasoning, 160)),
                "keywords": [],
            })

        elif t == "tool/call":
            # 只留关键字段摘要，完整内容由 tool/result 补
            name = d.get("name") or "?"
            args = d.get("arguments")
            if not isinstance(args, str):
                args = json.dumps(args, ensure_ascii=False)
            brief = _brief_args(name, args)
            recs.append({
                "kind": "tool_call", "seq": seq, "body": brief,
                "summary": f"{name}({clip(brief, 110)})",
                "keywords": [],
            })

        elif t == "tool/result":
            name = d.get("name") or "?"
            msg = d.get("message") or {}
            body = _blocks_text(msg.get("content"), ("text",))
            if not body:
                r = d.get("result")
                body = r if isinstance(r, str) else json.dumps(
                    r, ensure_ascii=False)
            body = _trim_result(name, body)
            low = str(body).lower()
            st = "失败" if re.search(
                r"error|traceback|exception|failed|denied", low) else "成功"
            recs.append({
                "kind": "tool_result", "seq": seq, "body": body,
                "summary": f"{name} → {st}: {clip(first_line(body), 110)}",
                "keywords": [],
            })
    return recs


# ── 主流程 ───────────────────────────────────────────────
def main():
    ap = argparse.ArgumentParser(description='会话上下文压缩')
    ap.add_argument('--session', required=True, help='会话目录或 .zstd')
    ap.add_argument('--session-id', default=None, help='自定义会话 id')
    ap.add_argument('--out-dir', default=HERE, help='索引表输出目录')
    ap.add_argument('--embed', action='store_true', help='同时向量化（慢）')
    ap.add_argument('--dry-run', action='store_true', help='只统计不入库')
    ap.add_argument('--reasoning', action='store_true',
                    help='保留 assistant 思考片段（默认丢弃）')
    ap.add_argument('--ttl', type=int, default=RS.DEFAULT_TTL_SEC)
    a = ap.parse_args()

    t0 = time.time()
    print('=' * 66)
    print('会话上下文压缩')
    print('=' * 66)

    events, path = load_events(a.session)
    sid = a.session_id or session_id_of(events, path)
    print(f'会话文件 : {path}')
    print(f'会话 ID  : {sid}')
    print(f'事件数   : {len(events)}')

    recs = events_to_records(events, keep_reasoning=a.reasoning)
    total_units = sum(RS.u16(r['body']) for r in recs)
    by_kind = {}
    for r in recs:
        k = r['kind']
        by_kind[k] = by_kind.get(k, 0) + RS.u16(r['body'])

    print()
    print(f'待入库记录: {len(recs)} 条 / {total_units:,} 单位'
          f'（≈{int(total_units/1.8):,} token）')
    print('按类型:')
    for k, v in sorted(by_kind.items(), key=lambda x: -x[1]):
        print(f'  {k:<14} {v:>10,} 单位')

    if a.dry_run:
        print()
        print('（dry-run，未写入）')
        return 0

    # 入库（分批，避免一次性占内存）
    conn = RS.connect()
    try:
        emb = None
        if a.embed:
            print()
            print('加载向量模型…')
            sys.path.insert(0, HERE)
            from llm import local_embedder
            emb = local_embedder.Embedder()
            print('模型就绪')

        print()
        print('入库中…')
        batch = 200 if not a.embed else 16
        saved = dup = vec = 0
        for i in range(0, len(recs), batch):
            chunk = recs[i:i + batch]
            r = RS.save_records(conn, sid, chunk, ttl=a.ttl, embedder=emb)
            saved += r.get('saved', 0)
            dup += r.get('dup', 0)
            vec += r.get('vectors', 0)
            done = min(i + batch, len(recs))
            pct = done / len(recs) * 100
            print(f'\r  {done}/{len(recs)} ({pct:.0f}%) '
                  f'新增 {saved} 去重 {dup} 向量 {vec}', end='', flush=True)
        print()

        # 生成索引表
        table, n, units = RS.build_index_table(conn, sid)
        os.makedirs(a.out_dir, exist_ok=True)
        short = re.sub(r"[^0-9a-zA-Z]", "", sid)[:12]
        md_path = os.path.join(a.out_dir, f'index-{short}.md')
        with io.open(md_path, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(table)

        # 结构化
        rows = conn.execute(
            'SELECT hash,kind,seq,units,summary FROM records_v2 '
            'WHERE session_id=? ORDER BY seq', (sid,)).fetchall()
        js = {
            'sessionId': sid,
            'generatedAt': int(time.time()),
            'nRecords': len(rows),
            'totalUnits': units,
            'note': '完整原文在 rag.db；凭 hash 回取',
            'records': [
                {'hash': r[0], 'kind': r[1], 'seq': r[2],
                 'units': r[3], 'summary': r[4]} for r in rows
            ],
        }
        json_path = os.path.join(a.out_dir, f'index-{short}.json')
        with io.open(json_path, 'w', encoding='utf-8', newline='\n') as fh:
            json.dump(js, fh, ensure_ascii=False, indent=1)

        idx_units = RS.u16(table)
        elapsed = time.time() - t0

        print()
        print('=' * 66)
        print('压缩完成')
        print('=' * 66)
        print(f'记录数   : {n:,}')
        print(f'原始体积 : {units:,} 单位（≈{int(units/1.8):,} token）')
        print(f'索引体积 : {idx_units:,} 单位（≈{int(idx_units/1.8):,} token）')
        if idx_units:
            print(f'压缩比   : {units/max(idx_units,1):.1f}x')
        print(f'耗时     : {elapsed:.1f}s')
        print()
        print(f'索引表   : {md_path}')
        print(f'结构化   : {json_path}')
        print()
        print('提示：模型需要细节时，凭 hash 从 rag.db 回取原文')
    finally:
        conn.close()

    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
