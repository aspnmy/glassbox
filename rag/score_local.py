#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地向量/评分模型直跑（不依赖远端 API，也不走容器）。

背景
====
  用户要求：所有 ONNX 模型在 VM 内运行；用本地小模型给 RAG 记录打分，
  不用工作模型（成本高）。

  实测结论（见 reports/qwen3-reranker-vm-verdict.md）：
    · Qwen3-Reranker-0.6B  区分度 8.0 分，fp32 2389ms/条  ← 采用
    · bge-reranker-base    区分度 0.3 分，281ms/5探针     ← 备选

为什么是「常驻 worker」
=====================
  模型加载要 7 秒。每条记录都重新加载不可接受。
  所以：在 VM 里起一个常驻 Python 进程，
        GlassBox 通过「请求文件 → 响应文件」与它通信。
        模型只加载一次，后续每条只花推理时间。

  为什么不用 HTTP 服务：
    VM 的端口转发（28888→8888）是给 Jupyter 的，加新端口要重建机器。
    文件队列零配置、可调试、不需要额外端口。

协议
====
  GlassBox 写   /workspace/.glassbox/_score_io/req.json
  worker 读它 → 打分 → 写 res.json
  GlassBox 轮询 res.json

  请求 {"id": "<唯一串>", "items": [{"id":1,"text":"..."}, ...],
        "task": "...", "query": "..."}
  响应 {"id": "<同一个串>", "ok": true,
        "scores": {"1": -3.2, ...}, "ms": 1234}

用法
====
  from rag import score_local as SL
  SL.available(cfg)                  # VM 在跑 + 模型在
  SL.ensure_worker(cfg)              # 起常驻 worker（幂等）
  SL.score_batch(cfg, items)         # 返回 {id: (score, why)}
  SL.status()                        # worker 状态
"""
import json
import os
import sys
import time
import uuid

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import smolvm as SM

# ── VM 内路径（挂载点是宿主项目目录 → /workspace）──
VM_IO = '/workspace/.glassbox/_score_io'
VM_WORKER = '/workspace/.glassbox/_vm_scorer.py'
VM_PID = '/workspace/.glassbox/_vm_scorer.pid'
VM_LOG = '/workspace/.glassbox/_vm_scorer.log'

# 模型相对 .glassbox/models 的路径（默认 Qwen3-Reranker）
# int4 量化版：859MB，峰值内存 1505MB，延迟 1467ms/次。
# 对比 fp32（2383MB / 2914MB / 2400ms）：体积减 64%、内存减 48%、
# 速度 +39%，且区分度更高（GAP +6.21 vs +4.76，精确主题条件下）。
DEFAULT_MODEL = 'qwen3-rk-int4.onnx'
DEFAULT_TOKENIZER = 'qwen3-reranker-0.6b-raw/tokenizer.json'

# Qwen3-Reranker 的 yes/no token id（词表固定值）
YID, NID = 9693, 2152

# 官方 prompt 模板（必须按此格式，否则区分度消失）
PREFIX = ('<|im_start|>system\n'
          'Judge whether the Document meets the requirements based on the '
          'Query and the Instruct provided. Note that the answer can only be '
          '"yes" or "no".<|im_end|>\n<|im_start|>user\n')
SUFFIX = '<|im_end|>\n<|im_start|>assistant\n'

DEFAULT_TASK = 'Given a query, retrieve relevant passages that answer the query'

# ══════════ ⚠ 这个模型的正确用法（实测结论，别用错）══════════
#
# 同一模型、同一批文档，只换 query，结果差别巨大（GAP = 好记录减其余最高）：
#
#   具体主题「挂载超时 性能问题」
#     → 讲挂载的那条 +(-1.88)，其余 -5.6 ~ -10.4    GAP ≈ +3.7  ✓
#   具体主题「worktree 与文件副本的选择」
#     → 讲 worktree 的那条 +(0.70)，其余 -7.5 ~ -9.4 GAP ≈ +8.2  ✓
#   抽象质量描述「技术方案的原因分析与解决方案…」
#     → 全部分数接近，GAP = -1.05                    ✗ 失效
#   短问句「这条记录有技术价值吗」
#     → GAP = -3.21                                   ✗ 失效
#
# 结论：Qwen3-Reranker 是**检索相关度**模型，不是**质量评估**模型。
#      它的能力是「给定主题，找出讲这个主题的段落」，
#      不是「给任意段落打质量分」。
#
# 所以本模块提供两种打分方式：
#
#   ① score_by_topics(cfg, items, topics)
#      用主题列表筛选 —— 与记录主题匹配的得高分。这是模型的正确用法。
#      适合：找出「讲性能优化」「讲设计决策」的记录。
#
#   ② score_with_self_query(cfg, items)
#      用记录自身前段当 query 做自相似度。
#      实测对质量无区分度（GAP≈0），只能筛「内容是否连贯」。
#      不推荐用于价值评分。
#
# 如果确实需要「按价值打分」而不用工作模型：
#   请看 reports/small-model-scoring-eval.md —— 那需要微调专用回归模型
#   （num_labels=1 + MSE + 校准），或至少有人工标注数据。
#   Reranker 不能直接当价值评分器用。
# ══════════════════════════════════════════════════════════════

DEFAULT_QUERY = ''

# 默认主题集（可按业务改）。每条记录取「与任一主题的最高匹配」作为分数。
# 实测：主题越短越具体，得分越高、区分越好。
# 带冒号的多子句长描述会拉低分数（模型按整体语义匹配）。
# 默认只留 3 个高价值主题 —— 主题数是延迟的线性因子。
DEFAULT_TOPICS = [
    '性能优化与超时问题的原因和解决方法',
    '架构设计决策与方案权衡的理由',
    '踩过的坑与错误根因分析',
]

# worker 脚本本体（写进 VM 后 nohup 起）
WORKER_SRC = r'''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GlassBox VM 常驻评分 worker（由 rag/score_local.py 写入并启动）。"""
import json
import os
import sys
import time
import traceback

