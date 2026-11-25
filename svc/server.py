#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本机向量库服务 (SQLite + ONNX embedding), OpenAI vector_stores 兼容.

为什么是这套组合
================
  嵌入: Qwen3-Embedding-0.6B ONNX (CPU, 无 torch), 完全离线
  存储: SQLite WAL + float32 原始向量, 万级块量级矩阵点积足够
  协议: 与 OpenAI /v1/vector_stores 契约一致, 网关可直接对接
        (litellm pg_vector provider 走的就是这套 URL 形态)

端点
====
  GET    /health
  GET    /config                         (url|sk|model, 供内部配置源读取)
  GET    /v1/models                       (仅列出嵌入模型名)
  POST   /v1/embeddings                  (OpenAI 兼容)
  POST   /v1/vector_stores
  GET    /v1/vector_stores
  GET    /v1/vector_stores/{sid}
  DELETE /v1/vector_stores/{sid}
  POST   /v1/vector_stores/{sid}/files
  GET    /v1/vector_stores/{sid}/files
  GET    /v1/vector_stores/{sid}/files/{fid}
  GET    /v1/vector_stores/{sid}/files/{fid}/content
  DELETE /v1/vector_stores/{sid}/files/{fid}
  POST   /v1/vector_stores/{sid}/search

鉴权
====
  api_key 非空时校验 Authorization: Bearer <key>;
  为空则本机免校验 (只用于隔离内网调试).

分块
====
  先按空行切段落, 段落过长再按 chunk_size 滑动切分, overlap 重叠;
  过短段落 (小于 min_chars) 与相邻段落合并, 避免碎片化影响召回.
