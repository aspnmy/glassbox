#!/usr/bin/env python3
"""网关 <-> 本机向量库 对接验收 (v2, 两通道对照).

通道 A  pg_vector: 网关注册 api_base=http://10.168.3.123:18088
         -> 网关请求 {api_base}/v1/vector_stores/... ; 仅 search 可用
通道 B  openai:    网关注册 api_base=http://10.168.3.123:18088/v1
         -> 网关请求 {api_base}/vector_stores/... ; search + files 全可用
         文件需先直传到本机 /v1/files 取 file_id (litellm 只转发 file_id,
         且网关自身 /v1/files 需要 config.yaml 里的 files_settings, 未配置)

用法:
  python test_gateway_v2.py <gateway> <master_key> <local_base> <local_key>
"""
import json
import sys
import urllib.error
import urllib.request

GW = sys.argv[1] if len(sys.argv) > 1 else "http://10.168.3.123:31400"
MK = sys.argv[2] if len(sys.argv) > 2 else ""
LB = sys.argv[3] if len(sys.argv) > 3 else "http://10.168.3.123:18088"
LK = sys.argv[4] if len(sys.argv) > 4 else ""

DOC = """容器镜像与推理引擎运维要点

第一节 镜像仓库
生产镜像统一推送到 10.168.3.123:30002 的 aspnmy 命名空间。基础镜像前缀 base_ 表示 slim 基座，
act_runner_ 前缀表示编译镜像。推送前必须先查 registry 是否已有同名 tag。

第二节 推理并发
llama.cpp 的 -np 与 -npl 同源，都映射到 n_seq_max。生产环境 PARALLEL=9 时聚合吞吐约 3.2 倍，
单 slot 上下文长度等于总 KV 池除以并行数，因此调高并发会直接压低单会话可用上下文。

第三节 网关防护
litellm guardrail 名称禁止使用中文，该值会写入 x-litellm-applied-guardrails 响应头，
latin-1 编码遇到 CJK 字符抛异常导致全站 500。全局规范挂在 guardrails 的 default_on。

第四节 冷备同步
外置 SSD 冷备盘挂载在 /mnt/cold-backup-01，每日 01:00 增量同步到 NAS，只增不删。
模型目录 /model 每日 03:00 同步，同样只增不删，避免误删造成不可恢复损失。
"""

CASES = [
    ("镜像推送到哪个仓库", "10.168.3.123:30002"),
    ("并发数怎么影响上下文长度", "n_seq_max"),
    ("guardrail 名称能用中文吗", "x-litellm-applied-guardrails"),
    ("冷备盘每天几点同步", "/mnt/cold-backup-01"),
]

OK = FAIL = 0


def check(name, cond, detail=""):
    global OK, FAIL
    if cond:
        OK += 1
        print(f"  ✅ {name}{(' — ' + str(detail)) if detail else ''}")
    else:
        FAIL += 1
        print(f"  ❌ {name}{(' — ' + str(detail)[:300]) if detail else ''}")


