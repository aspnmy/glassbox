#!/usr/bin/env python3
"""本机向量库服务端到端验收 (容器内/宿主均可)."""
import json
import sys
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18088"
KEY = sys.argv[2] if len(sys.argv) > 2 else "sk-local-vs-2026"

DOC = """网关向量库对接测试文档

第一条 内网镜像仓库
生产镜像统一推送到 10.168.3.123:30002 的 aspnmy 命名空间, 基础镜像前缀 base_ 表示 slim 基座,
act_runner_ 表示编译镜像. 推送前必须先查 registry 是否已有同名 tag, 避免重复上传。

第二条 推理引擎参数
llama.cpp 的 -np 与 -npl 同源, 都映射到 n_seq_max. 生产环境 PARALLEL=9 时聚合吞吐约 3.2 倍,
单个 slot 的上下文长度等于总 KV 池除以并行数, 因此调并发会直接压低单会话可用上下文。

第三条 网关防护规则
litellm guardrail 名称禁止使用中文, 因为该值会写入 x-litellm-applied-guardrails 响应头,
latin-1 编码遇到 CJK 字符会抛异常导致全站 500. 全局规范挂在 guardrails 的 default_on 上。

第四条 冷备份策略
外置 SSD 冷备盘挂载在 /mnt/cold-backup-01, 每日 01:00 增量同步到 165 NAS, 只增不删。
模型目录 /model 每日 03:00 同步, 同样只增不删, 避免误删造成不可恢复的损失。
"""


def call(method, path, body=None, key=KEY, raw=False):
    url = BASE + path
    data = None
    headers = {}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (txt if raw else json.loads(txt))
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def main():
    ok = fail = 0

    def check(name, cond, detail=""):
        nonlocal ok, fail
        if cond:
            ok += 1
            print(f"  ✅ {name}{(' — ' + detail) if detail else ''}")
        else:
            fail += 1
            print(f"  ❌ {name}{(' — ' + str(detail)[:200]) if detail else ''}")

    print("=" * 70)
    print(f"本机向量库端到端验收  BASE={BASE}")
    print("=" * 70)

    # 1 健康
    s, r = call("GET", "/health", key=None)
    check("健康检查", s == 200 and r.get("dim") == 1024, f"dim={r.get('dim') if s == 200 else r}")

    # 2 鉴权
    s, r = call("GET", "/v1/vector_stores", key="wrong-key")
    check("错误 key 被拒 (401)", s == 401, f"status={s}")
    s, r = call("GET", "/v1/vector_stores")
    check("正确 key 通过", s == 200, f"status={s}")

    # 3 embeddings 维度与归一化
    s, r = call("POST", "/v1/embeddings", {"input": ["测试文本", "第二段"]})
    okdim = s == 200 and len(r["data"]) == 2 and len(r["data"][0]["embedding"]) == 1024
    check("embeddings 返回 1024 维 ×2", okdim, f"status={s}")
    if okdim:
        import math
        v = r["data"][0]["embedding"]
        norm = math.sqrt(sum(x * x for x in v))
        check("向量已 L2 归一化", abs(norm - 1.0) < 1e-3, f"norm={norm:.6f}")

    # 4 建库
    s, r = call("POST", "/v1/vector_stores", {"name": "acceptance-store"})
    sid = r.get("id") if isinstance(r, dict) else None
    check("创建向量库", s == 200 and bool(sid), f"id={sid}")

    # 5 上传文件
    s, r = call(
        "POST",
        f"/v1/vector_stores/{sid}/files",
        {"filename": "gateway-vs-test.txt", "content": DOC},
    )
    fid = r.get("id") if isinstance(r, dict) else None
    nchunk = r.get("chunk_count") if isinstance(r, dict) else 0
    check("上传并分块入向量", s == 200 and bool(fid) and nchunk >= 2, f"file={fid} chunks={nchunk}")

    # 6 文件列表
    s, r = call("GET", f"/v1/vector_stores/{sid}/files")
    check("文件列表包含新文件", s == 200 and any(f["id"] == fid for f in r["data"]), f"n={len(r.get('data') or [])}")

    # 7 向量召回正确性 —— 四类语义查询
    cases = [
        ("镜像推送到哪个仓库", "第一条", "10.168.3.123:30002"),
        ("llama.cpp 并行数怎么影响上下文", "第二条", "n_seq_max"),
        ("guardrail 名字能用中文吗", "第三条", "x-litellm-applied-guardrails"),
        ("冷备盘每天几点同步", "第四条", "/mnt/cold-backup-01"),
    ]
    print("\n  ── 向量召回正确性 ──")
    for q, expect_sec, expect_kw in cases:
        s, r = call(
            "POST", f"/v1/vector_stores/{sid}/search", {"query": q, "max_num_results": 3}
        )
        if s != 200 or not r.get("data"):
            check(f"召回 «{q}»", False, f"status={s} {str(r)[:120]}")
            continue
        top = r["data"][0]
        text = top["content"][0]["text"]
        hit = expect_sec in "".join(
            d["content"][0]["text"] for d in r["data"]
        ) and expect_kw in "".join(d["content"][0]["text"] for d in r["data"])
        check(
            f"召回 «{q}» 命中{expect_sec}",
            hit,
            f"top_score={top['score']} kw={expect_kw}",
        )

    # 8 过滤
    s, r = call(
        "POST",
        f"/v1/vector_stores/{sid}/search",
        {"query": "镜像", "max_num_results": 5, "filters": {"file_id": fid}},
    )
    check("filters 按 file_id 过滤", s == 200 and all(d["file_id"] == fid for d in r["data"]), f"n={len(r.get('data') or [])}")

    # 9 语义排序（正相关 vs 无关）
    s, r = call("POST", "/v1/vector_stores/" + sid + "/search", {"query": "镜像仓库推送", "max_num_results": 4})
    if s == 200 and r["data"]:
        scores = [d["score"] for d in r["data"]]
        check("检索结果按分降序", scores == sorted(scores, reverse=True), f"{scores[:3]}")

    # 10 原文回取（OpenAI 契约: JSON data[].text）
    s, r = call("GET", f"/v1/vector_stores/{sid}/files/{fid}/content")
    body = "".join(d.get("text") or "" for d in (r.get("data") or [])) if isinstance(r, dict) else ""
    check(
        "按 file 回取原文完整",
        s == 200 and "10.168.3.123:30002" in body and "/mnt/cold-backup-01" in body,
        f"status={s} len={len(body)}",
    )

    # 11 重启持久化（由外层脚本验证，这里只查库存在）
    s, r = call("GET", f"/v1/vector_stores/{sid}")
    check("库可回读", s == 200 and r["id"] == sid, f"status={s}")

    # 12 清理
    s, r = call("DELETE", f"/v1/vector_stores/{sid}/files/{fid}")
    check("删除文件", s == 200 and r.get("deleted"), f"status={s}")
    s, r = call("DELETE", f"/v1/vector_stores/{sid}")
    check("删除向量库", s == 200 and r.get("deleted"), f"status={s}")

    print()
    print("=" * 70)
    print(f"结果: {ok} 通过 / {ok + fail} 总计")
    print("=" * 70)
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