MODEL = os.environ.get('GB_MODEL', '')
TOK_PATH = os.environ.get('GB_TOK', '')
IO = os.environ.get('GB_IO', '')
YID = int(os.environ.get('GB_YID', '9693'))
NID = int(os.environ.get('GB_NID', '2152'))
MAXLEN = int(os.environ.get('GB_MAXLEN', '1024'))

PREFIX = os.environ.get('GB_PREFIX', '').replace('\\n', '\n')
SUFFIX = os.environ.get('GB_SUFFIX', '').replace('\\n', '\n')

# ⚠ 注意：WORKER_SRC 是原始字符串（r 前缀），
#   所以下一步的 .replace('\\n', '\n') 里：
#     前一个是**字面两个字符**（反斜杠 + n）—— 环境变量里就是这个形态
#     后一个是**真实换行**
#   这正是我们要的转换。若写成 .replace('\n', '\n') 会变成无操作（实测踩过）。


def log(msg):
    try:
        with open(os.path.join(os.path.dirname(IO), '_vm_scorer.log'),
                  'a', encoding='utf-8') as f:
            f.write('%s %s\n' % (time.strftime('%H:%M:%S'), msg))
    except OSError:
        pass


def main():
    import numpy as np

    if not os.path.exists(os.path.join(IO, 'worker.ready')):
        pass

    log('loading model %s' % MODEL)
    t0 = time.time()
    try:
        import onnxruntime as ort

        # ★ 内存约束下的关键设置
        #   VM 只有 3GB 内存，模型 fp32 权重 2.38GB。
        #   默认 session 配置会在加载期额外分配 arena + mem pattern，
        #   峰值超过 3GB 被内核 OOM kill（实测：日志停在 loading 后进程消失）。
        #
        #   关掉 arena 与 mem pattern 后，onnxruntime 直接 mmap 权重文件，
        #   不再全量复制到堆里，峰值降到可接受范围。
        so = ort.SessionOptions()
        so.enable_cpu_mem_arena = False
        so.enable_mem_pattern = False
        so.intra_op_num_threads = int(os.environ.get('GB_THREADS', '2'))
        so.inter_op_num_threads = 1
        so.graph_optimization_level = \
            ort.GraphOptimizationLevel.ORT_ENABLE_BASIC
        # 让 onnxruntime 用只读映射读权重，避免加载期双份内存
        try:
            so.add_session_config_entry('session.use_ort_model_bytes_directly',
                                        '1')
        except Exception:
            pass

        sess = ort.InferenceSession(MODEL, sess_options=so,
                                    providers=['CPUExecutionProvider'])
        try:
            from tokenizers import Tokenizer
            tok = Tokenizer.from_file(TOK_PATH)
        except Exception:
            tok = None
        log('loaded in %.1fs' % (time.time() - t0))
        try:
            import resource
            _rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
            log('peak rss %.0f MB' % _rss)
        except Exception:
            pass
    except Exception as e:
        log('LOAD_FAIL %s: %s' % (type(e).__name__, e))
        with open(os.path.join(IO, 'worker.fail'), 'w',
                  encoding='utf-8') as f:
            f.write('%s: %s' % (type(e).__name__, e))
        return 1

    open(os.path.join(IO, 'worker.ready'), 'w').close()
    os.makedirs(os.path.join(IO, 'done'), exist_ok=True)

    def score_one(task, query, doc, maxlen):
        text = (PREFIX + '<Instruct>: ' + task + '\n<Query>: ' + query +
                '\n<Document>: ' + doc + SUFFIX)
        ids = np.array([tok.encode(text).ids[:maxlen]], dtype=np.int64)
        n = ids.shape[1]
        out = sess.run(['logits'], {
            'input_ids': ids,
            'attention_mask': np.ones((1, n), dtype=np.int64),
        })[0]
        if out.ndim == 3:
            out = out[0]
        z = out[-1]
        return float(z[YID] - z[NID])

    idle = 0
    while True:
        req = os.path.join(IO, 'req.json')
        res = os.path.join(IO, 'res.json')
        if not os.path.exists(req):
            idle += 1
            time.sleep(0.15)
            # 空闲 20 分钟后自退，避免僵尸进程
            if idle > 8000:
                log('idle timeout, exit')
                return 0
            continue
        idle = 0
        try:
            with open(req, encoding='utf-8') as f:
                payload = json.load(f)
            rid = payload.get('id') or ''
            items = payload.get('items') or []
            task = payload.get('task') or ''
            query = payload.get('query') or ''
            maxlen = int(payload.get('maxlen') or MAXLEN)

            t0 = time.time()
            scores = {}
            # queries 为空时用单个 query（兼容旧调用）
            queries = payload.get('queries') or [query]
            for it in items:
                txt = str(it.get('text') or '')[:1200]
                best = None
                bestq = ''
                for q in queries:
                    try:
                        v = score_one(task, q, txt, maxlen)
                    except Exception as e:
                        log('item %s q=%s fail: %s' % (it.get('id'),
                                                       q[:16], e))
                        continue
                    if best is None or v > best:
                        best = v
                        bestq = q
                if best is not None:
                    scores[str(it['id'])] = best
                    if len(queries) > 1:
                        scores[str(it['id']) + '__q'] = bestq
            ms = int((time.time() - t0) * 1000)

            tmp = res + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump({'id': rid, 'ok': True, 'scores': scores,
                           'ms': ms}, f, ensure_ascii=False)
            os.replace(tmp, res)
            # 归档请求失败不能影响已写好的响应
            # （实测：文件名按秒生成会撞名，os.replace 抛
            #  FileNotFoundError 把整个请求判成失败）
            try:
                import shutil
                dst = os.path.join(IO, 'done', 'req-%d-%s.json'
                                   % (int(time.time() * 1000), rid[:6]))
                shutil.move(req, dst)
            except Exception as e:
                log('archive req failed (ignored): %s' % e)
        except Exception as e:
            log('REQ_FAIL %s: %s' % (type(e).__name__, e))
            try:
                tmp = res + '.tmp'
                with open(tmp, 'w', encoding='utf-8') as f:
                    json.dump({'id': '', 'ok': False,
                               'error': '%s: %s' % (type(e).__name__, e)}, f,
                              ensure_ascii=False)
                os.replace(tmp, res)
            except OSError:
                pass
            time.sleep(0.5)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
