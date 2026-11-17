#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地治理代理 —— 客户端眼中的「模型端点」，内部完成全部治理。

架构（2026-11-14 修正）
======================
客户端把本代理当模型：

    baseURL = http://127.0.0.1:8788/v1
    apiKey  = 任意

**工作模型由代理配置面板决定，不看客户端的 model 字段。**

完整流程
========
  ① 解析请求（忽略客户端 model 字段）
  ② 并行双分支
     A. 工具评分：分片 → 并发调【评分模型】→ 收 0-100 分
     B. 历史量化：hash 寻址 → 本地 SQLite → 本地向量 → 摘要索引表
  ③ 规则式组装：筛工具 + 换历史为摘要 + 造提示词（无模型）
  ④ 提交【工作模型】（配置面板指定）
  ⑤ 响应透传

配置面板
========
  http://127.0.0.1:8788/admin

用法
====
  python governance-proxy.py                    # 默认 8788
  python governance-proxy.py --port 8789
  python governance-proxy.py --config <path>
  python governance-proxy.py --dry-run          # 只治理不转发
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import copy
import hashlib
import io
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse as up
import subprocess
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# 依赖优先从 .glassbox/pkgs 导入（复制目录即用）
try:
    from core import deps as _DEPS      # noqa: F401  (导入即注入)
except ImportError:
    pass

from core import config as CFG  # noqa: E402
from rag import store as RS  # noqa: E402
from rag import search as RG  # noqa: E402
from server import tools as CT  # noqa: E402
from core import install as INST  # noqa: E402

# 数据目录与配置模块保持一致
GLASSBOX_HOME = CFG.GLASSBOX_HOME
ARCHIVE = os.path.join(GLASSBOX_HOME, 'proxy-events.jsonl')

# ── 业务域定义（顺序重要：具体在前，core 在后）───────────
DOMAIN_PREFIX = {
    'reverse': ['mcp__rea__'],
    'voice': ['mcp__voice__', 'voice_'],
    'desktop': ['desktop_', 'mcp__vision__'],
    'memory': ['kb_', 'local_rag', 'index_table'],
    'token': ['mcp__agent-token-api__'],
    'gis': ['mcp__misakanet__'],
    'plugin': ['plugin_', 'cordis_'],
    'core': ['read', 'write', 'edit', 'glob', 'grep', 'pwsh', 'todo_write',
             'ask_user_question', 'job_', 'schedule_', 'present',
             'working_directory', 'get_goal', 'create_goal', 'update_goal',
             'create_worktree', 'skill', 'load_workspace_dependencies',
             'subagent', 'subagent_fork', 'workflow', 'team_task',
             'spawn_teammate', 'send_message', 'list_agents',
             'list_subagent_models', 'wait_agent', 'interrupt_agent'],
}

PRESET_BIZ = {
    'general': ['core', 'memory', 'token'],
    'coding':  ['core', 'memory', 'token', 'gis'],
    'ops':     ['core', 'memory', 'token'],
    'memory':  ['core', 'memory', 'token'],
    'reverse': ['core', 'reverse'],
    'all':     list(DOMAIN_PREFIX.keys()),
}

# ── 项目标识 ─────────────────────────────────────────────
# 版本号从仓库根的 ver 文件读取（单行，内容即 BUILD_DATE）。
# 模型别名 = aspnmy/glassbox-<BUILD_DATE>，客户端配置这个即可，
# 代理内部会忽略它，改用配置面板里的工作模型。
GLASSBOX_NAME = 'GlassBox'
GLASSBOX_DESC = '提示词透明盒 · 端侧治理微型网关'
VER_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'ver')
DEFAULT_BUILD_DATE = '20261114'


def read_build_date():
    """读 ver 文件；缺失或非法则回退默认值。"""
    try:
        with io.open(VER_FILE, encoding='utf-8') as fh:
            v = fh.read().strip()
        if v and len(v) <= 32 and v.isdigit():
            return v
    except (OSError, UnicodeDecodeError):
        pass
    return DEFAULT_BUILD_DATE


BUILD_DATE = read_build_date()


def detect_lan_ips():
    """探测本机可用于局域网访问的 IPv4 地址。

    优先返回物理网卡（DHCP/静态）地址，排除：
      · 回环 127.0.0.0/8
      · 链路本地 169.254.0.0/16
      · 虚拟网卡（WSL / Hyper-V / Docker / VirtualBox）
    """
    import socket
    ips = []

    # 方法一：连一个外部地址看本机出口 IP（不实际发包，只让系统选路）
    try:
        s_ = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s_.connect(('10.255.255.255', 1))
            ips.append(s_.getsockname()[0])
        finally:
            s_.close()
    except OSError:
        pass

    # 方法二：解析主机名
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None,
                                       socket.AF_INET):
            ip = info[4][0]
            if ip not in ips:
                ips.append(ip)
    except OSError:
        pass

    # 过滤：排除回环、链路本地、虚拟网卡网段
    # 172.16.0.0/12 常用于 WSL / Hyper-V / Docker，但仍可能是真实局域网
    # 这里用「是否为已知虚拟接口」判断更准
    VIRTUAL_HINTS = ('vEthernet', 'WSL', 'Hyper-V', 'VirtualBox',
                     'VMware', 'Loopback', 'Teredo', 'Docker')

    def ok(ip):
        if ip.startswith('127.') or ip.startswith('169.254.'):
            return False
        return True

    # 优先用 psutil 排除虚拟网卡（若可用）
    real = []
    try:
        import psutil
        for name, addrs in psutil.net_if_addrs().items():
            if any(h.lower() in name.lower() for h in VIRTUAL_HINTS):
                continue
            for a in addrs:
                if a.family.name == 'AF_INET' and ok(a.address):
                    if a.address not in real:
                        real.append(a.address)
    except (ImportError, Exception):
        real = []

    # 回退：用 UDP 探测 + 主机名解析的结果，过滤虚拟网段
    if not real:
        def likely_virtual(ip):
            # 172.16-31.x.x 多为虚拟网卡
            parts = ip.split('.')
            if len(parts) == 4 and parts[0] == '172':
                try:
                    n = int(parts[1])
                    if 16 <= n <= 31:
                        return True
                except ValueError:
                    pass
            return False
        real = [ip for ip in ips if ok(ip) and not likely_virtual(ip)]

    return real or [ip for ip in ips if ok(ip)]
GLASSBOX_ALIAS = f'aspnmy/glassbox-{BUILD_DATE}'

# 全局写锁：整理与清理会大量写库，串行化避免 database is locked。
# 宁可排队等待，也不要让用户看到 500。
_DB_WRITE_LOCK = threading.Lock()
# 锁持有者追踪：谁在用、什么时候开始的。
# 之前锁被评分任务占用 67~120 秒时，用户点「清理」只会看到
# 「另一个任务正在运行」，完全不知道是谁 —— 无法判断是卡死还是正常。
_DB_LOCK_OWNER = {'who': '', 'since': 0.0}


def _db_lock_acquire(who, timeout=60):
    """获取写锁，并记录持有者。"""
    got = _DB_WRITE_LOCK.acquire(timeout=timeout)
    if got:
        _DB_LOCK_OWNER['who'] = who
        _DB_LOCK_OWNER['since'] = time.time()
    return got


def _db_lock_release():
    """释放写锁，清空持有者。"""
    try:
        _DB_LOCK_OWNER['who'] = ''
        _DB_LOCK_OWNER['since'] = 0.0
        _DB_WRITE_LOCK.release()
    except RuntimeError:
        pass


def _db_lock_status():
    """当前锁状态（供面板显示「谁在占着」）。"""
    locked = _DB_WRITE_LOCK.locked()
    who = _DB_LOCK_OWNER.get('who') or ''
    since = _DB_LOCK_OWNER.get('since') or 0.0
    held = round(time.time() - since, 1) if (locked and since) else 0
    return {'locked': locked, 'owner': who, 'heldSec': held}


_STARTED_AT = time.time()

STATS = {
    'requests': 0, 'toolsBefore': 0, 'toolsAfter': 0,
    'bytesBefore': 0, 'bytesAfter': 0,
    'scoringCalls': 0, 'scoringMs': 0,
    'errors': 0, 'started': time.time(),
}
LOCK = threading.Lock()

# 评分缓存：key = hash(工具名集合 + 任务关键词) → {scores, at}
SCORE_CACHE = {}
CACHE_LOCK = threading.Lock()


def log(msg):
    print(f'[{datetime.now().strftime("%H:%M:%S")}] {msg}', flush=True)


def biz_of(name):
    n = str(name or '').lower()
    for slug, prefixes in DOMAIN_PREFIX.items():
        for p in prefixes:
            lp = p.lower()
            if n == lp:
                return slug
            if lp.endswith('_') and n.startswith(lp):
                return slug
            if n.startswith(lp) and (len(n) == len(lp) or n[len(lp)] in '_'):
                return slug
    return 'other'


def first_sentence(desc, maxlen):
    if not desc:
        return ''
    d = str(desc).strip()
    parts = re.split(r'(?<=[。！？.!?])\s|\n', d, maxsplit=1)
    s = (parts[0] if parts else d).strip()
    return s if len(s) <= maxlen else s[:maxlen] + '…'


# ── 会话指纹（代理无法直接拿到 sessionId，从消息推断）─────
_SESSION_STABLE_PAT = re.compile(
    r'(Time sampled[^\n]*|今天的日期[^\n]*|currentDate[^\n]*'
    r'|\b1[6-9]\d{11}\b|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-'
    r'[0-9a-f]{4}-[0-9a-f]{12})', re.I)


def _stable(text):
    """去掉动态部分，保留稳定骨架。"""
    return _SESSION_STABLE_PAT.sub('<x>', str(text or ''))


# 显式会话 ID 的合法字符（防注入、防超长）
_SID_RE = re.compile(r'[^0-9A-Za-z_:-]')


def sanitize_sid(raw, maxlen=64):
    """清洗客户端传来的会话 ID。"""
    if not raw:
        return ''
    t = str(raw).strip()
    if not t:
        return ''
    t = _SID_RE.sub('', t)
    return t[:maxlen]


def resolve_session_id(messages, headers=None, body=None):
    """解析会话 ID，三级优先级。

    ① 显式 ID（请求头 / body 字段）—— 最可靠，客户端可控
    ② 客户端标识 + 首条 user —— 客户端能带 client 但不会生成 ID 时
    ③ system + 首条 user 指纹 —— 兜底

    返回 (sid, source)
    """
    headers = headers or {}
    body = body or {}

    def _hdr(name):
        try:
            return headers.get(name) or ''
        except Exception:
            return ''

    # ① 显式
    for cand in (_hdr('x-glassbox-session'),
                 _hdr('x-session-id'),
                 body.get('session'),
                 body.get('session_id'),
                 body.get('conversation_id')):
        sid = sanitize_sid(cand)
        if sid:
            return 'sid-' + sid, 'explicit'

    # ② 客户端标识 + 首条 user
    client = sanitize_sid(_hdr('x-glassbox-client'), 32)
    if client:
        fp = session_fingerprint(messages)
        core = fp[3:] if fp.startswith('fp-') else fp
        return f'sid-{client}-{core}', 'client'

    # ③ 指纹兜底
    return session_fingerprint(messages), 'fingerprint'


def session_fingerprint(messages):
    """推断会话指纹。

    **只用 system 骨架**，不看 user 消息 —— 因为同一客户端的连续对话，
    system 提示词稳定，而 user 首问各不相同。

    实测教训：早先用「system + 首条 user」导致同会话的两轮被判成
    两个不同会话，存进去的历史查不到。

    依据（两段拼接）：
      · system 稳定骨架   —— 区分不同客户端/工作区
      · 首条 user 稳定骨架 —— 区分同一客户端的多个会话

    **为什么必须带首条 user**：
      实测所有 DSH 会话的 system 提示词骨架完全相同，
      只用 system 会让所有会话共用一个指纹，数据互相污染
      （曾出现测试数据与真实会话混在同一 session_id 下）。

    稳定性保证：
      · 首条 user 只在会话建立时出现一次，后续轮次都在历史里，
        所以同一会话每轮算出来的值一致。
      · _stable() 去掉时间戳/uuid，避免动态内容影响。
    """
    if not isinstance(messages, list):
        return 'anon'

    sys_part = ''
    first_user = ''
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get('role')
        c = m.get('content')
        text = c if isinstance(c, str) else ''
        if not text and isinstance(c, list):
            text = ' '.join(p.get('text', '') for p in c
                            if isinstance(p, dict) and p.get('text'))
        if not text:
            continue
        if role in ('system', 'developer') and not sys_part:
            sys_part = _stable(text)[:2000]
        elif role == 'user' and not first_user:
            # 跳过内部请求（标题生成等），它们不是会话的真正起点
            hit, _ = detect_internal(text)
            if not hit:
                first_user = _stable(text)[:200]
        if sys_part and first_user:
            break

    if not sys_part and not first_user:
        return 'anon'

    raw = sys_part + '||' + first_user
    return 'fp-' + hashlib.sha256(
        raw.encode('utf-8', 'replace')).hexdigest()[:16]


# ── 用户任务提取 ─────────────────────────────────────────
# 客户端内部请求特征（不是真实用户任务，不应参与治理统计）
INTERNAL_PATTERNS = [
    (r'generate the session title', '会话标题生成'),
    (r'session title from this json', '会话标题生成'),
    (r'生成.*会话标题', '会话标题生成'),
    (r'summarize.*conversation.*title', '会话标题生成'),
    (r'you are a title generator', '会话标题生成'),
    (r'write a short title', '会话标题生成'),
]


def detect_internal(text):
    """识别客户端内部请求。返回 (是否内部, 类型)。"""
    t = str(text or '').lower()[:300]
    for pat, kind in INTERNAL_PATTERNS:
        if __import__('re').search(pat, t):
            return True, kind
    return False, ''


def system_text_of(messages, maxlen=1200):
    """取第一条 system/developer 的文本（原始，治理前）。"""
    if not isinstance(messages, list):
        return ''
    for m in messages:
        if not isinstance(m, dict):
            continue
        if m.get('role') not in ('system', 'developer'):
            continue
        c = m.get('content')
        text = c if isinstance(c, str) else ''
        if not text and isinstance(c, list):
            text = '\n'.join(p.get('text', '') for p in c
                              if isinstance(p, dict) and p.get('text'))
        if text:
            return text[:maxlen]
    return ''


def user_text_of(messages):
    if not isinstance(messages, list):
        return ''
    for m in reversed(messages):
        if not isinstance(m, dict):
            continue
        if m.get('role') != 'user':
            continue
        c = m.get('content')
        if isinstance(c, str):
            return c
        if isinstance(c, list):
            parts = [p.get('text', '') for p in c
                     if isinstance(p, dict) and p.get('text')]
            if parts:
                return '\n'.join(parts)
    return ''


