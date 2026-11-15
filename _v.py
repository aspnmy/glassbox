import sys
sys.path.insert(0, r'X:\git_data\glassbox')
import rag_store as RS
c = RS.connect()
print('records_v2:', c.execute('SELECT COUNT(*) FROM records_v2').fetchone()[0])
print('vectors_v2:', c.execute('SELECT COUNT(*) FROM vectors_v2').fetchone()[0])
print('vectors(旧):', c.execute('SELECT COUNT(*) FROM vectors').fetchone()[0])
print()
print('会话:')
for r in c.execute('SELECT session_id, COUNT(*) FROM records_v2 GROUP BY session_id').fetchall():
    nv = c.execute('SELECT COUNT(*) FROM vectors_v2 WHERE session_id=?',(r[0],)).fetchone()[0]
    print(f'  {r[0]:40} {r[1]:>5}条 {nv:>5}向量')
c.close()