'''


# ══════════ 配置读取 ══════════
def _cfg_of(cfg):
    """从完整配置里取本地模型设置。"""
    if not isinstance(cfg, dict):
        return {}
    loc = (cfg.get('scoring') or {}).get('local') or {}
    return loc if isinstance(loc, dict) else {}


def _model_path(cfg):
    loc = _cfg_of(cfg)
    name = str(loc.get('model') or DEFAULT_MODEL)
    if name.startswith('/'):
        return name
    return '/workspace/.glassbox/models/' + name


def _tok_path(cfg):
    loc = _cfg_of(cfg)
    name = str(loc.get('tokenizer') or DEFAULT_TOKENIZER)
    if name.startswith('/'):
        return name
    return '/workspace/.glassbox/models/' + name


def _task_query(cfg):
    loc = _cfg_of(cfg)
    return (str(loc.get('task') or DEFAULT_TASK),
            str(loc.get('query') or DEFAULT_QUERY))


def _maxlen(cfg):
    try:
        return max(64, min(4096, int(_cfg_of(cfg).get('maxLen') or 1024)))
    except (TypeError, ValueError):
        return 1024


# ══════════ 可用性 ══════════
def available(cfg=None):
    """VM 在跑 + 模型文件在 → True。"""
    try:
        if not SM.is_running():
            return False
    except Exception:
        return False
    mp = _model_path(cfg)
    r = SM.exec_cmd(f'ls -1 {mp} 2>/dev/null | head -1', timeout=25)
    out = str(r.get('stdout') or '').strip() if isinstance(r, dict) else ''
    return bool(out)


def describe(cfg=None):
    """人类可读状态。"""
    info = {'vmRunning': False, 'modelExists': False, 'workerAlive': False,
            'model': _model_path(cfg), 'tokenizer': _tok_path(cfg)}
    try:
        info['vmRunning'] = bool(SM.is_running())
    except Exception:
        pass
    if not info['vmRunning']:
        info['note'] = 'VM 未运行，无法使用本地模型'
        return info

    r = SM.exec_cmd(
        f'ls -1 {info["model"]} {info["tokenizer"]} 2>/dev/null; '
        f'echo ---; cat {VM_PID} 2>/dev/null; echo ---; '
        f'test -f {VM_IO}/worker.ready && echo READY || echo NOTREADY',
        timeout=30)
    out = str(r.get('stdout') or '') if isinstance(r, dict) else ''
    parts = out.split('---')
    files = [x for x in parts[0].strip().split('\n') if x.strip()]
    info['modelExists'] = len(files) >= 2
    pid = parts[1].strip() if len(parts) > 1 else ''
    info['pid'] = pid
    info['workerReady'] = 'READY' in (
        parts[2] if len(parts) > 2 else '')
    if pid:
        alive = SM.exec_cmd(
            f'test -d /proc/{pid} && echo ALIVE || echo DEAD', timeout=20)
        a = str(alive.get('stdout') or '') if isinstance(alive, dict) else ''
        info['workerAlive'] = 'ALIVE' in a
    return info


# ══════════ worker 管理 ══════════
def ensure_worker(cfg=None, force=False):
    """确保 VM 里有常驻 worker 在跑。幂等。

    返回 {ok, note, pid, loaded}
    """
    if not SM.is_running():
        return {'ok': False, 'note': 'VM 未运行'}

    mp, tp = _model_path(cfg), _tok_path(cfg)

    # 模型存在性
    r = SM.exec_cmd(f'ls -1 {mp} {tp} 2>/dev/null | wc -l', timeout=25)
    n = str(r.get('stdout') or '0').strip() if isinstance(r, dict) else '0'
    if not n.isdigit() or int(n) < 2:
        return {'ok': False,
                'note': f'模型文件缺失（需要 {mp} 与 {tp}）'}

    # 已在跑？还要看脚本是否变过（变了必须重启，否则跑的是旧代码）
    if not force:
        import hashlib
        want = hashlib.sha256(WORKER_SRC.encode('utf-8')).hexdigest()[:16]
        st = SM.exec_cmd(
            f'P=$(cat {VM_PID} 2>/dev/null); '
            f'if [ -n "$P" ] && [ -d /proc/$P ]; then '
            f'  H=$(md5sum {VM_WORKER} 2>/dev/null | cut -c1-32); '
            f'  echo ALIVE:$P:$H; '
            f'else echo DEAD; fi', timeout=25)
        s = str(st.get('stdout') or '').strip() if isinstance(st, dict) else ''
        if s.startswith('ALIVE:'):
            parts = s.split(':')
            pid = parts[1] if len(parts) > 1 else ''
            # 用文件长度+mtime 做轻量指纹（md5sum 可能不存在）
            fp = SM.exec_cmd(
                f'stat -c "%s-%Y" {VM_WORKER} 2>/dev/null || echo none',
                timeout=20)
            cur_fp = (str(fp.get('stdout') or '').strip()
                      if isinstance(fp, dict) else '')
            last_fp = ''
            g = SM.exec_cmd(f'cat {VM_PID}.fp 2>/dev/null', timeout=20)
            if isinstance(g, dict):
                last_fp = str(g.get('stdout') or '').strip()
            if cur_fp and last_fp and cur_fp != last_fp:
                # 脚本变了 → 重启
                SM.exec_cmd(f'kill -9 {pid} 2>/dev/null; true', timeout=20)
            else:
                return {'ok': True, 'note': 'worker 已在运行',
                        'pid': pid, 'loaded': True}
        # 旧进程清理
        SM.exec_cmd(f'P=$(cat {VM_PID} 2>/dev/null); '
                    f'[ -n "$P" ] && kill -9 $P 2>/dev/null; true', timeout=20)

    # 写 worker 脚本
    w = SM.write_file(VM_WORKER, WORKER_SRC, timeout=60)
    if isinstance(w, dict) and not w.get('ok', True):
        return {'ok': False, 'note': f'写 worker 失败: {w}'}

    task, query = _task_query(cfg)
    ml = _maxlen(cfg)

    # 准备 IO 目录 + 清理旧状态
    SM.exec_cmd(
        f'rm -rf {VM_IO}; mkdir -p {VM_IO}/done; '
        f'rm -f {VM_IO}/req.json {VM_IO}/res.json '
        f'{VM_IO}/worker.ready {VM_IO}/worker.fail', timeout=30)

    # 启动（环境变量传参，避免脚本内硬编码模型名）
    pre = PREFIX.replace('\n', '\\n').replace("'", "'\\''")
    suf = SUFFIX.replace('\n', '\\n').replace("'", "'\\''")
    env = (f"GB_MODEL='{mp}' GB_TOK='{tp}' GB_IO='{VM_IO}' "
           f"GB_YID={YID} GB_NID={NID} GB_MAXLEN={ml} "
           f"GB_PREFIX='{pre}' GB_SUFFIX='{suf}'")
    cmd = (f'cd /workspace && {env} nohup python3 {VM_WORKER} '
           f'> {VM_LOG} 2>&1 & echo $! > {VM_PID}; cat {VM_PID}')
    r2 = SM.exec_cmd(cmd, timeout=60)
    pid = ''
    if isinstance(r2, dict):
        pid = str(r2.get('stdout') or '').strip().split('\n')[-1]

    # 等模型加载完成（最多 90 秒；实测 7 秒，冷启动含磁盘可能更久）
    # 实测：模型加载 35s（含磁盘读取），加冷启动可达 60s，
    # 留 180s 余量
    for _ in range(180):
        chk = SM.exec_cmd(
            f'test -f {VM_IO}/worker.ready && echo R; '
            f'test -f {VM_IO}/worker.fail && echo F; true', timeout=20)
        c = str(chk.get('stdout') or '') if isinstance(chk, dict) else ''
        if 'R' in c:
            # 记下当前脚本指纹，下次判断是否需要重启
            SM.exec_cmd(
                f'stat -c "%s-%Y" {VM_WORKER} 2>/dev/null > {VM_PID}.fp; true',
                timeout=20)
            return {'ok': True, 'note': 'worker 就绪', 'pid': pid,
                    'loaded': True}
        if 'F' in c:
            err = SM.exec_cmd(f'cat {VM_IO}/worker.fail 2>/dev/null',
                              timeout=20)
            e = str(err.get('stdout') or '') if isinstance(err, dict) else ''
            return {'ok': False, 'note': f'模型加载失败: {e[:200]}'}
        time.sleep(1)
    return {'ok': False, 'note': 'worker 启动超时（180s）', 'pid': pid}


def stop_worker():
    """停掉 worker（不常用，调试用）。"""
    r = SM.exec_cmd(
        f'P=$(cat {VM_PID} 2>/dev/null); '
        f'[ -n "$P" ] && kill -9 $P 2>/dev/null; '
        f'rm -f {VM_PID} {VM_IO}/worker.ready; echo DONE', timeout=30)
    return str(r.get('stdout') or '') if isinstance(r, dict) else ''


# ══════════ 打分 ══════════
def score_batch(cfg, items, timeout=1800, queries=None,
                task_override=None):
    """给一批记录打分。

    items: [{'id': 1, 'text': '...'}, ...]
    返回  {id: (score, why)}   score 为 logit 差（越大越有价值）

    流程：
      ① 确保 worker 就绪（首次会加载模型 7s）
      ② 写 req.json
      ③ 轮询 res.json
    """
    if not items:
        return {}

    up = ensure_worker(cfg)
    if not up.get('ok'):
        raise RuntimeError(f'VM 评分 worker 不可用: {up.get("note")}')

    rid = uuid.uuid4().hex[:16]
    task, query = _task_query(cfg)
    if task_override:
        task = task_override
    ml = _maxlen(cfg)

    payload = {'id': rid, 'task': task, 'query': query, 'maxlen': ml,
               'items': [{'id': it['id'],
                          'text': str(it.get('text') or '')[:1200]}
                         for it in items]}
    if queries:
        payload['queries'] = [str(q) for q in queries]
    raw = json.dumps(payload, ensure_ascii=False)

    # 写请求（用 base64 避免引号/换行转义问题）
    import base64
    b64 = base64.b64encode(raw.encode('utf-8')).decode('ascii')
    w = SM.exec_cmd(
        f'echo {b64} | base64 -d > {VM_IO}/req.json && '
        f'rm -f {VM_IO}/res.json && echo WROTE', timeout=60)
    if not (isinstance(w, dict) and 'WROTE' in str(w.get('stdout') or '')):
        raise RuntimeError(f'写请求失败: {w}')

    # 轮询响应
    t0 = time.time()
    while time.time() - t0 < timeout:
        r = SM.exec_cmd(f'cat {VM_IO}/res.json 2>/dev/null', timeout=30)
        txt = str(r.get('stdout') or '').strip() if isinstance(r, dict) else ''
        if txt:
            try:
                data = json.loads(txt)
            except json.JSONDecodeError:
                time.sleep(0.5)
                continue
            if data.get('id') != rid:
                time.sleep(0.3)
                continue
            if not data.get('ok'):
                raise RuntimeError(f'worker 报错: {data.get("error")}')
            scores = data.get('scores') or {}
            out = {}
            for it in items:
                v = scores.get(str(it['id']))
                if v is None:
                    continue
                q = scores.get(str(it['id']) + '__q') or ''
                why = (f'最匹配主题：{q}' if q
                       else f'本地模型 logit 差 {float(v):+.2f}')
                out[it['id']] = (float(v), why)
            return out
        time.sleep(0.6)

    raise RuntimeError(f'评分超时（{timeout}s，{len(items)} 条）')


def score_by_topics(cfg, items, topics=None, timeout=None):
    """用主题列表给记录打分（Reranker 的正确用法）。

    items:  [{'id': 1, 'text': '...'}, ...]
    topics: 主题描述列表；省略则用配置里的 local.topics 或 DEFAULT_TOPICS

    返回 {id: (score, why)}
      score = 与所有主题中最匹配那个的 logit 差（越大越相关）
      why   = 命中的主题

    为什么这样用：
      Reranker 训练目标是「给定 query 找相关段落」。
      给它一个主题，它能准确找出讲这个主题的段落；
      但给它「评估质量」这种抽象要求，它无法区分（实测 GAP 由正转负）。

    性能说明：
      一次请求把「全部记录 × 全部主题」发过去，worker 内部循环评估。
      比逐个主题发请求快得多（省掉往返与轮询开销）。
    """
    if not items:
        return {}

    loc = _cfg_of(cfg)
    if topics is None:
        topics = loc.get('topics') or DEFAULT_TOPICS
    if isinstance(topics, str):
        topics = [topics]
    topics = [str(t) for t in topics if str(t).strip()]
    if not topics:
        raise ValueError('topics 不能为空')

    task = str(loc.get('task') or DEFAULT_TASK)
    to = timeout or int(loc.get('timeoutSec') or 1800)

    # 单次请求，worker 内部对每条记录跑全部主题取最大
    return score_batch(cfg, items, timeout=to,
                       queries=topics, task_override=task)


def score_with_self_query(cfg, items, prefix_len=40, timeout=None):
    """用记录自身前段当 query（自相似度）。

    ⚠ 实测对「质量」无区分度（GAP≈0 甚至为负），
      只能反映「内容是否连贯」，不能反映「有没有价值」。
      保留此函数是为了让调用方能用它做「重复度/连贯性」判断，
      不要用它给记录打价值分。
    """
    if not items:
        return {}
    loc = _cfg_of(cfg)
    to = timeout or int(loc.get('timeoutSec') or 1800)
    best = {}
    for it in items:
        text = str(it.get('text') or '')
        if not text:
            continue
        q = text[:max(8, prefix_len)]
        tmp_cfg = dict(cfg or {})
        sc = dict(tmp_cfg.get('scoring') or {})
        lc = dict(sc.get('local') or {})
        lc['query'] = q
        sc['local'] = lc
        tmp_cfg['scoring'] = sc
        try:
            part = score_batch(tmp_cfg, [it], timeout=to)
        except Exception:
            continue
        for k, (v, _w) in part.items():
            best[k] = (v, '自相似度（不含价值判断）')
    return best


def logit_to_score(v, lo=-13.0, hi=0.0):
    """logit 差 → 0-100 分。

    int4 实测范围（精确主题条件下）：
      CHAT -12.95 / BAD -9.24 / MID -7.58 / GOOD -1.37
    映射 [-13, 0] 线性到 [0, 100]：
      CHAT → 0 ；BAD → 29 ；MID → 42 ；GOOD → 90
    """
    x = max(lo, min(hi, float(v)))
    return int(round((x - lo) / (hi - lo) * 100))


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    from core import config as CFG
    c = CFG.load()
    act = sys.argv[1] if len(sys.argv) > 1 else 'status'

    if act == 'status':
        print(json.dumps(describe(c), ensure_ascii=False, indent=1))
    elif act == 'start':
        print(json.dumps(ensure_worker(c, force=True), ensure_ascii=False))
    elif act == 'stop':
        print(stop_worker())
    elif act == 'test':
        demo = [
            {'id': 1, 'text': 'smolvm 的 staged 挂载会把整个项目同步进虚拟机，'
                             '1GB 目录导致 33 秒超时；改用 rw 挂载只需 10 秒'},
            {'id': 2, 'text': '已完成修改，重启后服务正常'},
            {'id': 3, 'text': '嗯'},
            {'id': 4, 'text': '今天天气不错适合出去玩'},
        ]
        r = score_batch(c, demo)
        for k in sorted(r):
            v, why = r[k]
            print(f'  id={k}  logit={v:+8.3f}  score={logit_to_score(v):>3}')
    else:
        print('用法: python rag/score_local.py [status|start|stop|test]')
