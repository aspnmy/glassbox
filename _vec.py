import sys, time
sys.path.insert(0, r'X:\git_data\glassbox')
import rag_store as RS, local_embedder

print('加载向量模型...', flush=True)
emb = local_embedder.Embedder()
print('模型就绪', flush=True)

c = RS.connect()
# 找出缺向量的记录
rows = c.execute(
    'SELECT r.session_id, r.hash, COALESCE(r.summary, substr(r.body,1,400)) '
    'FROM records_v2 r LEFT JOIN vectors_v2 v '
    'ON v.session_id=r.session_id AND v.hash=r.hash '
    'WHERE v.hash IS NULL').fetchall()
print(f'待向量化: {len(rows)} 条', flush=True)

BATCH = 32
t0 = time.time()
done = 0
for i in range(0, len(rows), BATCH):
    chunk = rows[i:i+BATCH]
    texts = [r[2] or '' for r in chunk]
    try:
        vecs = emb.embed_documents(texts)
    except Exception as e:
        print(f'  批次 {i} 失败: {e}', flush=True)
        continue
    import numpy as np
    for (sid, h, _t), v in zip(chunk, vecs):
        arr = np.asarray(v, dtype=np.float32)
        try:
            c.execute(
                'INSERT OR REPLACE INTO vectors_v2'
                '(session_id,hash,dim,vec,created_at) VALUES(?,?,?,?,?)',
                (sid, h, int(arr.shape[0]), arr.tobytes(), int(time.time())))
        except Exception:
            pass
    c.commit()
    done += len(chunk)
    el = time.time()-t0
    eta = (len(rows)-done)/max(done/el,0.01) if done else 0
    print(f'  {done}/{len(rows)} ({done/len(rows)*100:.0f}%) '
          f'{el:.0f}s 预计剩余 {eta:.0f}s', flush=True)

n = c.execute('SELECT COUNT(*) FROM vectors_v2').fetchone()[0]
print(f'完成: vectors_v2 = {n:,}', flush=True)
c.close()