# ── 评分：分片 + 并发 ────────────────────────────────────
def _post_json(url, sk, body, timeout):
    data = json.dumps(body, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        url.rstrip('/') + '/chat/completions', data=data, method='POST',
        headers={'Content-Type': 'application/json',
                 **({'Authorization': 'Bearer ' + sk} if sk else {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8', 'replace'))


def _parse_scores(text, n):
    """从模型回复解析分数数组。"""
    nums = [int(x) for x in re.findall(r'\b\d{1,3}\b', text or '')
            if 0 <= int(x) <= 100]
    if len(nums) < max(1, int(n * 0.8)):
        return None
    return nums[:n]


def score_chunk(cfg, task, chunk):
    """给一片工具打分。chunk = [(name, desc)]，返回 {name: score}。"""
    sc = cfg['scoring']
    lines = [f'{i+1}. {n} - {d}' for i, (n, d) in enumerate(chunk)]
    prompt = (
        '任务：为每个工具打 0-100 分，表示它与用户任务的关联度。\n'
        '规则：90+ 直接需要；60-89 可能有用；30-59 边缘；0-29 无关。\n'
        f'输出：按顺序只给 {len(chunk)} 个数字，逗号分隔，不要其他内容。\n\n'
        f'用户任务：{task[:1200]}\n\n工具：\n' + '\n'.join(lines))

    body = {
        'model': sc['model'],
        'messages': [{'role': 'user', 'content': prompt}],
        'max_tokens': min(1024, 48 + len(chunk) * 8),
        'temperature': 0,
        'stream': False,
    }
    r = _post_json(sc['url'], sc.get('sk'), body, sc['timeoutMs'] / 1000)
    text = ((r.get('choices') or [{}])[0].get('message') or {}).get('content') or ''
    nums = _parse_scores(text, len(chunk))
    if nums is None:
        raise ValueError(f'分数解析失败（{len(chunk)} 工具）')

    out = {}
    for i, (name, _d) in enumerate(chunk):
        out[name] = nums[i] if i < len(nums) else 0
    return out


def score_tools(cfg, task, tools):
    """分片并发打分。

    返回 {name: score}；失败的工具不出现在结果里（调用方按 0 处理）。
    """
    sc = cfg['scoring']
    if not sc.get('enabled') or not tools:
        return {}

    # 缓存键：工具名排序 + 任务前 200 字
    names_key = hashlib.sha256(
        '|'.join(sorted(t[0] for t in tools)).encode()).hexdigest()[:16]
    task_key = hashlib.sha256(task[:200].encode()).hexdigest()[:8]
    ck = names_key + ':' + task_key

    ttl = int(cfg['governance'].get('cacheTtlSec', 3600))
    now = int(time.time())

    # 1) 内存缓存（最快）
    with CACHE_LOCK:
        hit = SCORE_CACHE.get(ck)
        if hit and (now - hit['at']) < ttl:
            log(f'评分缓存命中[内存]（{len(hit["scores"])} 工具）')
            return dict(hit['scores'])

    # 2) SQLite 缓存（跨重启）
    try:
        conn = RS.connect()
        try:
            RS.purge_expired(conn)
            row = conn.execute(
                'SELECT scores FROM score_cache WHERE cache_key=?', (ck,)).fetchone()
            if row:
                conn.execute(
                    'UPDATE score_cache SET last_accessed=? WHERE cache_key=?',
                    (now, ck))
                conn.commit()
                scores_db = json.loads(row[0])
                log(f'评分缓存命中[SQLite]（{len(scores_db)} 工具）')
                with CACHE_LOCK:
                    SCORE_CACHE[ck] = {'scores': dict(scores_db), 'at': now}
                return scores_db
        finally:
            conn.close()
    except Exception as e:
        log(f'SQLite 缓存读取失败（忽略）: {e}')

    # ── 后端分流：laya 一次请求全工具（其最优用法），openai 分片并发 ──
    backend = str(sc.get('backend') or 'openai').lower()

    if backend == 'laya':
        # laya 单次请求处理全部工具，无需分片
        per = len(tools)
        conc = 1
    else:
        per = max(5, int(sc['maxPerChunk']))
        conc = max(1, int(sc['concurrency']))
    chunks = [tools[i:i + per] for i in range(0, len(tools), per)]

    t0 = time.time()
    scores = {}
    failed = 0

    def _run_chunk(chunk):
        if backend == 'laya':
            from llm import score_laya
            return score_laya.score_chunk_laya(cfg, task, chunk)
        return score_chunk(cfg, task, chunk)

    with ThreadPoolExecutor(max_workers=conc) as ex:
        futs = {ex.submit(_run_chunk, c): i
                for i, c in enumerate(chunks)}
        for f in as_completed(futs):
            try:
                scores.update(f.result())
            except Exception as e:
                failed += 1
                if failed <= 2:
                    log(f'评分片失败: {e}')

    ms = int((time.time() - t0) * 1000)
    with STATS_LOCK_UPDATE() as s:
        s['scoringCalls'] += len(chunks)
        s['scoringMs'] += ms

    log(f'评分完成[{backend}] {len(tools)} 工具 / {len(chunks)} 片 / '
        f'并发{conc} | {ms}ms | 失败{failed}片')

    if scores and failed < len(chunks):
        with CACHE_LOCK:
            SCORE_CACHE[ck] = {'scores': dict(scores), 'at': now}
            for k in [k for k, v in SCORE_CACHE.items()
                      if now - v['at'] > ttl * 2]:
                SCORE_CACHE.pop(k, None)
        # 持久化到 SQLite
        try:
            conn = RS.connect()
            try:
                conn.execute(
                    'INSERT OR REPLACE INTO score_cache'
                    '(cache_key,scores,created_at,ttl_seconds,last_accessed,max_lifetime)'
                    ' VALUES(?,?,?,?,?,?)',
                    (ck, json.dumps(scores, ensure_ascii=False),
                     now, ttl, now, ttl * 4))
                conn.commit()
            finally:
                conn.close()
        except Exception as e:
            log(f'SQLite 缓存写入失败（忽略）: {e}')

    return scores


class STATS_LOCK_UPDATE:
    def __enter__(self):
        LOCK.acquire()
        return STATS

    def __exit__(self, *a):
        LOCK.release()
        return False


# ── 成本事件聚合 ─────────────────────────────────────────
BIZ_RULES = [
    ('编译构建', ('编译', '构建', 'cargo', 'build', 'compile', 'make', '链接')),
    ('数据库', ('数据库', 'sql', 'mysql', 'postgres', '迁移', 'migrate', '表')),
    ('逆向分析', ('逆向', '脱壳', '反编译', 'apk', 'ida', 'frida', '加固')),
    ('测试验证', ('测试', 'pytest', '单测', '覆盖率', 'test')),
    ('文档写作', ('文档', 'readme', '注释', '说明', 'markdown')),
    ('部署运维', ('部署', 'docker', 'k8s', '容器', '上线', '运维', 'systemd')),
    ('网络接口', ('接口', '网络', 'http', '端口', '网关', 'baseurl', 'api')),
    ('语音视觉', ('语音', 'tts', '播报', '视觉', '截图', '图像')),
    ('记忆检索', ('记忆', 'rag', '检索', '向量', '索引', '知识库')),
    ('提示词治理', ('提示词', '治理', 'token', '压缩', '上下文', '成本')),
    ('插件开发', ('插件', 'plugin', '技能', 'skill', '扩展')),
    ('性能优化', ('性能', '缓存', '优化', '加速', '命中率')),
]


def classify_task(task):
    """按任务文本判定业务主题。"""
    t = str(task or '').lower()
    for name, kws in BIZ_RULES:
        for k in kws:
            if k in t:
                return name
    return '其他'


def load_cost_events(limit=200):
    """读成本事件（从 JSONL 尾部取）。"""
    if not os.path.exists(ARCHIVE):
        return []
    out = []
    try:
        with open(ARCHIVE, encoding='utf-8') as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if e.get('ev') == 'cost':
                    out.append(e)
    except OSError:
        return []
    return out[-limit:] if limit else out


def aggregate_cost(events):
    """聚合成本数据：总体 + 按主题 + 明细列表。"""
    if not events:
        return {
            'empty': True,
            'note': '暂无成本记录。发起一次对话后这里会出现数据。',
            'byBiz': [], 'items': [],
            'total': {'before': 0, 'after': 0, 'saved': 0, 'pct': 0,
                      'requests': 0},
        }

    def tok(u):
        return int(u / 1.8)

    tot_b = tot_a = 0
    biz_map = {}
    internal_cnt = 0
    internal_b = internal_a = 0

    items = []
    for e in events:
        t = e.get('total') or {}
        b = int(t.get('before') or 0)
        a = int(t.get('after') or 0)

        # 内部请求（会话标题生成等）单独统计，不进业务主题
        if e.get('isInternal'):
            internal_cnt += 1
            internal_b += b
            internal_a += a
            continue

        tot_b += b
        tot_a += a

        biz = classify_task(e.get('task'))
        m = biz_map.setdefault(biz, {
            'biz': biz, 'requests': 0,
            'before': 0, 'after': 0,
            'sysBefore': 0, 'sysAfter': 0,
            'toolsBefore': 0, 'toolsAfter': 0,
            'histBefore': 0, 'histAfter': 0,
            'systemMode': '', 'historyMode': '',
        })
        m['requests'] += 1
        m['before'] += b
        m['after'] += a

        sy = e.get('system') or {}
        tl = e.get('tools') or {}
        hs = e.get('history') or {}
        m['sysBefore'] += int(sy.get('before') or 0)
        m['sysAfter'] += int(sy.get('after') or 0)
        m['toolsBefore'] += int(tl.get('before') or 0)
        m['toolsAfter'] += int(tl.get('after') or 0)
        m['coreAdded'] = m.get('coreAdded', 0) + int(tl.get('coreAdded') or 0)
        m['histBefore'] += int(hs.get('before') or 0)
        m['histAfter'] += int(hs.get('after') or 0)
        if sy.get('mode'):
            m['systemMode'] = sy['mode']
        if hs.get('mode'):
            m['historyMode'] = hs['mode']

        # 明细（倒序，最新在前）
        items.append({
            'at': e.get('at'),
            'task': e.get('task') or '',
            'biz': biz,
            'session': e.get('session') or '',
            'before': b, 'after': a,
            'savedPct': round((1 - a / b) * 100, 1) if b else 0,
            'tokBefore': tok(b), 'tokAfter': tok(a),
            'consists': {
                'system': {'before': int(sy.get('before') or 0),
                           'after': int(sy.get('after') or 0),
                           'mode': sy.get('mode') or ''},
                'tools': {'before': int(tl.get('before') or 0),
                          'after': int(tl.get('after') or 0),
                          'coreAdded': int(tl.get('coreAdded') or 0),
                          'coreCount': tl.get('coreCount') or 0,
                          'countBefore': tl.get('countBefore'),
                          'countAfter': tl.get('countAfter')},
                'history': {'before': int(hs.get('before') or 0),
                            'after': int(hs.get('after') or 0),
                            'mode': hs.get('mode') or '',
                            'quantified': hs.get('quantified') or 0},
            },
            'submit': int(t.get('submit') or 0),
            'coreAdded': int(t.get('coreAdded') or 0),
            'sample': e.get('sample') or {},
            'isInternal': bool(e.get('isInternal')),
            'internalKind': e.get('internalKind') or '',
            'model': e.get('model') or '',
            'ms': e.get('ms') or 0,
        })

    items.reverse()

    by_biz = []
    for m in biz_map.values():
        b, a = m['before'], m['after']
        by_biz.append({
            'biz': m['biz'],
            'requests': m['requests'],
            'before': b, 'after': a,
            'tokBefore': tok(b), 'tokAfter': tok(a),
            'saved': b - a,
            'savedPct': round((1 - a / b) * 100, 1) if b else 0,
            'consists': {
                'system': {'before': m['sysBefore'], 'after': m['sysAfter'],
                           'mode': m['systemMode']},
                'tools': {'before': m['toolsBefore'],
                          'after': m['toolsAfter'],
                          'coreAdded': m.get('coreAdded', 0)},
                'history': {'before': m['histBefore'],
                            'after': m['histAfter'],
                            'mode': m['historyMode']},
            },
        })
    by_biz.sort(key=lambda x: -x['before'])

    return {
        'empty': False,
        'total': {
            'before': tot_b, 'after': tot_a,
            'tokBefore': tok(tot_b), 'tokAfter': tok(tot_a),
            'saved': tot_b - tot_a,
            'pct': round((1 - tot_a / tot_b) * 100, 1) if tot_b else 0,
            'requests': len(events) - internal_cnt,
        },
        'internal': {
            'requests': internal_cnt,
            'before': internal_b, 'after': internal_a,
            'note': '客户端内部请求（会话标题生成等），不参与业务治理统计',
        },
        'byBiz': by_biz,
        'items': items[:100],
        'currency': '单位（UTF-16 码元）；token ≈ 单位 / 1.8',
    }


# ── 体积测量 ─────────────────────────────────────────────
def units_of(obj):
    """把对象序列化后算 UTF-16 单位数（与 token 换算口径一致）。"""
    try:
        return len(json.dumps(obj, ensure_ascii=False)) if not isinstance(
            obj, str) else len(obj)
    except (TypeError, ValueError):
        return 0


def msg_units(messages):
    """一组消息的总体积。"""
    return units_of(messages or [])


def split_units(messages):
    """拆分 system 部分与非 system 部分。"""
    sys_u = hist_u = 0
    for m in (messages or []):
        if not isinstance(m, dict):
            continue
        u = units_of(m)
        if m.get('role') in ('system', 'developer'):
            sys_u += u
        else:
            hist_u += u
    return sys_u, hist_u


# ── 系统提示词治理 ───────────────────────────────────────
# 核心：客户端注入的 system 提示词含大量品牌自述/运行时噪音，
#       替换为固定提示词后：
#         ① 大幅省 token（实测客户端可达 13 万单位）
#         ② **前缀完全一致 → 工作模型前缀缓存命中率极高**

def govern_system(messages, gov):
    """治理 system / developer 消息。

    三种模式：
      replace  用配置的固定提示词整体替换（省 token 最多，缓存最好）
      extract  只保留含安全关键词的片段（折中）
      keep     不动

    返回 (新 messages, 统计)
    """
    mode = gov.get('systemMode', 'keep')
    if mode == 'keep' or not isinstance(messages, list):
        return messages, None

    sys_idx = [i for i, m in enumerate(messages)
               if isinstance(m, dict) and m.get('role') in ('system', 'developer')]
    if not sys_idx:
        return messages, None

    orig_units = sum(
        len(json.dumps(messages[i], ensure_ascii=False)) for i in sys_idx)
    orig_count = len(sys_idx)

    if mode == 'replace':
        fixed = gov.get('systemPrompt') or ''
        if not fixed.strip():
            return messages, None      # 未配置则不替换
        # 每轮前缀完全一致 → 缓存命中
        new_msgs = [m for i, m in enumerate(messages) if i not in set(sys_idx)]
        new_msgs = [{'role': 'system', 'content': fixed}] + new_msgs
        stat = {'mode': 'replace', 'from': orig_count, 'to': 1,
                'origUnits': orig_units, 'newUnits': len(fixed)}
        return new_msgs, stat

    if mode == 'extract':
        kws = [str(k).lower() for k in (gov.get('systemExtractKeep') or [])]
        kept = []
        for i in sys_idx:
            m = messages[i]
            c = m.get('content')
            text = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
            low = text.lower()
            if any(k in low for k in kws):
                kept.append(m)
        # 若一条都没留下来，保留第一条避免裸奔
        if not kept:
            kept = [messages[sys_idx[0]]]

        # 截短（只保留命中关键词附近的段落）
        trimmed = []
        for m in kept:
            c = m.get('content')
            if isinstance(c, str) and len(c) > 2000:
                lines = c.split('\n')
                sel = [ln for ln in lines
                       if any(k in ln.lower() for k in kws)]
                txt = '\n'.join(sel)[:2000] if sel else c[:2000]
                trimmed.append({**m, 'content': txt})
            else:
                trimmed.append(m)

        new_msgs = trimmed + [m for i, m in enumerate(messages)
                              if i not in set(sys_idx)]
        new_units = sum(len(json.dumps(m, ensure_ascii=False)) for m in trimmed)
        return new_msgs, {'mode': 'extract', 'from': orig_count,
                          'to': len(trimmed), 'origUnits': orig_units,
                          'newUnits': new_units}

    return messages, None


# ── 提示词治理 ───────────────────────────────────────────
def clean_messages(messages, gov):
    if gov.get('promptMode') == 'off' or not isinstance(messages, list):
        return messages
    pats = [re.compile(r'\n{4,}')]
    seen = set()
    out = []
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        c = m.get('content')
        if not isinstance(c, str):
            out.append(m)
            continue
        text = c
        for p in pats:
            text = p.sub('\n\n', text)
        if m.get('role') == 'user':
            key = text.strip()[:400]
            if key and key in seen:
                continue
            if key:
                seen.add(key)
            mx = gov.get('maxUserChars', 12000)
            if len(text) > mx:
                head = int(mx * 0.75)
                tail = mx - head - 30
                text = (text[:head] + f'\n…[截断 {len(text)-head-tail} 字符]…\n'
                        + text[-tail:])
        out.append({**m, 'content': text} if text != c else m)
    return out


# ── 档案 ─────────────────────────────────────────────────
def record(entry):
    try:
        os.makedirs(os.path.dirname(ARCHIVE), exist_ok=True)
        with open(ARCHIVE, 'a', encoding='utf-8', newline='\n') as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + '\n')
    except OSError:
        pass


# ── HTTP 代理 ────────────────────────────────────────────
class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'
    dry_run = False

    def log_message(self, *a):
        pass

    # ── 客户端接入鉴权（单一 SK）──
    def check_client_sk(self):
        """校验客户端携带的 SK。

        规则：
          · requireSk=false → 不校验（仅限本机）
          · requireSk=true  → 必须带 Bearer <proxy.sk>
        管理端点 /admin 与 /health 不受此限，避免配置错误锁死。
        """
        cfg = CFG.load()
        px = cfg.get('proxy') or {}

        # 管理/健康端点豁免
        path = self.path.split('?', 1)[0]
        if path.startswith('/admin') or path in ('/health', '/'):
            return True

        if not px.get('requireSk'):
            return True

        expect = str(px.get('sk') or '')
        if not expect:
            # requireSk=true 但没设 sk → 拒绝（配置错误，fail closed）
            self.send_json(401, {'error': {
                'message': '代理已开启鉴权但未配置 SK，请在 /admin 设置'}})
            return False

        auth = self.headers.get('authorization') or ''
        token = ''
        if auth.lower().startswith('bearer '):
            token = auth[7:].strip()
        if not token:
            # 兼容 x-api-key 头（部分客户端用它）
            token = (self.headers.get('x-api-key') or '').strip()

        import hmac as _hmac
        ok = _hmac.compare_digest(token, expect)
        if not ok:
            log(f'鉴权失败: 来自 {self.client_address[0]} 的请求')
            self.send_json(401, {'error': {
                'message': 'invalid api key',
                'type': 'authentication_error'}})
            return False
        return True

    # ── 路由 ──
    def do_GET(self):
        if not self.check_client_sk():
            return
        # 剥离 query string 后匹配路由
        p = self.path.split('?', 1)[0].rstrip('/')
        if p.endswith('/models'):
            self.serve_models()
        elif p in ('/v1/stats', '/stats'):
            self.send_json(200, self.stats())
        elif p in ('/health', '', '/v1'):
            cfg = CFG.load()
            ok, probs = CFG.validate(cfg)
            self.send_json(200, {
                'status': 'ok' if ok else 'config-invalid',
                'name': GLASSBOX_NAME,
                'alias': GLASSBOX_ALIAS,
                'description': GLASSBOX_DESC,
                'problems': probs,
                'scoring': cfg['scoring']['model'],
                'working': cfg['working']['model'],
            })
        elif p.startswith('/admin/static/'):
            self.serve_static(p[len('/admin/static/'):])
        elif p in ('/admin', '/v1/admin'):
            self.serve_admin()
        elif p == '/admin/rag/records':
            self.handle_rag_records()
        elif p == '/admin/rag/body':
            self.handle_rag_record_body()
        elif p == '/admin/rag/topics':
            self.handle_rag_topics()
        elif p == '/admin/cost':
            self.handle_cost()
        elif p == '/admin/endpoint':
            self.handle_endpoint_info()
        elif p.startswith('/admin/scoring/local/'):
            self.handle_scoring_local(p.rsplit('/', 1)[-1])
        elif p == '/admin/models/probe':
            self.handle_models_probe()
        elif p == '/admin/selfevo':
            self.handle_selfevo()
        elif p == '/admin/version':
            self.handle_version()
        elif p == '/admin/toolset':
            self.handle_toolset()
        elif p == '/admin/tool/list':
            self.handle_tool_list()
        elif p == '/admin/permissions':
            self.handle_permissions()
        elif p == '/admin/runtime':
            self.handle_runtime(None, None)
        elif p == '/admin/deps':
            self.handle_deps(None, False)
        elif p == '/admin/paths':
            self.handle_paths()
        elif p == '/admin/laya/probe':
            self.handle_laya_probe()
        elif p == '/admin/embedding/probe':
            self.handle_embedding_probe()
        elif p == '/admin/env':
            self.handle_env_check()
        elif p in ('/v1/rag/search', '/rag/search'):
            self.handle_rag_search()
        elif p in ('/v1/rag/ask', '/rag/ask'):
            self.handle_rag_ask()
        elif p == '/admin/config':
            cfg = CFG.load()
            safe = copy.deepcopy(cfg)
            for sec in ('proxy', 'scoring', 'working'):
                if sec in safe and isinstance(safe[sec], dict):
                    safe[sec]['sk'] = CFG.mask_sk(safe[sec].get('sk'))
            self.send_json(200, safe)
        else:
            self.send_json(404, {'error': {'message': 'not found'}})

    def do_POST(self):
        if not self.check_client_sk():
            return
        p = self.path.split('?', 1)[0].rstrip('/')
        n = int(self.headers.get('content-length') or 0)
        raw = self.rfile.read(n) if n else b''

        if p == '/admin/config':
            self.handle_config_save(raw)
            return
        if p == '/admin/restart':
            self.handle_restart()
            return
        if p == '/admin/rag/score':
            self.handle_rag_score(raw)
            return
        if p == '/admin/rag/consolidate':
            self.handle_rag_consolidate(raw)
            return
        if p.startswith('/admin/scoring/local/'):
            self.handle_scoring_local(p.rsplit('/', 1)[-1], raw)
            return
        if p == '/admin/models/probe':
            self.handle_models_probe(raw)
            return
        if p == '/admin/selfevo/action':
            self.handle_selfevo(raw, action=True)
            return
        if p == '/admin/tool/exec':
            self.handle_tool_exec(raw)
            return
        if p == '/admin/runtime/action':
            self.handle_runtime(raw, 'act')
            return
        if p == '/admin/deps/install':
            self.handle_deps(raw, True)
            return
        if p == '/admin/laya/deploy':
            self.handle_laya_deploy(raw)
            return
        if p == '/admin/rag/autoscore':
            self.handle_rag_autoscore(raw)
            return
        if p == '/admin/rag/clean':
            self.handle_rag_clean(raw)
            return
        if p == '/admin/cost/clear':
            self.handle_cost_clear()
            return
        if p == '/admin/env':
            self.handle_env_action(raw)
            return
        if p in ('/v1/rag/search', '/rag/search'):
            self.handle_rag_search(raw)
            return
        if p in ('/v1/rag/ask', '/rag/ask'):
            self.handle_rag_ask(raw)
            return
        if not p.endswith('/chat/completions'):
            self.send_json(404, {'error': {'message': 'not found'}})
            return
        try:
            body = json.loads(raw.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self.send_json(400, {'error': {'message': f'bad json: {e}'}})
            return
        self.handle_chat(body)

    # ── 主流程 ──
    def handle_chat(self, body):
        cfg = CFG.load()
        ok, probs = CFG.validate(cfg)
        if not ok:
            self.send_json(500, {'error': {
                'message': '代理配置无效: ' + '; '.join(probs)}})
            return

        t0 = time.time()
        gov = cfg['governance']
        orig_bytes = len(json.dumps(body, ensure_ascii=False))

        # ── 成本追踪：记录治理前各环节体积 ──
        raw_messages = body.get('messages') or []
        raw_tools = body.get('tools') or []
        cost_sys0, cost_hist0 = split_units(raw_messages)
        cost_tools0 = units_of(raw_tools)
        # 治理前的原始系统提示词（供面板对比展示）
        sys_before_text = system_text_of(raw_messages, 1200)

        messages = clean_messages(body.get('messages'), gov)

        # ── 系统提示词治理（省 token + 保前缀缓存）──
        sys_stat = None
        messages, sys_stat = govern_system(messages, gov)
        if sys_stat:
            pct = ((sys_stat['origUnits'] - sys_stat['newUnits']) /
                   max(sys_stat['origUnits'], 1) * 100)
            log(f'系统提示词 {sys_stat["mode"]}: {sys_stat["from"]}→{sys_stat["to"]} 条 '
                f'| {sys_stat["origUnits"]}→{sys_stat["newUnits"]} 单位 '
                f'(省{pct:.1f}%)')

        cost_sys1 = split_units(messages)[0]

        task = user_text_of(messages)

        # ── 客户端是否自执行全部工具 ──
        # X-GlassBox-Client-Exec: 1 表示客户端自带执行能力，
        # 所有 tool_calls 都回给它，服务端只做治理不做执行。
        _ce = str(self.headers.get('x-glassbox-client-exec') or '').strip()
        client_exec = _ce in ('1', 'true', 'yes', 'on')

        # ── 权限模式（影响 fs_* / exec 工具的可用范围）──
        try:
            from core import permissions as PERM
            _pmode = PERM.current(cfg)
        except Exception:
            _pmode = 'normal'

        # ── 会话标识 + 历史量化（会话隔离）──
        # 优先客户端显式传的 ID，其次客户端标识，最后指纹推断
        sid, sid_src = resolve_session_id(
            messages, self.headers, body)
        if sid_src != 'fingerprint':
            log(f'会话标识[{sid_src}]: {sid}')

        # 服务端按 SID 补历史：让"会话隔离"真正意味着"历史能找回"
        if gov.get('historyInjectFromStore'):
            try:
                messages, injected = self._load_history_from_store(
                    sid, messages, gov)
                if injected:
                    log(f'从库补历史 {injected} 条（sid={sid}）')
            except Exception as e:
                log(f'补历史失败（忽略）: {e}')
        history_note = None
        if gov.get('historyEnabled', True) and isinstance(messages, list):
            try:
                history_note = self.quantify_history(sid, messages, gov, task)
                # 应用替换：历史 → 摘要索引表
                if history_note and history_note.get('messages'):
                    messages = history_note['messages']
                    log(f'历史已替换：{len(messages)} 条消息 / '
                        f'{history_note["newUnits"]} 单位')
            except Exception as e:
                log(f'历史量化失败（忽略）: {e}')

        # ── 工具治理 ──
        raw_tools = body.get('tools') or []
        tools_out = raw_tools
        n_before = n_after = 0
        if raw_tools and gov.get('toolsMode') != 'off':
            n_before = len(raw_tools)
            # 提取 (name, desc) 供评分
            named = []
            for t in raw_tools:
                fn = t.get('function') if isinstance(t.get('function'), dict) else t
                nm = fn.get('name', '')
                ds = first_sentence(fn.get('description'), gov.get('maxToolDesc', 180))
                named.append((nm, ds))

            # 业务预筛（可选）
            allowed = set(PRESET_BIZ.get(gov.get('preset'), PRESET_BIZ['all']))
            if gov.get('preset') != 'all':
                named = [(n, d) for n, d in named if biz_of(n) in allowed]

            # 评分
            # 工具少时不值得调模型：1 个工具评分实测耗时 6.4 秒，
            # 而结果一定是全留（没有可比较的对象）。
            min_score_count = int(gov.get('minScoreCount', 4))
            if len(named) <= min_score_count or not task:
                scores = {}
                log(f'工具数 {len(named)} ≤ {min_score_count}，跳过评分直接保留')
            else:
                scores = score_tools(cfg, task, named)
            # 阈值按后端取：优先用 thresholdByBackend[backend]，
            # 没有则回退到通用 threshold（保持向后兼容）
            _sc = cfg['scoring']
            _be = str(_sc.get('backend') or 'openai').lower()
            _tbb = _sc.get('thresholdByBackend') or {}
            thr = int(_tbb.get(_be, _sc.get('threshold', 80)))

            # 重建 kept（按 named 顺序，保证与评分对齐）
            name2tool = {}
            for t in raw_tools:
                fn = t.get('function') if isinstance(t.get('function'), dict) else t
                name2tool[fn.get('name', '')] = t

            kept = []
            for nm, ds in named:
                orig = name2tool.get(nm)
                if orig is None:
                    continue
                s = scores.get(nm)
                is_core = biz_of(nm) == 'core'
                # core 兜底；评分缺失（None）也保留，避免误杀
                if is_core or s is None or s >= thr:
                    fn = orig.get('function') if isinstance(orig.get('function'), dict) else orig
                    # 压缩参数：保留参数名与类型，丢弃嵌套 desc/schema
                    # 关键：不能清空 properties，否则模型无法传参
                    src_params = fn.get('parameters') or {}
                    src_props = src_params.get('properties') or {}
                    src_req = set(src_params.get('required') or [])
                    slim_props = {}
                    for pk, pv in src_props.items():
                        pt = pv.get('type') if isinstance(pv, dict) else 'string'
                        slim_props[pk] = {'type': pt or 'string'}
                    new_params = {'type': 'object', 'properties': slim_props}
                    if src_req:
                        new_params['required'] = [k for k in slim_props
                                                  if k in src_req]
                    kept.append({'type': 'function', 'function': {
                        'name': nm,
                        'description': ds,
                        'parameters': new_params,
                    }})
            # 兜底：评分把所有工具剃光时，至少留分数最高的几个，
            # 否则模型失去全部能力（实测出现过 1→0）。
            if not kept and named:
                min_keep = max(1, min(int(gov.get('minKeepTools', 3)), len(named)))
                ranked = sorted(
                    named,
                    key=lambda x: -(scores.get(x[0]) or 0))[:min_keep]
                for nm, ds in ranked:
                    orig = name2tool.get(nm)
                    if orig is None:
                        continue
                    fn = orig.get('function') if isinstance(
                        orig.get('function'), dict) else orig
                    src_params = fn.get('parameters') or {}
                    src_props = src_params.get('properties') or {}
                    src_req = set(src_params.get('required') or [])
                    slim = {}
                    for pk, pv in src_props.items():
                        pt = pv.get('type') if isinstance(pv, dict) else 'string'
                        slim[pk] = {'type': pt or 'string'}
                    np_ = {'type': 'object', 'properties': slim}
                    if src_req:
                        np_['required'] = [k for k in slim if k in src_req]
                    kept.append({'type': 'function', 'function': {
                        'name': nm, 'description': ds, 'parameters': np_}})
                log(f'工具被全剔除，兜底保留 {len(kept)} 个（{", ".join(n for n, _ in ranked)}）')

            tools_out = kept
            n_after = len(kept)

        # ── 预检：历史库有内容才注入 rag_* 工具 ──
        # 业务原则：RAG 是记忆辅助，不是必经关卡。
        # 历史为空时注入检索工具，模型会反复空转（实测连调 6 轮全空，
        # 耗尽轮次后给用户返回空回复），反而妨碍它用自身知识作答。
        rag_available = False
        hist_count = 0
        if gov.get('coreToolsEnabled', True):
            try:
                _pc = RS.connect()
                try:
                    hist_count = _pc.execute(
                        'SELECT COUNT(*) FROM records_v2 WHERE session_id=?',
                        (sid,)).fetchone()[0]
                    min_rec = int(gov.get('ragMinRecords', 3))
                    rag_available = hist_count >= min_rec
                finally:
                    _pc.close()
            except Exception as e:
                # 预检失败不阻断业务：宁可注入也别让用户用不了
                log(f'RAG 预检失败（默认注入）: {e}')
                rag_available = True

        # ── 合并本组件核心工具 + 同步工具索引 ──
        core_added = 0
        core_units = 0
        # ★ injected：本次真正由 GlassBox 注入的工具名。
        #   只有这些工具的执行权归 GlassBox；客户端自带的同名工具
        #   （Chat UI 的 fs_* / 外部客户端的 read/write）一律转交客户端。
        #   这是「执行权归提供者」原则的唯一依据。
        injected = set()
        if gov.get('coreToolsEnabled', True) and rag_available:
            before_merge = units_of(tools_out)
            tools_out, injected = CT.merge_into(tools_out, return_names=True)
            core_added = len(injected)
            core_units = units_of(tools_out) - before_merge
            out_tools = tools_out
            log(f'会话历史 {hist_count} 条 → 注入 {core_added} 个工具'
                f'（{", ".join(sorted(injected)) if injected else "无"}）')
        else:
            out_tools = tools_out
            if gov.get('coreToolsEnabled', True):
                log(f'会话历史仅 {hist_count} 条 → 不注入 rag 工具'
                    f'（模型直接用自身知识作答）')

        # 每次治理都同步工具索引（去重后入库）
        try:
            _tc = RS.connect()
            try:
                st = RS.sync_tool_registry(_tc, out_tools, source='client')
                if n_before:
                    RS.save_tool_scores(_tc, scores if 'scores' in dir() else {}, task)
                log(f'工具索引同步: 新增{st["new"]} 更新{st["updated"]} '
                    f'未变{st["unchanged"]}')
            finally:
                _tc.close()
        except Exception as e:
            log(f'工具索引同步失败（忽略）: {e}')

        # 组装
        out = dict(body)
        out['messages'] = messages
        if out_tools:
            out['tools'] = out_tools
        # ★ 用配置面板的工作模型，忽略客户端的 model
        out['model'] = cfg['working']['model']

        cost_hist1 = split_units(messages)[1]
        cost_tools1 = units_of(out_tools or [])
        new_bytes = len(json.dumps(out, ensure_ascii=False))
        elapsed = int((time.time() - t0) * 1000)

        with STATS_LOCK_UPDATE() as s:
            s['requests'] += 1
            s['toolsBefore'] = n_before
            s['toolsAfter'] = n_after
            s['bytesBefore'] += orig_bytes
            s['bytesAfter'] += new_bytes

        log(f'工具 {n_before}→{n_after} | 字节 {orig_bytes}→{new_bytes} '
            f'(省{(1-new_bytes/orig_bytes)*100 if orig_bytes else 0:.1f}%) '
            f'| 组装 {elapsed}ms | 工作模型={cfg["working"]["model"]}')

        record({'at': int(time.time() * 1000), 'ev': 'proxy',
                'toolsBefore': n_before, 'toolsAfter': n_after,
                'bytesBefore': orig_bytes, 'bytesAfter': new_bytes,
                'ms': elapsed, 'workingModel': cfg['working']['model']})

        # ── 成本明细事件（供面板做对比）──
        c_sys = {'before': cost_sys0, 'after': cost_sys1,
                 'mode': (sys_stat or {}).get('mode', 'keep')}
        # 工具口径：
        #   clientBefore 客户端原始
        #   clientAfter  治理压缩后的客户端工具（不含核心工具）
        #   coreAdded    代理新增的核心工具（换取能力，非退化）
        c_tools = {
            'before': cost_tools0,
            'after': cost_tools1 - core_units,
            'countBefore': n_before,
            'countAfter': n_after - core_added,
            'coreAdded': core_units,
            'coreCount': core_added,
            'totalAfter': cost_tools1,
        }
        c_hist = {'before': cost_hist0, 'after': cost_hist1,
                  'mode': (history_note or {}).get('mode', 'full'),
                  'quantified': (history_note or {}).get('quantified', 0)}

        # 总计口径：
        #   治理后（同口径）= 系统 + 压缩后客户端工具 + 历史
        #   实际提交       = 治理后 + 代理新增核心工具
        tot_before = cost_sys0 + cost_tools0 + cost_hist0
        tot_after = cost_sys1 + (cost_tools1 - core_units) + cost_hist1
        tot_submit = cost_sys1 + cost_tools1 + cost_hist1

        internal_hit, internal_kind = detect_internal(task)

        record({
            'at': int(time.time() * 1000),
            'ev': 'cost',
            'session': sid,
            'task': (task or '')[:120],
            'isInternal': internal_hit,
            'internalKind': internal_kind,
            'preset': gov.get('preset', 'all'),
            'system': c_sys,
            'tools': c_tools,
            'history': c_hist,
            'total': {'before': tot_before, 'after': tot_after,
                      'submit': tot_submit,
                      'coreAdded': core_units},
            'ms': elapsed,
            'model': cfg['working']['model'],
            # 提示词样本（清晰区分 system 与 user）
            'sample': {
                # 系统提示词：治理前 → 治理后
                'systemBefore': sys_before_text,
                'systemAfter': (gov.get('systemPrompt') or '')
                    if c_sys['mode'] == 'replace' else sys_before_text,
                'systemBeforeUnits': cost_sys0,
                'systemAfterUnits': cost_sys1,
                'systemMode': c_sys['mode'],
                # 用户提问（真实任务，不会被治理改动）
                'userQuestion': ('' if internal_hit else (task or ''))[:600],
                'userUnits': cost_hist0,
                # 内部请求标记
                'isInternal': internal_hit,
                'internalKind': internal_kind,
                'rawTask': (task or '')[:300],
                'indexUnits': (history_note or {}).get('indexUnits', 0),
            },
        })

        if self.dry_run:
            self.send_json(200, {'dryRun': True, 'meta': {
                'toolsBefore': n_before, 'toolsAfter': n_after,
                'bytesBefore': orig_bytes, 'bytesAfter': new_bytes}})
            return

        self.forward(cfg, out, session_id=sid, injected=injected,
                        client_exec=client_exec)

    # ── 依赖状态与安装 ──
    def handle_deps(self, raw, do_install=False):
        """GET  /admin/deps         查询依赖状态
           POST /admin/deps/install 安装到 .glassbox/pkgs
        """
        try:
            from core import deps as DEPS
            if do_install:
                d0 = DEPS.describe()
                todo = d0['missing'] or d0['external']
                if not todo:
                    self.send_json(200, {
                        'ok': True, 'installed': [],
                        'message': '依赖已齐备且都在项目内',
                        'status': d0})
                    return
                log(f'开始安装依赖: {todo}')
                r = DEPS.install(todo,
                                 progress=lambda m: log(f'  {m}'))
                r['status'] = DEPS.describe()
                log(f'依赖安装结果: {r["message"]}')
                self.send_json(200 if r['ok'] else 500, r)
            else:
                self.send_json(200, DEPS.describe())
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── 本地模型（VM 内 ONNX 评分）──
    def handle_scoring_local(self, action, raw=None):
        """本地模型状态与启停。

        GET  /admin/scoring/local/status   查状态
        POST /admin/scoring/local/start    启动评分 worker
        POST /admin/scoring/local/stop     停止

        模型在 VM 内运行（零 API 成本）。首次启动约 40 秒（加载模型）。
        """
        try:
            from rag import score_local as SL
            cfg = CFG.load()
            act = (action or 'status').lower()

            if act == 'status':
                self.send_json(200, SL.describe(cfg))
                return

            if act == 'start':
                r = SL.ensure_worker(cfg)
                self.send_json(200, r)
                return

            if act == 'stop':
                SL.stop_worker()
                self.send_json(200, {'ok': True, 'note': '已停止'})
                return

            if act == 'test':
                items = [{'id': 1, 'text': 'smolvm staged 挂载导致 33 秒超时，'
                                          '改用 rw 只需 10 秒'},
                         {'id': 2, 'text': '嗯'}]
                r = SL.score_by_topics(cfg, items)
                out = {str(k): {'logit': v, 'score': SL.logit_to_score(v),
                                'why': w}
                       for k, (v, w) in r.items()}
                self.send_json(200, {'ok': True, 'result': out})
                return

            self.send_json(400, {'error': {'message': f'未知动作 {act}'}})
        except Exception as e:
            import traceback
            log(f'scoring/local 异常: {type(e).__name__}: {e}')
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}',
                'trace': traceback.format_exc()[-500:]}})

    # ── 探测可用模型 ──
    def handle_models_probe(self, raw=None):
        """GET  /admin/models/probe?role=working|scoring
           POST /admin/models/probe  {role, url, sk}

        拉上游 /v1/models，返回可选模型清单。
        这样用户不必手写模型名 —— 模型名绝不该硬编码。
        """
        import urllib.error
        import urllib.request

        try:
            role = 'working'
            url = ''
            sk = ''

            qs = up.urlparse(self.path).query
            if qs:
                q = up.parse_qs(qs)
                role = (q.get('role') or ['working'])[0]
                url = (q.get('url') or [''])[0]
                sk = (q.get('sk') or [''])[0]

            if raw:
                try:
                    prm = json.loads(raw.decode('utf-8'))
                    role = prm.get('role') or role
                    url = prm.get('url') or url
                    sk = prm.get('sk') or sk
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass

            cfg = CFG.load()
            if not url:
                sec = cfg.get(role) or {}
                url = str(sec.get('url') or '')
                sk = sk or str(sec.get('sk') or '')

            if not url:
                self.send_json(400, {'error': {
                    'message': f'{role}.url 未配置，请先填写接口地址'}})
                return

            u = url.rstrip('/')
            if not u.endswith('/v1'):
                u += '/v1'
            u += '/models'

            headers = {'Accept': 'application/json'}
            if sk:
                headers['Authorization'] = 'Bearer ' + sk

            req = urllib.request.Request(u, headers=headers, method='GET')
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode('utf-8', 'replace'))
            except urllib.error.HTTPError as e:
                detail = e.read()[:300].decode('utf-8', 'replace')
                self.send_json(200, {
                    'ok': False, 'role': role, 'models': [],
                    'error': f'HTTP {e.code}: {detail}'})
                return
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                self.send_json(200, {
                    'ok': False, 'role': role, 'models': [],
                    'error': f'{type(e).__name__}: {e}'})
                return

            items = data.get('data') if isinstance(data, dict) else data
            models = []
            for it in (items or []):
                if not isinstance(it, dict):
                    continue
                mid = it.get('id') or it.get('model')
                if not mid:
                    continue
                models.append({
                    'id': mid,
                    'ownedBy': it.get('owned_by') or '',
                    'maxInput': it.get('max_input_tokens'),
                    'maxOutput': it.get('max_output_tokens'),
                })

            cur = str((cfg.get(role) or {}).get('model') or '')
            self.send_json(200, {
                'ok': True, 'role': role, 'source': u,
                'count': len(models), 'models': models,
                'current': cur,
                'currentAvailable': any(m['id'] == cur for m in models),
            })
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── 自我进化审查（给人看的界面后端）──
    def handle_selfevo(self, raw=None, action=None):
        """GET  /admin/selfevo           候选列表与验证证据
           POST /admin/selfevo/action    审查动作

        这个端点的设计目标是「审查员能看懂」：
        返回的每个字段都尽量翻成人话，不暴露 gitSha/worktree 术语。
        """
        try:
            from core.selfevo import review as RV

            if action:
                prm = {}
                if raw:
                    try:
                        prm = json.loads(raw.decode('utf-8'))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        prm = {}
                act = str(prm.get('action') or '').lower()
                wt = str(prm.get('worktree') or '')

                if act == 'start':
                    # 为审查拉起副本服务
                    r = RV.start_review_service(
                        wt, port=int(prm.get('port') or 0) or None)
                    self.send_json(200, {
                        'ok': r.get('ok', False),
                        'action': act,
                        'port': r.get('port'),
                        'url': r.get('reviewUrl') or '',
                        'checks': r.get('checks') or {},
                        'error': r.get('error', ''),
                    })
                    return

                if act == 'stop':
                    r = RV.stop_review_service(
                        wt=wt, port=int(prm.get('port') or 0) or None)
                    self.send_json(200, {'ok': r.get('ok', False),
                                         'action': act, 'result': r})
                    return

                if act == 'purge':
                    # 清理所有残缺实例（进程在跑但代码目录缺文件）
                    from core.selfevo import prerestart as _PR
                    orphans = _PR.scan_orphans()
                    purged = []
                    for o in orphans:
                        root = o.get('root') or ''
                        port = o.get('port') or ''
                        if port == '8788':
                            continue        # 绝不碰主实例
                        # 杀进程
                        try:
                            subprocess = __import__('subprocess')
                            subprocess.run(
                                ['taskkill', '/F', '/T', '/PID',
                                 o['pid']], capture_output=True,
                                timeout=15)
                        except Exception:
                            pass
                        purged.append(o)
                    # 再清残留目录
                    import glob as _glob
                    for d0 in _glob.glob(
                            os.path.join(os.path.dirname(
                                os.path.dirname(_ROOT)),
                                'glassbox-wt-*')):
                        if os.path.isdir(d0) and \
                                not os.path.exists(
                                    os.path.join(d0, '.git')):
                            _PR.purge_worktree(d0)
                    log(f'清理残缺实例 {len(purged)} 个')
                    self.send_json(200, {
                        'ok': True, 'action': act,
                        'count': len(purged),
                        'purged': purged,
                    })
                    return

                if act in ('approved', 'rejected', 'changes'):
                    r = RV.mark_decision(wt, act,
                                         prm.get('note') or '')
                    self.send_json(200, dict(r, action=act))
                    return

                self.send_json(400, {'error': {
                    'message': f'未知动作: {act}'}})
                return

            # GET：返回候选列表
            self.send_json(200, RV.overview())
        except Exception as e:
            import traceback
            log(f'selfevo 端点异常: {type(e).__name__}: {e}')
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}',
                'trace': traceback.format_exc()[-800:]}})

    # ── 运行时版本自证 ──
    def handle_version(self):
        """GET /admin/version —— 运行时版本自证。

        这是自进化协议的硬要求：唯一能证明「真的换上了新版本」的证据。
        重启前后对比 gitSha + startedAt，即可判断是否真换了版本。
        """
        try:
            import subprocess

            def _git(*a):
                try:
                    r = subprocess.run(
                        ['git'] + list(a), cwd=_ROOT,
                        capture_output=True, text=True, timeout=15,
                        encoding='utf-8', errors='replace')
                    return (r.stdout or '').strip() if r.returncode == 0 else ''
                except Exception:
                    return ''

            sha = _git('rev-parse', 'HEAD')
            branch = _git('rev-parse', '--abbrev-ref', 'HEAD')
            dirty = bool(_git('status', '--porcelain'))
            live_sha = _git('rev-parse', 'selfevo-live^{commit}')

            # 进程启动时长（直接算，不依赖 psutil）
            uptime = int(time.time() - _STARTED_AT)

            self.send_json(200, {
                'ok': True,
                'gitSha': sha[:12],
                'gitShaFull': sha,
                'branch': branch,
                'dirty': dirty,
                'liveTagSha': live_sha[:12] if live_sha else '',
                'pid': os.getpid(),
                'startedAt': int(_STARTED_AT),
                'uptimeSec': uptime,
                'pythonVersion': sys.version.split()[0],
                'buildDate': read_build_date(),
            })
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── 工具目录（可选环节）──
    def handle_toolset(self):
        """从网关拉工具目录（MCP over HTTP）。

        真实协议（历史纠错）
        ====================
          端点不是 /v1/toolset，而是 /toolset/<name>/mcp
          标准 MCP：initialize → tools/list
          认证头是 x-litellm-api-key: Bearer <sk>（不是 Authorization）

        三级降级
        ========
          ① 用户配的网关（governance.toolsetUrl + toolsetName）
          ② GitHub 公共目录（catalog/tools.json，本项目维护）
          ③ 都不可用 → enabled=false，客户端用内置工具，不报错

        返回的 tools 只有元数据（name/description/inputSchema），
        没有工具本体 —— 本体在执行端，客户端按 schema 自己吸收。
        """
        import urllib.error
        import urllib.request

        try:
            cfg = CFG.load()
            gov = cfg.get('governance') or {}
            base = str(gov.get('toolsetUrl') or '').strip()
            name = str(gov.get('toolsetName') or '').strip()
            sk = str(gov.get('toolsetSk') or '').strip()

            if not base:
                self.send_json(200, {
                    'ok': True, 'enabled': False,
                    'tools': [], 'count': 0,
                    'note': ('未配置工具目录地址，使用客户端内置工具。'
                             '内网用户请填 http://10.168.3.123:31400 '
                             '并指定 toolset 名称。'),
                })
                return

            if not gov.get('toolsetEnabled', True):
                self.send_json(200, {
                    'ok': True, 'enabled': False, 'tools': [], 'count': 0,
                    'note': 'toolsetEnabled=false，已停用',
                })
                return

            # 缓存：只缓存「成功」结果。
            # 失败绝不缓存 —— 否则用户改对配置后，仍要等缓存过期
            # 才能生效（实测踩过：改成正确地址后依然返回旧的 404，
            # 因为之前那次失败被缓存了 1 小时）。
            cache_sec = int(gov.get('toolsetCacheSec') or 3600)
            now = time.time()
            ck = '_toolset_cache'
            cached = getattr(self.__class__, ck, None)
            # 缓存结构是 {'at': ts, 'data': out}，
            # ok 在 data 里，不在外层 —— 判断时必须取 data['ok']。
            # （之前写 cached.get('ok') 永远为 None，缓存等于没生效）
            if cached and isinstance(cached, dict):
                _data = cached.get('data') or {}
                if (_data.get('ok')
                        and (now - cached.get('at', 0)) < cache_sec):
                    self.send_json(200, dict(_data, cached=True))
                    return

            b = base.rstrip('/')
            if not name:
                self.send_json(200, {
                    'ok': True, 'enabled': False, 'tools': [], 'count': 0,
                    'note': ('已配地址但未填 toolset 名称。'
                             '端点形态为 '
                             f'{b}/toolset/<名称>/mcp'),
                })
                return

            url = f'{b}/toolset/{name}/mcp'
            headers = {
                # ★ 关键：认证头是 x-litellm-api-key，用 Authorization
                #   会得到「tools 为空」的空壳响应（不报错，很难查）
                'x-litellm-api-key': 'Bearer ' + (sk or ''),
                'Content-Type': 'application/json',
                'Accept': 'application/json, text/event-stream',
            }

            # MCP 是有状态的：initialize 响应头返回 mcp-session-id，
            # 后续 tools/list 必须回传该头，否则服务端视为新会话、
            # 返回 tools 为空数组（不报错，极难查 —— 实测踩过）。
            _mcp_session = {'id': ''}

            def _mcp(method, params, req_id):
                """发一次 JSON-RPC 请求，解析 SSE 或裸 JSON。

                维护 mcp-session-id：initialize 后记住，后续请求带上。
                """
                body = json.dumps({
                    'jsonrpc': '2.0', 'id': req_id,
                    'method': method, 'params': params or {},
                }).encode('utf-8')
                h = dict(headers)
                if _mcp_session['id']:
                    h['mcp-session-id'] = _mcp_session['id']
                rq = urllib.request.Request(url, data=body, method='POST',
                                            headers=h)
                with urllib.request.urlopen(rq, timeout=40) as rr:
                    sid = (rr.headers.get('mcp-session-id')
                           or rr.headers.get('Mcp-Session-Id') or '')
                    if sid:
                        _mcp_session['id'] = sid
                    raw = rr.read().decode('utf-8', 'replace')
                for line in raw.splitlines():
                    if line.startswith('data: '):
                        try:
                            return json.loads(line[6:])
                        except json.JSONDecodeError:
                            continue
                try:
                    return json.loads(raw)
                except json.JSONDecodeError:
                    return {'error': {'parse': raw[:200]}}

            attempts = []
            try:
                ini = _mcp('initialize', {
                    'protocolVersion': '2024-11-05',
                    'capabilities': {},
                    'clientInfo': {'name': 'glassbox', 'version': '1.0'},
                }, 1)
                if 'error' in ini:
                    attempts.append({'stage': 'initialize',
                                     'error': str(ini['error'])[:200]})
                    raise RuntimeError(str(ini['error'])[:200])

                info = (ini.get('result') or {}).get('serverInfo') or {}

                # ★ MCP 规范要求 initialize 之后必须发 notifications/initialized，
                #   否则服务端视为「会话未就绪」，tools/list 返回空数组。
                #   实测：不发这条通知 → tools=0；发了 → tools=3。
                #   它没有 id，是通知（notification），不是请求。
                try:
                    _nb = json.dumps({
                        'jsonrpc': '2.0',
                        'method': 'notifications/initialized',
                    }).encode('utf-8')
                    _nh = dict(headers)
                    if _mcp_session['id']:
                        _nh['mcp-session-id'] = _mcp_session['id']
                    _nrq = urllib.request.Request(
                        url, data=_nb, method='POST', headers=_nh)
                    with urllib.request.urlopen(_nrq, timeout=20):
                        pass
                except Exception:
                    pass        # 通知失败不阻断，继续试 tools/list

                lst = _mcp('tools/list', {}, 2)
                if 'error' in lst:
                    attempts.append({'stage': 'tools/list',
                                     'error': str(lst['error'])[:200]})
                    raise RuntimeError(str(lst['error'])[:200])

                tools_raw = (lst.get('result') or {}).get('tools') or []
                attempts.append({'stage': 'ok', 'ok': True,
                                 'count': len(tools_raw)})
            except (urllib.error.HTTPError, urllib.error.URLError,
                    TimeoutError, OSError, RuntimeError) as e:
                attempts.append({'stage': 'transport',
                                 'error': f'{type(e).__name__}: '
                                          f'{str(e)[:150]}'})
                tools_raw = None

            # ① 网关成功 → 用它
            if tools_raw is not None:
                norm = []
                for t in tools_raw:
                    if not isinstance(t, dict):
                        continue
                    nm = t.get('name')
                    if not nm:
                        continue
                    norm.append({
                        'name': nm,
                        'description': str(t.get('description') or '')[:600],
                        # MCP 用 inputSchema，OpenAI 用 parameters
                        'inputSchema': t.get('inputSchema') or {},
                    })
                out = {
                    'ok': True, 'enabled': True,
                    'source': 'gateway', 'sourceLabel': '网关',
                    'serverName': info.get('name', ''),
                    'serverVersion': info.get('version', ''),
                    'endpoint': url, 'toolset': name,
                    'count': len(norm), 'tools': norm,
                    'at': int(now), 'attempts': attempts,
                    'fellBack': False,
                }
                setattr(self.__class__, ck, {'at': now, 'data': out})
                log(f'工具目录已拉取: {name} {len(norm)} 个（{url}）')
                self.send_json(200, out)
                return

            # ② 回退 GitHub 公共目录
            allow_fb = bool(gov.get('toolsetAllowFallback', True))
            fb_url = str(gov.get('toolsetFallbackUrl') or '').strip()
            if allow_fb and fb_url:
                try:
                    rq = urllib.request.Request(
                        fb_url,
                        headers={'Accept': 'application/json',
                                 'User-Agent': 'GlassBox/1.0'},
                        method='GET')
                    with urllib.request.urlopen(rq, timeout=30) as rr:
                        data = json.loads(
                            rr.read().decode('utf-8', 'replace'))
                    items = (data.get('tools')
                             if isinstance(data, dict) else data) or []
                    norm = []
                    for t in items:
                        if not isinstance(t, dict):
                            continue
                        nm = t.get('name')
                        if not nm:
                            continue
                        norm.append({
                            'name': nm,
                            'description':
                                str(t.get('description') or '')[:600],
                            'inputSchema': (t.get('parameters')
                                            or t.get('inputSchema') or {}),
                        })
                    out = {
                        'ok': True, 'enabled': True,
                        'source': 'github',
                        'sourceLabel': '公共目录',
                        'endpoint': fb_url,
                        'count': len(norm), 'tools': norm,
                        'at': int(now), 'attempts': attempts,
                        'fellBack': True,
                        'note': ('网关不可用，已回退到公共目录。'
                                 '如需用自己的工具集，请在面板填写正确的'
                                 ' toolset 名称。'),
                    }
                    setattr(self.__class__, ck, {'at': now, 'data': out})
                    log(f'工具目录回退公共目录: {len(norm)} 个')
                    self.send_json(200, out)
                    return
                except Exception as e:
                    attempts.append({'stage': 'github',
                                     'error': f'{type(e).__name__}: '
                                              f'{str(e)[:120]}'})

            # ③ 全失败 → 降级为内置工具（不报错）
            self.send_json(200, {
                'ok': True, 'enabled': False,
                'tools': [], 'count': 0,
                'attempts': attempts,
                'note': ('工具目录全部不可用，已降级为使用客户端内置工具'
                         '（功能不受影响）。'),
            })
        except Exception as e:
            import traceback
            log(f'toolset 异常: {type(e).__name__}: {e}')
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}',
                'trace': traceback.format_exc()[-600:]}})

    # ── 探测可用模型 ──
    def handle_models_probe(self, raw=None):
        """GET  /admin/models/probe?role=working|scoring
           POST /admin/models/probe  {role, url, sk}

        拉上游 /v1/models，返回可选模型清单。
        这样用户不必手写模型名 —— 模型名绝不该硬编码。
        """
        import urllib.error
        import urllib.request

        try:
            role = 'working'
            url = ''
            sk = ''

            qs = up.urlparse(self.path).query
            if qs:
                q = up.parse_qs(qs)
                role = (q.get('role') or ['working'])[0]
                url = (q.get('url') or [''])[0]
                sk = (q.get('sk') or [''])[0]

            if raw:
                try:
                    prm = json.loads(raw.decode('utf-8'))
                    role = prm.get('role') or role
                    url = prm.get('url') or url
                    sk = prm.get('sk') or sk
                except (json.JSONDecodeError, UnicodeDecodeError):
                    pass

            cfg = CFG.load()
            if not url:
                sec = cfg.get(role) or {}
                url = str(sec.get('url') or '')
                sk = sk or str(sec.get('sk') or '')

            if not url:
                self.send_json(400, {'error': {
                    'message': f'{role}.url 未配置，请先填写接口地址'}})
                return

            u = url.rstrip('/')
            if not u.endswith('/v1'):
                u += '/v1'
            u += '/models'

            headers = {'Accept': 'application/json'}
            if sk:
                headers['Authorization'] = 'Bearer ' + sk

            req = urllib.request.Request(u, headers=headers, method='GET')
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    data = json.loads(r.read().decode('utf-8', 'replace'))
            except urllib.error.HTTPError as e:
                detail = e.read()[:300].decode('utf-8', 'replace')
                self.send_json(200, {
                    'ok': False, 'role': role, 'models': [],
                    'error': f'HTTP {e.code}: {detail}'})
                return
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                self.send_json(200, {
                    'ok': False, 'role': role, 'models': [],
                    'error': f'{type(e).__name__}: {e}'})
                return

            items = data.get('data') if isinstance(data, dict) else data
            models = []
            for it in (items or []):
                if not isinstance(it, dict):
                    continue
                mid = it.get('id') or it.get('model')
                if not mid:
                    continue
                models.append({
                    'id': mid,
                    'ownedBy': it.get('owned_by') or '',
                    'maxInput': it.get('max_input_tokens'),
                    'maxOutput': it.get('max_output_tokens'),
                })

            cur = str((cfg.get(role) or {}).get('model') or '')
            self.send_json(200, {
                'ok': True, 'role': role, 'source': u,
                'count': len(models), 'models': models,
                'current': cur,
                'currentAvailable': any(m['id'] == cur for m in models),
            })
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── 自我进化审查（给人看的界面后端）──
    def handle_selfevo(self, raw=None, action=None):
        """GET  /admin/selfevo           候选列表与验证证据
           POST /admin/selfevo/action    审查动作

        这个端点的设计目标是「审查员能看懂」：
        返回的每个字段都尽量翻成人话，不暴露 gitSha/worktree 术语。
        """
        try:
            from core.selfevo import review as RV

            if action:
                prm = {}
                if raw:
                    try:
                        prm = json.loads(raw.decode('utf-8'))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        prm = {}
                act = str(prm.get('action') or '').lower()
                wt = str(prm.get('worktree') or '')

                if act == 'start':
                    # 为审查拉起副本服务
                    r = RV.start_review_service(
                        wt, port=int(prm.get('port') or 0) or None)
                    self.send_json(200, {
                        'ok': r.get('ok', False),
                        'action': act,
                        'port': r.get('port'),
                        'url': r.get('reviewUrl') or '',
                        'checks': r.get('checks') or {},
                        'error': r.get('error', ''),
                    })
                    return

                if act == 'stop':
                    r = RV.stop_review_service(
                        wt=wt, port=int(prm.get('port') or 0) or None)
                    self.send_json(200, {'ok': r.get('ok', False),
                                         'action': act, 'result': r})
                    return

                if act == 'purge':
                    # 清理所有残缺实例（进程在跑但代码目录缺文件）
                    from core.selfevo import prerestart as _PR
                    orphans = _PR.scan_orphans()
                    purged = []
                    for o in orphans:
                        root = o.get('root') or ''
                        port = o.get('port') or ''
                        if port == '8788':
                            continue        # 绝不碰主实例
                        # 杀进程
                        try:
                            subprocess = __import__('subprocess')
                            subprocess.run(
                                ['taskkill', '/F', '/T', '/PID',
                                 o['pid']], capture_output=True,
                                timeout=15)
                        except Exception:
                            pass
                        purged.append(o)
                    # 再清残留目录
                    import glob as _glob
                    for d0 in _glob.glob(
                            os.path.join(os.path.dirname(
                                os.path.dirname(_ROOT)),
                                'glassbox-wt-*')):
                        if os.path.isdir(d0) and \
                                not os.path.exists(
                                    os.path.join(d0, '.git')):
                            _PR.purge_worktree(d0)
                    log(f'清理残缺实例 {len(purged)} 个')
                    self.send_json(200, {
                        'ok': True, 'action': act,
                        'count': len(purged),
                        'purged': purged,
                    })
                    return

                if act in ('approved', 'rejected', 'changes'):
                    r = RV.mark_decision(wt, act,
                                         prm.get('note') or '')
                    self.send_json(200, dict(r, action=act))
                    return

                self.send_json(400, {'error': {
                    'message': f'未知动作: {act}'}})
                return

            # GET：返回候选列表
            self.send_json(200, RV.overview())
        except Exception as e:
            import traceback
            log(f'selfevo 端点异常: {type(e).__name__}: {e}')
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}',
                'trace': traceback.format_exc()[-800:]}})

    # ── 运行时版本自证 ──
    def handle_version(self):
        """GET /admin/version —— 运行时版本自证。

        这是自进化协议的硬要求：唯一能证明「真的换上了新版本」的证据。
        重启前后对比 gitSha + startedAt，即可判断是否真换了版本。
        """
        try:
            import subprocess

            def _git(*a):
                try:
                    r = subprocess.run(
                        ['git'] + list(a), cwd=_ROOT,
                        capture_output=True, text=True, timeout=15,
                        encoding='utf-8', errors='replace')
                    return (r.stdout or '').strip() if r.returncode == 0 else ''
                except Exception:
                    return ''

            sha = _git('rev-parse', 'HEAD')
            branch = _git('rev-parse', '--abbrev-ref', 'HEAD')
            dirty = bool(_git('status', '--porcelain'))
            live_sha = _git('rev-parse', 'selfevo-live^{commit}')

            # 进程启动时长（直接算，不依赖 psutil）
            uptime = int(time.time() - _STARTED_AT)

            self.send_json(200, {
                'ok': True,
                'gitSha': sha[:12],
                'gitShaFull': sha,
                'branch': branch,
                'dirty': dirty,
                'liveTagSha': live_sha[:12] if live_sha else '',
                'pid': os.getpid(),
                'startedAt': int(_STARTED_AT),
                'uptimeSec': uptime,
                'pythonVersion': sys.version.split()[0],
                'buildDate': read_build_date(),
            })
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── 工具目录（可选环节）──
    def handle_tool_list(self):
        """返回可用工具 schema。

        Chat UI 用它初始化（也可以前端写死，这里给一份服务端权威版）。
        """
        try:
            from server import tools as CT
            from core import permissions as PERM
            items = []
            for t in CT._all_tools():
                fn = t.get('function') or {}
                items.append({
                    'name': fn.get('name'),
                    'description': fn.get('description', ''),
                    'parameters': fn.get('parameters') or {},
                })
            self.send_json(200, {
                'ok': True,
                'count': len(items),
                'tools': items,
                'permissionMode': PERM.current(),
                'workspace': PERM.workspace(),
            })
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    def handle_tool_exec(self, raw):
        """执行一个工具调用。

        输入 {name, args}，输出 {ok, result}。
        权限检查在 fs_tools 内部完成（普通/专家模式自动生效）。
        """
        try:
            from server import tools as CT
            import json as _json

            try:
                prm = _json.loads((raw or b'{}').decode('utf-8'))
            except (ValueError, UnicodeDecodeError) as e:
                self.send_json(400, {'error': {
                    'message': f'参数解析失败: {e}'}})
                return

            name = str(prm.get('name') or '').strip()
            args = prm.get('args') or {}
            if not name:
                self.send_json(400, {'error': {
                    'message': '缺少 name'}})
                return

            t0 = time.time()
            # CT.execute(name, args, session_id) —— session_id 用于 rag_* 隔离
            sid = str(prm.get('session_id') or 'chatui-default')
            try:
                res, _is_core = CT.execute(name, args, sid)
            except TypeError:
                res = CT.execute(name, args, sid)
            ms = int((time.time() - t0) * 1000)

            ok = bool(res.get('ok')) if isinstance(res, dict) else False
            log(f'ChatUI 工具 {name}: ok={ok} {ms}ms')

            self.send_json(200, {
                'ok': ok,
                'name': name,
                'ms': ms,
                'result': res,
            })
        except Exception as e:
            log(f'ChatUI 工具执行异常 {type(e).__name__}: {e}')
            self.send_json(500, {'ok': False, 'result': {
                'error': f'{type(e).__name__}: {e}'}})

    # ── 权限模式 ──
    def handle_permissions(self):
        """GET /admin/permissions —— 返回两种模式的权限矩阵。"""
        try:
            from core import permissions as PERM
            cur = PERM.current()
            self.send_json(200, {
                'current': cur,
                'normal': PERM.describe(PERM.MODE_NORMAL),
                'expert': PERM.describe(PERM.MODE_EXPERT),
                'workspace': PERM.workspace(),
            })
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── 运行环境 ──
    def handle_runtime(self, raw=None, action=None):
        """GET  /admin/runtime          探测 VM 环境与当前模式
           POST /admin/runtime/action   VM 准备/启停

        VM 后端是 smolvm（轻量 libkrun 虚拟机），不是 QEMU。
        镜像来自内网 registry，先下载层拼成 rootfs，再 --image ./dir 用，
        避免 smolvm 对内网 HTTP registry 的 HTTPS 强制要求。
        """
        try:
            from core import mode as MODE
            from core import executor as EX

            def _sm():
                from core import smolvm as SM
                from core import executor_smolvm as ES
                return SM, ES

            # ═══ 动作 ═══
            if action:
                prm = {}
                if raw:
                    try:
                        prm = json.loads(raw.decode('utf-8'))
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        prm = {}
                act = str(prm.get('action') or '').lower()

                try:
                    SM, ES = _sm()
                except Exception as e:
                    self.send_json(500, {'error': {
                        'message': f'smolvm 模块加载失败: {e}'}})
                    return

                if act == 'bootstrap':
                    # 全自动：rootfs → create → start → jupyter
                    steps = []
                    r = ES.bootstrap(progress=lambda rec: steps.append(rec),
                                     user=prm.get('user') or None,
                                     password=prm.get('password') or None,
                                     timeout=int(prm.get('timeout') or 900))
                    log(f"VM bootstrap: ok={r.get('ok')} "
                        f"steps={[(s2['step'], s2['ok']) for s2 in steps]}")
                    self.send_json(200, {
                        'ok': r.get('ok', False),
                        'action': act,
                        'steps': steps,
                        'url': r.get('url', ''),
                        'token': r.get('token', ''),
                        'error': r.get('error', ''),
                        'message': ('VM 已就绪' if r.get('ok')
                                    else '准备失败'),
                        'vm': r.get('vm') or ES.describe_all(),
                    })
                    return

                if act == 'prepare':
                    # 下载 rootfs（首次）
                    r = ES.prepare(
                        user=prm.get('user') or None,
                        password=prm.get('password') or None)
                    log(f'VM prepare: {r}')
                    self.send_json(200, {
                        'ok': r.get('ok', False),
                        'action': act,
                        'result': r,
                        'message': ('rootfs 就绪' if r.get('ok')
                                    else 'rootfs 准备失败'),
                        'vm': ES.describe_all(),
                    })
                    return

                if act == 'start':
                    r = ES.ensure_machine(
                        cpus=prm.get('cpus'), mem=prm.get('mem'),
                        storage=prm.get('storage'))
                    log(f'VM start: {r}')
                    self.send_json(200, {
                        'ok': r.get('ok', False), 'action': act,
                        'result': r,
                        'message': ('已启动' if r.get('ok') else '启动失败'),
                        'vm': ES.describe_all(),
                    })
                    return

                if act == 'stop':
                    r = SM.stop()
                    self.send_json(200, {
                        'ok': r.get('ok', False), 'action': act,
                        'result': r, 'message': '已停止',
                        'vm': ES.describe_all(),
                    })
                    return

                if act == 'delete':
                    SM.stop()
                    r = SM.delete(force=True)
                    self.send_json(200, {
                        'ok': r.get('ok', False), 'action': act,
                        'result': r, 'message': '已删除',
                        'vm': ES.describe_all(),
                    })
                    return

                if act == 'jupyter':
                    sub = str(prm.get('sub') or 'start').lower()
                    if sub == 'stop':
                        r = ES.stop_jupyter()
                    else:
                        r = ES.ensure_jupyter()
                    self.send_json(200, {
                        'ok': r.get('ok', False), 'action': act,
                        'result': r, 'vm': ES.describe_all(),
                    })
                    return

                if act == 'status':
                    self.send_json(200, {
                        'ok': True, 'action': act,
                        'vm': ES.describe_all(),
                    })
                    return

                self.send_json(400, {'error': {
                    'message': f'未知 action: {act}'
                               '（支持 prepare/start/stop/delete/status）'}})
                return

            # ═══ 探测 ═══
            cur = MODE.current()
            try:
                from core import executor_smolvm as ES
                vm = ES.describe_all()
            except Exception as e:
                vm = {'available': False, 'reason': str(e)}

            # 有 rootfs + 机器能跑 → 推荐 vm
            rec = 'native'
            reason = ''
            if vm.get('available') and vm.get('rootfsReady'):
                if vm.get('running'):
                    rec, reason = 'vm', 'VM 运行中，执行类任务已交给虚拟机'
                elif vm.get('machineExists'):
                    rec, reason = 'vm', 'VM 已就绪，启动后可用'
                else:
                    rec, reason = 'vm', 'rootfs 已就绪，首次启动约 10 秒'
            else:
                reason = vm.get('reason') or 'VM 未准备（需先下载 rootfs）'

            self.send_json(200, {
                'current': cur,
                'recommend': rec,
                'reason': reason,
                'caps': MODE.capabilities_for(cur),
                'executor': EX.describe(),
                'vm': vm,
                # 兼容旧字段
                'cap': {
                    'vmDeployed': vm.get('available', False),
                    'vmRunning': vm.get('running', False),
                    'vmDiskExists': vm.get('rootfsReady', False),
                    'whpx': vm.get('available', False),
                },
            })
        except Exception as e:
            log(f'runtime 端点异常: {type(e).__name__}: {e}')
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── 路径信息 ──
    def handle_paths(self):
        """GET /admin/paths —— 返回数据/模型路径，供面板显示。"""
        try:
            from core import paths as GP
            d = GP.describe()
            # 补充体积与记录数
            try:
                import os as _os
                if _os.path.exists(d['dbPath']):
                    d['dbSizeMB'] = round(
                        _os.path.getsize(d['dbPath']) / 1048576, 2)
                conn = RS.connect()
                try:
                    d['records'] = conn.execute(
                        'SELECT COUNT(*) FROM records_v2').fetchone()[0]
                finally:
                    conn.close()
            except Exception:
                pass
            # 模型体积
            try:
                import os as _os
                md = d.get('modelDir') or ''
                if _os.path.isdir(md):
                    tot = 0
                    for root, _dirs, files in _os.walk(md):
                        for f in files:
                            tot += _os.path.getsize(_os.path.join(root, f))
                    d['modelSizeMB'] = round(tot / 1048576, 1)
            except Exception:
                pass
            self.send_json(200, d)
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── laya 部署参数保存 ──
    def handle_laya_deploy(self, raw):
        """POST /admin/laya/deploy —— 保存 laya 部署参数。"""
        try:
            prm = json.loads(raw.decode('utf-8')) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            prm = {}
        try:
            cfg = CFG.load()
            gov = cfg.setdefault('governance', {})
            lay = gov.setdefault('laya', {})
            dp = lay.setdefault('deploy', {})
            for k in ('repo', 'dir', 'image', 'memory', 'mount', 'models'):
                if k in prm:
                    dp[k] = str(prm.get(k) or '')
            for k in ('port', 'maxLoaded', 'threads'):
                if k in prm:
                    try:
                        dp[k] = int(prm.get(k) or 0)
                    except (ValueError, TypeError):
                        pass
            CFG.save(cfg)
            self.send_json(200, {'ok': True, 'deploy': dp})
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── laya 节点探测 ──
    def handle_laya_probe(self):
        """GET /admin/laya/probe —— 探测 laya 节点健康与延迟。"""
        try:
            from llm import laya_client as LC
            cfg = CFG.load()
            lay = (cfg.get('governance') or {}).get('laya') or {}
            url = lay.get('url') or 'http://127.0.0.1:8000'
            fb = lay.get('fallbackUrl') or None
            c = LC.LayaClient(url, lay.get('sk') or 'sk-laya',
                              timeout=int(lay.get('timeoutSec') or 10),
                              fallbacks=[fb] if fb else None)
            nodes = c.health()
            # 用一次真实决策测延迟
            probe_ok = False
            probe_ms = 0
            probe_err = ''
            if any(n['ok'] for n in nodes):
                try:
                    r = c.noul('这是一个测试判断')
                    probe_ok = True
                    probe_ms = r.get('ms') or 0
                except Exception as e:
                    probe_err = f'{type(e).__name__}: {str(e)[:100]}'
            self.send_json(200, {
                'configured': url,
                'nodes': nodes,
                'decision': {'ok': probe_ok, 'ms': probe_ms,
                             'error': probe_err},
                'ready': probe_ok,
            })
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── RAG 自动评分（调评分模型）──
    def handle_rag_autoscore(self, raw):
        """POST /admin/rag/autoscore

        body: {session?, limit?, batch?, concurrency?, rescore?, preview?}
          preview=true 只打前 5 条看效果，不写库
        """
        try:
            prm = json.loads(raw.decode('utf-8')) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            prm = {}

        try:
            from rag import score as RSC
        except ImportError as e:
            self.send_json(500, {'error': {
                'message': f'无法加载评分模块: {e}'}})
            return

        cfg = CFG.load()
        model_cfg = dict(cfg['scoring'])
        # ★ 把完整配置与 backend 塞进 model_cfg：
        #   scoring.backend 配成 laya 时，rag/score.py 需要
        #   governance.laya 的地址与密钥，还要知道走哪个后端。
        #   原先这里只传 scoring 小节，导致 laya 配置永远不生效，
        #   RAG 评分一直卡在 openai 路径上反复超时。
        model_cfg['_fullCfg'] = cfg
        _be = str(model_cfg.get('backend') or 'openai').lower()
        model_cfg['backend'] = _be
        # 记录评分独立后端（为空则跟随 backend）
        _rbe = str(model_cfg.get('recordsBackend') or '').lower() or _be
        model_cfg['recordsBackend'] = _rbe

        # 记录评分若也走 laya，直接拒绝（避免给错分）
        if _rbe == 'laya':
            self.send_json(400, {'error': {
                'message': ('RAG 记录评分不能用 laya：实测对中文无语义区分度'
                            '（完整技术结论与单字「嗯」都判低价值）。'
                            '请在「① 评分模型」把「记录评分后端」设为 openai'
                            '，工具评分仍可用 laya。'),
                'code': 'laya_unsuitable_for_records'}})
            return

        # laya 后端不需要 scoring.url（它用 governance.laya.url）
        if _be == 'laya':
            _lay = (cfg.get('governance') or {}).get('laya') or {}
            if not _lay.get('url'):
                self.send_json(400, {'error': {
                    'message': '评分后端设为 laya，但未配置 laya 地址，'
                               '请先在「① 评分模型」填写 laya URL'}})
                return
        elif not model_cfg.get('url'):
            self.send_json(400, {'error': {
                'message': '评分模型未配置，请先在「① 评分模型」设置 url'}})
            return

        preview = bool(prm.get('preview'))
        session = prm.get('session') or None
        limit = int(prm.get('limit') or 0)
        # 评分模型延迟波动大（实测 7~76s），默认串行避免排队
        batch = int(prm.get('batch') or 5)
        conc = int(prm.get('concurrency') or 1)
        rescore = bool(prm.get('rescore'))

        if preview:
            limit = 5
            rescore = True   # 预览时忽略已有评分

        # 评分会写库，与整理/清理串行
        got = _db_lock_acquire('评分', timeout=120)
        if not got:
            st = _db_lock_status()
            self.send_json(503, {'error': {
                'message': (f"数据库正被「{st['owner'] or '其他任务'}」"
                            f"占用 {st['heldSec']:.0f} 秒，请稍后重试"),
                'lock': st}})
            return

        conn = RS.connect()
        try:
            t0 = time.time()

            def prog(done, total, scored):
                if done % 5 == 0 or done == total:
                    log(f'自动评分 {done}/{total} 批，已评 {scored} 条')

            if preview:
                # 预览模式：dry=True，完全不写库
                st = RSC.score_records(
                    conn, model_cfg, session_id=session, limit=limit,
                    batch=batch, concurrency=conc, rescore=True,
                    progress=prog, dry=True)
                elapsed = round(time.time() - t0, 1)
                self.send_json(200, {
                    'ok': True, 'preview': True,
                    'elapsed': elapsed,
                    'message': f'预览：试评 {st["total"]} 条，'
                               f'耗时 {elapsed}s（未写库）',
                    'result': st,
                })
                return

            st = RSC.score_records(
                conn, model_cfg, session_id=session, limit=limit,
                batch=batch, concurrency=conc, rescore=rescore,
                progress=prog)

            elapsed = round(time.time() - t0, 1)
            log(f'自动评分完成: {st["message"]}，耗时 {elapsed}s')

            self.send_json(200, {
                'ok': True, 'preview': False,
                'elapsed': elapsed,
                'result': st,
                'stats': RS.score_stats(conn, session),
                'message': st['message'] + f'，耗时 {elapsed}s',
            })
        except Exception as e:
            log(f'自动评分失败: {type(e).__name__}: {e}')
            self.send_json(500, {'error': {
                'message': f'评分失败: {type(e).__name__}: {e}'}})
        finally:
            conn.close()
            try:
                _db_lock_release()
            except RuntimeError:
                pass

    # ── RAG 清理（面板按钮触发）──
    def handle_rag_clean(self, raw):
        """POST /admin/rag/clean

        body: {level?: 'noise'|'log'|'all', byScore?: int,
               preview?: bool, session?: str, vacuum?: bool}
        """
        try:
            prm = json.loads(raw.decode('utf-8')) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            prm = {}

        try:
            from rag import clean as RCL
        except ImportError as e:
            self.send_json(500, {'error': {
                'message': f'无法加载清理模块: {e}'}})
            return

        level = prm.get('level') or None
        by_score = prm.get('byScore')
        preview = bool(prm.get('preview'))
        session = prm.get('session') or None
        do_vacuum = bool(prm.get('vacuum'))

        if not level and by_score is None:
            self.send_json(400, {'error': {
                'message': '需要 level 或 byScore 参数'}})
            return

        # 串行化写操作：拿不到锁就排队等（最多等 60 秒）
        got = _db_lock_acquire('整理', timeout=60)
        if not got:
            st = _db_lock_status()
            self.send_json(503, {'error': {
                'message': (f"数据库正被「{st['owner'] or '其他任务'}」"
                            f"占用 {st['heldSec']:.0f} 秒，请稍后重试"),
                'lock': st}})
            return

        conn = RS.connect()
        try:
            records, _agg, _r = RCL.scan(conn)
            if session:
                records = [r for r in records if r['session'] == session]

            targets = []
            if level == 'noise':
                targets = [r for r in records if r['cat'] == 'noise']
            elif level == 'log':
                targets = [r for r in records
                           if r['cat'] in ('noise', 'log')]
            elif level == 'all':
                targets = [r for r in records if r['cat'] != 'knowledge']

            if by_score is not None:
                rows = conn.execute(
                    'SELECT session_id, hash, kind, units, human_score, '
                    'substr(COALESCE(summary,body),1,70) FROM records_v2 '
                    'WHERE human_score IS NOT NULL AND human_score <= ?',
                    (int(by_score),)).fetchall()
                for sid, h, kind, units, sc, prev in rows:
                    targets.append({
                        'session': sid, 'hash': h, 'kind': kind,
                        'units': int(units or 0), 'cat': 'scored',
                        'reason': f'评分{sc}', 'preview': prev or ''})

            seen = set()
            uniq = []
            for t in targets:
                k = (t['session'], t['hash'])
                if k in seen:
                    continue
                seen.add(k)
                uniq.append(t)
            targets = uniq

            by_reason = {}
            for t in targets:
                by_reason[t['reason']] = by_reason.get(t['reason'], 0) + 1
            total_u = sum(t['units'] for t in targets)

            if preview:
                self.send_json(200, {
                    'ok': True, 'preview': True,
                    'count': len(targets), 'units': total_u,
                    'byReason': by_reason,
                    'samples': [
                        {'cat': t['cat'], 'units': t['units'],
                         'reason': t['reason'], 'preview': t['preview']}
                        for t in targets[:20]],
                    'message': f'将清理 {len(targets)} 条 / {total_u:,} 单位',
                })
                return

            n = 0
            for t in targets:
                try:
                    conn.execute(
                        'DELETE FROM records_v2 WHERE session_id=? AND hash=?',
                        (t['session'], t['hash']))
                    conn.execute(
                        'DELETE FROM vectors_v2 WHERE session_id=? AND hash=?',
                        (t['session'], t['hash']))
                    n += 1
                except Exception:
                    pass

            # 同步计数与清理孤儿
            for sid, cnt, u in conn.execute(
                    'SELECT session_id, COUNT(*), COALESCE(SUM(units),0) '
                    'FROM records_v2 GROUP BY session_id').fetchall():
                nv = conn.execute(
                    'SELECT COUNT(*) FROM vectors_v2 WHERE session_id=?',
                    (sid,)).fetchone()[0]
                conn.execute(
                    'UPDATE sessions_v2 SET n_records=?, n_vectors=?, units=? '
                    'WHERE session_id=?', (cnt, nv, u, sid))
            conn.execute(
                'DELETE FROM vectors_v2 WHERE NOT EXISTS ('
                ' SELECT 1 FROM records_v2 r WHERE '
                ' r.session_id = vectors_v2.session_id '
                ' AND r.hash = vectors_v2.hash)')
            conn.execute(
                'DELETE FROM sessions_v2 WHERE session_id NOT IN ('
                ' SELECT DISTINCT session_id FROM records_v2)')
            conn.commit()

            # VACUUM 需要独占锁，容易与其他连接冲突。
            # 它只是压缩文件体积，失败不影响已删除的数据 —— 单独兜住。
            vacuum_ok = False
            vacuum_err = ''
            if do_vacuum:
                try:
                    conn.execute('VACUUM')
                    vacuum_ok = True
                except Exception as ve:
                    vacuum_err = f'{type(ve).__name__}: {ve}'
                    log(f'VACUUM 跳过（{vacuum_err}），数据已删除')

            left = conn.execute(
                'SELECT COUNT(*), COALESCE(SUM(units),0) '
                'FROM records_v2').fetchone()
            log(f'清理 {n} 条，剩余 {left[0]} 条 / {left[1]} 单位')

            msg = f'已清理 {n} 条，剩余 {left[0]} 条'
            if do_vacuum:
                msg += '（数据库已压缩）' if vacuum_ok else '（VACUUM 跳过）'
            self.send_json(200, {
                'ok': True, 'preview': False,
                'deleted': n, 'byReason': by_reason,
                'left': {'records': left[0], 'units': left[1]},
                'vacuum': {'ok': vacuum_ok, 'error': vacuum_err},
                'message': msg,
            })
        except Exception as e:
            log(f'清理失败: {type(e).__name__}: {e}')
            self.send_json(500, {'error': {
                'message': f'清理失败: {type(e).__name__}: {e}'}})
        finally:
            conn.close()
            try:
                _db_lock_release()
            except RuntimeError:
                pass

    # ── RAG 整理（面板按钮触发）──
    def handle_rag_consolidate(self, raw):
        """POST /admin/rag/consolidate

        body: {session?, mode?: 'rule'|'llm', dry?: bool}
          session 省略时整理全部会话
          mode 默认 rule（规则提炼，快）
        """
        try:
            prm = json.loads(raw.decode('utf-8')) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            prm = {}

        mode = prm.get('mode') or 'rule'
        dry = bool(prm.get('dry'))
        force = bool(prm.get('force'))
        sid = prm.get('session') or None

        try:
            from rag import consolidate as RC
        except ImportError as e:
            self.send_json(500, {'error': {
                'message': f'无法加载整理模块: {e}'}})
            return

        got = _db_lock_acquire('清理', timeout=60)
        if not got:
            st = _db_lock_status()
            self.send_json(503, {'error': {
                'message': (f"数据库正被「{st['owner'] or '其他任务'}」"
                            f"占用 {st['heldSec']:.0f} 秒，请稍后重试"),
                'lock': st}})
            return

        conn = RS.connect()
        try:
            sids = [sid] if sid else [
                r[0] for r in RS.list_sessions(conn)]
            if not sids:
                self.send_json(200, {
                    'ok': True, 'results': [],
                    'message': '没有可整理的会话'})
                return

            results = []
            t0 = time.time()
            for s in sids:
                try:
                    st = RC.consolidate(
                        conn, s,
                        use_llm=(mode == 'llm'),
                        dry=dry,
                        force=force)
                    if 'error' in st:
                        results.append({
                            'session': s, 'error': st['error'],
                            'protected': st.get('protected', False),
                            'keptArtifacts': st.get('keptArtifacts'),
                            'currentRecords': st.get('currentRecords'),
                        })
                        continue
                    results.append({
                        'session': s,
                        'origRecords': st['origRecords'],
                        'newRecords': st.get('newRecords', 0),
                        'knownRecords': st.get('knownRecords', 0),
                        'goneRecords': st.get('goneRecords', 0),
                        'noChange': st.get('noChange', False),
                        'incremental': st.get('incremental', False),
                        'message': st.get('message', ''),
                        'origUnits': st['origUnits'],
                        'deduped': st['deduped'],
                        'keptRecords': st['keptRecords'],
                        'groups': st['groups'],
                        'groupUnits': st['groupUnits'],
                        'topics': len(st['topics']),
                        'topicUnits': st['topicUnits'],
                        'ratioGroup': st['ratioGroup'],
                        'ratioTopic': st['ratioTopic'],
                        'method': st['method'],
                    })
                    log(f'整理 {s[:12]}: {st["groups"]} 组 / '
                        f'{len(st["topics"])} 主题，压缩 {st["ratioTopic"]}x')
                except Exception as e:
                    results.append({'session': s,
                                    'error': f'{type(e).__name__}: {e}'})

            elapsed = round(time.time() - t0, 1)
            self.send_json(200, {
                'ok': True,
                'mode': mode,
                'dry': dry,
                'elapsed': elapsed,
                'results': results,
                'message': f'整理完成：{len(results)} 个会话，耗时 {elapsed}s',
            })
        except Exception as e:
            log(f'整理失败: {type(e).__name__}: {e}')
            self.send_json(500, {'error': {
                'message': f'整理失败: {type(e).__name__}: {e}'}})
        finally:
            conn.close()
            try:
                _db_lock_release()
            except RuntimeError:
                pass

    # ── RAG 数据浏览与人工打分 ──
    def handle_rag_records(self):
        """GET /admin/rag/records —— 分页查记录。"""
        import urllib.parse as up
        prm = {}
        if '?' in self.path:
            qs = up.parse_qs(self.path.split('?', 1)[1])
            prm = {k: v[0] for k, v in qs.items()}

        def b(k):
            v = prm.get(k)
            return None if v in (None, '') else v in ('1', 'true', 'True')

        conn = RS.connect()
        try:
            r = RS.list_records(
                conn,
                session_id=prm.get('session') or None,
                kind=prm.get('kind') or None,
                scored=b('scored'),
                min_score=int(prm['min']) if prm.get('min') else None,
                max_score=int(prm['max']) if prm.get('max') else None,
                q=prm.get('q') or '',
                limit=min(int(prm.get('limit') or 50), 200),
                offset=int(prm.get('offset') or 0),
                order=prm.get('order') or 'seq')
            r['stats'] = RS.score_stats(conn, prm.get('session') or None)
            r['sessions'] = [
                {'id': x[0], 'records': x[5], 'units': x[7]}
                for x in RS.list_sessions(conn)]
        finally:
            conn.close()
        self.send_json(200, r)

    def handle_rag_record_body(self):
        """GET /admin/rag/body?session=&hash= —— 取单条原文。"""
        import urllib.parse as up
        prm = {}
        if '?' in self.path:
            qs = up.parse_qs(self.path.split('?', 1)[1])
            prm = {k: v[0] for k, v in qs.items()}
        sid, h = prm.get('session'), prm.get('hash')
        if not sid or not h:
            self.send_json(400, {'error': {'message': '需要 session 和 hash'}})
            return
        conn = RS.connect()
        try:
            row = RS.get_by_hash(conn, sid, h)
            if not row:
                self.send_json(404, {'error': {'message': '未找到'}})
                return
            body = row[5] or ''
            self.send_json(200, {
                'hash': row[0], 'kind': row[1], 'seq': row[2],
                'units': row[3], 'summary': row[4],
                'body': body[:20000],
                'truncated': len(body) > 20000,
                'totalUnits': row[3],
            })
        finally:
            conn.close()

    def handle_rag_score(self, raw):
        """POST /admin/rag/score —— 人工打分。

        body: {session, hash, score, note}  单条
              或 {session, items:[{hash,score,note}]}  批量
        """
        try:
            prm = json.loads(raw.decode('utf-8')) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            prm = {}
        sid = prm.get('session')
        if not sid:
            self.send_json(400, {'error': {'message': '需要 session'}})
            return

        conn = RS.connect()
        try:
            if 'items' in prm and isinstance(prm['items'], list):
                n = RS.batch_score(conn, sid, prm['items'])
                log(f'批量评分 {n} 条')
            else:
                h = prm.get('hash')
                if not h:
                    self.send_json(400, {'error': {'message': '需要 hash'}})
                    return
                sc = prm.get('score')
                RS.set_human_score(conn, sid, h,
                                   None if sc in (None, '') else int(sc),
                                   prm.get('note') or '')
                n = 1
                log(f'人工评分 {h} → {sc}')
            self.send_json(200, {'ok': True, 'count': n,
                                 'stats': RS.score_stats(conn, sid)})
        finally:
            conn.close()

    def handle_rag_topics(self):
        """GET /admin/rag/topics —— 整理结果（分组 + 主题）。"""
        import urllib.parse as up
        prm = {}
        if '?' in self.path:
            qs = up.parse_qs(self.path.split('?', 1)[1])
            prm = {k: v[0] for k, v in qs.items()}
        sid = prm.get('session') or None

        conn = RS.connect()
        try:
            try:
                RS._migrate(conn)
                conn.executescript(
                    __import__('rag_consolidate').SCHEMA)
                conn.commit()
            except Exception:
                pass

            w = ' WHERE session_id=?' if sid else ''
            a = (sid,) if sid else ()

            topics = []
            for r in conn.execute(
                    f'SELECT session_id,biz,n_groups,units_before,units_after,'
                    f'methodology,keywords,updated_at FROM rag_topics{w} '
                    f'ORDER BY units_after DESC', a):
                topics.append({
                    'session': r[0], 'biz': r[1], 'groups': r[2],
                    'unitsBefore': r[3], 'unitsAfter': r[4],
                    'methodology': r[5] or '',
                    'keywords': json.loads(r[6]) if r[6] else [],
                    'updatedAt': r[7],
                    'ratio': round((r[3] or 0) / max(r[4] or 1, 1), 1),
                })

            groups = []
            for r in conn.execute(
                    f'SELECT session_id,biz,seq_start,seq_end,n_records,'
                    f'units_before,units_after,summary,method,created_at '
                    f'FROM rag_groups{w} ORDER BY biz,seq_start', a):
                groups.append({
                    'session': r[0], 'biz': r[1],
                    'seqStart': r[2], 'seqEnd': r[3], 'records': r[4],
                    'unitsBefore': r[5], 'unitsAfter': r[6],
                    'summary': r[7] or '', 'method': r[8],
                })

            self.send_json(200, {'topics': topics, 'groups': groups})
        finally:
            conn.close()

    # ── 成本对比（透明盒核心视图）──
    def handle_cost(self):
        """GET /admin/cost —— 返回成本对比数据。

        按主题（业务域）聚合，展示：
          · 治理前体积 / token
          · 治理后体积 / token
          · 各环节节省明细
          · 实际提示词样本
        """
        import urllib.parse as up
        prm = {}
        if '?' in self.path:
            qs = up.parse_qs(self.path.split('?', 1)[1])
            prm = {k: v[0] for k, v in qs.items()}

        limit = int(prm.get('limit') or 200)
        events = load_cost_events(limit)
        summary = aggregate_cost(events)
        self.send_json(200, summary)

    def handle_cost_clear(self):
        """POST /admin/cost/clear —— 清空成本记录（归档后清空）。"""
        try:
            if os.path.exists(ARCHIVE):
                bak = ARCHIVE + '.old'
                try:
                    if os.path.exists(bak):
                        os.remove(bak)
                    os.replace(ARCHIVE, bak)
                except OSError:
                    pass
            self.send_json(200, {'ok': True,
                                 'message': '成本记录已归档为 .old'})
        except OSError as e:
            self.send_json(500, {'error': {'message': str(e)}})

    # ── 接入信息（baseURL / SK 组合）──
    def handle_endpoint_info(self):
        """返回客户端可用的接入地址组合。

        绑定 127.0.0.1  → 只有回环地址
        绑定 0.0.0.0    → 回环 + 每个局域网 IP 各一条
        """
        cfg = CFG.load()
        px = cfg.get('proxy') or {}
        host = str(px.get('host') or '127.0.0.1')
        port = int(px.get('port') or 8788)
        sk = str(px.get('sk') or '')
        need_sk = bool(px.get('requireSk'))
        alias = GLASSBOX_ALIAS

        endpoints = []

        if host == '0.0.0.0':
            # 局域网模式：回环 + 所有局域网 IP
            endpoints.append({
                'kind': 'loopback',
                'label': '本机访问',
                'baseUrl': f'http://127.0.0.1:{port}/v1',
            })
            for ip in detect_lan_ips():
                endpoints.append({
                    'kind': 'lan',
                    'label': f'局域网（{ip}）',
                    'baseUrl': f'http://{ip}:{port}/v1',
                })
            if len(endpoints) == 1:
                endpoints.append({
                    'kind': 'lan',
                    'label': '局域网（未探测到 IP）',
                    'baseUrl': f'http://<本机IP>:{port}/v1',
                })
        else:
            # 本机模式：仅回环（或配置的地址）
            endpoints.append({
                'kind': 'loopback',
                'label': '本机访问',
                'baseUrl': f'http://{host}:{port}/v1',
            })

        self.send_json(200, {
            'host': host,
            'port': port,
            'alias': alias,
            'sk': sk,
            'requireSk': need_sk,
            'endpoints': endpoints,
            'note': ('绑定 0.0.0.0 时局域网可访问，客户端用对应 IP 替换 baseURL；'
                     'SK 必须开启校验' if host == '0.0.0.0'
                     else '仅本机可访问；如需局域网使用请把监听地址改为 0.0.0.0'),
        })

    # ── 向量后端探测 ──
    def handle_embedding_probe(self):
        """GET /admin/embedding/probe —— 探测本地与外部向量后端。"""
        try:
            from llm import embedder as EMB
            cfg = CFG.load()
            r = EMB.probe(cfg.get('embedding') or {})
            self.send_json(200, r)
        except Exception as e:
            self.send_json(500, {'error': {
                'message': f'{type(e).__name__}: {e}'}})

    # ── 环境安装（检查 / 装依赖 / 下模型）──
    def handle_env_check(self):
        """GET /admin/env —— 返回环境状态。"""
        try:
            r = INST.check_all()
            self.send_json(200, r)
        except Exception as e:
            self.send_json(500, {'error': {'message': str(e)}})

    def handle_env_action(self, raw):
        """POST /admin/env {action, url} —— 执行安装动作。"""
        try:
            prm = json.loads(raw.decode('utf-8')) if raw else {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            prm = {}

        action = str(prm.get('action') or '')
        url = prm.get('url') or None

        if action == 'install':
            log('开始安装 Python 依赖…')
            ok, logs = INST.install_deps()
            log(f'依赖安装{"成功" if ok else "失败"}')
            self.send_json(200, {'ok': ok, 'action': 'install', 'logs': logs,
                                 'env': INST.check_all()})
            return

        if action == 'download':
            log(f'开始下载模型（源: {url or INST.DEFAULT_MODEL_URL}）…')
            ok, logs = INST.download_model(url)
            log(f'模型下载{"完成" if ok else "未完成"}')
            self.send_json(200, {'ok': ok, 'action': 'download', 'logs': logs,
                                 'env': INST.check_all()})
            return

        if action == 'verify':
            ok, msg = INST.verify()
            log(f'安装验证: {msg}')
            self.send_json(200, {'ok': ok, 'action': 'verify',
                                 'message': msg, 'env': INST.check_all()})
            return

        self.send_json(400, {'error': {
            'message': f'未知动作 {action}，支持 install / download / verify'}})

    # ── 重启（自重启子进程后退出）──
    def handle_restart(self):
        """重启代理：拉起新进程后自身退出。

        做法：
          ① 用当前 Python 解释器 + 相同参数启动一个 detached 子进程
          ② 子进程等 1.5 秒（等父进程释放端口）
          ③ 父进程响应后退出
        """
        import subprocess
        import sys as _sys

        cfg = CFG.load()
        px = cfg.get('proxy') or {}
        host = str(px.get('host') or '127.0.0.1')
        port = int(px.get('port') or 8788)

        script = os.path.abspath(__file__)
        cmd = [_sys.executable, script, '--host', host, '--port', str(port)]

        log(f'收到重启请求 → 将监听 {host}:{port}')

        # 先回响应，让浏览器拿到结果
        self.send_json(200, {
            'ok': True,
            'message': f'正在重启，稍后请访问 http://{host}:{port}/admin',
            'host': host, 'port': port,
        })

        # 用 detached 方式拉起新进程（Windows 用 CREATE_NEW_CONSOLE / DETACHED）
        def _spawn():
            time.sleep(1.5)          # 等父进程释放端口
            try:
                flags = 0
                if os.name == 'nt':
                    # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
                    flags = 0x00000008 | 0x00000200
                subprocess.Popen(
                    cmd, cwd=os.path.dirname(script),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    stdin=subprocess.DEVNULL,
                    creationflags=flags,
                    close_fds=True)
                log('新进程已拉起，父进程退出')
            except Exception as e:
                log(f'拉起新进程失败: {e}')
            finally:
                os._exit(0)

        # 后台线程执行，主线程返回后进程退出
        th = threading.Thread(target=_spawn, daemon=True)
        th.start()

    # ── RAG 检索端点（对应 kb_search / kb_rag）──
    def _rag_params(self, raw=None):
        """从 query string 或 body 取参数。"""
        import urllib.parse as up
        params = {}
        if '?' in self.path:
            qs = up.parse_qs(self.path.split('?', 1)[1])
            params.update({k: v[0] for k, v in qs.items()})
        if raw:
            try:
                params.update(json.loads(raw.decode('utf-8')))
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
        return params

    def handle_rag_search(self, raw=None):
        """kb_search 等价：返回最相关片段 + 来源。"""
        prm = self._rag_params(raw)
        sid = str(prm.get('session') or prm.get('session_id') or '')
        query = str(prm.get('query') or prm.get('q') or '')
        if not sid or not query:
            self.send_json(400, {'error': {
                'message': '需要 session 和 query 参数'}})
            return

        conn = RS.connect()
        try:
            RS.purge_expired(conn)
            r = RG.search(
                conn, sid, query,
                top_k=int(prm.get('top_k') or 5),
                mode=prm.get('mode') or 'hybrid',
                snippet=int(prm.get('snippet') or 300))
        finally:
            conn.close()

        log(f'RAG检索 [{sid[:12]}] "{query[:30]}" → '
            f'{len(r.get("hits") or [])} 命中 / {r.get("ms")}ms')
        self.send_json(200, r)

    def handle_rag_ask(self, raw=None):
        """kb_rag 等价：返回 evidence 集合供模型作答。"""
        prm = self._rag_params(raw)
        sid = str(prm.get('session') or prm.get('session_id') or '')
        q = str(prm.get('query') or prm.get('question') or prm.get('q') or '')
        if not sid or not q:
            self.send_json(400, {'error': {
                'message': '需要 session 和 query 参数'}})
            return

        conn = RS.connect()
        try:
            RS.purge_expired(conn)
            r = RG.rag(
                conn, sid, q,
                top_k=int(prm.get('top_k') or 3),
                mode=prm.get('mode') or 'hybrid',
                snippet=int(prm.get('snippet') or 400),
                strict=bool(prm.get('strict')))
        finally:
            conn.close()

        log(f'RAG问答 [{sid[:12]}] "{q[:30]}" → '
            f'{len(r.get("evidence") or [])} 条证据 / {r.get("ms")}ms')
        self.send_json(200, r)

    def _load_history_from_store(self, sid, messages, gov):
        """从 rag.db 按 sid 找回历史消息，补到 messages 前面。

        返回 (新 messages, 补了几条)。
        客户端已带的同内容消息会被去重，不会重复。
        """
        max_n = int(gov.get('historyInjectMax', 20))
        if max_n <= 0:
            return messages, 0

        # 客户端已带的消息指纹（用于去重）
        def _fp(role, text):
            return role + '|' + hashlib.sha256(
                text.encode('utf-8', 'replace')).hexdigest()[:16]

        seen = set()
        for m in messages:
            if not isinstance(m, dict):
                continue
            role = m.get('role') or ''
            if role in ('system', 'developer'):
                continue
            c = m.get('content')
            text = c if isinstance(c, str) else (
                json.dumps(c, ensure_ascii=False) if c else '')
            if text:
                seen.add(_fp(role, text))

        # 从库里取最近记录
        try:
            conn = RS.connect()
            try:
                RS.purge_expired(conn)
                rows = conn.execute(
                    'SELECT kind, body, created_at, seq FROM records_v2 '
                    'WHERE session_id=? ORDER BY created_at DESC, seq DESC '
                    'LIMIT ?', (sid, max_n * 3)).fetchall()
            finally:
                conn.close()
        except Exception as e:
            log(f'补历史读取失败（忽略）: {e}')
            return messages, 0

        # 按时间正序还原，去重
        picked = []
        for kind, body, _ca, _seq in reversed(rows):
            role = kind if kind in ('user', 'assistant') else None
            if not role:
                continue
            text = (body or '')[:4000]
            if not text:
                continue
            fp = _fp(role, text)
            if fp in seen:
                continue
            seen.add(fp)
            picked.append({'role': role, 'content': text})
            if len(picked) >= max_n:
                break

        if not picked:
            return messages, 0

        # 找插入点：第一个非 system 消息之前
        out = list(messages)
        ins = 0
        for i, m in enumerate(out):
            if isinstance(m, dict) and m.get('role') not in (
                    'system', 'developer'):
                ins = i
                break
        out[ins:ins] = picked
        return out, len(picked)

    def _archive_messages(self, sid, messages, gov, task=''):
        """把消息入库（不替换），供后续检索。

        与 quantify_history 的区别：只入库，不改 messages。
        """
        recs = []
        for i, m in enumerate(messages):
            if not isinstance(m, dict):
                continue
            role = m.get('role')
            if role in ('system', 'developer'):
                continue          # 系统提示词不入历史库
            c = m.get('content')
            if isinstance(c, str):
                text = c
            elif isinstance(c, list):
                text = json.dumps(c, ensure_ascii=False)
            else:
                text = ''
            if not text:
                continue
            recs.append({
                'kind': role or 'other',
                'seq': i,
                'body': text,
                'summary': first_sentence(text, 240),
                'keywords': [],
            })

        if not recs:
            return

        conn = RS.connect()
        try:
            RS.purge_expired(conn)
            saved = RS.save_records(
                conn, sid, recs,
                ttl=int(gov.get('ttlSec', RS.DEFAULT_TTL_SEC)),
                max_lifetime=int(gov.get('maxLifetimeSec',
                                         RS.DEFAULT_MAX_LIFETIME_SEC)),
                embedder=None)
            if saved.get('saved'):
                log(f'已入库 {saved["saved"]} 条（去重 {saved.get("dup", 0)}）')
        finally:
            conn.close()

    # ── 历史量化 ──
    def quantify_history(self, sid, messages, gov, task=''):
        """把较旧的历史消息量化入库，返回统计。

        策略：
          · 保留最近 K 条原文（K 由 recentKeep 配置）
          · 更早的消息 → 入 SQLite + 向量 → 生成摘要索引表
          · 索引表体积更小，替换掉原始消息
        """
        # ── 模式判定 ──
        # ① 先算当前历史 token 估算
        hist_units = sum(
            RS.u16(m.get('content') if isinstance(m.get('content'), str)
                   else json.dumps(m.get('content'), ensure_ascii=False))
            for m in messages if isinstance(m, dict))
        hist_tokens = int(hist_units / 1.8)   # 中英混合经验系数

        # ② 自动切换：低于阈值保正确率，超过则压 token
        mode = gov.get('historyMode', 'diff')
        if gov.get('historyAutoSwitch', True):
            thr = int(gov.get('historyTokenThreshold', 20000))
            mode = 'full' if hist_tokens < thr else 'diff'
            auto_note = f'auto({hist_tokens}<{thr}→full)' if hist_tokens < thr \
                else f'auto({hist_tokens}≥{thr}→diff)'
        else:
            auto_note = f'manual({mode})'

        # ③ 业务主题覆盖（优先级最高）
        by_biz = gov.get('historyModeByBiz') or {}
        biz_hit = None
        for b, m in by_biz.items():
            if b and b.lower() in (task or '').lower():
                biz_hit = m
                break
        if biz_hit:
            mode = biz_hit
            auto_note = f'biz({b}→{mode})'

        if mode == 'full':
            # full 模式：原文透传，但**仍然入库**，保证后续可检索。
            # 早期版本直接 return 不写库，导致真实客户端历史从未被记录，
            # rag_search 永远返回空（实测连调 6 轮全空）。
            log(f'历史模式 {auto_note}：原文透传 {hist_tokens} token')
            try:
                self._archive_messages(sid, messages, gov, task)
            except Exception as e:
                log(f'full 模式入库失败（忽略）: {e}')
            return {'mode': 'full', 'messages': None,
                    'autoNote': auto_note, 'histTokens': hist_tokens,
                    'note': 'full 模式，原文透传（已入库）'}


        keep_recent = int(gov.get('recentKeep', 8))
        if len(messages) <= keep_recent + 2:
            return None

        # 原文本总长不足阈值时量化无意义（索引表可能更大）
        min_units = int(gov.get('historyMinUnits', 8000))
        total_units = sum(
            RS.u16(m.get('content') if isinstance(m.get('content'), str)
                   else json.dumps(m.get('content'), ensure_ascii=False))
            for m in messages if isinstance(m, dict))
        if total_units < min_units:
            return None

        old_msgs = messages[:-keep_recent]
        recent = messages[-keep_recent:]

        # 组记录
        recs = []
        for i, m in enumerate(old_msgs):
            if not isinstance(m, dict):
                continue
            c = m.get('content')
            text = c if isinstance(c, str) else json.dumps(c, ensure_ascii=False)
            if not text:
                continue
            recs.append({
                'kind': m.get('role', 'other'),
                'seq': i,
                'body': text,
                'summary': first_sentence(text, 200),
                'keywords': [],
            })

        if not recs:
            return None

        conn = RS.connect()
        try:
            RS.purge_expired(conn)          # 惰性清理
            saved = RS.save_records(
                conn, sid, recs,
                ttl=int(gov.get('ttlSec', RS.DEFAULT_TTL_SEC)),
                max_lifetime=int(gov.get('maxLifetimeSec', RS.DEFAULT_MAX_LIFETIME_SEC)),
                embedder=None,              # 向量异步/离线做，避免阻塞请求
            )
            table, n, units = RS.build_index_table(conn, sid)
        finally:
            conn.close()

        if not table:
            return None

        idx_units = RS.u16(table)
        # 索引表更大就不替换（无收益）
        if idx_units >= units:
            log(f'历史量化无收益（索引 {idx_units} ≥ 原 {units}），跳过')
            return None

        note = {
            'sessionId': sid,
            'mode': 'diff',          # 必须显式标注，否则聚合时误显示为 full
            'quantified': len(recs),
            'saved': saved.get('saved', 0),
            'indexUnits': idx_units,
            'origUnits': units,
        }
        log(f'历史量化 [{sid[:14]}] {len(recs)} 条 → 索引 {idx_units} 单位'
            f'（原 {units}，压缩 {units/max(idx_units,1):.1f}x）')

        # ★ 构造替换后的 messages（B 策略：user 全留 + assistant 压缩）
        # 实测依据：30 主题对比，B 策略准确率与 full 相同（29/30），
        #           而 A 策略（全压）只有 27/30 —— 关键数字会被摘要吃掉。
        sys_msgs = [m for m in messages
                    if isinstance(m, dict) and m.get('role') == 'system']
        # 旧消息拆成 user / assistant
        old_user = [m for m in old_msgs
                    if isinstance(m, dict) and m.get('role') == 'user']
        old_asst = [m for m in old_msgs
                    if isinstance(m, dict) and m.get('role') == 'assistant']
        # assistant 压缩成索引行
        asst_lines = []
        for m in old_asst:
            c = str(m.get('content') or '').replace('\n', ' ')
            if not c:
                continue
            asst_lines.append(f'{RS.norm_hash(c)[:8]} {c[:40]}')
        asst_index = ('早期助手回复索引（原文可按 hash 回取）：\n'
                      + '\n'.join(asst_lines)) if asst_lines else ''

        replaced = list(sys_msgs) + list(old_user)
        if asst_index:
            replaced.append({'role': 'system', 'content': asst_index})
        replaced += recent

        note['messages'] = replaced
        note['newUnits'] = sum(
            RS.u16(m.get('content') if isinstance(m.get('content'), str)
                   else json.dumps(m.get('content'), ensure_ascii=False))
            for m in replaced)
        return note

    # ── 转发工作模型（含本组件工具调用循环）──
    def forward(self, cfg, body, session_id='', dry=False,
                injected=None, client_exec=False):
        """转发工作模型，支持流式与非流式。

        stream=true  → SSE 逐块转发，正确发 finish_reason 与 [DONE]
        stream=false → 一次性 JSON
        """
        wk = cfg['working']
        url = wk['url'].rstrip('/')
        if not url.endswith('/v1'):
            url += '/v1'
        url += '/chat/completions'

        want_stream = bool(body.get('stream'))
        msgs = list(body.get('messages') or [])
        tools = body.get('tools') or []
        # 工具调用最多轮次：每轮是一次完整的模型请求。
        # 核心工具需要「执行 → 回灌 → 再请求」，至少 2 轮；
        # 留 6 轮余量应付多工具链式调用。
        max_rounds = 6
        rnd = 0

        while rnd < max_rounds:
            rnd += 1
            payload = {
                'model': wk['model'],
                'messages': msgs,
                'temperature': body.get('temperature', 0),
                # 始终向上游要流式：即使客户端要非流式，
                # 我们也需要增量来判断 tool_calls，最后再聚合返回。
                'stream': True,
            }
            if tools:
                payload['tools'] = tools
            if body.get('max_tokens'):
                payload['max_tokens'] = body['max_tokens']
            # 始终要求用量统计：非流式客户端也需要 usage，
            # 且成本追踪依赖它（上游只在 stream 模式下返回 usage）。
            so = dict(body.get('stream_options') or {})
            so['include_usage'] = True
            payload['stream_options'] = so

            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            headers = {
                'Content-Type': 'application/json',
                'Accept': 'text/event-stream',
            }
            if wk.get('sk'):
                headers['Authorization'] = 'Bearer ' + wk['sk']

            req = urllib.request.Request(url, data=data, method='POST',
                                        headers=headers)
            try:
                upstream = urllib.request.urlopen(
                    req, timeout=wk['timeoutMs'] / 1000)
            except urllib.error.HTTPError as e:
                detail = e.read()[:2000]
                with STATS_LOCK_UPDATE() as s_:
                    s_['errors'] += 1
                log(f'工作模型 HTTP {e.code}: {detail[:200]}')
                self.send_raw(e.code, detail,
                              e.headers.get('content-type',
                                            'application/json'))
                return
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                with STATS_LOCK_UPDATE() as s_:
                    s_['errors'] += 1
                log(f'工作模型连接失败: {e}')
                self.send_json(502, {'error': {
                    'message': f'working model unreachable: {e}'}})
                return

            # ── 逐块读上游 SSE ──
            acc_text = []          # 累积正文
            acc_calls = {}         # 累积 tool_calls: index -> {id,name,args}
            finish = None
            usage = None
            role_sent = False

            streamed_any = False   # 是否已向客户端吐过内容
            pending_out = []       # 客户端非流式时，先缓存起来

            started_sse = False

            def _ensure_sse():
                """首次输出前切到 SSE 响应头。"""
                nonlocal started_sse, streamed_any
                if started_sse:
                    return
                started_sse = True
                self.send_response(200)
                self.send_header('Content-Type', 'text/event-stream; '
                                                'charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.send_header('Connection', 'keep-alive')
                self.send_header('X-Accel-Buffering', 'no')
                self.end_headers()

            def _emit(obj):
                """向客户端发一条 SSE 事件（仅流式模式）。"""
                nonlocal streamed_any
                if not want_stream:
                    pending_out.append(obj)
                    return
                _ensure_sse()
                try:
                    chunk = 'data: ' + json.dumps(
                        obj, ensure_ascii=False) + '\n\n'
                    self.wfile.write(chunk.encode('utf-8'))
                    self.wfile.flush()
                    streamed_any = True
                except (BrokenPipeError, ConnectionResetError, OSError):
                    raise _ClientGone()

            try:
                for raw_line in upstream:
                    line = raw_line.decode('utf-8', 'replace').strip()
                    if not line or line.startswith(':'):
                        continue
                    if not line.startswith('data:'):
                        continue
                    chunk = line[5:].strip()
                    if chunk == '[DONE]':
                        break
                    try:
                        ev = json.loads(chunk)
                    except json.JSONDecodeError:
                        continue

                    ch = (ev.get('choices') or [{}])[0]
                    delta = ch.get('delta') or {}
                    fr = ch.get('finish_reason')
                    if fr:
                        finish = fr
                    if ev.get('usage'):
                        usage = ev['usage']
                    # 部分上游把 usage 放在 choices 为空的块里
                    elif ev.get('object') == 'chat.completion.chunk' \
                            and not ev.get('choices') and ev.get('usage'):
                        usage = ev['usage']

                    # 累积正文
                    txt = delta.get('content')
                    if txt:
                        acc_text.append(txt)

                    # 累积 tool_calls（增量分片）
                    for tc in (delta.get('tool_calls') or []):
                        idx = tc.get('index', 0)
                        cur = acc_calls.setdefault(idx, {
                            'id': '', 'name': '', 'arguments': ''})
                        if tc.get('id'):
                            cur['id'] = tc['id']
                        fn = tc.get('function') or {}
                        if fn.get('name'):
                            cur['name'] = fn['name']
                        if fn.get('arguments'):
                            cur['arguments'] += fn['arguments']

                    # 无工具调用意图时，实时转发正文给客户端
                    if want_stream and txt and not acc_calls:
                        _emit({
                            'id': ev.get('id') or 'chatcmpl-glassbox',
                            'object': 'chat.completion.chunk',
                            'created': ev.get('created') or int(time.time()),
                            'model': ev.get('model') or wk['model'],
                            'choices': [{
                                'index': 0,
                                'delta': ({'role': 'assistant'}
                                          if not role_sent else {'content': txt}),
                                'finish_reason': None,
                            }],
                        })
                        role_sent = True

            except _ClientGone:
                log('客户端断开，中止本轮转发')
                try:
                    upstream.close()
                except Exception:
                    pass
                return
            finally:
                try:
                    upstream.close()
                except Exception:
                    pass

            # ── 判断工具调用 ──
            tool_calls = []
            for idx in sorted(acc_calls):
                c = acc_calls[idx]
                if not c['name']:
                    continue
                tool_calls.append({
                    'id': c['id'] or f'call_gb_{idx}',
                    'type': 'function',
                    'function': {'name': c['name'],
                                 'arguments': c['arguments'] or '{}'},
                })

            # 无工具调用 → 收尾
            if not tool_calls:
                full_text = ''.join(acc_text)
                if want_stream:
                    tail = {
                        'id': 'chatcmpl-glassbox',
                        'object': 'chat.completion.chunk',
                        'created': int(time.time()),
                        'model': wk['model'],
                        'choices': [{
                            'index': 0,
                            'delta': ({'content': full_text}
                                      if not role_sent and full_text else {}),
                            'finish_reason': finish or 'stop',
                        }],
                    }
                    if usage:
                        tail['usage'] = usage
                    _emit(tail)
                    # 必须发 [DONE]，客户端靠它结束
                    _ensure_sse()
                    try:
                        self.wfile.write(b'data: [DONE]\n\n')
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return

                self.send_json(200, {
                    'id': 'chatcmpl-glassbox',
                    'object': 'chat.completion',
                    'created': int(time.time()),
                    'model': wk['model'],
                    'choices': [{
                        'index': 0,
                        'message': {'role': 'assistant',
                                    'content': full_text},
                        'finish_reason': finish or 'stop',
                    }],
                    'usage': usage or {},
                })
                return

            # ── 执行权归属 ──
            # 原则：会话起点决定终点，终点决定执行者。
            #
            #   client_exec=True  客户端声明「我自己执行全部工具」
            #     → 任何 tool_calls 都原样返回，服务端一个都不碰。
            #       用于 ChatUI 这类自带执行能力的内嵌客户端。
            #
            #   client_exec=False 默认
            #     → 只看「本次是否由 GlassBox 注入」：
            #       注入的（客户端没有的）由代理执行；
            #       客户端自带的转交客户端。
            #
            # 为什么需要 client_exec：
            #   网关注入的目录（rag_* 等）客户端本来没有实现，
            #   但客户端可以「按 schema 自己吸收注册」（见 ChatUI 的
            #   absorbTools），此时它要求全部 tool_calls 都回给自己，
            #   由它统一分发到自己的执行表。服务端不该抢。
            if client_exec:
                log(f'客户端声明自执行，转交全部 {len(tool_calls)} 个工具调用')
                self._stream_tool_calls(tool_calls, acc_text, wk, want_stream)
                return

            _inj = set(injected or ())
            core_calls = [tc for tc in tool_calls
                          if tc['function']['name'] in _inj]
            client_calls = [tc for tc in tool_calls
                            if tc['function']['name'] not in _inj]

            if not core_calls:
                # 全是客户端工具 → 转交流式 tool_calls
                log(f'转交客户端执行 {len(client_calls)} 个工具调用')
                self._stream_tool_calls(tool_calls, acc_text, wk, want_stream)
                return

            log(f'代理自执行 {len(core_calls)} 个核心工具'
                f'（客户端工具 {len(client_calls)} 个）')

            # 熔断：连续空结果就不再让模型继续问下去。
            # 实测出现过模型连调 6 轮 rag_search 全返回空，
            # 耗尽轮次上限后给用户返回空回复。
            empty_rounds = 0

            # 执行核心工具，结果回灌
            msgs.append({
                'role': 'assistant',
                'content': ''.join(acc_text) or '',
                'tool_calls': core_calls,
            })
            for tc in core_calls:
                name = tc['function']['name']
                try:
                    args = json.loads(tc['function']['arguments'] or '{}')
                except json.JSONDecodeError:
                    args = {}
                result, _ = CT.execute(name, args, session_id)
                log(f'  {name}({str(args)[:60]}) → '
                    f'{str(result)[:80].replace(chr(10), " ")}')

                # 空结果判定：hits/evidence 全空，或带 error
                is_empty = False
                if isinstance(result, dict):
                    if result.get('error'):
                        is_empty = True
                    elif 'hits' in result and not result.get('hits'):
                        is_empty = True
                    elif 'evidence' in result and not result.get('evidence'):
                        is_empty = True
                if not is_empty:
                    empty_rounds = 0
                else:
                    empty_rounds += 1
                msgs.append({
                    'role': 'tool',
                    'tool_call_id': tc['id'],
                    'content': json.dumps(result, ensure_ascii=False)[:8000],
                })

            if client_calls:
                log(f'  同时有 {len(client_calls)} 个客户端工具，先转交')
                self._stream_tool_calls(client_calls, acc_text, wk, want_stream)
                return

            # 熔断：检索连续为空 → 明确告知模型用自身知识回答。
            # 业务原则：RAG 只是记忆辅助，查不到不代表不能回答。
            if empty_rounds >= 2:
                log(f'  连续 {empty_rounds} 轮检索为空 → 转交工作模型自行作答')
                msgs.append({
                    'role': 'system',
                    'content': (
                        '【重要】历史检索多次返回空结果，说明本次会话的'
                        '历史库中没有相关内容。这不影响你的能力：\n'
                        '· 请直接基于你自己的知识完整回答用户的问题\n'
                        '· 不要再调用任何 rag_* 检索工具\n'
                        '· 如果确实需要项目内信息，请调用文件类工具'
                        '（read / glob / grep）而不是历史检索\n'
                        '· 不要告诉用户"检索失败"，就当没有历史记忆这回事，'
                        '正常把任务做完'),
                })
                # 清空工具，强制模型直接作答
                tools = []
                empty_rounds = 0

            # 继续下一轮（核心工具结果已回灌）
            log(f'  核心工具已执行，发起第 {rnd + 1} 轮请求')

        # ── 轮次耗尽兜底：不带工具再请求一次，确保用户拿到回答 ──
        log(f'工具调用达 {max_rounds} 轮上限 → 兜底请求（不带工具）')
        try:
            fb_msgs = list(msgs)
            fb_msgs.append({
                'role': 'system',
                'content': ('工具调用已达上限。请立即基于现有信息给用户'
                            '一个完整回答，不要再调用任何工具。'),
            })
            fb_payload = {
                'model': wk['model'],
                'messages': fb_msgs,
                'temperature': body.get('temperature', 0),
                'stream': True,
            }
            if body.get('max_tokens'):
                fb_payload['max_tokens'] = body['max_tokens']
            if body.get('stream_options'):
                fb_payload['stream_options'] = body['stream_options']

            fb_data = json.dumps(fb_payload, ensure_ascii=False).encode('utf-8')
            fb_headers = {'Content-Type': 'application/json',
                          'Accept': 'text/event-stream'}
            if wk.get('sk'):
                fb_headers['Authorization'] = 'Bearer ' + wk['sk']
            fb_req = urllib.request.Request(url, data=fb_data,
                                            method='POST', headers=fb_headers)

            fb_text = []
            fb_finish = None
            fb_usage = None
            with urllib.request.urlopen(fb_req,
                                        timeout=wk['timeoutMs'] / 1000) as fr:
                for raw in fr:
                    line = raw.decode('utf-8', 'replace').strip()
                    if not line.startswith('data:'):
                        continue
                    d0 = line[5:].strip()
                    if d0 == '[DONE]':
                        break
                    try:
                        ev = json.loads(d0)
                    except json.JSONDecodeError:
                        continue
                    ch = (ev.get('choices') or [{}])[0]
                    txt = (ch.get('delta') or {}).get('content')
                    if txt:
                        fb_text.append(txt)
                    if ch.get('finish_reason'):
                        fb_finish = ch['finish_reason']
                    if ev.get('usage'):
                        fb_usage = ev['usage']

            full = ''.join(fb_text)
            log(f'兜底回答 {len(full)} 字')

            if want_stream:
                self.send_response(200)
                self.send_header('Content-Type',
                                 'text/event-stream; charset=utf-8')
                self.send_header('Cache-Control', 'no-cache')
                self.end_headers()
                base = {'id': 'chatcmpl-glassbox',
                        'object': 'chat.completion.chunk',
                        'created': int(time.time()), 'model': wk['model']}
                for obj in (
                    {**base, 'choices': [{'index': 0,
                                          'delta': {'role': 'assistant',
                                                    'content': full},
                                          'finish_reason': None}]},
                    {**base, 'choices': [{'index': 0, 'delta': {},
                                          'finish_reason': fb_finish or 'stop'}]},
                ):
                    try:
                        self.wfile.write(
                            ('data: ' + json.dumps(obj, ensure_ascii=False)
                             + '\n\n').encode('utf-8'))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        return
                try:
                    self.wfile.write(b'data: [DONE]\n\n')
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
            else:
                self.send_json(200, {
                    'id': 'chatcmpl-glassbox',
                    'object': 'chat.completion',
                    'created': int(time.time()),
                    'model': wk['model'],
                    'choices': [{'index': 0,
                                 'message': {'role': 'assistant',
                                             'content': full},
                                 'finish_reason': fb_finish or 'stop'}],
                    'usage': fb_usage or {},
                })
            return
        except Exception as e:
            log(f'兜底请求失败: {e}')
            # 最终保底：至少给客户端一个合法的结束
            if want_stream:
                self._ensure_done(wk['model'])
            else:
                self.send_json(200, {
                    'id': 'chatcmpl-glassbox',
                    'object': 'chat.completion',
                    'created': int(time.time()),
                    'model': wk['model'],
                    'choices': [{'index': 0,
                                 'message': {'role': 'assistant',
                                             'content': ''},
                                 'finish_reason': 'stop'}],
                })

    def _stream_tool_calls(self, tool_calls, acc_text, wk, want_stream):
        """把工具调用以流式格式发给客户端。"""
        if not want_stream:
            self.send_json(200, {
                'id': 'chatcmpl-glassbox',
                'object': 'chat.completion',
                'created': int(time.time()),
                'model': wk['model'],
                'choices': [{
                    'index': 0,
                    'message': {
                        'role': 'assistant',
                        'content': ''.join(acc_text) or None,
                        'tool_calls': tool_calls,
                    },
                    'finish_reason': 'tool_calls',
                }],
            })
            return

        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream; charset=utf-8')
        self.send_header('Cache-Control', 'no-cache')
        self.send_header('Connection', 'keep-alive')
        self.end_headers()

        def _w(obj):
            try:
                self.wfile.write(
                    ('data: ' + json.dumps(obj, ensure_ascii=False)
                     + '\n\n').encode('utf-8'))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

        base = {'id': 'chatcmpl-glassbox',
                'object': 'chat.completion.chunk',
                'created': int(time.time()), 'model': wk['model']}

        # 首块：role + 可能的正文
        _w({**base, 'choices': [{
            'index': 0,
            'delta': {'role': 'assistant',
                      'content': ''.join(acc_text) or None},
            'finish_reason': None}]})

        # 每个工具调用一块
        for i, tc in enumerate(tool_calls):
            _w({**base, 'choices': [{
                'index': 0,
                'delta': {'tool_calls': [{
                    'index': i, 'id': tc['id'], 'type': 'function',
                    'function': tc['function']}]},
                'finish_reason': None}]})

        # 结束块
        _w({**base, 'choices': [{'index': 0, 'delta': {},
                                 'finish_reason': 'tool_calls'}]})
        try:
            self.wfile.write(b'data: [DONE]\n\n')
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _ensure_done(self, model):
        """兜底：发一个空的结束块 + [DONE]。

        注意：不检查 _headers_buffer / _headers_sent，这两个属性在
        BaseHTTPRequestHandler 上不存在（名字是 _headers_buffer 但
        仅在 send_response 后才初始化）。直接发即可，失败静默。
        """
        try:
            base = {'id': 'chatcmpl-glassbox',
                    'object': 'chat.completion.chunk',
                    'created': int(time.time()), 'model': model,
                    'choices': [{'index': 0, 'delta': {},
                                 'finish_reason': 'stop'}]}
            self.wfile.write(
                ('data: ' + json.dumps(base, ensure_ascii=False)
                 + '\n\n').encode('utf-8'))
            self.wfile.write(b'data: [DONE]\n\n')
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def relay(self, resp):
        ctype = resp.headers.get('content-type', 'application/json')
        self.send_response(resp.status)
        self.send_header('content-type', ctype)
        self.send_header('cache-control', 'no-store')
        self.send_header('transfer-encoding', 'chunked')
        self.end_headers()
        try:
            while True:
                rd = getattr(resp, 'read1', None)
                chunk = rd(8192) if rd else resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(b'%x\r\n%s\r\n' % (len(chunk), chunk))
                self.wfile.flush()
            self.wfile.write(b'0\r\n\r\n')
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            pass

    # ── models 端点（客户端列模型用）──
    def serve_models(self):
        """客户端列模型端点。

        暴露两个 id：
          · GLASSBOX_ALIAS  —— 本组件别名，客户端配这个即可
          · 工作模型真名     —— 便于调试时直接用
        """
        cfg = CFG.load()
        mid = cfg['working']['model']
        data = [
            {'id': GLASSBOX_ALIAS, 'object': 'model',
             'created': 1794000000, 'owned_by': 'glassbox'},
        ]
        if mid and mid != GLASSBOX_ALIAS:
            data.append({'id': mid, 'object': 'model',
                         'created': 1677610602, 'owned_by': 'glassbox'})
        self.send_json(200, {'object': 'list', 'data': data})

    # ── 配置面板 ──
    def handle_config_save(self, raw):
        try:
            incoming = json.loads(raw.decode('utf-8'))
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            self.send_json(400, {'error': {'message': f'bad json: {e}'}})
            return
        cur = CFG.load()
        # 五个段都要处理（proxy 是代理自身配置）
        for sec in ('proxy', 'scoring', 'working', 'embedding', 'governance'):
            if sec not in incoming or not isinstance(incoming[sec], dict):
                continue
            for k, v in incoming[sec].items():
                # SK 传打码值时不覆盖；但空串**允许**（表示清空/不启用）
                if k == 'sk' and '***' in str(v):
                    continue
                cur[sec][k] = v
        ok, probs = CFG.validate(cur)
        if not ok:
            self.send_json(400, {'error': {'message': '配置校验失败',
                                           'problems': probs}})
            return

        # 检测 host/port 是否变化（这两项必须重启才能生效）
        old_px = CFG.load().get('proxy') or {}
        new_px = cur.get('proxy') or {}
        host_changed = str(old_px.get('host') or '') != str(new_px.get('host') or '')
        port_changed = int(old_px.get('port') or 0) != int(new_px.get('port') or 0)
        need_restart = host_changed or port_changed

        path = CFG.save(cur)
        # 向量配置可能变了，重置后端缓存
        try:
            from rag import search as _RG
            _RG.reset_embedder()
        except Exception:
            pass
        log(f'配置已保存: {path}' +
            (f'（host/port 变更，需重启）' if need_restart else ''))

        resp = {'ok': True, 'path': path, 'needRestart': need_restart}
        if need_restart:
            resp['restartReason'] = (
                f'监听地址从 {old_px.get("host")}:{old_px.get("port")} '
                f'改为 {new_px.get("host")}:{new_px.get("port")}，'
                f'端口绑定在启动时完成，必须重启才能生效')
        self.send_json(200, resp)

    def serve_static(self, name):
        """提供 /admin/static/* 静态文件（css/js）。

        白名单方式，只允许 admin/ 下的固定文件，防目录穿越。
        """
        import mimetypes

        ALLOWED = {
            'admin.css', 'admin.js',
            'logo.png', 'logo-512.png',
            'favicon.ico', 'apple-touch-icon.png',
        }
        if name not in ALLOWED:
            self.send_json(404, {'error': {'message': 'not found'}})
            return

        # 静态资源可能在 admin/static/ 下，也可能直接放 admin/
        cands = [os.path.join(ADMIN_DIR, 'static', name),
                 os.path.join(ADMIN_DIR, name)]
        path = None
        data = None
        for c in cands:
            try:
                with open(c, 'rb') as f:
                    data = f.read()
                path = c
                break
            except OSError:
                continue
        if data is None:
            self.send_json(404, {'error': {
                'message': f'静态文件缺失: {name}'}})
            return

        ctype = mimetypes.guess_type(name)[0] or 'application/octet-stream'
        if name.endswith('.css'):
            ctype = 'text/css; charset=utf-8'
        elif name.endswith('.js'):
            ctype = 'application/javascript; charset=utf-8'

        # 缓存策略：URL 带 ?v=<mtime>，文件一改版本就变，
        # 所以同版本可以放心长期缓存（省流量、加载快）。
        # 若客户端已缓存旧 URL，HTML 里的版本号变化会让它请求新 URL。
        req_ver = ''
        if '?' in self.path:
            try:
                qs = up.parse_qs(self.path.split('?', 1)[1])
                req_ver = (qs.get('v') or [''])[0]
            except Exception:
                pass
        cur_ver = asset_version()
        is_current = (req_ver == cur_ver)

        self.send_response(200)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        if is_current:
            self.send_header('Cache-Control', 'public, max-age=31536000, immutable')
        else:
            # 版本不匹配（手工改 URL 或旧链接）→ 不缓存，下次拿新版
            self.send_header('Cache-Control',
                             'no-store, no-cache, must-revalidate, max-age=0')
            self.send_header('Pragma', 'no-cache')
        # 供排查：响应头里带上当前版本
        self.send_header('X-Asset-Version', cur_ver)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def serve_admin(self):
        # 注入静态资源版本号（文件 mtime），避免浏览器用旧的 css/js
        ver = asset_version()
        page = ADMIN_HTML
        page = page.replace('/admin/static/admin.css',
                            f'/admin/static/admin.css?v={ver}')
        page = page.replace('/admin/static/admin.js',
                            f'/admin/static/admin.js?v={ver}')
        # 图标也带版本号，换 logo 后能立即生效
        for icon in ('favicon.ico', 'logo.png',
                     'apple-touch-icon.png', 'logo-512.png'):
            page = page.replace(f'/admin/static/{icon}',
                                f'/admin/static/{icon}?v={ver}')
        html = page.encode('utf-8')
        self.send_response(200)
        self.send_header('content-type', 'text/html; charset=utf-8')
        self.send_header('content-length', str(len(html)))
        # 禁止缓存：面板改版后浏览器必须拿到新版本，否则会出现
        # 「源码已改但浏览器仍报旧函数未定义」的假故障。
        self.send_header('cache-control',
                         'no-store, no-cache, must-revalidate, max-age=0')
        self.send_header('pragma', 'no-cache')
        self.send_header('expires', '0')
        self.end_headers()
        self.wfile.write(html)

    # ── 辅助 ──
    def stats(self):
        with LOCK:
            s = dict(STATS)
        up = time.time() - s['started']
        bb, ba = s['bytesBefore'], s['bytesAfter']
        return {**s, 'uptimeSec': int(up),
                'savedBytes': bb - ba,
                'savedPct': round((bb - ba) / bb * 100, 1) if bb else 0,
                'cacheEntries': len(SCORE_CACHE)}

    def send_json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode('utf-8')
        self.send_raw(code, data, 'application/json')

    def send_raw(self, code, data, ctype):
        self.send_response(code)
        self.send_header('content-type', ctype)
        self.send_header('content-length', str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass


# 面板静态文件目录（改 UI 无需动 Python 源码，避免多层转义）
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADMIN_DIR = os.path.join(_ROOT, 'admin')


def _load_admin_html():
    """读取面板 HTML。找不到就返回最小可用页面。"""
    path = os.path.join(ADMIN_DIR, 'index.html')
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return f.read()
    except OSError as e:
        return ('<!doctype html><meta charset="utf-8">'
                '<h1>GlassBox 面板文件缺失</h1>'
                f'<p>请检查 {path}</p><pre>{e}</pre>')


ADMIN_HTML = _load_admin_html()

# 静态资源版本号：取 admin/ 下文件的最大 mtime。
# 文件一改，URL 里的 ?v= 就变，浏览器必然重新拉取。
# 这样既可长期缓存（同版本命中缓存），又不会用到旧文件。
_ASSET_FILES = ('index.html', 'admin.css', 'admin.js',
                'logo.png', 'favicon.ico',
                'apple-touch-icon.png', 'logo-512.png')


def asset_version():
    ver = 0
    for f in _ASSET_FILES:
        for sub in ('static', ''):
            p = os.path.join(ADMIN_DIR, sub, f) if sub else os.path.join(ADMIN_DIR, f)
            try:
                mt = int(os.path.getmtime(p))
                if mt > ver:
                    ver = mt
                break
            except OSError:
                continue
    return str(ver or 1)



def main():
    ap = argparse.ArgumentParser(description='本地治理代理')
    ap.add_argument('--port', type=int, default=8788)
    ap.add_argument('--host', default='127.0.0.1')
    ap.add_argument('--dry-run', action='store_true')
    a = ap.parse_args()

    cfg = CFG.load()
    ok, probs = CFG.validate(cfg)
    Handler.dry_run = a.dry_run

    log('=' * 62)
    log(f'GlassBox · 提示词透明盒  v{GLASSBOX_ALIAS.split("-")[-1]}')
    log(f'端点     http://{a.host}:{a.port}/v1')
    log(f'模型别名 {GLASSBOX_ALIAS}')
    log(f'配置面板 http://{a.host}:{a.port}/admin')
    log(f'评分模型 {cfg["scoring"]["model"]}（分片{cfg["scoring"]["maxPerChunk"]}'
        f' 并发{cfg["scoring"]["concurrency"]}）')
    log(f'工作模型 {cfg["working"]["model"]}')
    emb = CFG.detect_embedding_dir()
    log(f'向量模型 {"已检测" if emb else "未检测到"}')
    if not ok:
        log('配置问题: ' + '; '.join(probs))
    if a.dry_run:
        log('模式 干跑（不转发）')
    log('=' * 62)

    # ★ 端口必须独占。
    #   Windows 的 SO_REUSEADDR 语义与 Linux 不同：允许新进程绑一个
    #   已有进程在监听的端口，造成两个进程同时"监听"、请求随机分流，
    #   表现为「重启后旧代码仍在响应」。
    #   只设 allow_reuse_address=False 在 Windows 上不够，
    #   必须显式设 SO_EXCLUSIVEADDRUSE。
    import socket as _sock

    class _ExclusiveHTTPServer(ThreadingHTTPServer):
        daemon_threads = True
        allow_reuse_address = False

        def server_bind(self):
            if os.name == 'nt':
                try:
                    self.socket.setsockopt(
                        _sock.SOL_SOCKET,
                        _sock.SO_EXCLUSIVEADDRUSE, 1)
                except (AttributeError, OSError):
                    pass
            # 跳过 HTTPServer.server_bind 里的 bind 前设置，
            # 但保留 TCPServer 的 getservername/bind/activate 流程
            super(ThreadingHTTPServer, self).server_bind()

    try:
        srv = _ExclusiveHTTPServer((a.host, a.port), Handler)
    except OSError as e:
        log(f'端口 {a.port} 无法独占绑定：{e}')
        log('已有实例在运行时会这样。请先停止旧进程，'
            '或用 --port 换端口。')
        return 3

    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log('已停止')
    finally:
        srv.server_close()


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
            sys.stderr.reconfigure(encoding='utf-8')
        except Exception:
            pass
    main()
