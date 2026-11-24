#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""SQLite 向量库存储层.

表结构
======
  vs_store    向量库 (对应网关一个 vector_store)
  vs_file     文件 (对应网关 vector store 内的一个 file)
  vs_chunk    分块 + 原文 (检索输出单位)
  vs_vector   块向量 (float32 原始字节, 与 vs_chunk 一对一)
  vs_meta     键值元信息 (模型名/维度/版本)

设计取舍
========
  - 向量直接存 numpy float32 原始字节, 不引入 sqlite-vec/faiss,
    在几千到几万块量级用矩阵点积足夠快且零外部依赖.
  - WAL 模式 + busy_timeout, 读写不互斥.
  - 分块按段落 + 滑动窗口, 保留 ordinal 便于还原原文顺序.
"""
import os
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS vs_store (
  store_id   TEXT PRIMARY KEY,
  name       TEXT,
  model      TEXT,
  dim        INTEGER NOT NULL,
  created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS vs_file (
  file_id     TEXT PRIMARY KEY,
  store_id    TEXT NOT NULL,
  filename    TEXT,
  bytes       INTEGER DEFAULT 0,
  n_chunks    INTEGER DEFAULT 0,
  status      TEXT DEFAULT 'completed',
  created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vs_file_store ON vs_file(store_id);

CREATE TABLE IF NOT EXISTS vs_chunk (
  store_id    TEXT NOT NULL,
  chunk_id    TEXT PRIMARY KEY,
  file_id     TEXT NOT NULL,
  filename    TEXT,
  ordinal     INTEGER NOT NULL,
  text        TEXT NOT NULL,
  tokens_est  INTEGER DEFAULT 0,
  created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vs_chunk_store ON vs_chunk(store_id);
CREATE INDEX IF NOT EXISTS idx_vs_chunk_file ON vs_chunk(file_id);

CREATE TABLE IF NOT EXISTS vs_vector (
  chunk_id    TEXT PRIMARY KEY,
  store_id    TEXT NOT NULL,
  dim         INTEGER NOT NULL,
  vec         BLOB NOT NULL,
  created_at  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_vs_vec_store ON vs_vector(store_id);

-- 原始文件 (OpenAI 两段式: 先 /v1/files 上传, 再 attach 到 vector store)
CREATE TABLE IF NOT EXISTS vs_blob (
  id          TEXT PRIMARY KEY,
  filename    TEXT,
  bytes       INTEGER DEFAULT 0,
  content     TEXT NOT NULL,
  created_at  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS vs_meta (
  key    TEXT PRIMARY KEY,
  value  TEXT
);
"""

_INITED = set()


