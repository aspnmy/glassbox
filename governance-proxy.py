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
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

# 依赖优先从 .glassbox/pkgs 导入（复制目录即用）
try:
    import glassbox_deps as _DEPS      # noqa: F401  (导入即注入)
except ImportError:
    pass

import proxy_config as CFG  # noqa: E402
import rag_store as RS  # noqa: E402
import rag_search as RG  # noqa: E402
import core_tools as CT  # noqa: E402
import install as INST  # noqa: E402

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
            import score_laya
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

        # ── 会话指纹 + 历史量化（会话隔离）──
        sid = session_fingerprint(messages)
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
        if gov.get('coreToolsEnabled', True) and rag_available:
            before_merge = units_of(tools_out)
            tools_out, core_added = CT.merge_into(tools_out)
            core_units = units_of(tools_out) - before_merge
            out_tools = tools_out
            log(f'会话历史 {hist_count} 条 → 注入 {core_added} 个 rag 工具')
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

        self.forward(cfg, out, session_id=sid)

    # ── 依赖状态与安装 ──
    def handle_deps(self, raw, do_install=False):
        """GET  /admin/deps         查询依赖状态
           POST /admin/deps/install 安装到 .glassbox/pkgs
        """
        try:
            import glassbox_deps as DEPS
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

    # ── 路径信息 ──
    def handle_paths(self):
        """GET /admin/paths —— 返回数据/模型路径，供面板显示。"""
        try:
            import glassbox_paths as GP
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
            import laya_client as LC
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
            import rag_score as RSC
        except ImportError as e:
            self.send_json(500, {'error': {
                'message': f'无法加载评分模块: {e}'}})
            return

        cfg = CFG.load()
        model_cfg = cfg['scoring']
        if not model_cfg.get('url'):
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
        got = _DB_WRITE_LOCK.acquire(timeout=120)
        if not got:
            self.send_json(503, {'error': {
                'message': '另一个整理/清理/评分任务正在运行'}})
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
                _DB_WRITE_LOCK.release()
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
            import rag_clean as RCL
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
        got = _DB_WRITE_LOCK.acquire(timeout=60)
        if not got:
            self.send_json(503, {'error': {
                'message': '另一个整理/清理任务正在运行，请稍后重试'}})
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
                _DB_WRITE_LOCK.release()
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
            import rag_consolidate as RC
        except ImportError as e:
            self.send_json(500, {'error': {
                'message': f'无法加载整理模块: {e}'}})
            return

        got = _DB_WRITE_LOCK.acquire(timeout=60)
        if not got:
            self.send_json(503, {'error': {
                'message': '另一个整理/清理任务正在运行，请稍后重试'}})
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
                _DB_WRITE_LOCK.release()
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
            import embedder as EMB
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
    def forward(self, cfg, body, session_id='', dry=False):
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

            # ── 分离核心工具 vs 客户端工具 ──
            core_calls = [tc for tc in tool_calls
                          if CT.is_core_tool(tc['function']['name'])]
            client_calls = [tc for tc in tool_calls
                            if not CT.is_core_tool(tc['function']['name'])]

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
            import rag_search as _RG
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

    def serve_admin(self):
        html = ADMIN_HTML.encode('utf-8')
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