def call(base, method, path, body=None, key="", raw=False, timeout=180, form=None):
    url = base + path
    headers = {}
    data = None
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if form is not None:
        boundary = "----vsboundary123"
        parts = []
        for name, (fn, content) in form.items():
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; '
                f'name="{name}"; filename="{fn}"\r\n'
                f"Content-Type: text/plain\r\n\r\n{content}\r\n"
            )
        payload = "".join(parts) + f"--{boundary}--\r\n"
        data = payload.encode()
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
    elif body is not None:
        data = json.dumps(body, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read().decode("utf-8", "replace")
            return r.status, (txt if raw else json.loads(txt))
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except Exception as e:  # noqa: BLE001
        return 0, f"{type(e).__name__}: {e}"


def recall_via_gateway(vs, label):
    """经网关做四类语义召回."""
    print(f"\n  ── {label}: 经网关向量召回 ──")
    for q, kw in CASES:
        s, r = call(GW, "POST", f"/v1/vector_stores/{vs}/search", {"query": q}, MK)
        if s != 200 or not isinstance(r, dict):
            check(f"召回 «{q}»", False, f"status={s} {str(r)[:120]}")
            continue
        data = r.get("data") or []
        texts = "".join(
            (d.get("content") or [{}])[0].get("text", "") for d in data
        )
        top = data[0] if data else {}
        check(
            f"召回 «{q}»",
            kw in texts,
            f"top_score={top.get('score')} kw={kw} n={len(data)}",
        )


def main():
    if not (MK and LK):
        print("用法: test_gateway_v2.py <gateway> <master_key> <local_base> <local_key>")
        return 2

    print("=" * 74)
    print(f"网关 <-> 本机向量库 对接验收")
    print(f"  网关     {GW}")
    print(f"  本机服务 {LB}")
    print("=" * 74)

    # ── 本机服务基础 ──
    print("\n[本机服务]")
    s, r = call(LB, "GET", "/health", key="")
    check("健康 + 维度 1024", s == 200 and r.get("dim") == 1024, f"dim={r.get('dim')}")

    # ── 通道 A: pg_vector ──
    vs_a = "pgvector-test"
    print(f"\n[通道 A · pg_vector] 库={vs_a}")
    call(LB, "POST", "/v1/vector_stores", {"name": vs_a}, LK)
    s, r = call(
        GW,
        "POST",
        "/vector_store/new",
        {
            "vector_store_id": vs_a,
            "custom_llm_provider": "pg_vector",
            "vector_store_name": "本机SQLite-ONNX(pgvector通道)",
            "litellm_params": {"api_base": LB, "api_key": LK},
        },
        MK,
    )
    check("网关注册 pg_vector 库", s == 200, f"status={s}")

    # 直传四段文档
    s, r = call(
        LB,
        "POST",
        f"/v1/vector_stores/{vs_a}/files",
        {"filename": "pgvector-doc.txt", "content": DOC},
        LK,
    )
    check("直传文档入向量", s == 200 and r.get("chunk_count", 0) >= 4, f"chunks={r.get('chunk_count') if isinstance(r, dict) else r}")

    s, r = call(GW, "GET", "/vector_store/list", None, MK)
    check(
        "UI /vector_store/list 可见本机库",
        s == 200 and any(d.get("vector_store_id") == vs_a for d in (r.get("data") or [])),
        f"status={s}",
    )
    s, r = call(GW, "POST", "/vector_store/info", {"vector_store_id": vs_a}, MK)
    check("UI /vector_store/info 详情正常", s == 200, f"status={s}")
    recall_via_gateway(vs_a, "pg_vector")

    # 上游限制取证
    s, r = call(
        GW,
        "POST",
        f"/v1/vector_stores/{vs_a}/files",
        {"file_id": "x", "filename": "x.txt", "content": "x"},
        MK,
    )
    check(
        "pg_vector 文件接口不支持（上游限制，已知）",
        s == 500 and "not supported for pg_vector" in str(r),
        f"status={s}",
    )

    # ── 通道 B: openai ──
    vs_b = "openai-test"
    print(f"\n[通道 B · openai] 库={vs_b}")
    call(LB, "POST", "/v1/vector_stores", {"name": vs_b}, LK)
    s, r = call(
        GW,
        "POST",
        "/vector_store/new",
        {
            "vector_store_id": vs_b,
            "custom_llm_provider": "openai",
            "vector_store_name": "本机SQLite-ONNX(openai通道)",
            "litellm_params": {"api_base": f"{LB}/v1", "api_key": LK},
        },
        MK,
    )
    check("网关注册 openai 库", s == 200, f"status={s}")

    # 两段式: 本机 /v1/files -> 网关 attach
    s, r = call(
        LB, "POST", "/v1/files",
        {"filename": "openai-doc.txt", "content": DOC}, LK,
    )
    fid = r.get("id") if isinstance(r, dict) else None
    check("本机 /v1/files 取得 file_id", s == 200 and bool(fid), f"id={fid}")

    s, r = call(
        GW, "POST", f"/v1/vector_stores/{vs_b}/files", {"file_id": fid}, MK
    )
    check(
        "经网关 attach 文件（落向量）",
        s == 200 and (isinstance(r, dict) and r.get("chunk_count", 0) >= 4),
        f"status={s} chunks={r.get('chunk_count') if isinstance(r, dict) else str(r)[:100]}",
    )

    s, r = call(GW, "GET", f"/v1/vector_stores/{vs_b}/files", None, MK)
    check(
        "经网关列文件",
        s == 200 and any(f.get("id") == fid for f in (r.get("data") or [])),
        f"status={s} n={len(r.get('data') or []) if isinstance(r, dict) else '?'}",
    )
    s, r = call(GW, "GET", f"/v1/vector_stores/{vs_b}/files/{fid}", None, MK)
    check("经网关取单文件信息", s == 200 and (r.get("id") == fid), f"status={s}")
    s, r = call(
        GW, "GET", f"/v1/vector_stores/{vs_b}/files/{fid}/content", None, MK
    )
    check(
        "经网关回取原文",
        s == 200
        and isinstance(r, dict)
        and any("10.168.3.123:30002" in (d.get("text") or "") for d in (r.get("data") or [])),
        f"status={s} {str(r)[:120]}",
    )

    recall_via_gateway(vs_b, "openai")

    # 响应契约
    s, r = call(GW, "POST", f"/v1/vector_stores/{vs_b}/search", {"query": "镜像仓库"}, MK)
    ui_ok = (
        s == 200
        and r.get("object") == "vector_store.search_results.page"
        and isinstance(r.get("data"), list)
        and all(
            isinstance(d.get("score"), (int, float))
            and isinstance(d.get("content"), list)
            and d["content"]
            and "text" in d["content"][0]
            for d in r["data"][:3]
        )
    )
    check("search 响应契约符合 UI 渲染", ui_ok, f"object={r.get('object') if isinstance(r, dict) else '?'}")

    # 分数单调
    s, r = call(GW, "POST", f"/v1/vector_stores/{vs_b}/search", {"query": "并发 上下文", "max_num_results": 4}, MK)
    if s == 200 and r.get("data"):
        sc = [d["score"] for d in r["data"]]
        check("检索结果按分降序", sc == sorted(sc, reverse=True), f"{sc}")

    # 清理
    print("\n[清理]")
    s, r = call(GW, "DELETE", f"/v1/vector_stores/{vs_b}/files/{fid}", None, MK)
    check("经网关删文件", s == 200, f"status={s}")
    for vs in (vs_a, vs_b):
        call(GW, "POST", "/vector_store/delete", {"vector_store_id": vs}, MK)
        call(LB, "DELETE", f"/v1/vector_stores/{vs}", None, LK)
    s, r = call(GW, "GET", "/vector_store/list", None, MK)
    gone = not any(
        d.get("vector_store_id") in (vs_a, vs_b) for d in (r.get("data") or [])
    )
    check("测试库已从网关清除", s == 200 and gone, f"status={s}")

    print()
    print("=" * 74)
    print(f"结果: {OK} 通过 / {OK + FAIL} 总计")
    print("=" * 74)
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