def connect(path):
    """打开连接并按需建表 (每库每进程只初始化一次)."""
    p = os.path.abspath(path)
    d = os.path.dirname(p)
    if d:
        os.makedirs(d, exist_ok=True)
    conn = sqlite3.connect(p, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=60000")
    if p not in _INITED:
        conn.executescript(SCHEMA)
        conn.commit()
        _INITED.add(p)
    return conn


def est_tokens(s):
    """粗估 token: 中文按字, 其他按 3.5 字符/token."""
    if not s:
        return 0
    cn = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    return int(cn + (len(s) - cn) / 3.5)


def ensure_store(conn, store_id, name="", model="", dim=0):
    """确保库存在; 已存在则按需补 model/dim."""
    row = conn.execute(
        "SELECT dim, model FROM vs_store WHERE store_id=?", (store_id,)
    ).fetchone()
    if row:
        if dim and row[0] != dim:
            conn.execute(
                "UPDATE vs_store SET dim=?, model=? WHERE store_id=?",
                (dim, model or row[1], store_id),
            )
            conn.commit()
        return False
    conn.execute(
        "INSERT INTO vs_store(store_id,name,model,dim,created_at) VALUES(?,?,?,?,?)",
        (store_id, name, model, dim or 0, int(time.time())),
    )
    conn.commit()
    return True


def get_store(conn, store_id):
    row = conn.execute(
        "SELECT store_id,name,model,dim,created_at FROM vs_store WHERE store_id=?",
        (store_id,),
    ).fetchone()
    if not row:
        return None
    return {
        "store_id": row[0],
        "name": row[1] or "",
        "model": row[2] or "",
        "dim": row[3],
        "created_at": row[4],
    }


def list_stores(conn):
    rows = conn.execute(
        "SELECT s.store_id,s.name,s.model,s.dim,s.created_at,"
        "(SELECT COUNT(*) FROM vs_file f WHERE f.store_id=s.store_id),"
        "(SELECT COUNT(*) FROM vs_chunk c WHERE c.store_id=s.store_id) "
        "FROM vs_store s ORDER BY s.created_at DESC"
    ).fetchall()
    return [
        {
            "store_id": r[0],
            "name": r[1] or "",
            "model": r[2] or "",
            "dim": r[3],
            "created_at": r[4],
            "files": r[5],
            "chunks": r[6],
        }
        for r in rows
    ]


def delete_store(conn, store_id):
    for t in ("vs_vector", "vs_chunk", "vs_file", "vs_store"):
        conn.execute(f"DELETE FROM {t} WHERE store_id=?", (store_id,))
    conn.commit()


def save_file(conn, store_id, file_id, filename, nbytes, chunks, vectors):
    """写入文件与其分块向量 (同一事务)."""
    import numpy as np

    now = int(time.time())
    conn.execute(
        "INSERT OR REPLACE INTO vs_file"
        "(file_id,store_id,filename,bytes,n_chunks,status,created_at) "
        "VALUES(?,?,?,?,?,'completed',?)",
        (file_id, store_id, filename, nbytes, len(chunks), now),
    )
    for i, text in enumerate(chunks):
        cid = f"{file_id}-{i:05d}"
        conn.execute(
            "INSERT OR REPLACE INTO vs_chunk"
            "(store_id,chunk_id,file_id,filename,ordinal,text,tokens_est,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (store_id, cid, file_id, filename, i, text, est_tokens(text), now),
        )
        arr = np.asarray(vectors[i], dtype=np.float32)
        conn.execute(
            "INSERT OR REPLACE INTO vs_vector"
            "(chunk_id,store_id,dim,vec,created_at) VALUES(?,?,?,?,?)",
            (cid, store_id, int(arr.shape[0]), arr.tobytes(), now),
        )
    conn.commit()
    return len(chunks)


def list_files(conn, store_id):
    rows = conn.execute(
        "SELECT file_id,filename,bytes,n_chunks,status,created_at "
        "FROM vs_file WHERE store_id=? ORDER BY created_at DESC",
        (store_id,),
    ).fetchall()
    return [
        {
            "file_id": r[0],
            "filename": r[1] or "",
            "bytes": r[2],
            "chunks": r[3],
            "status": r[4],
            "created_at": r[5],
        }
        for r in rows
    ]


def get_file(conn, store_id, file_id):
    row = conn.execute(
        "SELECT file_id,filename,bytes,n_chunks,status,created_at "
        "FROM vs_file WHERE store_id=? AND file_id=?",
        (store_id, file_id),
    ).fetchone()
    if not row:
        return None
    return {
        "file_id": row[0],
        "filename": row[1] or "",
        "bytes": row[2],
        "chunks": row[3],
        "status": row[4],
        "created_at": row[5],
    }


def delete_file(conn, store_id, file_id):
    conn.execute(
        "DELETE FROM vs_vector WHERE chunk_id IN "
        "(SELECT chunk_id FROM vs_chunk WHERE store_id=? AND file_id=?)",
        (store_id, file_id),
    )
    conn.execute(
        "DELETE FROM vs_chunk WHERE store_id=? AND file_id=?", (store_id, file_id)
    )
    cur = conn.execute(
        "DELETE FROM vs_file WHERE store_id=? AND file_id=?", (store_id, file_id)
    )
    conn.commit()
    return cur.rowcount > 0


def file_content(conn, store_id, file_id):
    """按 ordinal 还原文件原文."""
    rows = conn.execute(
        "SELECT text FROM vs_chunk WHERE store_id=? AND file_id=? ORDER BY ordinal",
        (store_id, file_id),
    ).fetchall()
    return "\n".join(r[0] for r in rows)


def load_matrix(conn, store_id):
    """载入该库全部向量. 返回 (chunk_rows, matrix).

    chunk_rows 与 matrix 行一一对应; 维度不一致的行跳过.
    """
    import numpy as np

    rows = conn.execute(
        "SELECT c.chunk_id,c.file_id,c.filename,c.ordinal,c.text,v.dim,v.vec "
        "FROM vs_chunk c JOIN vs_vector v ON v.chunk_id=c.chunk_id "
        "WHERE c.store_id=? ORDER BY c.ordinal",
        (store_id,),
    ).fetchall()
    if not rows:
        return [], None
    dim = rows[0][5]
    meta, mats = [], []
    for r in rows:
        if r[5] != dim:
            continue
        meta.append(
            {
                "chunk_id": r[0],
                "file_id": r[1],
                "filename": r[2] or "",
                "ordinal": r[3],
                "text": r[4],
            }
        )
        mats.append(np.frombuffer(r[6], dtype=np.float32))
    if not mats:
        return [], None
    return meta, np.vstack(mats)


def save_blob(conn, blob_id, filename, content):
    """保存原始文件 (供两段式 attach 使用)."""
    data = content.encode("utf-8") if isinstance(content, str) else content
    conn.execute(
        "INSERT OR REPLACE INTO vs_blob(id,filename,bytes,content,created_at) "
        "VALUES(?,?,?,?,?)",
        (blob_id, filename, len(data), data.decode("utf-8", "replace"), int(time.time())),
    )
    conn.commit()
    return blob_id


def get_blob(conn, blob_id):
    row = conn.execute(
        "SELECT id,filename,bytes,content,created_at FROM vs_blob WHERE id=?",
        (blob_id,),
    ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "filename": row[1] or "",
        "bytes": row[2],
        "content": row[3],
        "created_at": row[4],
    }


def stats(conn):
    out = {}
    for t in ("vs_store", "vs_file", "vs_chunk", "vs_vector", "vs_blob"):
        try:
            out[t] = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        except sqlite3.Error:
            out[t] = -1
    return out


if __name__ == "__main__":
    import sys

    db = sys.argv[1] if len(sys.argv) > 1 else "vs.db"
    c = connect(db)
    print(f"数据库: {os.path.abspath(db)}")
    for k, v in stats(c).items():
        print(f"  {k:<12} {v}")
    print()
    for s in list_stores(c):
        print(
            f"  {s['store_id']:<32} {s['files']:>4}文件 "
            f"{s['chunks']:>6}块 dim={s['dim']} {s['model']}"
        )
    c.close()