"""
import json
import logging
import os
import time
import uuid
from typing import Any

import numpy as np
from fastapi import Body, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel

import store as VS
from embedder_onnx import OnnxEmbedder

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("vector-store")

MODEL_DIR = os.environ.get("MODEL_DIR", "/models")
DB_PATH = os.environ.get("VS_DB", "/data/vs.db")
API_KEY = os.environ.get("VS_API_KEY", "")
MODEL_TAG = os.environ.get("MODEL_TAG", "qwen3-embedding-0.6b")
SELF_URL = os.environ.get("CONFIG_SELF_URL", "http://127.0.0.1:8000")
CHUNK_SIZE = int(os.environ.get("CHUNK_SIZE", "800"))
CHUNK_OVERLAP = int(os.environ.get("CHUNK_OVERLAP", "120"))
MIN_CHUNK_CHARS = int(os.environ.get("MIN_CHUNK_CHARS", "40"))
MAX_NUM_RESULTS = int(os.environ.get("MAX_NUM_RESULTS", "50"))

app = FastAPI(title="Local Vector Store", version="1.0.0")

log.info("加载 ONNX 模型: %s", MODEL_DIR)
EMB = OnnxEmbedder(MODEL_DIR)
DIM = EMB.dim()
log.info("模型维度: %d, KV 层: %d", DIM, len(EMB.kv_names))


# ── 鉴权 ─────────────────────────────────────────────────
def auth(authorization: str | None):
    if not API_KEY:
        return
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
    if token != API_KEY:
        raise HTTPException(status_code=401, detail="invalid api key")


# ── 分块 ─────────────────────────────────────────────────
def chunk_text(text, size=None, overlap=None):
    """段落优先 + 超长滑窗 + 短段合并."""
    size = size or CHUNK_SIZE
    overlap = overlap if overlap is not None else CHUNK_OVERLAP
    text = (text or "").strip()
    if not text:
        return []
    paras = [p.strip() for p in text.split("\n\n") if p.strip()]

    raw = []
    for p in paras:
        if len(p) <= size:
            raw.append(p)
            continue
        step = max(1, size - overlap)
        for i in range(0, len(p), step):
            piece = p[i : i + size]
            if piece.strip():
                raw.append(piece.strip())
            if i + size >= len(p):
                break

    # 短块与后一块合并，避免大量碎片
    merged = []
    for piece in raw:
        if merged and len(merged[-1]) < MIN_CHUNK_CHARS:
            merged[-1] = f"{merged[-1]}\n{piece}"
        else:
            merged.append(piece)
    return merged


# ── 向量 ─────────────────────────────────────────────────
def embed(texts):
    return EMB.embed_documents(texts)


def embed_query(q):
    return EMB.embed_query(q)


# ── 基础端点 ─────────────────────────────────────────────
@app.get("/health")
def health():
    return {
        "status": "ok",
        "model": MODEL_TAG,
        "dim": DIM,
        "db": DB_PATH,
        "chunk_size": CHUNK_SIZE,
        "auth": bool(API_KEY),
    }


@app.get("/config")
def config():
    """内部配置源: url|sk|model (按竖线分隔)."""
    return PlainTextResponse(f"{SELF_URL}|{API_KEY or 'local-embed'}|{MODEL_TAG}")


@app.get("/v1/models")
def models():
    return {
        "object": "list",
        "data": [{"id": MODEL_TAG, "object": "model", "owned_by": "local"}],
    }


class EmbeddingRequest(BaseModel):
    input: str | list[str]
    model: str | None = None


@app.post("/v1/embeddings")
def embeddings(
    req: EmbeddingRequest, authorization: str | None = Header(default=None)
):
    auth(authorization)
    texts = [req.input] if isinstance(req.input, str) else list(req.input)
    if not texts:
        raise HTTPException(400, "input 不能为空")
    vecs = embed(texts)
    data = [
        {"object": "embedding", "index": i, "embedding": v.tolist()}
        for i, v in enumerate(vecs)
    ]
    return {
        "object": "list",
        "data": data,
        "model": req.model or MODEL_TAG,
        "usage": {
            "prompt_tokens": sum(VS.est_tokens(t) for t in texts),
            "total_tokens": sum(VS.est_tokens(t) for t in texts),
        },
    }


# ── 向量库 CRUD ──────────────────────────────────────────
def _store_obj(row, status="completed"):
    return {
        "id": row["store_id"],
        "object": "vector_store",
        "name": row["name"],
        "status": status,
        "created_at": row["created_at"],
        "metadata": {"model": row["model"], "dim": row["dim"]},
        "file_counts": {
            "in_progress": 0,
            "completed": row.get("files", 0),
            "failed": 0,
            "cancelled": 0,
            "total": row.get("files", 0),
        },
    }


@app.post("/v1/vector_stores")
def create_store(
    payload: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
):
    auth(authorization)
    sid = payload.get("id") or payload.get("name") or f"vs_{uuid.uuid4().hex[:16]}"
    name = payload.get("name") or sid
    conn = VS.connect(DB_PATH)
    try:
        created = VS.ensure_store(conn, sid, name=name, model=MODEL_TAG, dim=DIM)
        row = VS.get_store(conn, sid)
        return JSONResponse(
            status_code=200 if created else 200, content=_store_obj(row)
        )
    finally:
        conn.close()


@app.get("/v1/vector_stores")
def list_stores(authorization: str | None = Header(default=None)):
    auth(authorization)
    conn = VS.connect(DB_PATH)
    try:
        items = VS.list_stores(conn)
        return {
            "object": "list",
            "data": [_store_obj(s) for s in items],
            "has_more": False,
        }
    finally:
        conn.close()


@app.get("/v1/vector_stores/{sid}")
def get_store(sid: str, authorization: str | None = Header(default=None)):
    auth(authorization)
    conn = VS.connect(DB_PATH)
    try:
        row = VS.get_store(conn, sid)
        if not row:
            raise HTTPException(404, f"vector store {sid} not found")
        row["files"] = len(VS.list_files(conn, sid))
        return _store_obj(row)
    finally:
        conn.close()


@app.delete("/v1/vector_stores/{sid}")
def delete_store(sid: str, authorization: str | None = Header(default=None)):
    auth(authorization)
    conn = VS.connect(DB_PATH)
    try:
        if not VS.get_store(conn, sid):
            raise HTTPException(404, f"vector store {sid} not found")
        VS.delete_store(conn, sid)
        return {"id": sid, "object": "vector_store.deleted", "deleted": True}
    finally:
        conn.close()


# ── 文件 ─────────────────────────────────────────────────
@app.post("/v1/files")
async def upload_file_blob(
    request: Request, authorization: str | None = Header(default=None)
):
    """OpenAI 两段式第一步: 上传原始文件, 返回 file id.

    网关 (litellm openai provider) 的 vector store 文件流程是
    先 POST /v1/files 拿 id, 再 POST /vector_stores/{sid}/files {"file_id": id}.
    """
    auth(authorization)
    ctype = (request.headers.get("content-type") or "").lower()
    filename, content = "upload.txt", ""

    if "multipart/form-data" in ctype:
        form = await request.form()
        up = form.get("file")
        if up is None:
            raise HTTPException(400, "缺少 file 字段")
        raw = await up.read()
        filename = getattr(up, "filename", None) or "upload.txt"
        content = raw.decode("utf-8", "replace")
    else:
        body = await request.json()
        content = body.get("content") or ""
        filename = body.get("filename") or "upload.txt"

    if not content.strip():
        raise HTTPException(400, "内容为空")

    fid = uuid.uuid4().hex
    conn = VS.connect(DB_PATH)
    try:
        VS.save_blob(conn, fid, filename, content)
        return {
            "id": fid,
            "object": "file",
            "bytes": len(content.encode("utf-8")),
            "created_at": int(time.time()),
            "filename": filename,
            "purpose": "assistants",
            "status": "processed",
        }
    finally:
        conn.close()


def _file_obj(row):
    return {
        "id": row["file_id"],
        "object": "vector_store.file",
        "vector_store_id": None,
        "status": row["status"],
        "created_at": row["created_at"],
        "usage_bytes": row["bytes"],
        "chunk_count": row["chunks"],
    }


@app.post("/v1/vector_stores/{sid}/files")
async def upload_file(
    sid: str,
    request: Request,
    authorization: str | None = Header(default=None),
):
    """attach 文件到向量库. 支持三种入参:

    ① application/json {"file_id"} + 已通过 POST /v1/files 上传的 blob
       —— 网关 (litellm openai provider) 走的就是这条两段式
    ② application/json {"filename","content",["file_id"]}  直接带正文
    ③ multipart/form-data file=<上传文件>
    """
    auth(authorization)
    ctype = (request.headers.get("content-type") or "").lower()
    filename, content, fid = "", "", uuid.uuid4().hex

    if "multipart/form-data" in ctype:
        form = await request.form()
        up = form.get("file")
        if up is None:
            raise HTTPException(400, "缺少 file 字段")
        raw = await up.read()
        filename = getattr(up, "filename", None) or "upload.txt"
        content = raw.decode("utf-8", "replace")
        if form.get("file_id"):
            fid = str(form.get("file_id"))
    else:
        body = await request.json()
        content = body.get("content") or ""
        filename = body.get("filename") or "upload.txt"
        if body.get("file_id"):
            fid = str(body["file_id"])

    conn0 = VS.connect(DB_PATH)
    try:
        # 两段式: 只有 file_id, 正文在 vs_blob 里
        if not content.strip() and fid:
            blob = VS.get_blob(conn0, fid)
            if blob is None:
                raise HTTPException(
                    400, f"file_id {fid} 无对应已上传文件, 请先 POST /v1/files"
                )
            content = blob["content"]
            filename = blob["filename"] or filename
    finally:
        conn0.close()

    if not content.strip():
        raise HTTPException(400, "内容为空")

    chunks = chunk_text(content)
    if not chunks:
        raise HTTPException(400, "分块结果为空")
    vecs = embed(chunks)

    conn = VS.connect(DB_PATH)
    try:
        VS.ensure_store(conn, sid, name=sid, model=MODEL_TAG, dim=DIM)
        VS.save_file(
            conn, sid, fid, filename, len(content.encode("utf-8")), chunks, vecs
        )
        row = VS.get_file(conn, sid, fid)
        obj = _file_obj(row)
        obj["vector_store_id"] = sid
        return obj
    finally:
        conn.close()


@app.get("/v1/vector_stores/{sid}/files")
def list_files(sid: str, authorization: str | None = Header(default=None)):
    auth(authorization)
    conn = VS.connect(DB_PATH)
    try:
        rows = VS.list_files(conn, sid)
        out = []
        for r in rows:
            o = _file_obj(r)
            o["vector_store_id"] = sid
            out.append(o)
        return {"object": "list", "data": out, "has_more": False}
    finally:
        conn.close()


@app.get("/v1/vector_stores/{sid}/files/{fid}")
def get_file(sid: str, fid: str, authorization: str | None = Header(default=None)):
    auth(authorization)
    conn = VS.connect(DB_PATH)
    try:
        row = VS.get_file(conn, sid, fid)
        if not row:
            raise HTTPException(404, f"file {fid} not found")
        o = _file_obj(row)
        o["vector_store_id"] = sid
        return o
    finally:
        conn.close()


@app.get("/v1/vector_stores/{sid}/files/{fid}/content")
def file_content(
    sid: str, fid: str, authorization: str | None = Header(default=None)
):
    """文件内容. 契约按 OpenAI: JSON {"file_id","data":[{"type","text"}]}.

    不能返回纯文本 —— litellm 网关会按 JSON 解析本端点响应,
    纯文本会触发 "Expecting value: line 1 column 1" 500.
    """
    auth(authorization)
    conn = VS.connect(DB_PATH)
    try:
        if not VS.get_file(conn, sid, fid):
            raise HTTPException(404, f"file {fid} not found")
        text = VS.file_content(conn, sid, fid)
        return {
            "file_id": fid,
            "object": "vector_store.file_content.page",
            "data": [{"type": "text", "text": text}],
            "has_more": False,
        }
    finally:
        conn.close()


@app.delete("/v1/vector_stores/{sid}/files/{fid}")
def delete_file(
    sid: str, fid: str, authorization: str | None = Header(default=None)
):
    auth(authorization)
    conn = VS.connect(DB_PATH)
    try:
        ok = VS.delete_file(conn, sid, fid)
        if not ok:
            raise HTTPException(404, f"file {fid} not found")
        return {"id": fid, "object": "vector_store.file.deleted", "deleted": True}
    finally:
        conn.close()


# ── 检索 ─────────────────────────────────────────────────
@app.post("/v1/vector_stores/{sid}/search")
def search(
    sid: str,
    payload: dict[str, Any] = Body(default_factory=dict),
    authorization: str | None = Header(default=None),
):
    """向量召回.

    query 支持单串或字符串数组; 数组按顺序逐条检索后合并排序.
    filters 支持 {"file_id": "..."} 与 {"filename": "..."} 简单等值过滤.
    """
    auth(authorization)

    q_raw = payload.get("query")
    queries = [q_raw] if isinstance(q_raw, str) else list(q_raw or [])
    queries = [q for q in queries if str(q).strip()]
    if not queries:
        raise HTTPException(400, "query 不能为空")

    top_k = int(payload.get("max_num_results") or 10)
    top_k = max(1, min(top_k, MAX_NUM_RESULTS))
    filters = payload.get("filters") or {}

    conn = VS.connect(DB_PATH)
    try:
        if not VS.get_store(conn, sid):
            raise HTTPException(404, f"vector store {sid} not found")
        meta, matrix = VS.load_matrix(conn, sid)
        if matrix is None:
            return {
                "object": "vector_store.search_results.page",
                "search_query": queries[0],
                "data": [],
                "has_more": False,
                "note": "该库暂无向量",
            }

        keep = np.ones(len(meta), dtype=bool)
        if isinstance(filters, dict):
            for key in ("file_id", "filename"):
                want = filters.get(key)
                if want:
                    keep &= np.array([m[key] == want for m in meta])

        qvecs = [embed_query(q) for q in queries]

        scored = {}
        for qi, qv in enumerate(qvecs):
            sims = matrix @ qv.astype(np.float32)
            order = np.argsort(-sims)
            rank = 0
            for idx in order:
                if not keep[idx]:
                    continue
                cid = meta[idx]["chunk_id"]
                entry = scored.setdefault(
                    cid, {"best": float(sims[idx]), "ranks": {}}
                )
                entry["best"] = max(entry["best"], float(sims[idx]))
                entry["ranks"][qi] = rank
                rank += 1

        # 多 query 用 RRF 融合 (k=60, 与内部检索层一致)
        K = 60
        fused = []
        for cid, e in scored.items():
            s = e["best"]
            if len(qvecs) > 1:
                s = sum(1.0 / (K + r + 1) for r in e["ranks"].values())
            fused.append((cid, s))
        fused.sort(key=lambda x: -x[1])

        byid = {m["chunk_id"]: m for m in meta}
        data = []
        for cid, score in fused[:top_k]:
            m = byid[cid]
            data.append(
                {
                    "file_id": m["file_id"],
                    "filename": m["filename"],
                    "score": round(float(score), 6),
                    "content": [{"type": "text", "text": m["text"]}],
                    "attributes": {
                        "chunk_id": cid,
                        "ordinal": m["ordinal"],
                    },
                }
            )

        return {
            "object": "vector_store.search_results.page",
            "search_query": queries[0],
            "data": data,
            "has_more": False,
            "scan": {
                "chunks": len(meta),
                "filtered": int(keep.sum()),
                "queries": len(queries),
            },
        }
    finally:
        conn.close()


@app.get("/v1/stats")
def stats(authorization: str | None = Header(default=None)):
    auth(authorization)
    conn = VS.connect(DB_PATH)
    try:
        return {"db": DB_PATH, "tables": VS.stats(conn), "stores": VS.list_stores(conn)}
    finally:
        conn.close()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "8000")),
        log_level="info",
    )