ADMIN_HTML = '''<!DOCTYPE html>
<html><head><meta charset="utf-8"><title>GlassBox · 提示词透明盒 · 配置面板</title>
<style>
body{font-family:system-ui,-apple-system,sans-serif;max-width:880px;margin:24px auto;padding:0 16px;background:#0d1117;color:#c9d1d9;line-height:1.6}
h1{font-size:18px;border-bottom:1px solid #30363d;padding-bottom:10px;margin-bottom:4px}
.sub{font-size:12px;color:#6e7681;margin-bottom:20px}
h2{font-size:14px;color:#58a6ff;margin-top:28px;padding-top:8px;border-top:1px solid #21262d}
h2 .badge{font-size:10px;color:#f0883e;font-weight:400;margin-left:8px}
label{display:block;margin:10px 0 3px;font-size:12px;color:#8b949e}
label .en{color:#484f58;font-size:11px;font-family:ui-monospace,monospace;margin-left:6px}
input,select,textarea{width:100%;padding:7px 9px;background:#161b22;border:1px solid #30363d;border-radius:4px;color:#c9d1d9;font-size:13px;box-sizing:border-box}
textarea{font-family:ui-monospace,monospace;resize:vertical;line-height:1.5}
input:focus,select:focus,textarea:focus{outline:none;border-color:#58a6ff}
input:disabled,select:disabled,textarea:disabled{opacity:.4;cursor:not-allowed}
.row{display:flex;gap:12px}.row>div{flex:1}
.hint{font-size:11px;color:#6e7681;margin-top:4px;line-height:1.5}
.hint code{background:#161b22;padding:1px 4px;border-radius:3px;color:#79c0ff;font-size:11px}
button{margin-top:20px;padding:9px 24px;background:#238636;border:0;border-radius:4px;color:#fff;cursor:pointer;font-size:13px;font-weight:500}
button:hover{background:#2ea043}
#msg{margin-top:14px;font-size:13px;min-height:22px;padding:8px;border-radius:4px}
.ok{color:#3fb950;background:#0d1a0d}.err{color:#f85149;background:#1a0d0d}
.tag{display:inline-block;font-size:10px;padding:1px 6px;border-radius:8px;background:#1f6feb33;color:#58a6ff;margin-left:6px}
/* RAG 数据浏览 */
#ragFilters{display:flex;gap:8px;flex-wrap:wrap;align-items:flex-end;
  margin:14px 0;padding:12px;background:#0d1117;border:1px solid #30363d;
  border-radius:6px}
#ragFilters>div{flex:0 0 auto}
#ragFilters label{margin:0 0 4px;font-size:11px}
#ragFilters input,#ragFilters select{padding:5px 8px;font-size:12px;
  min-width:100px;margin:0}
#ragFilters .wide input{min-width:180px}
#ragStats{display:grid;grid-template-columns:repeat(5,1fr);gap:8px;margin:10px 0}
#ragStats .s{background:#0d1117;border:1px solid #30363d;border-radius:5px;
  padding:9px;text-align:center}
#ragStats .s .k{font-size:10px;color:#6e7681}
#ragStats .s .v{font-size:15px;font-weight:600;color:#c9d1d9;
  font-family:ui-monospace,monospace}
.rec{padding:10px;margin:6px 0;background:#0d1117;border:1px solid #21262d;
  border-radius:5px}
.rec.scored{border-left:3px solid #3fb950}
.rec.hi{border-left:3px solid #f0883e}
.rec-head{display:flex;gap:8px;align-items:center;flex-wrap:wrap;
  font-size:11px;color:#6e7681;margin-bottom:5px}
.rec-kind{padding:1px 6px;border-radius:8px;background:#1f6feb33;color:#58a6ff}
.rec-sum{font-size:12px;color:#c9d1d9;line-height:1.5;margin:4px 0;
  word-break:break-word}
.rec-btns{display:flex;gap:4px;align-items:center;margin-top:6px;
  flex-wrap:wrap}
.score-btn{padding:3px 9px;font-size:11px;border-radius:4px;border:1px solid #30363d;
  background:#161b22;color:#8b949e;cursor:pointer;margin:0}
.score-btn:hover{border-color:#58a6ff;color:#58a6ff}
.score-btn.on{background:#238636;border-color:#238636;color:#fff}
.score-btn.clear{background:#21262d}
.score-cur{font-size:12px;color:#3fb950;font-family:ui-monospace;
  margin-left:6px;min-width:50px}
#pathsBar{background:#0d1117;border:1px solid #1f3a5f;border-radius:6px;
  padding:12px 14px;margin:0 0 18px 0}
#pathsBar .k{display:inline-block;min-width:88px;color:#6e7681}
#pathsBar .v{color:#79c0ff}
#pathsBar .ok{color:#3fb950}
#pathsBar .warn{color:#d29922}
#autoScoreBar{background:#0d1117;border:1px solid #1f3a5f;border-radius:6px;
  padding:14px;margin:12px 0}
#autoScoreBar .row2{display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap}
#autoScoreBar .row2>div{flex:1;min-width:150px}
#autoScoreBar label{margin:0 0 4px;font-size:11px}
#autoScoreBar select{padding:6px 8px;font-size:12px;margin:0}
#asStatus{margin-top:10px;font-size:12px;display:none}
#asStatus.show{display:block}
#asStatus .line{padding:3px 0;color:#8b949e;font-family:ui-monospace,monospace;
  font-size:11px}
#asStatus .ok{color:#3fb950}
#asStatus .err{color:#f85149}
#cleanBar{background:#0d1117;border:1px solid #3d2f2f;border-radius:6px;
  padding:14px;margin:12px 0}
#cleanBar .row2{display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap}
#cleanBar .row2>div{flex:1;min-width:150px}
#cleanBar label{margin:0 0 4px;font-size:11px}
#cleanBar select{padding:6px 8px;font-size:12px;margin:0}
#clnStatus{margin-top:10px;font-size:12px;display:none}
#clnStatus.show{display:block}
#clnStatus .line{padding:3px 0;color:#8b949e;font-family:ui-monospace,monospace;
  font-size:11px}
#clnStatus .ok{color:#3fb950}
#clnStatus .err{color:#f85149}
#clnStatus .warn{color:#d29922}
#consolBar{background:#0d1117;border:1px solid #30363d;border-radius:6px;
  padding:14px;margin:12px 0}
#consolBar .row2{display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap}
#consolBar .row2>div{flex:1;min-width:140px}
#consolBar label{margin:0 0 4px;font-size:11px}
#consolBar select{padding:6px 8px;font-size:12px;margin:0}
#clStatus{margin-top:10px;font-size:12px;display:none}
#clStatus.show{display:block}
#clStatus .line{padding:3px 0;color:#8b949e;font-family:ui-monospace,monospace;
  font-size:11px}
#clStatus .ok{color:#3fb950}
#clStatus .err{color:#f85149}
.topic-card{background:#0d1117;border:1px solid #30363d;border-radius:6px;
  padding:14px;margin:10px 0}
.topic-card h4{margin:0 0 8px;font-size:13px;color:#58a6ff;
  display:flex;justify-content:space-between}
.topic-card .meta{font-size:11px;color:#6e7681;font-weight:400}
.topic-card .meth{font-size:12px;color:#8b949e;line-height:1.7;
  white-space:pre-wrap;max-height:260px;overflow-y:auto;
  background:#010409;padding:10px;border-radius:4px;margin-top:8px}
/* Tab 导航 */
#tabBar{display:flex;gap:4px;border-bottom:1px solid #30363d;
  margin:18px 0 0;padding:0}
.tab-btn{padding:9px 20px;background:transparent;border:0;
  border-bottom:2px solid transparent;color:#8b949e;cursor:pointer;
  font-size:13px;font-family:inherit;margin:0;border-radius:4px 4px 0 0}
.tab-btn:hover{color:#c9d1d9;background:#161b22}
.tab-btn.active{color:#58a6ff;border-bottom-color:#58a6ff;background:#161b22}
.tab-btn .cnt{display:inline-block;font-size:10px;padding:1px 6px;
  border-radius:8px;background:#1f6feb33;color:#58a6ff;margin-left:6px}
.tab-btn .cnt.warn{background:#9e6a0333;color:#d29922}
.tab-pane{display:none;padding-top:4px}
.tab-pane.active{display:block}
/* 成本对比 */
#costSection{margin:20px 0}
.cost-kpi{display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin:14px 0}
.cost-card{background:#0d1117;border:1px solid #30363d;border-radius:6px;padding:14px}
.cost-card .k{font-size:11px;color:#6e7681;margin-bottom:6px}
.cost-card .v{font-size:20px;font-weight:600;color:#c9d1d9;font-family:ui-monospace,monospace}
.cost-card .u{font-size:11px;color:#484f58;margin-left:3px;font-weight:400}
.cost-card.good .v{color:#3fb950}
.cost-card.warn .v{color:#f0883e}
.bar-row{margin:10px 0}
.bar-label{display:flex;justify-content:space-between;font-size:11px;
  color:#8b949e;margin-bottom:4px}
.bar-track{height:8px;background:#161b22;border-radius:4px;overflow:hidden;
  display:flex}
.bar-before{background:#f85149;height:100%}
.bar-after{background:#3fb950;height:100%}
.bar-saved{background:#21262d;height:100%}
table.cost-tbl{width:100%;border-collapse:collapse;font-size:12px;
  font-family:ui-monospace,monospace}
table.cost-tbl th{text-align:left;padding:8px 6px;color:#6e7681;font-weight:500;
  border-bottom:1px solid #30363d;font-size:11px;white-space:nowrap}
table.cost-tbl td{padding:7px 6px;border-bottom:1px solid #161b22;
  color:#c9d1d9;vertical-align:top}
table.cost-tbl tr:hover td{background:#161b22}
table.cost-tbl td.num{text-align:right;white-space:nowrap}
.tag-mode{display:inline-block;font-size:10px;padding:1px 6px;border-radius:8px;
  background:#1f6feb33;color:#58a6ff}
.pct-good{color:#3fb950}.pct-mid{color:#d29922}.pct-bad{color:#f85149}
.cost-item{border:1px solid #21262d;border-radius:6px;margin:8px 0;
  background:#0d1117;overflow:hidden}
.cost-item summary{padding:10px 12px;cursor:pointer;font-size:12px;
  display:flex;gap:10px;align-items:center;list-style:none}
.cost-item summary::-webkit-details-marker{display:none}
.cost-item summary:hover{background:#161b22}
.cost-item[open] summary{border-bottom:1px solid #21262d}
.cost-body{padding:12px;font-size:12px;line-height:1.7}
.cost-body .row2{display:grid;grid-template-columns:100px 1fr;gap:8px;
  margin:4px 0}
.cost-body .k2{color:#6e7681}
.prompt-box{background:#010409;border:1px solid #21262d;border-radius:4px;
  padding:10px;margin:6px 0;font-family:ui-monospace,monospace;font-size:11px;
  color:#8b949e;white-space:pre-wrap;max-height:200px;overflow-y:auto}
.mini-bars{display:inline-flex;gap:1px;height:12px;vertical-align:middle}
.mini-bars span{width:4px;border-radius:1px}
.arrow{color:#484f58;margin:0 4px}
/* 接入信息卡片 */
#epCards{margin:12px 0}
.ep-card{background:#0d1117;border:1px solid #30363d;border-radius:6px;
  padding:12px;margin-bottom:10px}
.ep-card .ep-label{font-size:11px;color:#6e7681;margin-bottom:6px}
.ep-card .ep-row{display:flex;align-items:center;gap:8px;margin-bottom:6px}
.ep-card .ep-row:last-child{margin-bottom:0}
.ep-card .ep-key{font-size:11px;color:#6e7681;min-width:52px}
.ep-card input{flex:1;font-family:ui-monospace,monospace;font-size:12px;
  padding:6px 8px;background:#161b22;border:1px solid #30363d;border-radius:4px;
  color:#79c0ff;margin:0}
.copy-btn{padding:5px 12px;font-size:11px;background:#21262d;border:1px solid #30363d;
  border-radius:4px;color:#c9d1d9;cursor:pointer;white-space:nowrap;margin:0}
.copy-btn:hover{background:#30363d;border-color:#58a6ff}
.copy-btn.done{background:#238636;border-color:#238636;color:#fff}
/* 环境状态条 */
#envBar{margin:16px 0;padding:14px;border-radius:6px;border:1px solid #30363d;
  background:#161b22;font-size:13px}
#envBar.ok{border-color:#238636;background:#0d1a0d}
#envBar.warn{border-color:#9e6a03;background:#1a1500}
#envBar .row{display:flex;align-items:center;gap:12px;flex-wrap:wrap}
#envBar .status{flex:1;min-width:200px}
#envBar .badge{display:inline-block;padding:2px 8px;border-radius:10px;
  font-size:11px;margin-right:6px}
.badge-ok{background:#23863633;color:#3fb950}
.badge-no{background:#f8514933;color:#f85149}
#envLogs{margin-top:10px;font-family:ui-monospace,monospace;font-size:11px;
  color:#8b949e;max-height:140px;overflow-y:auto;background:#0d1117;
  padding:8px;border-radius:4px;display:none;white-space:pre-wrap}
#envProgress{margin-top:8px;font-size:12px;color:#58a6ff;display:none}
button.env-btn{padding:7px 14px;font-size:12px;background:#1f6feb;margin:0}
button.env-btn:disabled{background:#30363d;cursor:not-allowed;opacity:.6}
/* 重启确认弹窗 */
#restartDlg{display:none;position:fixed;inset:0;background:#00000099;z-index:1000;
  align-items:center;justify-content:center;backdrop-filter:blur(2px)}
#restartBox{background:#161b22;border:1px solid #30363d;border-radius:8px;
  padding:24px;max-width:520px;width:90%;box-shadow:0 8px 32px #00000080}
#restartBox h3{margin:0 0 12px;font-size:16px;color:#f0883e}
#restartBox p{margin:8px 0;font-size:13px;color:#c9d1d9;line-height:1.6}
#restartBox code{background:#0d1117;padding:2px 6px;border-radius:3px;color:#79c0ff}
#restartReason{font-size:12px;color:#8b949e;background:#0d1117;
  padding:10px;border-radius:4px;border-left:2px solid #f0883e;margin:12px 0}
.restartBtns{display:flex;gap:10px;justify-content:flex-end;margin-top:20px}
.restartBtns button{margin:0;padding:8px 18px;font-size:13px}
.btn-cancel{background:#21262d!important;color:#c9d1d9!important}
.btn-cancel:hover{background:#30363d!important}
#restartStatus{font-size:12px;color:#58a6ff;margin-top:10px;min-height:18px}
</style></head><body>

<h1>GlassBox <span style="font-size:12px;color:#6e7681;font-weight:400">提示词透明盒</span></h1>
<div class="sub">端侧治理微型网关 · 配置后端模型 · 提示词治理 · 工具缩水 · 历史量化</div>
<div class="sub" style="margin-top:-12px">
  客户端模型别名：<code style="background:#161b22;padding:2px 6px;border-radius:3px;color:#79c0ff">aspnmy/glassbox-20261114</code>
  <span style="color:#484f58">（日期即版本号，与业务流程无关）</span>
</div>

<div id="tabBar"><button class="tab-btn active" data-tab="settings" onclick="switchTab('settings')">设置</button><button class="tab-btn" data-tab="cost" onclick="switchTab('cost')">成本对比<span class="cnt" id="costCnt" style="display:none">0</span></button><button class="tab-btn" data-tab="rag" onclick="switchTab('rag')">RAG 数据</button></div>

<div id="paneSettings" class="tab-pane active">
<div id="envBar" class="warn">
  <div class="row">
    <div class="status" id="envStatus">正在检查环境…</div>
    <button class="env-btn" id="btnInstall" onclick="envAction('install')" style="display:none">安装依赖</button>
    <button class="env-btn" id="btnDownload" onclick="envAction('download')" style="display:none">下载模型</button>
    <button class="env-btn" id="btnVerify" onclick="envAction('verify')" style="display:none">验证安装</button>
  </div>
  <div id="envProgress"></div>
  <div id="envLogs"></div>
</div>

<div id="envUrlBox" style="display:none;margin:10px 0">
  <label for="envUrl">模型下载地址 <span class="en">modelUrl</span></label>
  <input id="envUrl" placeholder="留空用默认 HuggingFace 源；可填内网镜像或 file:// 路径">
  <div class="hint">约 596 MB。内网环境建议填本地镜像地址，或先把模型放到本地再用 file:// 引用</div>
</div>

<div id="pathsBar">
  <div style="display:flex;justify-content:space-between;align-items:center;
    margin-bottom:8px">
    <b style="font-size:12px;color:#58a6ff">运行数据位置</b>
    <span class="hint" style="margin:0">所有依赖都在项目目录内，可整体迁移</span>
  </div>
  <div id="pathsInfo" style="font-size:11px;line-height:1.9;
    font-family:ui-monospace,monospace;color:#8b949e">
    加载中…
  </div>
  <div id="depsInfo" style="font-size:11px;line-height:1.9;
    font-family:ui-monospace,monospace;color:#8b949e;margin-top:10px;
    padding-top:10px;border-top:1px solid #21262d">
    依赖检查中…
  </div>
  <div style="margin-top:8px;display:flex;gap:8px">
    <button type="button" class="env-btn" style="padding:5px 12px;font-size:11px"
            onclick="loadDeps()">刷新依赖状态</button>
    <button type="button" class="env-btn" style="padding:5px 12px;font-size:11px;
            background:#21262d" onclick="installDeps()">安装依赖到项目</button>
  </div>
</div>

<h2>⓪ 代理节点 <span class="tag">客户端如何接入本组件</span></h2>
<div class="hint">本代理对客户端暴露 OpenAI 兼容端点。<b>点右侧按钮可直接复制</b>到客户端配置。</div>

<div id="epCards">
  <div class="hint" style="padding:10px 0">正在读取接入信息…</div>
</div>

<div class="hint" style="border-left:2px solid #30363d;padding-left:10px;margin:10px 0">
  <b style="color:#8b949e">配置说明</b>：<br>
  · <b>baseURL</b> → 上方复制的地址<br>
  · <b>apiKey</b>  → 上方复制的密钥（若开启了强制校验）<br>
  · <b>model</b>   → 上方复制的别名，内部会自动切到工作模型<br>
  <br>
  <b style="color:#f0883e">局域网提示</b>：监听地址选 <code>0.0.0.0</code> 时，
  会同时列出本机回环地址与局域网 IP 地址；其他机器用局域网 IP 那条。
</div>

<div class="row">
  <div>
    <label for="p_host">监听地址 <span class="en">host</span></label>
    <select id="p_host">
      <option value="127.0.0.1">127.0.0.1 —— 仅本机访问（安全）</option>
      <option value="0.0.0.0">0.0.0.0 —— 局域网可访问（需设 SK）</option>
    </select>
    <div class="hint">0.0.0.0 时其他机器可通过本机 IP 访问本代理</div>
  </div>
  <div>
    <label for="p_port">监听端口 <span class="en">port</span></label>
    <input id="p_port" type="number" value="8788" min="1" max="65535">
    <div class="hint">改端口后需重启代理生效</div>
  </div>
</div>

<label for="p_sk">接入密钥 <span class="en">sk</span></label>
<input id="p_sk" placeholder="留空则不修改；客户端 apiKey 填这个值">
<div class="hint">端侧代理自身的鉴权 SK（单一用户，暂不支持多租户）</div>

<label for="p_requiresk">强制校验 <span class="en">requireSk</span></label>
<select id="p_requiresk">
  <option value="0">关闭 —— 本机访问无需密钥（仅建议 127.0.0.1 时用）</option>
  <option value="1">开启 —— 必须携带正确密钥才能访问</option>
</select>
<div class="hint">绑定 0.0.0.0 时必须开启，否则局域网任何人可访问</div>

<div class="hint" style="border-left:2px solid #30363d;padding-left:10px;margin-top:10px">
  <b style="color:#8b949e">自动生成密钥</b>：点下面的按钮生成一个随机 SK，
  然后复制到客户端配置的 apiKey 里。<br>
  <button type="button" onclick="genSk()" style="margin-top:8px;padding:6px 14px;background:#1f6feb;font-size:12px">生成随机密钥</button>
</div>

<h2>① 评分模型 <span class="tag">用于工具关联打分</span></h2>
<div class="hint">工具缩水前先给每个工具打 0-100 分，低于阈值的剔除。
  <b>打分后端可切换</b>：可以调 OpenAI 兼容模型，也可以调 laya 决策模型。</div>

<div class="row">
  <div style="flex:1.2">
    <label for="s_backend">打分后端 <span class="en">backend</span></label>
    <select id="s_backend" onchange="toggleScoringBackend()">
      <option value="openai">OpenAI 兼容 —— 分片并发，精度高</option>
      <option value="laya">laya 决策模型（fastapi）—— 一次全量，快</option>
    </select>
    <div class="hint">选择后只需填对应后端的地址参数</div>
  </div>
  <div style="flex:2">
    <label>当前后端说明</label>
    <div id="s_backendTip" style="font-size:11px;color:#8b949e;
      background:#0d1117;border:1px solid #21262d;border-radius:4px;
      padding:8px;line-height:1.6"></div>
  </div>
</div>

<div id="scoringOpenAIBox">
<label for="s_url">接口地址 <span class="en">url</span></label>
<input id="s_url" placeholder="http://10.168.3.123:31400/v1">
<div class="hint">评分模型所在网关的 OpenAI 兼容端点，需以 <code>/v1</code> 结尾</div>

<label for="s_sk">访问密钥 <span class="en">sk</span></label>
<input id="s_sk" placeholder="留空则不修改现有值">
<div class="hint">评分模型的 API Key；留空或显示打码值时不覆盖</div>

<div class="row">
  <div>
    <label for="s_model">模型名称 <span class="en">model</span></label>
    <input id="s_model" placeholder="aspnmy/qwen3.8-27b-local">
    <div class="hint">建议用本地小模型，零成本</div>
  </div>
  <div>
    <label for="s_chunk">每片工具数 <span class="en">maxPerChunk</span></label>
    <input id="s_chunk" type="number" value="25" min="5" max="100">
    <div class="hint">单次请求给模型几个工具，实测 15-30 较优</div>
  </div>
  <div>
    <label for="s_conc">并发分片数 <span class="en">concurrency</span></label>
    <input id="s_conc" type="number" value="6" min="1" max="32">
    <div class="hint">并行请求数，实测并行比串行快 8 倍</div>
  </div>
  <div>
    <label for="s_thr">保留分数阈值 <span class="en">threshold</span></label>
    <input id="s_thr" type="number" value="80" min="0" max="100">
    <div class="hint">
      <b style="color:#3fb950">实测 80 较优</b>（默认 80）<br>
      ≥此分的工具保留，低于则剔除
    </div>
  </div>
</div>
</div>

<div id="scoringLayaBox" style="display:none">
  <div class="hint" style="border-left:2px solid #f0883e;padding-left:12px">
    使用 ③-b 区配置的 laya 决策模型打分。无需重复填写地址，
    只需在下方确认启用并设置阈值。
    <br><br>
    <b style="color:#f0883e">精度说明</b>：laya 是 0.6B 轻量决策模型，
    在"任务-工具语义匹配"上精度有限（实测准确率 48-75%，倾向高召回）。
    适合作为粗筛或大模型不可用时的兜底，不建议独自承担缩水职责。
  </div>
  <div class="row" style="margin-top:10px">
    <div>
      <label for="s_layaStatus">laya 服务状态</label>
      <div id="s_layaStatus" style="font-size:11px;color:#8e949e;
        padding:6px 0">未检查</div>
    </div>
    <div>
      <label for="s_thr2">保留分数阈值 <span class="en">threshold</span></label>
      <input id="s_thr2" type="number" value="30" min="0" max="100">
      <div class="hint">
        <b style="color:#3fb950">实测 30 更优</b>（默认 30）<br>
        三档映射：直接需要=90 / 可能有用=30 / 完全无关=0<br>
        <span style="color:#f0883e">laya 倾向高召回，设 80 会误删大量相关工具</span>
      </div>
    </div>
    <div style="display:flex;align-items:flex-end">
      <button type="button" class="env-btn" style="padding:6px 14px"
              onclick="checkLayaScoring()">检查 laya</button>
    </div>
  </div>
</div>

<h2>② 工作模型 <span class="tag">实际执行任务</span></h2>
<div class="hint">客户端的 <code>model</code> 字段会被忽略，一律用这里配置的模型。</div>

<label for="w_url">接口地址 <span class="en">url</span></label>
<input id="w_url" placeholder="http://10.168.3.123:31400/v1">
<div class="hint">工作模型所在网关的 OpenAI 兼容端点</div>

<label for="w_sk">访问密钥 <span class="en">sk</span></label>
<input id="w_sk" placeholder="留空则不修改现有值">
<div class="hint">工作模型的 API Key</div>

<label for="w_model">模型名称 <span class="en">model</span></label>
<input id="w_model" placeholder="aspnmy/deepseek-v4-flash">
<div class="hint">建议用大上下文快模型，治理后请求已很精简</div>

<h2>③ 向量模型 <span class="tag">本地 ONNX 或外部 API</span></h2>
<div class="hint">向量模型用于历史检索的语义路。本地不可用时可以接外部服务。</div>

<div class="row">
  <div>
    <label for="e_provider">后端类型 <span class="en">provider</span></label>
    <select id="e_provider" onchange="toggleEmb()">
      <option value="local">local —— 本机 ONNX（离线，需 596MB 模型）</option>
      <option value="remote">remote —— 外部 OpenAI 兼容 API</option>
      <option value="auto">auto —— 优先本地，失败回退外部</option>
    </select>
    <div class="hint">local 完全离线；remote 无需本地模型但走网络</div>
  </div>
  <div>
    <label for="e_dim">向量维度 <span class="en">dim</span></label>
    <input id="e_dim" type="number" value="1024" min="0">
    <div class="hint">local 固定 1024；remote 留 0 自动探测</div>
  </div>
</div>

<label for="e_dir">本地模型目录 <span class="en">modelDir</span></label>
<input id="e_dir" placeholder="留空 = 自动检测 GLASSBOX_HOME/models/...">
<div class="hint">仅 local / auto 使用。可填绝对路径指向已有模型</div>

<div id="embRemoteBox">
  <label for="e_url">外部接口地址 <span class="en">url</span></label>
  <input id="e_url" placeholder="http://10.168.3.123:31400/v1">
  <div class="hint">OpenAI 兼容的 /v1/embeddings 端点，须以 /v1 结尾</div>

  <div class="row">
    <div>
      <label for="e_sk">访问密钥 <span class="en">sk</span></label>
      <input id="e_sk" placeholder="留空则不修改">
      <div class="hint">外部服务的 API Key</div>
    </div>
    <div>
      <label for="e_model">模型名称 <span class="en">model</span></label>
      <input id="e_model" placeholder="text-embedding-3-small">
      <div class="hint">如 Ollama 可用 nomic-embed-text</div>
    </div>
  </div>
</div>

<div id="embStatus" style="margin-top:10px"></div>
<button type="button" class="env-btn" style="margin-top:10px;padding:6px 14px"
        onclick="probeEmb()">探测向量后端</button>

<h2>③-b laya 决策模型 <span class="tag">自托管 CPU 版</span></h2>
<div class="hint" style="border-left:2px solid #f0883e;padding-left:12px;margin-bottom:14px">
  <b style="color:#f0883e">laya 与 OpenAI 协议不同</b>，它只做类型化决策，不做文本生成：
  <table style="width:100%;margin-top:6px;font-size:11px;border-collapse:collapse">
    <tr><td style="color:#58a6ff;width:80px;padding:2px 0">noul</td>
        <td style="color:#8b949e">二分类概率（0-1）—— 门禁判断、是否命中</td></tr>
    <tr><td style="color:#58a6ff;padding:2px 0">choice</td>
        <td style="color:#8b949e">多选分类 —— 业务域识别、标签归类</td></tr>
    <tr><td style="color:#58a6ff;padding:2px 0">score</td>
        <td style="color:#8b949e">等级打分 —— 复杂度评估、优先级排序</td></tr>
  </table>
  <div style="margin-top:6px">
    端点 <code>POST /v1/systemone</code>（批量：<code>/v1/systemone/batch</code>）。
    <b style="color:#f0883e">不能填在「① 评分模型」位置</b>——那里要 OpenAI 兼容接口。
  </div>
</div>

<div class="row">
  <div>
    <label for="ly_url">服务地址 <span class="en">url</span></label>
    <input id="ly_url" placeholder="http://10.168.3.123:58181">
    <div class="hint">laya-serve 的地址，不含 /v1 后缀</div>
  </div>
  <div>
    <label for="ly_fallback">备用地址 <span class="en">fallbackUrl</span></label>
    <input id="ly_fallback" placeholder="（单节点留空）">
    <div class="hint">主节点失败自动切换</div>
  </div>
</div>

<div class="row">
  <div>
    <label for="ly_sk">访问密钥 <span class="en">sk</span></label>
    <input id="ly_sk" placeholder="sk-test">
    <div class="hint">Bearer 密钥，自托管通常不校验</div>
  </div>
  <div>
    <label for="ly_timeout">超时秒数 <span class="en">timeoutSec</span></label>
    <input id="ly_timeout" type="number" value="30" min="1">
    <div class="hint">实测 138-721ms，30 秒足够</div>
  </div>
  <div>
    <label for="ly_enabled">启用 <span class="en">enabled</span></label>
    <select id="ly_enabled">
      <option value="1">开启</option>
      <option value="0">关闭</option>
    </select>
    <div class="hint">关闭后不使用 laya 决策</div>
  </div>
</div>

<div id="lyStatus" style="margin-top:12px"></div>
<button type="button" class="env-btn" style="margin-top:10px;padding:6px 14px"
        onclick="probeLaya()">探测服务状态</button>

<h3 style="font-size:13px;color:#58a6ff;margin:22px 0 8px;
    border-top:1px solid #21262d;padding-top:14px">
  自托管部署配置 <span style="font-size:11px;color:#6e7681;font-weight:400">
  ← 参数可改，命令自动生成</span></h3>

<div class="hint">
  公开仓库：<a href="https://github.com/aspnmy/laya-cpu-docker"
     target="_blank" style="color:#58a6ff;text-decoration:none">
     github.com/aspnmy/laya-cpu-docker ↗</a>
  <br>CPU 版 laya-serve，模型权重已烘焙进镜像，开箱即用。
</div>

<div class="row" style="margin-top:12px">
  <div style="flex:2">
    <label for="dp_repo">仓库地址 <span class="en">repo</span></label>
    <input id="dp_repo" value="https://github.com/aspnmy/laya-cpu-docker.git">
    <div class="hint">git clone 的目标地址</div>
  </div>
  <div style="flex:1">
    <label for="dp_dir">克隆目录 <span class="en">dir</span></label>
    <input id="dp_dir" value="laya-cpu-docker">
    <div class="hint">本地目录名</div>
  </div>
</div>

<div class="row">
  <div style="flex:2">
    <label for="dp_image">镜像地址 <span class="en">image</span></label>
    <input id="dp_image" value="ghcr.io/aspnmy/laya-cpu:0.4.31-165">
    <div class="hint">权重已烘焙，约 2.3GB</div>
  </div>
  <div style="flex:1">
    <label for="dp_port">暴露端口 <span class="en">port</span></label>
    <input id="dp_port" type="number" value="58181" min="1" max="65535">
    <div class="hint">宿主机映射端口</div>
  </div>
</div>

<div class="row">
  <div>
    <label for="dp_maxloaded">最大常驻模型 <span class="en">LAYA_MAX_LOADED</span></label>
    <input id="dp_maxloaded" type="number" value="3" min="1" max="8">
    <div class="hint">3=全部常驻(快但吃内存)；1=按需加载(省内存但切换慢)</div>
  </div>
  <div>
    <label for="dp_threads">CPU 线程数 <span class="en">LAYA_THREADS</span></label>
    <input id="dp_threads" type="number" value="8" min="1" max="64">
    <div class="hint">建议设为物理核数</div>
  </div>
  <div>
    <label for="dp_mem">内存上限 <span class="en">memory limit</span></label>
    <input id="dp_mem" value="8g" placeholder="8g">
    <div class="hint">峰值 4-5GB，建议限 8GB 防 OOM</div>
  </div>
</div>

<div class="row">
  <div style="flex:2">
    <label for="dp_mount">模型挂载路径 <span class="en">model mount</span></label>
    <input id="dp_mount" placeholder="（留空 = 用镜像内嵌模型）">
    <div class="hint">如需外部模型：填宿主机路径，如 /data/models/laya</div>
  </div>
  <div style="flex:1">
    <label for="dp_models">加载模型 <span class="en">LAYA_MODELS</span></label>
    <input id="dp_models" value="english,multilingual,typed-decisions">
    <div class="hint">逗号分隔</div>
  </div>
</div>

<div style="display:flex;gap:8px;margin-top:12px;flex-wrap:wrap">
  <button type="button" class="env-btn" style="padding:6px 14px"
          onclick="genLayaCmd()">生成部署命令</button>
  <button type="button" class="env-btn" style="padding:6px 14px;background:#21262d"
          onclick="copyLayaCmd()">复制命令</button>
  <button type="button" class="env-btn" style="padding:6px 14px;background:#21262d"
          onclick="saveLayaDeploy()">保存部署参数</button>
</div>

<div id="layaCmd" style="display:none;margin-top:12px">
  <div class="hint" style="margin-bottom:6px">
    <b style="color:#3fb950">部署命令</b>（复制到终端执行）：
  </div>
  <pre id="layaCmdText" style="background:#010409;border:1px solid #21262d;
    padding:12px;border-radius:4px;overflow-x:auto;font-size:11px;
    color:#79c0ff;white-space:pre;margin:0"></pre>
</div>

<div class="hint" style="margin-top:14px;border-left:2px solid #30363d;padding-left:12px">
  <b style="color:#8b949e">部署步骤</b><br>
  1. 点「生成部署命令」→「复制命令」<br>
  2. 在目标机器执行（需 Docker + docker compose）<br>
  3. 启动约 240 秒预加载模型<br>
  4. 回到上方「服务地址」填入 <code>http://目标IP:端口</code><br>
  5. 点「探测服务状态」确认<br>
  <br>
  <b style="color:#8b949e">两种模型来源</b><br>
  · <b>镜像内嵌</b>（默认）：模型烘焙进镜像层，2.3GB/副本，自包含好迁移<br>
  · <b>只读挂载</b>：填「模型挂载路径」，全机共享一份，换模型只改宿主机文件<br>
  <span style="color:#6e7681">实测两种方式 CPU 推理性能无差异（139ms），选型看工程属性。</span><br>
  <br>
  <b style="color:#8b949e">性能要点</b><br>
  · 一次请求提交多个 question 最快（28ms/问 vs 单发 186ms/问）<br>
  · 并发退化正常：1→16 并发吞吐 7.2→25.6 请求/秒<br>
  · 偶发尖峰 500-1200ms 占 3-4%，是主机调度抖动
</div>

<h2>④ 系统提示词治理 <span class="badge">省 token + 保前缀缓存</span></h2>
<div class="hint">客户端注入的 system 提示词实测可达 13 万单位，含大量品牌自述等无效内容。
替换为固定提示词后，每轮前缀完全一致，工作模型前缀缓存命中率极高。</div>

<label for="g_sysmode">治理模式 <span class="en">systemMode</span></label>
<select id="g_sysmode" onchange="toggleSys()">
  <option value="replace">replace —— 用固定提示词整体替换（推荐）</option>
  <option value="extract">extract —— 只保留安全相关片段</option>
  <option value="keep">keep —— 不处理，原样透传</option>
</select>
<div class="hint"><code>replace</code> 省 token 最多且缓存最好；<code>extract</code> 折中；<code>keep</code> 仅调试用</div>

<label for="g_sysprompt">固定系统提示词 <span class="en">systemPrompt</span></label>
<textarea id="g_sysprompt" rows="8" placeholder="留空则 replace 模式不生效。示例：&#10;You are a coding assistant.&#10;Follow the workspace conventions.&#10;Ask before destructive actions."></textarea>
<div class="hint">此文本会替换客户端全部 system/developer 消息，直接决定工作模型行为</div>

<label for="g_syskeep">extract 保留关键词 <span class="en">systemExtractKeep</span></label>
<input id="g_syskeep" placeholder="approval,permission,sandbox,审批,权限,沙箱,安全">
<div class="hint">仅 extract 模式生效：含这些词的 system 片段会保留</div>

<h2>⑤ 历史治理模式 <span class="badge">决定 token 恒定 or 线性增长</span></h2>
<div class="hint">端侧用户需求线性关联（实测 75-99.9% 复用）。
<code>diff</code> 让 token 恒定；<code>full</code> 全量原文防幻觉但线性膨胀。</div>

<label for="g_hmode">默认模式 <span class="en">historyMode</span></label>
<select id="g_hmode" onchange="toggleHmode()">
  <option value="diff">diff —— 索引表 + 增量（推荐）</option>
  <option value="full">full —— 全量原文（防幻觉）</option>
</select>
<div class="hint"><code>diff</code> = user 消息全留 + assistant 压成索引行；<code>full</code> = 原样透传</div>

<div class="row">
  <div>
    <label for="g_hauto">自动切换开关 <span class="en">historyAutoSwitch</span></label>
    <select id="g_hauto">
      <option value="1">开启 —— 按阈值自动选模式（推荐）</option>
      <option value="0">关闭 —— 固定用上面的默认模式</option>
    </select>
    <div class="hint">开启后按历史 token 量自动决定用 diff 还是 full</div>
  </div>
  <div>
    <label for="g_hthr">切换阈值 <span class="en">historyTokenThreshold</span></label>
    <input id="g_hthr" type="number" value="20000" min="1000">
    <div class="hint">低于此值用 full 保正确率，超过用 diff 压 token</div>
  </div>
  <div>
    <label for="g_hkeep">保留最近条数 <span class="en">recentKeep</span></label>
    <input id="g_hkeep" type="number" value="8" min="2" max="50">
    <div class="hint">最近 N 条消息始终保留原文，不参与压缩</div>
  </div>
</div>
<div class="hint">实测参考：20 轮历史约 7.5k token，50 轮约 19k，100 轮约 45k</div>

<label for="g_hbiz">按业务主题覆盖 <span class="en">historyModeByBiz</span></label>
<input id="g_hbiz" placeholder='{"编译":"full","数据库":"diff"}'>
<div class="hint" style="border-left:2px solid #30363d;padding-left:10px;margin-top:6px">
  <b style="color:#8b949e">格式</b>：JSON 对象，键值对形式 <code>{"关键词":"模式"}</code><br>
  <b style="color:#8b949e">键</b>：任务文本中的关键词（不区分大小写，子串匹配）<br>
  <b style="color:#8b949e">值</b>：只能是 <code>"full"</code> 或 <code>"diff"</code><br>
  <b style="color:#8b949e">优先级</b>：最高，命中即覆盖自动切换与默认模式<br>
  <b style="color:#8b949e">匹配规则</b>：按顺序遍历，<b>第一个命中的键</b>生效；都不命中则走自动切换<br>
  <br>
  <b style="color:#8b949e">示例</b>：<br>
  <code>{"编译":"full","构建":"full","cargo":"full"}</code> — 编译类用全量原文防错<br>
  <code>{"数据库":"diff","查询":"diff"}</code> — 查询类用 diff 省 token<br>
  <code>{"编译":"full","数据库":"diff","测试":"full"}</code> — 混合配置<br>
  <br>
  <b style="color:#8b949e">留空</b>：填 <code>{}</code> 表示不启用主题覆盖，全部走自动切换<br>
  <b style="color:#f0883e">注意</b>：JSON 必须用双引号，不能用单引号；保存时会校验格式
</div>

<h2>⑥ 其他治理参数</h2>

<div class="row">
  <div>
    <label for="g_preset">业务场景 <span class="en">preset</span></label>
    <select id="g_preset">
      <option value="all">all —— 不按业务筛，只压 schema</option>
      <option value="general">general —— 日常问答</option>
      <option value="coding">coding —— 编程</option>
      <option value="ops">ops —— 运维</option>
      <option value="memory">memory —— 记忆/RAG</option>
      <option value="reverse">reverse —— 逆向</option>
    </select>
    <div class="hint">按业务域预筛工具；<code>all</code> 最安全</div>
  </div>
  <div>
    <label for="g_tools">工具治理 <span class="en">toolsMode</span></label>
    <select id="g_tools">
      <option value="summary">summary —— schema 压成字段名（推荐）</option>
      <option value="off">off —— 原样透传</option>
    </select>
    <div class="hint">实测压缩零风险，省 60%</div>
  </div>
  <div>
    <label for="g_prompt">提示词治理 <span class="en">promptMode</span></label>
    <select id="g_prompt">
      <option value="clean">clean —— 去重+剥离空行（推荐）</option>
      <option value="off">off —— 原样透传</option>
    </select>
    <div class="hint">清理重复消息与冗余空行</div>
  </div>
  <div>
    <label for="g_ttl">评分缓存时长 <span class="en">cacheTtlSec</span></label>
    <input id="g_ttl" type="number" value="3600" min="60">
    <div class="hint">单位秒；评分结果缓存，避免重试时重算</div>
  </div>
</div>

<div class="row">
  <div>
    <label for="g_henable">历史量化开关 <span class="en">historyEnabled</span></label>
    <select id="g_henable">
      <option value="1">开启 —— 正常量化</option>
      <option value="0">关闭 —— 不做量化</option>
    </select>
    <div class="hint">关闭后历史不做入库与索引</div>
  </div>
  <div>
    <label for="g_hmin">量化最小体积 <span class="en">historyMinUnits</span></label>
    <input id="g_hmin" type="number" value="8000" min="0">
    <div class="hint">历史总单位低于此不做量化（索引可能更大）</div>
  </div>
  <div>
    <label for="g_dttl">原始记录空闲过期 <span class="en">ttlSec</span></label>
    <input id="g_dttl" type="number" value="604800" min="600">
    <div class="hint">
      单位秒；每次被访问就重置计时<br>
      <b style="color:#3fb950">默认 604800 = 7 天</b>
    </div>
  </div>
  <div>
    <label for="g_dmax">原始记录绝对上限 <span class="en">maxLifetimeSec</span></label>
    <input id="g_dmax" type="number" value="2592000" min="3600">
    <div class="hint">
      单位秒；从创建起算，不可延长<br>
      <b style="color:#3fb950">默认 2592000 = 30 天</b>
    </div>
  </div>
</div>

<div class="hint" style="border-left:2px solid #1f6feb;padding-left:12px;margin-top:10px">
  <b style="color:#58a6ff">TTL 只作用于原始记录，不影响整理产物</b>
  <table style="width:100%;margin-top:6px;font-size:11px;border-collapse:collapse">
    <tr>
      <td style="color:#8b949e;width:110px;padding:3px 0">原始记录</td>
      <td style="color:#8b949e">records_v2 / vectors_v2 —— 受 TTL 约束，
        空闲超时或达绝对上限后清理</td>
    </tr>
    <tr>
      <td style="color:#3fb950;padding:3px 0">整理产物</td>
      <td style="color:#8b949e">rag_groups / rag_topics ——
        <b style="color:#3fb950">永久保留</b>，没有 TTL 字段</td>
    </tr>
  </table>
  <div style="margin-top:6px">
    所以「整理」是知识固化动作：把会过期的原始记录提炼成不过期的方法论。
    原始记录到期被清后，整理产物仍在，只是无法再凭 hash 回取原文。
  </div>
</div>

<button onclick="save()">保存配置</button>
<div id="msg"></div>


</div>

<div id="paneRag" class="tab-pane">
<h2>RAG 数据浏览与人工打分 <span class="tag">修正评分体系</span></h2>
<div class="hint" style="border-left:2px solid #1f6feb;padding-left:12px">
  <b style="color:#58a6ff">评分标准</b>：内容越接近方法论，分值越高；内容越无知识性，分值越低。
  <table style="width:100%;margin-top:8px;font-size:11px;border-collapse:collapse">
    <tr><td style="color:#3fb950;width:70px;padding:2px 0">90-100</td>
        <td style="color:#8b949e">可复用的方法论 —— 原理机制、结论、关键参数、踩过的坑、设计决策</td></tr>
    <tr><td style="color:#7ee787;padding:2px 0">70-89</td>
        <td style="color:#8b949e">有价值的经验 —— 实测数据、方案对比、问题定位过程</td></tr>
    <tr><td style="color:#d29922;padding:2px 0">40-69</td>
        <td style="color:#8b949e">过程性内容 —— 操作步骤、中间状态、临时结论</td></tr>
    <tr><td style="color:#f0883e;padding:2px 0">10-39</td>
        <td style="color:#8b949e">低价值 —— 寒暄、确认、无关闲聊、重复啰嗦</td></tr>
    <tr><td style="color:#f85149;padding:2px 0">0-9</td>
        <td style="color:#8b949e">无知识性 —— 纯报错堆栈、空泛表述、无法理解的内容</td></tr>
  </table>
  <div style="margin-top:8px">
    评分存在 <code>human_score</code> 字段，整理工具会读：
    高分内容优先提炼进方法论，低分内容可被合并或清理。
    可以人工逐条评分，也可以用下方按钮让评分模型批量打分。
  </div>
</div>

<div id="ragStats"></div>

<div id="autoScoreBar">
  <div class="row2">
    <div>
      <label for="asLimit">评分范围 <span class="en">limit</span></label>
      <select id="asLimit">
        <option value="20">前 20 条（快速试跑）</option>
        <option value="50">前 50 条</option>
        <option value="100">前 100 条</option>
        <option value="0" selected>全部（按体积降序）</option>
      </select>
      <div class="hint">按记录体积从大到小评，大内容通常信息密度更高</div>
    </div>
    <div>
      <label for="asRescore">已评过的 <span class="en">rescore</span></label>
      <select id="asRescore">
        <option value="0" selected>跳过（只评未评分的）</option>
        <option value="1">重新评分（覆盖已有分数）</option>
      </select>
      <div class="hint">人工评分也会被覆盖，慎用</div>
    </div>
    <div style="display:flex;align-items:flex-end;gap:6px">
      <button class="env-btn" style="background:#21262d" onclick="runAutoScore(true)">预览5条</button>
      <button class="env-btn" onclick="runAutoScore(false)">调模型批量打分</button>
    </div>
  </div>
  <div class="hint" style="margin-top:8px">
    调用「① 评分模型」给每条记录按方法论价值打分。
    模型打分结果标注 <code>[auto]</code> 前缀，与人工评分区分。
  </div>
  <div id="asStatus"></div>
</div>

<div id="cleanBar">
  <div class="row2">
    <div>
      <label for="clnLevel">清理档位 <span class="en">level</span></label>
      <select id="clnLevel">
        <option value="noise">noise —— 只清噪音（框架注入/空内容）</option>
        <option value="log" selected>log —— 清噪音+操作日志（推荐）</option>
        <option value="all">all —— 只留知识（最激进）</option>
      </select>
    </div>
    <div>
      <label for="clnScore">或按评分清理 <span class="en">byScore</span></label>
      <select id="clnScore">
        <option value="">不按评分</option>
        <option value="0">评分 = 0</option>
        <option value="20">评分 ≤ 20</option>
        <option value="40">评分 ≤ 40</option>
      </select>
    </div>
    <div style="display:flex;align-items:flex-end;gap:6px">
      <button class="env-btn" style="background:#21262d" onclick="runClean(true)">预览</button>
      <button class="env-btn" style="background:#8b2c2c" onclick="runClean(false)">执行清理</button>
    </div>
  </div>
  <div class="hint" style="margin-top:8px">
    <b>RAG 是有价值的方法论库，不是会话垃圾场。</b>
    知识 = 用户需求 + 助手结论；日志 = 操作记录 + 命令输出；噪音 = 框架注入。
    清理前会自动跳过 config/decision/reference 类型与人工高分记录。
  </div>
  <div id="clnStatus"></div>
</div>

<div id="ragFilters">
  <div><label for="rfKind">会话</label><select id="rfSession" onchange="loadRag(0)"></select></div>
  <div><label for="rfKind">类型</label><select id="rfKind" onchange="loadRag(0)">
    <option value="">全部</option><option value="user">用户</option>
    <option value="assistant">助手</option><option value="tool_call">工具调用</option>
    <option value="tool_result">工具结果</option></select></div>
  <div><label for="rfOrder">评分状态</label><select id="rfScored" onchange="loadRag(0)">
    <option value="">全部</option><option value="0">未评</option>
    <option value="1">已评</option></select></div>
  <div><label for="rfOrder">排序</label><select id="rfOrder" onchange="loadRag(0)">
    <option value="seq">时间序</option><option value="units">体积降序</option>
    <option value="score">评分降序</option></select></div>
  <div class="wide"><label for="rfQ">搜索</label>
    <input id="rfQ" placeholder="摘要或正文关键词"></div>
  <div><button class="env-btn" onclick="loadRag(0)">查询</button></div>
</div>

<div id="ragList"><div class="hint">加载中…</div></div>
<div id="ragPager" style="text-align:center;margin:14px 0"></div>

<h2>整理结果 <span class="tag">分组摘要与主题方法论</span></h2>
<div class="hint">整理 = 把原始记录按业务主题分组、去重、提炼成摘要与方法论。
不是简单压缩：原始记录完整保留，摘要与方法论作为上层沉淀。</div>

<div id="consolBar">
  <div class="row2">
    <div>
      <label for="clMode">提炼方式 <span class="en">mode</span></label>
      <select id="clMode">
        <option value="rule">规则提炼 —— 快速（几秒），罗列要点</option>
        <option value="llm">模型提炼 —— 较慢（数分钟/百组），归纳结论</option>
      </select>
    </div>
    <div>
      <label for="clScope">范围 <span class="en">scope</span></label>
      <select id="clScope">
        <option value="">全部会话</option>
      </select>
    </div>
    <div style="display:flex;align-items:flex-end">
      <button class="env-btn" id="clBtn" onclick="runConsolidate()">开始整理</button>
    </div>
  </div>
  <div id="clStatus"></div>
</div>

<div id="ragTopics"><div class="hint">加载中…</div></div>
</div>

<div id="paneCost" class="tab-pane">
<h2>成本对比 <span class="tag">透明盒核心视图</span></h2>
<div class="hint">按业务主题统计每次请求的提示词体积：治理前 → 治理后 → 节省比例。
数据来自真实请求，不是估算值。</div>

<div id="costSection">
  <div class="hint">正在加载成本数据…</div>
</div>


</div>

<script>
function $(id){return document.getElementById(id)}
// ══ RAG 数据浏览与打分 ══
let RAG_OFFSET = 0;
const RAG_LIMIT = 30;

async function loadRag(offset){
  if(offset !== undefined) RAG_OFFSET = offset;

  const sid = $('rfSession') ? $('rfSession').value : '';
  const kind = $('rfKind') ? $('rfKind').value : '';
  const scored = $('rfScored') ? $('rfScored').value : '';
  const order = $('rfOrder') ? $('rfOrder').value : 'seq';
  const q = $('rfQ') ? $('rfQ').value.trim() : '';

  const p = new URLSearchParams();
  if(sid) p.set('session', sid);
  if(kind) p.set('kind', kind);
  if(scored === '1') p.set('scored', '1');
  if(scored === '0') p.set('scored', '0');
  if(q) p.set('q', q);
  p.set('order', order);
  p.set('limit', RAG_LIMIT);
  p.set('offset', RAG_OFFSET);

  try{
    const r = await fetch('/admin/rag/records?' + p.toString());
    const d = await r.json();
    renderRagStats(d.stats);
    renderRagSessionOptions(d.sessions || []);
    renderRagList(d);
  }catch(e){
    $('ragList').innerHTML = '<div class="hint" style="color:#f85149">'
      + '加载失败: ' + e.message + '</div>';
  }
}

function renderRagSessionOptions(sessions){
  const sel = $('rfSession');
  if(!sel || sel.dataset.filled === '1') return;
  const cur = sel.value;
  sel.innerHTML = '<option value="">全部会话</option>';
  sessions.forEach(x => {
    const sid = x.id || '';
    const short = sid.replace(/^session-/, '').slice(0, 12);
    const o = document.createElement('option');
    o.value = sid;
    o.textContent = short + ' (' + (x.records||0) + '条)';
    sel.appendChild(o);
  });
  if(cur) sel.value = cur;
  sel.dataset.filled = '1';

  // 同步填充整理范围下拉
  const cl = $('clScope');
  if(cl && cl.dataset.filled !== '1'){
    cl.innerHTML = '<option value="">全部会话</option>';
    sessions.forEach(x => {
      const o = document.createElement('option');
      o.value = x.id;
      o.textContent = shortSid(x.id) + ' (' + (x.records||0) + '条)';
      cl.appendChild(o);
    });
    cl.dataset.filled = '1';
  }
}

function renderRagStats(st){
  if(!st) return;
  const dist = st.dist || {};
  let dh = '';
  Object.entries(dist).forEach(([k,v]) => {
    dh += '<span style="color:#8b949e;font-size:10px;margin-right:8px">'
       +  k + ':' + v + '</span>';
  });

  $('ragStats').innerHTML =
    '<div class="s"><div class="k">总记录</div><div class="v">'
      + fmtNum(st.total) + '</div></div>'
  + '<div class="s"><div class="k">已评分</div><div class="v" '
      + 'style="color:#3fb950">' + fmtNum(st.scored) + '</div></div>'
  + '<div class="s"><div class="k">未评分</div><div class="v" '
      + 'style="color:#f0883e">' + fmtNum(st.unscored) + '</div></div>'
  + '<div class="s"><div class="k">进度</div><div class="v">'
      + st.progress + '<span style="font-size:11px">%</span></div></div>'
  + '<div class="s"><div class="k">平均分</div><div class="v">'
      + (st.avgScore !== null ? st.avgScore : '-') + '</div></div>';
}

function renderRagList(d){
  const Q = String.fromCharCode(39);   // 单引号，避开转义层级
  const box = $('ragList');
  const items = d.items || [];

  if(!items.length){
    box.innerHTML = '<div class="hint" style="padding:14px;'
      + 'border:1px dashed #30363d;border-radius:6px">没有匹配的记录</div>';
    $('ragPager').innerHTML = '';
    return;
  }

  let html = '';
  items.forEach((it, i) => {
    const sc = it.score;
    const cls = sc === null || sc === undefined ? ''
              : (sc >= 70 ? ' hi' : ' scored');
    const sid = it.session || '';
    const h = it.hash || '';

    html += '<div class="rec' + cls + '">';
    html += '<div class="rec-head">';
    html += '<span class="rec-kind">' + (it.kind||'?') + '</span>';
    html += '<span>seq=' + (it.seq ?? '-') + '</span>';
    html += '<span>' + fmtNum(it.units) + ' 单位</span>';
    html += '<span style="font-family:ui-monospace;color:#484f58">'
         +  h + '</span>';
    html += '</div>';

    // 摘要
    html += '<div class="rec-sum">'
         +  (it.summary || '(无摘要)').replace(/</g,'&lt;') + '</div>';

    // 评分按钮
    html += '<div class="rec-btns">';
    html += '<span style="font-size:11px;color:#6e7681;margin-right:4px">'
         +  '人工评分</span>';
    // 用 data-* 携带参数，事件靠委托（避免引号拼接地狱）
    const dattr = ' data-sid="' + esc(sid) + '" data-hash="' + esc(h) + '"';
    [100, 80, 60, 40, 20, 0].forEach(v => {
      const on = (sc === v) ? ' on' : '';
      html += '<button class="score-btn' + on + '" data-score="' + v + '"'
           +  dattr + '>' + v + '</button>';
    });
    if(sc !== null && sc !== undefined){
      html += '<button class="score-btn clear" data-score="null"'
           +  dattr + '>清除</button>';
      html += '<span class="score-cur">当前 ' + sc + '</span>';
    }
    // 查看原文
    html += '<button class="score-btn view-body" style="margin-left:auto"'
         +  dattr + '>看原文</button>';
    html += '</div>';
    html += '</div>';
  });

  box.innerHTML = html;

  // 分页
  const total = d.total || 0;
  const cur = RAG_OFFSET;
  let pg = '<span style="font-size:12px;color:#6e7681">共 '
         + fmtNum(total) + ' 条　';
  if(cur > 0){
    pg += '<button class="score-btn" onclick="loadRag('
        + Math.max(0, cur - RAG_LIMIT) + ')">← 上一页</button> ';
  }
  if(cur + RAG_LIMIT < total){
    pg += '<button class="score-btn" onclick="loadRag('
        + (cur + RAG_LIMIT) + ')">下一页 →</button>';
  }
  pg += '</span>';
  $('ragPager').innerHTML = pg;
}

function esc(s){
  // 只转义会破坏 HTML 属性的字符；onclick 参数用 Q(单引号) 包裹
  return String(s||'').split('&').join('&amp;')
                    .split(String.fromCharCode(34)).join('&quot;')
                    .split('<').join('&lt;').split('>').join('&gt;');
}


// 事件委托：列表内所有含 data-hash 的按钮
document.addEventListener('click', function(ev){
  const btn = ev.target.closest('button[data-hash]');
  if(!btn) return;

  const sid = btn.getAttribute('data-sid') || '';
  const hash = btn.getAttribute('data-hash') || '';

  // 看原文
  if(btn.classList.contains('view-body')){
    ev.preventDefault();
    viewBody(sid, hash);
    return;
  }

  // 评分
  const sv = btn.getAttribute('data-score');
  if(sv === null) return;
  ev.preventDefault();
  const score = (sv === 'null') ? null : parseInt(sv, 10);
  scoreRec(sid, hash, score);
});

async function scoreRec(session, hash, score){
  if(!session || !hash){
    console.warn('scoreRec 参数缺失', {session, hash, score});
    return;
  }
  try{
    const r = await fetch('/admin/rag/score', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify({session: session, hash: hash, score: score})
    });
    if(!r.ok){
      const txt = await r.text();
      console.warn('评分接口返回', r.status, txt.slice(0, 200));
      return;
    }
    const d = await r.json();
    if(d.ok){
      renderRagStats(d.stats);
      loadRag(RAG_OFFSET);   // 保持当前页，不跳回第一页
    }
  }catch(e){
    console.warn('评分请求失败', e.message);
  }
}

async function viewBody(session, hash){
  try{
    const p = new URLSearchParams({session, hash});
    const r = await fetch('/admin/rag/body?' + p.toString());
    const d = await r.json();
    if(d.error){ alert(d.error.message || '读取失败'); return; }

    const html = '<div style="font-size:12px;color:#6e7681;margin-bottom:8px">'
      + d.kind + ' · seq=' + d.seq + ' · ' + fmtNum(d.units) + ' 单位'
      + (d.truncated ? '（已截断）' : '') + '</div>'
      + '<div class="prompt-box" style="max-height:420px">'
      + (d.body||'').replace(/</g,'&lt;') + '</div>';

    const w = window.open('', '_blank', 'width=800,height=600');
    w.document.write('<html><head><meta charset="utf-8">'
      + '<title>'+hash+'</title><style>body{background:#0d1117;color:#c9d1d9;'
      + 'font-family:system-ui;padding:16px}.prompt-box{background:#010409;'
      + 'border:1px solid #21262d;border-radius:4px;padding:12px;'
      + 'font-family:ui-monospace,monospace;font-size:11px;white-space:pre-wrap;'
      + 'overflow-y:auto}</style></head><body>' + html + '</body></html>');
    w.document.close();
  }catch(e){ alert('读取失败: ' + e.message); }
}

function shortSid(s){
  return String(s||'').replace(/^session-/, '').replace(/^fp-/, '').slice(0, 14);
}

// ══ 整理 ══
async function runConsolidate(){
  const btn = $('clBtn');
  const st = $('clStatus');
  const mode = $('clMode').value;
  const scope = $('clScope').value;

  btn.disabled = true;
  btn.textContent = '整理中…';
  st.className = 'show';
  st.innerHTML = '<div class="line">正在整理，'
    + (mode === 'llm' ? '模型提炼较慢，请耐心等待…' : '规则提炼，几秒即可…')
    + '</div>';

  const body = {mode};
  if(scope) body.session = scope;

  const t0 = Date.now();
  try{
    const r = await fetch('/admin/rag/consolidate', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)
    });
    const d = await r.json();
    const el = ((Date.now()-t0)/1000).toFixed(1);

    if(!d.ok){
      st.innerHTML = '<div class="line err">失败：'
        + ((d.error && d.error.message) || JSON.stringify(d.error)) + '</div>';
      return;
    }

    let html = '<div class="line ok">✓ 完成，耗时 ' + el + 's</div>';
    (d.results||[]).forEach(x => {
      if(x.error){
        html += '<div class="line err">  ' + shortSid(x.session)
             + ' 失败: ' + x.error + '</div>';
      } else {
        html += '<div class="line">  ' + shortSid(x.session)
             + '  ' + fmtNum(x.origRecords) + '条 → '
             + x.groups + '组 → ' + x.topics + '主题'
             + '  压缩 ' + x.ratioGroup + 'x / ' + x.ratioTopic + 'x'
             + '  (' + (x.method === 'llm' ? '模型' : '规则') + ')</div>';
      }
    });
    st.innerHTML = html;

    loadRagTopics();
    loadRag(0);
  }catch(e){
    st.innerHTML = '<div class="line err">请求失败: ' + e.message + '</div>';
  }finally{
    btn.disabled = false;
    btn.textContent = '开始整理';
  }
}

// ══ 清理 ══
// ══ 自动评分 ══
async function runAutoScore(preview){
  const st = $('asStatus');
  const limit = parseInt($('asLimit').value, 10) || 0;
  const rescore = $('asRescore').value === '1';
  const scope = $('rfSession') ? $('rfSession').value : '';

  if(!preview){
    const n = limit === 0 ? '全部未评分记录' : ('前 ' + limit + ' 条');
    let msg = '将调用评分模型给「' + n + '」打分。';
    if(rescore) msg += ' 注意：会覆盖现有分数（含人工评分）。';
    msg += ' 评分越多耗时越久（约 8 条/批）。继续？';
    if(!confirm(msg)) return;
  }

  st.className = 'show';
  st.innerHTML = '<div class="line">' + (preview ? '预览评分中…' : '正在评分，请稍候…')
    + '</div>';

  const body = {preview: preview, limit: limit, rescore: rescore};
  if(scope) body.session = scope;

  const t0 = Date.now();
  try{
    const r = await fetch('/admin/rag/autoscore', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)
    });
    const d = await r.json();
    const el = ((Date.now()-t0)/1000).toFixed(1);

    if(!d.ok){
      st.innerHTML = '<div class="line err">失败：'
        + ((d.error && d.error.message) || JSON.stringify(d.error)) + '</div>';
      return;
    }

    const res = d.result || {};
    let html = '<div class="line ok">✓ ' + (d.message || '完成') + '</div>';
    html += '<div class="line">  总数 ' + (res.total || 0)
         +  '  已评 ' + (res.scored || 0)
         +  '  跳过 ' + (res.skipped || 0);
    if(res.failed) html += '  失败批 ' + res.failed;
    html += '</div>';
    if(res.batches){
      html += '<div class="line">  分 ' + res.batches + ' 批，每批 '
           +  (res.batchSize || 8) + ' 条，并发 ' + (res.concurrency || 4)
           +  '</div>';
    }
    if(d.preview){
      html += '<div class="line" style="color:#d29922">（预览模式，未写入数据库）</div>';
    }
    st.innerHTML = html;

    if(!d.preview){ setTimeout(function(){ loadRag(0); }, 400); }
  }catch(e){
    st.innerHTML = '<div class="line err">请求失败: ' + e.message + '</div>';
  }
}


async function runClean(preview){
  const st = $('clnStatus');
  const level = $('clnLevel').value;
  const score = $('clnScore').value;

  if(!preview){
    const msg = [
      '将删除不符合「知识」标准的记录。',
      '',
      '清理档位：' + level,
      (score !== '' ? '同时清理评分 ≤' + score + ' 的记录' : ''),
      '',
      '删除后不可恢复，确定继续？'
    ].filter(function(x){ return x !== ''; }).join(String.fromCharCode(10));
    if(!confirm(msg)) return;
  }

  st.className = 'show';
  st.innerHTML = '<div class="line">' + (preview ? '正在预览…' : '正在清理…')
    + '</div>';

  const body = {level: level, preview: preview};
  if(score !== '') body.byScore = parseInt(score);
  if(!preview) body.vacuum = true;

  try{
    const r = await fetch('/admin/rag/clean', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(body)
    });
    const d = await r.json();

    if(!d.ok){
      st.innerHTML = '<div class="line err">失败：'
        + ((d.error && d.error.message) || JSON.stringify(d.error)) + '</div>';
      return;
    }

    let html = '';
    if(d.preview){
      html += '<div class="line warn">预览：' + d.message + '</div>';
      Object.keys(d.byReason || {}).forEach(k => {
        html += '<div class="line">  ' + k + ': ' + d.byReason[k] + ' 条</div>';
      });
      if(d.samples && d.samples.length){
        html += '<div class="line" style="margin-top:6px">样本：</div>';
        d.samples.slice(0, 10).forEach(s => {
          const pv = String(s.preview || '').replace(/</g, '&lt;').slice(0, 40);
          html += '<div class="line">  [' + s.cat + '] '
               +  s.units + '字 ' + s.reason + '  ' + pv + '</div>';
        });
      }
    } else {
      html += '<div class="line ok">✓ ' + d.message + '</div>';
      Object.keys(d.byReason || {}).forEach(k => {
        html += '<div class="line">  ' + k + ': ' + d.byReason[k] + ' 条</div>';
      });
      if(d.left){
        html += '<div class="line">  剩余 ' + fmtNum(d.left.records)
             +  ' 条 / ' + fmtNum(d.left.units) + ' 单位</div>';
      }
      setTimeout(function(){ loadRag(0); loadRagTopics(); }, 600);
    }
    st.innerHTML = html;
  }catch(e){
    st.innerHTML = '<div class="line err">请求失败: ' + e.message + '</div>';
  }
}

async function loadRagTopics(){
  const sid = $('rfSession') ? $('rfSession').value : '';
  const p = new URLSearchParams();
  if(sid) p.set('session', sid);

  try{
    const r = await fetch('/admin/rag/topics?' + p.toString());
    const d = await r.json();
    const box = $('ragTopics');
    const topics = d.topics || [];

    if(!topics.length){
      box.innerHTML = '<div class="hint" style="padding:14px;'
        + 'border:1px dashed #30363d;border-radius:6px">'
        + '还没有整理结果。运行 <code>python rag_consolidate.py --session ...</code>'
        + ' 生成分组摘要与主题方法论。</div>';
      return;
    }

    let html = '';
    topics.forEach(t => {
      html += '<div class="topic-card">';
      html += '<h4>' + t.biz
           +  '<span class="meta">' + t.groups + ' 组 · '
           +  fmtNum(t.unitsBefore) + ' → ' + fmtNum(t.unitsAfter)
           +  ' 单位 (' + t.ratio + 'x)</span></h4>';
      if(t.keywords && t.keywords.length){
        html += '<div style="font-size:11px;color:#6e7681;margin-bottom:6px">'
             +  t.keywords.map(k=>'#'+k).join(' ') + '</div>';
      }
      html += '<div class="meth">'
           +  (t.methodology||'').replace(/</g,'&lt;') + '</div>';
      html += '</div>';
    });
    box.innerHTML = html;
  }catch(e){
    $('ragTopics').innerHTML = '<div class="hint" style="color:#f85149">'
      + '加载失败: ' + e.message + '</div>';
  }
}

// ── Tab 切换 ──
function switchTab(name){
  document.querySelectorAll('.tab-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.tab === name);
  });
  document.querySelectorAll('.tab-pane').forEach(p => {
    p.classList.remove('active');
  });
  const pane = $('pane' + name.charAt(0).toUpperCase() + name.slice(1));
  if(pane) pane.classList.add('active');

  // 切到成本页时刷新数据
  if(name === 'cost') loadCost();
  // 切到 RAG 页时加载记录与整理结果
  if(name === 'rag'){ loadRag(0); loadRagTopics(); }
  try{ localStorage.setItem('glassbox-tab', name); }catch(e){}
}

// ── 成本对比 ──
async function loadCost(){
  try{
    const r = await fetch('/admin/cost?limit=300');
    const d = await r.json();
    renderCost(d);
  }catch(e){
    $('costSection').innerHTML =
      '<div class="hint" style="color:#f85149">读取成本数据失败: '
      + e.message + '</div>';
  }
}

function fmtNum(n){
  if(n === undefined || n === null) return '-';
  return Number(n).toLocaleString('en-US');
}

function pctClass(p){
  if(p >= 60) return 'pct-good';
  if(p >= 30) return 'pct-mid';
  return 'pct-bad';
}

function miniBars(before, after){
  // 用 20 格表示：红=治理后占比，绿=节省占比
  const total = 20;
  const keep = before > 0 ? Math.max(0, Math.round(after / before * total)) : 0;
  const saved = total - keep;
  let h = '<span class="mini-bars">';
  // 红色表示仍需发送的部分
  for(let i=0;i<keep;i++) h += '<span style="background:#f85149"></span>';
  // 绿色表示被治理掉的部分
  for(let i=0;i<saved;i++) h += '<span style="background:#3fb950"></span>';
  return h + '</span>';
}

function renderCost(d){
  const box = $('costSection');

  // 更新 tab 上的请求数徽章
  const badge = $('costCnt');
  if(badge){
    const n = (d.total && d.total.requests) || 0;
    if(n > 0){
      badge.textContent = n;
      badge.style.display = 'inline-block';
    } else {
      badge.style.display = 'none';
    }
  }

  if(d.empty){
    box.innerHTML = '<div class="hint" style="padding:14px;'
      + 'border:1px dashed #30363d;border-radius:6px">'
      + d.note + '</div>';
    return;
  }

  const t = d.total;
  let html = '';

  // ── KPI 卡片 ──
  html += '<div class="cost-kpi">';
  html += '<div class="cost-card"><div class="k">请求数</div>'
       +  '<div class="v">'+fmtNum(t.requests)+'</div></div>';
  html += '<div class="cost-card"><div class="k">治理前 token</div>'
       +  '<div class="v">'+fmtNum(t.tokBefore)+'</div></div>';
  html += '<div class="cost-card good"><div class="k">治理后 token</div>'
       +  '<div class="v">'+fmtNum(t.tokAfter)+'</div></div>';
  html += '<div class="cost-card good"><div class="k">同口径节省</div>'
       +  '<div class="v">'+t.pct+'<span class="u">%</span></div></div>';
  html += '</div>';
  html += '<div class="hint" style="margin-top:-4px">'
       +  '同口径 = 只对比客户端原有内容（系统提示词 + 工具 + 历史）。'
       +  '代理注入的 <code>rag_*</code> 核心工具属于新增能力，单独列出不计入节省。</div>';

  // 内部请求提示
  if(d.internal && d.internal.requests > 0){
    html += '<div class="hint" style="margin-top:6px;padding:8px 10px;'
         +  'background:#1a1500;border-left:2px solid #d29922;border-radius:4px">'
         +  '<b style="color:#d29922">已排除 '
         +  d.internal.requests + ' 次客户端内部请求</b>'
         +  '（会话标题生成等，' + fmtNum(d.internal.before) + ' → '
         +  fmtNum(d.internal.after) + ' 单位）。'
         +  '这些不是真实用户任务，不参与业务治理统计。</div>';
  }

  // ── 总节省条 ──
  const keepPct = t.before > 0 ? (t.after / t.before * 100) : 0;
  html += '<div class="bar-row">';
  html += '<div class="bar-label"><span>治理前 '+fmtNum(t.before)
       +  ' 单位</span><span>治理后 '+fmtNum(t.after)+' 单位</span></div>';
  html += '<div class="bar-track">';
  html += '<div class="bar-after" style="width:'+keepPct+'%"></div>';
  html += '<div class="bar-saved" style="width:'+(100-keepPct)+'%"></div>';
  html += '</div></div>';

  // ── 按主题表 ──
  html += '<h3 style="font-size:13px;color:#8b949e;margin:18px 0 8px">'
       +  '按业务主题</h3>';
  html += '<table class="cost-tbl"><thead><tr>'
       +  '<th>主题</th><th>次数</th><th style="text-align:right">治理前</th>'
       +  '<th style="text-align:right">治理后</th>'
       +  '<th style="text-align:right">节省</th><th>比例</th>'
       +  '<th>组成（系统/工具/历史）</th></tr></thead><tbody>';

  (d.byBiz||[]).forEach(b => {
    const c = b.consists || {};
    const sys = c.system || {}, tl = c.tools || {}, hs = c.history || {};
    const parts = [];
    if(sys.before) parts.push('系统 '+fmtNum(sys.after)+'/'+fmtNum(sys.before));
    if(tl.before){
      let t = '工具 '+fmtNum(tl.after)+'/'+fmtNum(tl.before);
      if(tl.coreAdded) t += ' <span style="color:#f0883e">+核心'
        + fmtNum(tl.coreAdded) + '</span>';
      parts.push(t);
    }
    if(hs.before) parts.push('历史 '+fmtNum(hs.after)+'/'+fmtNum(hs.before));

    html += '<tr>';
    html += '<td>'+b.biz+'</td>';
    html += '<td class="num">'+b.requests+'</td>';
    html += '<td class="num">'+fmtNum(b.tokBefore)+'</td>';
    html += '<td class="num">'+fmtNum(b.tokAfter)+'</td>';
    html += '<td class="num '+pctClass(b.savedPct)+'">'+b.savedPct+'%</td>';
    html += '<td>'+miniBars(b.before, b.after)+'</td>';
    html += '<td style="font-size:10px;color:#6e7681">'
         +  parts.join(' · ') + '</td>';
    html += '</tr>';
  });
  html += '</tbody></table>';

  // ── 明细 ──
  html += '<h3 style="font-size:13px;color:#8b949e;margin:18px 0 8px">'
       +  '最近请求明细 <span style="font-size:11px;color:#484f58">'
       +  '（点击展开看实际提示词）</span></h3>';

  (d.items||[]).slice(0, 40).forEach((it, i) => {
    const c = it.consists || {};
    const sys = c.system || {}, tl = c.tools || {}, hs = c.history || {};
    const when = it.at ? new Date(it.at).toLocaleTimeString('zh-CN') : '';

    html += '<details class="cost-item">';
    html += '<summary>';
    html += '<span style="color:#6e7681;min-width:60px;font-size:11px">'
         +  when + '</span>';
    html += '<span style="flex:1;overflow:hidden;text-overflow:ellipsis;'
         +  'white-space:nowrap">' + (it.task || '(无任务文本)') + '</span>';
    if(it.isInternal){
      html += '<span class="tag-mode" style="background:#9e6a0333;'
           +  'color:#d29922">内部请求</span>';
    } else {
      html += '<span class="tag-mode">' + it.biz + '</span>';
    }
    html += '<span style="font-family:ui-monospace;font-size:11px">';
    html += fmtNum(it.tokBefore) + ' <span class="arrow">→</span> '
         +  fmtNum(it.tokAfter) + ' token</span>';
    html += '<span class="'+pctClass(it.savedPct)+'" style="font-size:11px;'
         +  'min-width:46px;text-align:right">-' + it.savedPct + '%</span>';
    html += '</summary>';

    html += '<div class="cost-body">';

    // 组成明细
    html += '<div class="row2"><div class="k2">系统提示词</div><div>'
         +  fmtNum(sys.before) + ' <span class="arrow">→</span> '
         +  fmtNum(sys.after) + ' 单位 '
         +  '<span class="tag-mode">'+(sys.mode||'keep')+'</span></div></div>';
    html += '<div class="row2"><div class="k2">客户端工具</div><div>'
         +  fmtNum(tl.before) + ' <span class="arrow">→</span> '
         +  fmtNum(tl.after) + ' 单位'
         +  (tl.countBefore !== undefined && tl.countBefore !== null
             ? '（'+tl.countBefore+' → '+(tl.countAfter??'-')+' 个）' : '')
         +  '</div></div>';
    if(tl.coreAdded){
      html += '<div class="row2"><div class="k2">核心工具新增</div><div>'
           +  '<span style="color:#f0883e">+'+fmtNum(tl.coreAdded)+' 单位'
           +  (tl.coreCount ? '（'+tl.coreCount+' 个 rag_* 工具）' : '')
           +  '</span> <span style="color:#6e7681;font-size:11px">'
           +  '换取历史检索能力，非退化</span></div></div>';
    }
    html += '<div class="row2"><div class="k2">历史消息</div><div>'
         +  fmtNum(hs.before) + ' <span class="arrow">→</span> '
         +  fmtNum(hs.after) + ' 单位 '
         +  '<span class="tag-mode">'+(hs.mode||'full')+'</span>'
         +  (hs.quantified ? '（量化 '+hs.quantified+' 条）' : '')
         +  '</div></div>';
    html += '<div class="row2"><div class="k2">同口径节省</div><div><b>'
         +  fmtNum(it.before) + ' <span class="arrow">→</span> '
         +  fmtNum(it.after) + ' 单位</b>（≈'+fmtNum(it.tokAfter)
         +  ' token）</div></div>';
    if(it.submit){
      html += '<div class="row2"><div class="k2">实际提交</div><div>'
           +  fmtNum(it.submit) + ' 单位（≈'+fmtNum(Math.round(it.submit/1.8))
           +  ' token）<span style="color:#6e7681;font-size:11px">'
           +  ' 含核心工具</span></div></div>';
    }
    html += '<div class="row2"><div class="k2">模型</div><div>'
         +  (it.model||'-') + '</div></div>';
    if(it.session){
      html += '<div class="row2"><div class="k2">会话</div><div style="'
           +  'font-family:ui-monospace;font-size:11px;color:#6e7681">'
           +  it.session + '</div></div>';
    }

    // ── 提示词对比（明确区分系统提示词与用户提问）──
    const sm = it.sample || {};

    // 内部请求警告
    if(it.isInternal || sm.isInternal){
      html += '<div style="background:#1a1500;border-left:2px solid #d29922;'
           +  'padding:8px 10px;border-radius:4px;margin:8px 0;font-size:11px">'
           +  '⚠ 这是客户端内部请求（'
           +  (it.internalKind || sm.internalKind || '未知') + '），'
           +  '不是真实用户任务。</div>';
    }

    // ① 系统提示词（被治理的部分）
    if(sm.systemBefore || sm.systemAfter){
      const sbU = sm.systemBeforeUnits || 0;
      const saU = sm.systemAfterUnits || 0;
      const mode = sm.systemMode || 'keep';
      const savedPct = sbU > 0 ? Math.round((1 - saU/sbU)*100) : 0;

      html += '<div style="margin-top:12px;font-size:12px;color:#58a6ff;'
           +  'font-weight:500">① 系统提示词'
           +  ' <span class="tag-mode">'+mode+'</span>'
           +  ' <span style="color:#6e7681;font-size:11px">'
           +  fmtNum(sbU)+' → '+fmtNum(saU)+' 单位'
           +  (savedPct ? '（省 '+savedPct+'%）' : '') + '</span></div>';

      html += '<div style="font-size:11px;color:#6e7681;margin:6px 0 2px">'
           +  '客户端原始提交：</div>';
      html += '<div class="prompt-box" style="max-height:140px;'
           +  'border-color:#f8514966">'
           +  (sm.systemBefore||'(无系统提示词)').replace(/</g,'&lt;')
           +  '</div>';

      html += '<div style="font-size:11px;color:#6e7681;margin:8px 0 2px">'
           +  '治理后提交：</div>';
      html += '<div class="prompt-box" style="max-height:140px;'
           +  'border-color:#3fb95066">'
           +  (sm.systemAfter||'(无系统提示词)').replace(/</g,'&lt;')
           +  '</div>';
    }

    // ② 用户提问（不被治理改动）
    if(sm.userQuestion){
      html += '<div style="margin-top:12px;font-size:12px;color:#3fb950;'
           +  'font-weight:500">② 用户提问'
           +  ' <span style="color:#6e7681;font-size:11px;font-weight:400">'
           +  '（原样保留，不做替换）</span></div>';
      html += '<div class="prompt-box" style="max-height:120px">'
           +  (sm.userQuestion+'').replace(/</g,'&lt;') + '</div>';
    } else if(sm.rawTask && !it.isInternal){
      html += '<div style="margin-top:12px;font-size:12px;color:#3fb950;'
           +  'font-weight:500">② 用户提问</div>';
      html += '<div class="prompt-box" style="max-height:120px">'
           +  (sm.rawTask+'').replace(/</g,'&lt;') + '</div>';
    }

    html += '</div></details>';
  });

  // 说明
  html += '<div class="hint" style="margin-top:12px">'
       +  (d.currency || '') + '<br>'
       +  '每次请求的明细记在 <code>~/.glassbox/proxy-events.jsonl</code>，'
       +  '可 <code>tail -f</code> 实时查看。</div>';

  html += '<button class="copy-btn" style="margin-top:10px" '
       +  'onclick="clearCost()">归档并清空成本记录</button>';

  box.innerHTML = html;
}

async function clearCost(){
  if(!confirm('将现有成本记录归档为 .old 并清空，继续？')) return;
  try{
    const r = await fetch('/admin/cost/clear',{method:'POST',
      headers:{'Content-Type':'application/json'}, body:'{}'});
    const d = await r.json();
    if(d.ok){ loadCost(); }
  }catch(e){ alert('清空失败: '+e.message); }
}

// ── 接入信息（baseURL / SK 复制）──
async function loadEndpoint(){
  try{
    const r = await fetch('/admin/endpoint');
    const d = await r.json();
    renderEndpoint(d);
  }catch(e){
    $('epCards').innerHTML =
      '<div class="hint" style="color:#f85149">读取接入信息失败: '
      + e.message + '</div>';
  }
}

function renderEndpoint(d){
  const box = $('epCards');
  let html = '';

  // 每个 baseURL 一张卡片
  (d.endpoints||[]).forEach((ep, i) => {
    const id = 'ep'+i;
    html += '<div class="ep-card">';
    html += '<div class="ep-label">'+ep.label+'</div>';
    html += '<div class="ep-row">'
         +  '<span class="ep-key">baseURL</span>'
         +  '<input id="'+id+'_url" readonly value="'+ep.baseUrl+'">'
         +  '<button class="copy-btn" onclick="copyField(&quot;'+id+'_url&quot;,this)">复制</button>'
         +  '</div>';
    html += '</div>';
  });

  // SK 与 model 合并一张卡
  const skVal = d.sk || '';
  const skDisplay = d.requireSk
    ? (skVal ? skVal : '（未设置，请在上方填写）')
    : '（未开启校验，可留空）';
  const skReadonly = (d.requireSk && skVal) ? '' : 'readonly';

  html += '<div class="ep-card">';
  html += '<div class="ep-label">密钥与模型</div>';
  html += '<div class="ep-row">'
       +  '<span class="ep-key">apiKey</span>'
       +  '<input id="ep_sk" readonly value="'+skDisplay+'">'
       +  '<button class="copy-btn"'
       +  (d.requireSk && skVal ? '' : ' disabled style="opacity:.4"')
       +  ' onclick="copyField(&quot;ep_sk&quot;,this)">复制</button>'
       +  '</div>';
  html += '<div class="ep-row">'
       +  '<span class="ep-key">model</span>'
       +  '<input id="ep_model" readonly value="'+d.alias+'">'
       +  '<button class="copy-btn" onclick="copyField(&quot;ep_model&quot;,this)">复制</button>'
       +  '</div>';
  html += '</div>';

  if(d.note){
    html += '<div class="hint" style="margin-top:8px">'+d.note+'</div>';
  }

  box.innerHTML = html;
}

function copyField(inputId, btn){
  const el = $(inputId);
  if(!el) return;
  const val = el.value || '';
  if(!val || val.indexOf('（') === 0) {
    btn.textContent = '无内容';
    setTimeout(()=>{ btn.textContent='复制'; }, 1200);
    return;
  }

  const done = () => {
    btn.textContent = '已复制';
    btn.classList.add('done');
    setTimeout(()=>{
      btn.textContent = '复制';
      btn.classList.remove('done');
    }, 1500);
  };

  // 优先用 clipboard API（需要 https 或 localhost）
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(val).then(done).catch(()=>{
      fallbackCopy(el, done);
    });
  } else {
    fallbackCopy(el, done);
  }
}

function fallbackCopy(el, done){
  el.removeAttribute('readonly');
  el.select();
  el.setSelectionRange(0, 99999);
  try{
    const ok = document.execCommand('copy');
    if(ok) done();
  }catch(e){ /* ignore */ }
  el.setAttribute('readonly','');
  window.getSelection().removeAllRanges();
}

// ── 环境安装 ──
async function loadEnv(){
  try{
    const r = await fetch('/admin/env');
    const d = await r.json();
    renderEnv(d);
  }catch(e){
    $('envStatus').textContent = '环境检查失败: ' + e.message;
  }
}

function renderEnv(d){
  const bar = $('envBar');
  const depsOk = d.depsOk;
  const modelOk = d.model && d.model.complete;

  bar.className = (depsOk && modelOk) ? 'ok' : 'warn';

  let html = '';
  // 依赖
  html += '<span class="badge ' + (depsOk?'badge-ok':'badge-no') + '">'
       + (depsOk ? '✓ 依赖就绪' : '✗ 依赖缺失') + '</span>';
  // 模型
  html += '<span class="badge ' + (modelOk?'badge-ok':'badge-no') + '">'
       + (modelOk ? '✓ 模型就绪' : '✗ 模型缺失') + '</span>';
  if(modelOk){
    const mb = (d.model.totalBytes/1048576).toFixed(0);
    html += '<span style="color:#6e7681">(' + mb + ' MB)</span>';
  }
  $('envStatus').innerHTML = html;

  // 按钮显隐
  $('btnInstall').style.display  = depsOk ? 'none' : 'inline-block';
  $('btnDownload').style.display = modelOk ? 'none' : 'inline-block';
  $('btnVerify').style.display   = (depsOk && modelOk) ? 'inline-block' : 'none';

  // 下载地址输入框（模型缺失时显示）
  $('envUrlBox').style.display = modelOk ? 'none' : 'block';
  if(!modelOk && d.defaultUrl && !$('envUrl').placeholder.includes('http')){
    $('envUrl').placeholder = '默认: ' + d.defaultUrl;
  }
}

async function envAction(action){
  const logs = $('envLogs');
  const prog = $('envProgress');
  const btns = ['btnInstall','btnDownload','btnVerify'];

  btns.forEach(id => { const b=$(id); if(b) b.disabled = true; });
  logs.style.display='block';
  logs.textContent='';
  prog.style.display='block';

  const labels = {install:'安装依赖中…', download:'下载模型中…', verify:'验证中…'};
  prog.textContent = labels[action] || '处理中…';

  const body = {action};
  if(action==='download'){
    const u = $('envUrl').value.trim();
    if(u) body.url = u;
  }

  try{
    const r = await fetch('/admin/env', {method:'POST',
      headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
    const d = await r.json();

    if(d.logs){
      logs.textContent = d.logs.join(String.fromCharCode(10));
      logs.scrollTop = logs.scrollHeight;
    }
    if(d.message){
      logs.textContent += (logs.textContent?String.fromCharCode(10):'') + d.message;
    }

    prog.textContent = d.ok ? '完成 ✓' : '未完成，请查看日志';
    prog.style.color = d.ok ? '#3fb950' : '#f85149';

    if(d.env) renderEnv(d.env);
  }catch(e){
    prog.textContent = '请求失败: ' + e.message;
    prog.style.color = '#f85149';
  }finally{
    btns.forEach(id => { const b=$(id); if(b) b.disabled = false; });
  }
}

function toggleScoringBackend(){
  var be = ($('s_backend') || {}).value || 'openai';
  var oBox = $('scoringOpenAIBox');
  var lBox = $('scoringLayaBox');
  var tip = $('s_backendTip');
  if(oBox) oBox.style.display = (be === 'openai') ? 'block' : 'none';
  if(lBox) lBox.style.display = (be === 'laya') ? 'block' : 'none';

  // 两个后端的阈值各自独立，切换时不做覆盖：
  //   面板填的 laya=30 会一直保持，切回 openai 仍用它自己的 80

  if(tip){
    if(be === 'openai'){
      tip.innerHTML = '调 OpenAI 兼容接口打分。<b>分片并发</b>（默认每片 25 个工具、'
        + '并发 6），实测比串行快 8 倍。精度最高，但小模型延迟波动大（7-76 秒/片）。';
    } else {
      tip.innerHTML = '调 <b>laya 决策模型</b>（fastapi /v1/systemone）打分。'
        + '<b>一次请求提交全部工具</b>（laya 最优用法，实测 47ms/个）。'
        + '速度快，但精度有限（48-75%），倾向高召回。';
    }
  }
}

async function checkLayaScoring(){
  var box = $('s_layaStatus');
  box.textContent = '检查中…';
  try{
    var r = await fetch('/admin/laya/probe');
    var d = await r.json();
    if(d.ready){
      var ms = d.decision ? d.decision.ms : 0;
      box.innerHTML = '<span style="color:#3fb950">\u2713 可用</span> '
        + '<span style="color:#6e7681">' + (d.configured || '') + '</span> '
        + '<span style="color:#6e7681">' + ms + 'ms</span>';
    } else {
      box.innerHTML = '<span style="color:#f85149">\u2717 不可用</span> '
        + '<span style="color:#6e7681">请先在 ③-b 配置 laya 服务地址</span>';
    }
  }catch(e){
    box.innerHTML = '<span style="color:#f85149">检查失败: ' + e.message + '</span>';
  }
}

function toggleLayaDeploy(){
  var el = $('layaDeploy');
  if(!el) return;
  el.style.display = (el.style.display === 'none') ? 'block' : 'none';
}

// ══ laya 部署命令生成 ══
function genLayaCmd(){
  var repo = ($('dp_repo').value || '').trim();
  var dir = ($('dp_dir').value || 'laya-cpu-docker').trim();
  var image = ($('dp_image').value || '').trim();
  var port = ($('dp_port').value || '58181').trim();
  var maxLoaded = ($('dp_maxloaded').value || '3').trim();
  var threads = ($('dp_threads').value || '8').trim();
  var mem = ($('dp_mem').value || '8g').trim();
  var mount = ($('dp_mount').value || '').trim();
  var models = ($('dp_models').value || 'english,multilingual,typed-decisions').trim();

  var L = [];
  L.push('# ═══ laya-cpu 自托管部署 ═══');
  L.push('');
  L.push('# 1. 克隆仓库');
  L.push('git clone ' + repo);
  L.push('cd ' + dir);
  L.push('');
  L.push('# 2. 写入环境配置（.env）');
  L.push('cat > .env <<EOF');
  L.push('LAYA_DEVICE=cpu');
  L.push('LAYA_MODELS=' + models);
  L.push('LAYA_PRELOAD=1');
  L.push('LAYA_AUTO_TASK=1');
  L.push('LAYA_MAX_LOADED=' + maxLoaded);
  L.push('LAYA_THREADS=' + threads);
  L.push('LAYAHOST=0.0.0.0');
  L.push('LAYA_PORT=8000');
  L.push('HF_HUB_OFFLINE=1');
  L.push('EOF');
  L.push('');
  L.push('# 3. 启动（端口 ' + port + '，内存上限 ' + mem + '）');
  var BS = String.fromCharCode(92);   // 反斜杠，避免多层转义
  if(mount){
    L.push('docker run -d --name laya-cpu ' + BS);
    L.push('  --restart unless-stopped ' + BS);
    L.push('  --memory ' + mem + ' ' + BS);
    L.push('  -p ' + port + ':8000 ' + BS);
    L.push('  -v ' + mount + ':/models:ro ' + BS);
    L.push('  --env-file .env ' + BS);
    L.push('  ' + image);
  } else {
    L.push('docker compose up -d');
    L.push('');
    L.push('# 若 compose 未配置端口/内存，改用：');
    L.push('# docker run -d --name laya-cpu --restart unless-stopped ' + BS);
    L.push('#   --memory ' + mem + ' -p ' + port + ':8000 ' + BS);
    L.push('#   --env-file .env ' + image);
  }
  L.push('');
  L.push('# 4. 等待加载（约 240 秒），然后验证');
  L.push('curl http://127.0.0.1:' + port + '/health');
  L.push('');
  L.push('# 5. 测试决策能力');
  var SQ = String.fromCharCode(39);   // 单引号
  L.push('curl -X POST http://127.0.0.1:' + port + '/v1/systemone ' + BS);
  L.push('  -H "Content-Type: application/json" ' + BS);
  L.push('  -H "Authorization: Bearer sk-test" ' + BS);
  L.push('  -d ' + SQ + '{"state":"default","questions":');
  L.push('       {"q1":{"type":"noul","instructions":"test"}}}' + SQ);
  L.push('');
  L.push('# 6. 在面板「服务地址」填：http://<本机IP>:' + port);
  L.push('#    然后点「探测服务状态」');

  $('layaCmdText').textContent = L.join(String.fromCharCode(10));
  $('layaCmd').style.display = 'block';
}

function copyLayaCmd(){
  var el = $('layaCmdText');
  if(!el || !el.textContent) { genLayaCmd(); el = $('layaCmdText'); }
  var txt = el.textContent || '';
  if(!txt) return;
  if(navigator.clipboard && navigator.clipboard.writeText){
    navigator.clipboard.writeText(txt).then(function(){
      var btn = event && event.target;
      if(btn){ var o = btn.textContent; btn.textContent = '已复制';
        setTimeout(function(){ btn.textContent = o; }, 1500); }
    }).catch(function(){
      var ta = document.createElement('textarea');
      ta.value = txt; document.body.appendChild(ta); ta.select();
      document.execCommand('copy'); document.body.removeChild(ta);
    });
  } else {
    var ta = document.createElement('textarea');
    ta.value = txt; document.body.appendChild(ta); ta.select();
    document.execCommand('copy'); document.body.removeChild(ta);
  }
}

async function saveLayaDeploy(){
  var cfg = {
    repo: $('dp_repo').value,
    dir: $('dp_dir').value,
    image: $('dp_image').value,
    port: $('dp_port').value,
    maxLoaded: $('dp_maxloaded').value,
    threads: $('dp_threads').value,
    memory: $('dp_mem').value,
    mount: $('dp_mount').value,
    models: $('dp_models').value
  };
  try{
    var r = await fetch('/admin/laya/deploy', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body: JSON.stringify(cfg)
    });
    var d = await r.json();
    if(d.ok){
      var st = $('lyStatus');
      st.innerHTML = '<div class="hint" style="color:#3fb950">'
        + '\u2713 部署参数已保存</div>';
    } else {
      alert('保存失败: ' + ((d.error && d.error.message) || ''));
    }
  }catch(e){ alert('保存失败: ' + e.message); }
}

async function loadPaths(){
  var box = $('pathsInfo');
  if(!box) return;
  try{
    var r = await fetch('/admin/paths');
    var d = await r.json();
    if(d.error){ box.textContent = '读取失败: ' + d.error.message; return; }
    var html = '';
    html += '<span class="k">数据目录</span><span class="v">'
         + (d.dataDir || '') + '</span>';
    if(d.dataInProject) html += ' <span class="ok">\u2713 项目内</span>';
    else html += ' <span class="warn">\u26a0 项目外</span>';
    html += '<br><span class="k">数据库</span><span class="v">'
         + (d.dbPath || '') + '</span>';
    if(d.dbExists){
      html += ' <span class="ok">' + (d.dbSizeMB || 0) + ' MB';
      if(d.records != null) html += ' \u00b7 ' + d.records + ' 条';
      html += '</span>';
    } else {
      html += ' <span class="warn">未创建</span>';
    }
    html += '<br><span class="k">向量模型</span><span class="v">'
         + (d.modelDir || '') + '</span>';
    if(d.modelReady){
      html += ' <span class="ok">\u2713 ' + (d.modelSizeMB || 0) + ' MB</span>';
    } else {
      html += ' <span class="warn">未安装</span>';
    }
    html += '<br><span class="k">项目根</span><span class="v">'
         + (d.projectDir || '') + '</span>';
    box.innerHTML = html;
  }catch(e){
    box.textContent = '读取失败: ' + e.message;
  }
}

async function loadDeps(){
  var box = $('depsInfo');
  if(!box) return;
  try{
    var r = await fetch('/admin/deps');
    var d = await r.json();
    if(d.error){ box.textContent = '检查失败: ' + d.error.message; return; }
    var html = '<span class="k">依赖</span>';
    if(d.allInProject){
      html += '<span class="ok">\u2713 全部在项目内（可复制目录迁移）</span>';
    } else if(d.allOk){
      html += '<span class="warn">\u26a0 有依赖在项目外，迁移会丢</span>';
    } else {
      html += '<span style="color:#f85149">\u2717 缺少: ' + d.missing.join(', ') + '</span>';
    }
    html += '<br><span class="k">包目录</span><span class="v">'
         + (d.pkgsDir || '') + '</span>';
    html += '<br><span class="k">Python</span>'
         + (d.pythonVersion || '') + ' \u00b7 ' + (d.python || '');
    html += '<br><span class="k">清单</span>';
    (d.deps || []).forEach(function(it){
      var tag = it.inProject ? '\u2713项目内'
              : (it.ok ? '\u26a0项目外' : '\u2717缺失');
      var col = it.inProject ? '#3fb950'
              : (it.ok ? '#d29922' : '#f85149');
      html += ' <span style="color:' + col + '">' + it.pip + '(' + tag + ')</span>';
    });
    box.innerHTML = html;
  }catch(e){
    box.textContent = '检查失败: ' + e.message;
  }
}

async function installDeps(){
  var box = $('depsInfo');
  if(!confirm('将把依赖安装到 .glassbox/pkgs（约 150MB，需数分钟）。\n'
    + '这样整个项目目录可以复制迁移。继续？')) return;
  box.innerHTML = '<span class="warn">安装中，请稍候（可能需几分钟）…</span>';
  try{
    var r = await fetch('/admin/deps/install', {method:'POST'});
    var d = await r.json();
    if(d.ok){
      box.innerHTML = '<span class="ok">\u2713 ' + (d.message || '安装完成')
        + '</span>';
      setTimeout(loadDeps, 800);
    } else {
      box.innerHTML = '<span style="color:#f85149">\u2717 '
        + (d.message || '安装失败') + '</span>';
    }
  }catch(e){
    box.innerHTML = '<span style="color:#f85149">安装失败: ' + e.message + '</span>';
  }
}

async function probeLaya(){
  var box = $('lyStatus');
  box.innerHTML = '<div class="hint">探测中…</div>';
  try{
    var r = await fetch('/admin/laya/probe');
    var d = await r.json();
    if(d.error){
      box.innerHTML = '<div class="hint" style="color:#f85149">'
        + (d.error.message || '探测失败') + '</div>';
      return;
    }
    var html = '<div style="font-size:12px;line-height:1.9">';
    (d.nodes || []).forEach(function(n){
      var cls = n.ok ? 'badge-ok' : 'badge-no';
      html += '<span class="badge ' + cls + '">'
           +  (n.ok ? '\u2713 \u53ef\u7528' : '\u2717 \u4e0d\u53ef\u7528')
           +  '</span> <code style="font-size:11px">' + n.url + '</code> '
           +  '<span style="color:#6e7681;font-size:11px">' + n.ms + 'ms</span>';
      if(n.ok && n.info){
        var loaded = (n.info.loaded || []).join(', ');
        if(loaded){
          html += '<span style="color:#484f58;font-size:10px;margin-left:6px">'
               +  loaded + '</span>';
        }
      }
      if(n.error){
        html += '<div style="color:#f0883e;font-size:11px">'
             +  String(n.error).replace(/</g,'&lt;') + '</div>';
      }
      html += '<br>';
    });
    if(d.decision){
      if(d.decision.ok){
        html += '<div style="color:#3fb950;margin-top:6px">'
             +  '\u2713 \u51b3\u7b56\u6d4b\u8bd5\u901a\u8fc7\uff0c'
             +  '\u5ef6\u8fdf ' + d.decision.ms + 'ms</div>';
      } else if(d.decision.error){
        html += '<div style="color:#f0883e;font-size:11px;margin-top:6px">'
             +  String(d.decision.error).replace(/</g,'&lt;') + '</div>';
      }
    }
    html += '</div>';
    box.innerHTML = html;
  }catch(e){
    box.innerHTML = '<div class="hint" style="color:#f85149">'
      + e.message + '</div>';
  }
}

function toggleEmb(){
  const p = $('e_provider').value;
  const needRemote = (p === 'remote' || p === 'auto');
  const box = $('embRemoteBox');
  if(box) box.style.display = needRemote ? 'block' : 'none';
  const dim = $('e_dim');
  if(dim) dim.disabled = (p === 'local');
}

async function probeEmb(){
  const box = $('embStatus');
  box.innerHTML = '<div class="hint">探测中…</div>';
  try{
    const r = await fetch('/admin/embedding/probe');
    const d = await r.json();
    let html = '';
    const okL = d.local && d.local.available;
    const okR = d.remote && d.remote.available;

    html += '<div style="font-size:12px;line-height:1.8">';
    html += '<span class="badge ' + (okL?'badge-ok':'badge-no') + '">'
         +  (okL?'✓ 本地可用':'✗ 本地不可用') + '</span>';
    if(d.local && d.local.modelDir)
      html += '<span style="color:#6e7681;font-size:11px;margin-left:6px">'
           +  d.local.modelDir + '</span>';
    html += '<br>';

    html += '<span class="badge ' + (okR?'badge-ok':'badge-no') + '">'
         +  (okR?'✓ 外部可用':'✗ 外部不可用') + '</span>';
    if(d.remote && d.remote.dim)
      html += '<span style="color:#6e7681;font-size:11px;margin-left:6px">'
           +  '维度 ' + d.remote.dim + '</span>';
    if(d.remote && d.remote.error)
      html += '<div style="color:#f0883e;font-size:11px;margin:4px 0 0 0">'
           +  d.remote.error.replace(/</g,'&lt;') + '</div>';
    html += '<br>';

    html += '<b>实际生效：' + (d.effective || 'none') + '</b>';
    if(d.error)
      html += '<div style="color:#f85149;font-size:11px">'
           +  d.error.replace(/</g,'&lt;') + '</div>';
    html += '</div>';
    box.innerHTML = html;
  }catch(e){
    box.innerHTML = '<div class="hint" style="color:#f85149">探测失败: '
      + e.message + '</div>';
  }
}

function toggleSys(){
  const m=$('g_sysmode').value;
  $('g_sysprompt').disabled = (m!=='replace');
  $('g_syskeep').disabled = (m!=='extract');
}
function toggleHmode(){
  const m=$('g_hmode').value;
  $('g_hkeep').disabled = (m==='full');
}
function genSk(){
  const chars='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789';
  let s='sk-gb-';
  const arr=new Uint8Array(32);
  crypto.getRandomValues(arr);
  for(const b of arr) s+=chars[b%chars.length];
  $('p_sk').value=s;
  $('msg').className='ok';
  $('msg').textContent='已生成密钥，记得点「保存配置」后复制到客户端 apiKey';
}
async function load(){
  const r = await fetch('/admin/config');
  const c = await r.json();
  const g = c.governance||{}, sc=c.scoring||{}, wk=c.working||{};

  const px = c.proxy||{};
  $('p_host').value = px.host||'127.0.0.1';
  $('p_port').value = px.port||8788;
  $('p_sk').value = px.sk||'';
  $('p_requiresk').value = px.requireSk?'1':'0';

  $('s_url').value=sc.url||''; $('s_sk').value=sc.sk||'';
  $('s_model').value=sc.model||'';
  $('s_chunk').value=sc.maxPerChunk||25;
  $('s_conc').value=sc.concurrency||6;
  $('s_thr').value=sc.threshold||80;

  $('w_url').value=wk.url||''; $('w_sk').value=wk.sk||'';
  $('w_model').value=wk.model||'';

  // 评分后端
  const sc0 = c.scoring || {};
  if($('s_backend')) $('s_backend').value = sc0.backend || 'openai';
  // 阈值按后端分别填入
  var tbb = sc0.thresholdByBackend || {};
  var be0 = sc0.backend || 'openai';
  if($('s_thr')){
    $('s_thr').value = (tbb.openai != null)
      ? tbb.openai : (be0 === 'openai' && sc0.threshold != null ? sc0.threshold : 80);
  }
  if($('s_thr2')){
    $('s_thr2').value = (tbb.laya != null)
      ? tbb.laya : (be0 === 'laya' && sc0.threshold != null ? sc0.threshold : 30);
  }
  toggleScoringBackend();

  const ly = (c.governance || {}).laya || {};
  if($('ly_url')) $('ly_url').value = ly.url || '';
  if($('ly_fallback')) $('ly_fallback').value = ly.fallbackUrl || '';
  if($('ly_sk')) $('ly_sk').value = ly.sk || '';
  if($('ly_timeout')) $('ly_timeout').value = ly.timeoutSec || 30;
  if($('ly_enabled')) $('ly_enabled').value = (ly.enabled === false) ? '0' : '1';
  // 部署参数
  const dp = ly.deploy || {};
  if($('dp_repo')) $('dp_repo').value = dp.repo || 'https://github.com/aspnmy/laya-cpu-docker.git';
  if($('dp_dir')) $('dp_dir').value = dp.dir || 'laya-cpu-docker';
  if($('dp_image')) $('dp_image').value = dp.image || 'ghcr.io/aspnmy/laya-cpu:0.4.31-165';
  if($('dp_port')) $('dp_port').value = dp.port || 58181;
  if($('dp_maxloaded')) $('dp_maxloaded').value = dp.maxLoaded || 3;
  if($('dp_threads')) $('dp_threads').value = dp.threads || 8;
  if($('dp_mem')) $('dp_mem').value = dp.memory || '8g';
  if($('dp_mount')) $('dp_mount').value = dp.mount || '';
  if($('dp_models')) $('dp_models').value = dp.models || 'english,multilingual,typed-decisions';

  const em = c.embedding || {};
  $('e_provider').value = em.provider || 'local';
  $('e_dim').value = em.dim || 1024;
  $('e_dir').value = em.modelDir || '';
  $('e_url').value = em.url || '';
  $('e_sk').value = em.sk || '';
  $('e_model').value = em.model || '';
  toggleEmb();

  $('g_sysmode').value=g.systemMode||'replace';
  $('g_sysprompt').value=g.systemPrompt||'';
  $('g_syskeep').value=(g.systemExtractKeep||[]).join(',');

  $('g_hmode').value=g.historyMode||'diff';
  $('g_hauto').value=(g.historyAutoSwitch!==false)?'1':'0';
  $('g_hthr').value=g.historyTokenThreshold||20000;
  $('g_hkeep').value=g.recentKeep||8;
  $('g_hbiz').value=JSON.stringify(g.historyModeByBiz||{});

  $('g_preset').value=g.preset||'all';
  $('g_tools').value=g.toolsMode||'summary';
  $('g_prompt').value=g.promptMode||'clean';
  $('g_ttl').value=g.cacheTtlSec||3600;
  $('g_henable').value=(g.historyEnabled!==false)?'1':'0';
  $('g_hmin').value=g.historyMinUnits||8000;
  $('g_dttl').value=g.ttlSec||604800;
  $('g_dmax').value=g.maxLifetimeSec||2592000;

  toggleSys(); toggleHmode();
  loadEnv();
  loadEndpoint();
  loadPaths();
  loadDeps();

  // 恢复上次访问的 tab（成本页才拉数据）
  let tab = 'settings';
  try{ tab = localStorage.getItem('glassbox-tab') || 'settings'; }catch(e){}
  switchTab(tab);
}
async function save(){
  let biz={};
  try{ biz=JSON.parse($('g_hbiz').value||'{}') }catch(e){
    $('msg').className='err'; $('msg').textContent='业务主题覆盖不是合法 JSON'; return;
  }
  const body={
    proxy:{host:$('p_host').value,port:+$('p_port').value,
      sk:$('p_sk').value,requireSk:$('p_requiresk').value==='1'},
    scoring:(function(){
      // 两个后端的阈值分别保存，切换后端时保留各自的值
      // 当前后端用面板填的值（面板填 30 就按 30 跑）
      var be = ($('s_backend')||{}).value || 'openai';
      var vO = ($('s_thr')||{}).value;
      var vL = ($('s_thr2')||{}).value;
      var num = function(v, d){
        var n = parseInt(v, 10);
        return isNaN(n) ? d : n;
      };
      var tO = num(vO, 80);
      var tL = num(vL, 30);
      return {
        backend: be,
        threshold: (be === 'laya') ? tL : tO,
        thresholdByBackend: {openai: tO, laya: tL},
        url: ($('s_url')||{}).value || '',
        sk: ($('s_sk')||{}).value || '',
        model: ($('s_model')||{}).value || '',
        maxPerChunk: num(($('s_chunk')||{}).value, 25),
        concurrency: num(($('s_conc')||{}).value, 6)
      };
    })(),
    working:{url:$('w_url').value,sk:$('w_sk').value,model:$('w_model').value},
    embedding:{provider:$('e_provider').value,dim:+$('e_dim').value,
      modelDir:$('e_dir').value,url:$('e_url').value,
      sk:$('e_sk').value,model:$('e_model').value},
    governance:{
      systemMode:$('g_sysmode').value,
      systemPrompt:$('g_sysprompt').value,
      systemExtractKeep:$('g_syskeep').value.split(',').map(s=>s.trim()).filter(Boolean),
      historyMode:$('g_hmode').value,
      historyAutoSwitch:$('g_hauto').value==='1',
      historyTokenThreshold:+$('g_hthr').value,
      recentKeep:+$('g_hkeep').value,
      historyModeByBiz:biz,
      laya:{enabled:(($('ly_enabled')||{}).value||'1')==='1',
            url:($('ly_url')||{}).value || '',
            fallbackUrl:($('ly_fallback')||{}).value || '',
            sk:($('ly_sk')||{}).value || '',
            timeoutSec:+((($('ly_timeout')||{}).value)||30),
            deploy:{repo:(($('dp_repo')||{}).value)||'',
                    dir:(($('dp_dir')||{}).value)||'',
                    image:(($('dp_image')||{}).value)||'',
                    port:+((($('dp_port')||{}).value)||58181),
                    maxLoaded:+((($('dp_maxloaded')||{}).value)||3),
                    threads:+((($('dp_threads')||{}).value)||8),
                    memory:(($('dp_mem')||{}).value)||'8g',
                    mount:(($('dp_mount')||{}).value)||'',
                    models:(($('dp_models')||{}).value)||''}},
      preset:$('g_preset').value,
      toolsMode:$('g_tools').value,
      promptMode:$('g_prompt').value,
      cacheTtlSec:+$('g_ttl').value,
      historyEnabled:$('g_henable').value==='1',
      historyMinUnits:+$('g_hmin').value,
      ttlSec:+$('g_dttl').value,
      maxLifetimeSec:+$('g_dmax').value
    }
  };
  const r=await fetch('/admin/config',{method:'POST',
    headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const d=await r.json();
  const m=$('msg');

  if(!d.ok){
    m.className='err';
    m.textContent='保存失败：'+JSON.stringify(d.error);
    return;
  }

  m.className='ok';
  m.textContent='配置已保存 → '+d.path;
  loadEndpoint();          // 刷新接入信息卡片

  // host/port 变更 → 提示重启
  if(d.needRestart){
    showRestartDialog(d.restartReason, body.proxy);
  }
}

// ── 重启确认框 ──
function showRestartDialog(reason, proxyCfg){
  const dlg=$('restartDlg');
  $('restartReason').textContent = reason || '配置变更需要重启才能生效';
  const host = proxyCfg.host==='0.0.0.0' ? location.hostname : proxyCfg.host;
  $('restartTarget').textContent = 'http://'+host+':'+proxyCfg.port+'/admin';
  dlg.style.display='flex';
}

function closeRestartDialog(){
  $('restartDlg').style.display='none';
}

async function doRestart(){
  const btn=$('restartBtn');
  btn.disabled=true;
  btn.textContent='重启中…';
  $('restartStatus').textContent='正在拉起新进程，请稍候…';

  try{
    const r=await fetch('/admin/restart',{method:'POST',
      headers:{'Content-Type':'application/json'},body:'{}'});
    const d=await r.json();
    if(d.ok){
      $('restartStatus').textContent=
        '重启指令已发出。3 秒后自动刷新…';
      const target=d.host==='0.0.0.0'
        ? 'http://'+location.hostname+':'+d.port+'/admin'
        : 'http://'+d.host+':'+d.port+'/admin';
      setTimeout(()=>{ location.href = target; }, 3000);
    } else {
      $('restartStatus').textContent='重启失败：'+(d.error||'未知');
      btn.disabled=false; btn.textContent='确认重启';
    }
  }catch(e){
    // 进程被杀导致连接中断，属于正常现象
    $('restartStatus').textContent='进程已退出，3 秒后自动刷新…';
    setTimeout(()=>{ location.reload(); }, 3000);
  }
}
load();
</script>

<!-- 重启确认弹窗 -->
<div id="restartDlg">
  <div id="restartBox">
    <h3>⚠ 需要重启代理</h3>
    <p>监听地址或端口已变更，端口绑定在启动时完成，<b>必须重启才能生效</b>。</p>
    <div id="restartReason"></div>
    <p>重启后配置面板地址将变为：<br>
      <code id="restartTarget"></code></p>
    <p style="font-size:12px;color:#6e7681">
      重启期间代理会短暂中断（约 2 秒）。正在进行的请求可能失败。</p>
    <div id="restartStatus"></div>
    <div class="restartBtns">
      <button class="btn-cancel" onclick="closeRestartDialog()">稍后手动重启</button>
      <button id="restartBtn" onclick="doRestart()">确认重启</button>
    </div>
  </div>
</div>

</body></html>'''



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

    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log('已停止')
        srv.server_close()


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
            sys.stderr.reconfigure(encoding='utf-8')
        except Exception:
            pass
    main()
