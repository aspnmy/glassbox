#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""治理代理配置管理。

配置文件：<DSH_HOME>/governance/proxy-config.json

三段配置：
  scoring    评分模型（工具关联打分，分片并行调用）
  working    工作模型（实际任务执行）
  embedding  向量模型（本地，自动检测，无需配置 URL/SK）
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import copy
import io
import json
import os
import re
import time

# 数据目录：优先 GLASSBOX_HOME，其次 ~/.glassbox
# 数据目录统一由 glassbox_paths 解析：
#   GLASSBOX_HOME 环境变量 > <项目>/data > ~/.glassbox
try:
    from core import paths as _GP
    GLASSBOX_HOME = _GP.data_dir()
except ImportError:
    GLASSBOX_HOME = os.environ.get(
        'GLASSBOX_HOME',
        os.path.join(os.path.expanduser('~'), '.glassbox'))
CONFIG_DIR = GLASSBOX_HOME
CONFIG_PATH = os.path.join(CONFIG_DIR, 'proxy-config.json')
# 可选的本地凭据文件（用于首次填充 SK，找不到也不影响）。
# 优先项目内 .glassbox/credentials.yaml，其次旧的 DSH 位置；
# 都找不到就完全跳过 —— 不影响独立使用。
def _cred_path():
    env = os.environ.get('GLASSBOX_CRED')
    if env:
        return env
    local = os.path.join(GLASSBOX_HOME, 'credentials.yaml')
    if os.path.exists(local):
        return local
    legacy = os.path.join(os.path.expanduser('~'), '.dsh', '.credentials.yaml')
    return legacy if os.path.exists(legacy) else ''


CRED_PATH = _cred_path()

DEFAULTS = {
    # ── 本代理自身（客户端接入鉴权）──
    'proxy': {
        # 客户端接入本代理时需携带的 SK；留空表示不校验（仅限本机 127.0.0.1 安全）
        'sk': '',
        # 是否启用校验；绑定 0.0.0.0 时必须开启
        'requireSk': False,
        # 监听地址（0.0.0.0 表示局域网可访问）
        'host': '127.0.0.1',
        'port': 8788,
        'alias': 'aspnmy/glassbox-20261114',
    },
    'scoring': {
        # 打分后端：
        #   openai  OpenAI 兼容接口（分片并发，准确但不稳定）
        #   laya    fastapi/laya 决策模型（一次全量，快但精度有限）
        'backend': 'openai',
        # ★ 记录评分与工具评分的后端要能分开配：
        #   · 工具评分：工具名多为英文标识符，只需粗粒度匹配，
        #     laya（0.6B 本地决策模型）够用，零成本零延迟
        #   · 记录评分：需要真正理解中文语义，
        #     laya 实测无区分度，必须用大模型
        # 留空 = 跟随上面的 backend（向后兼容）
        'recordsBackend': '',
        # ── 本地模型评分（VM 内 ONNX，零 API 成本）──
        # recordsBackend 设为 'local' 时生效。
        # 实测 Qwen3-Reranker-0.6B 区分度 8.0 分，
        # 远优于 bge-reranker-base（0.3 分）。
        'local': {
            # int4 量化：859MB（fp32 是 2383MB）。
            # 实测 6GB 内存下 fp32 峰值 2914MB / int4 峰值 1505MB，
            # 且 int4 区分度更高（GAP +6.21 vs +4.76）、更快
            # （1467ms vs 2400ms）。所以默认用 int4。
            'model': 'qwen3-rk-int4.onnx',
            'tokenizer': 'qwen3-reranker-0.6b-raw/tokenizer.json',
            'task': 'Given a query, retrieve relevant passages that '
                    'answer the query',
            'query': '',
            # 主题列表：Reranker 按「与哪个主题最匹配」打分。
            # 主题要短、具体；数量直接影响延迟（线性）。
            'topics': [
                '性能优化与超时问题的原因和解决方法',
                '架构设计决策与方案权衡的理由',
                '踩过的坑与错误根因分析',
            ],
            'maxLen': 1024,
            # 打分超时（秒）。单条约 2.4s（fp32 未量化），
            # 一批 30 条约 72s，留足余量。
            'timeoutSec': 1800,
        },
        # url/sk/model 默认全部留空 —— 模型名绝不能硬编码。
        # 不同用户的内网网关有不同模型，写死会导致：
        #   ① 用户环境没有该模型 → 每次评分都 500/超时
        #   ② 该模型下线后代码还在调它
        # 正确做法：面板「探测可用模型」拉 /v1/models，用户自己选。
        'url': '',
        'sk': '',
        'model': '',
        'maxPerChunk': 25,
        'concurrency': 6,
        'timeoutMs': 30000,
        'threshold': 80,
        # 各后端的预设阈值（切换后端时面板自动填入）
        #   openai 80：实测 27b 模型打分准确，80 分能有效筛选
        #   laya   30：实测 laya 倾向高召回，80 分会误删大量相关工具，
        #              30 分（保留"可能有用"档）实测更优
        'thresholdByBackend': {
            'openai': 80,
            'laya': 30,
        },
        'enabled': True,
    },
    'working': {
        # 同 scoring：模型名由用户在面板选择，不硬编码
        'url': '',
        'sk': '',
        'model': '',
        'timeoutMs': 600000,
    },
    'embedding': {
        # local  本机 ONNX（离线，需 596MB 模型）
        # remote 外部 OpenAI 兼容 API（无需本地模型）
        # auto   优先本地，本地不可用回退 remote
        'provider': 'local',
        'modelDir': '',          # 空 = 自动检测 <项目>/models/ 或 ~/.glassbox/models/
        'dim': 1024,
        'enabled': True,
        # ── 外部 API（provider=remote 或 auto 回退时使用）──
        'url': '',               # 如 http://10.168.3.123:31400/v1
        'sk': '',
        'model': '',             # 如 text-embedding-3-small
        'timeoutSec': 60,
        # 批处理大小。默认 1（串行）：
        # 实测 10.168.3.165:11888 等服务批处理会污染向量，
        # 同一句在批次内 vs 单条算出的向量 cos 仅 0.30-0.95。
        # 若服务确认支持批处理可调大提速。
        'batch': 1,
        'fallbackLocal': True,   # remote 失败时是否回退本地
    },
    'governance': {
        'preset': 'all',
        'toolsMode': 'summary',
        # ── 工具目录（可选，留空=不启用）──
        # 本局域网 llm-gw 承担 N+1 个 agent 的业务转发，每个 agent
        # 有自己的工具集。从网关拉「目录」（只有名字+摘要+参数名，
        # 无工具本体）就是「众人拾柴」：不同 agent 的工具互相可见，
        # 客户端按 schema 自己吸收注册成本地工具。
        #
        # 但这不是所有用户都有的能力 —— 单机用户没有这种网关。
        # 所以留空即不启用，ChatUI 只用自己内置的 7 个工具。
        'toolsetUrl': '',
        # toolset 名称：端点形态为 <url>/toolset/<name>/mcp
        # 已知值：image_compress_mcp（3 个图片处理工具）
        'toolsetName': '',
        'toolsetSk': '',
        # MCP 握手实测 37 秒（网关侧延迟：initialize 13.6s +
        # initialized 19s + tools/list 4.7s），默认缓存 12 小时，
        # 避免每次开会话都等这么久。
        'toolsetCacheSec': 43200,
        'toolsetEnabled': True,
        # 没有自己网关时用 GitHub 上的公共目录（本项目维护）
        # 留空 = 不启用任何目录，ChatUI 只用内置工具
        'toolsetFallbackUrl':
            'https://raw.githubusercontent.com/aspnmy/glassbox/'
            'main/catalog/tools.json',
        # 是否允许回退到公共目录（内网用户可关，只用内部网关）
        'toolsetAllowFallback': True,   # summary | off
        'promptMode': 'clean',    # clean | off
        # ── 系统提示词治理（关键：省 token + 保前缀缓存）──
        'systemMode': 'replace',      # replace | extract | keep
        'systemPrompt': '',           # replace 模式下使用的固定提示词
        'systemExtractKeep': [        # extract 模式下保留的关键词
            'approval', 'permission', 'sandbox', 'safety', 'security',
            '审批', '权限', '沙箱', '安全', '工具',
        ],
        'cacheTtlSec': 3600,
        # 工具数 ≤ 此值时跳过评分直接保留（1 个工具评分要 6.4 秒，无意义）
        'minScoreCount': 4,
        # 评分把工具全剔除时的兜底保留数
        'minKeepTools': 3,
        # 会话历史少于此条数时不注入 rag 工具（避免模型空转）
        'ragMinRecords': 3,
        # ── 运行模式 ──
        #   auto   按硬件能力自动选（推荐）
        #   native 全部本机跑（硬件不支持虚拟化时）
        #   vm     执行类任务交给虚拟机，推理与服务仍本机
        'runtimeMode': 'auto',
        # ── 权限模式 ──
        #   normal  工作区完全权限（默认）
        #           读写仅限工作区，禁删、禁装包、命令限工区内
        #   expert  全系统权限
        #           读写任意路径、可删、可装包、命令任意目录
        #           系统关键路径与高危命令仍拦截
        'permissionMode': 'normal',
        # ── 会话隔离 ──
        # 开启后，服务端按 SID 从 rag.db 找回历史补进请求。
        # 意义：只要 SID 相同，换设备/清缓存也能续上对话，
        #       而不只是"数据不串"。
        # 注意：客户端已带的历史优先，服务端只补它没有的。
        'historyInjectFromStore': True,
        'historyInjectMax': 20,
        # ── laya 决策模型（自托管 CPU，协议非 OpenAI）──
        'laya': {
            # 单节点部署：镜像内嵌模型，CPU 模式
            # 同机两节点实测无法互补（共用 CPU），故只用一个
            'enabled': True,
            'url': 'http://10.168.3.123:58181',
            'fallbackUrl': '',
            'sk': 'sk-test',
            'timeoutSec': 30,
        },
        'maxUserChars': 12000,
        'maxToolDesc': 180,
        'audit': True,
        # ── 历史量化（会话隔离 + TTL）──
        'historyEnabled': True,
        'recentKeep': 8,              # 保留最近 N 条原文
        'historyMinUnits': 8000,      # 历史总量低于此不量化
        # ── 缓存/治理模式 ──
        # full = 每轮全量发送历史原文（防幻觉，token 高）
        # diff = 基准索引 + 本轮增量（端侧推荐，token 低）
        'historyMode': 'diff',        # diff | full
        # 自动切换：按历史 token 估算决定模式（实测 20 轮约 7.5k，50 轮约 19k）
        'historyAutoSwitch': True,
        'historyTokenThreshold': 20000,   # 低于此用 full（保正确率），超过用 diff
        # 按业务主题的模式覆盖（未命中则用 historyMode）
        'historyModeByBiz': {},       # {"coding":"full","reverse":"diff"}
        # ── 本组件核心工具（rag_search / rag_ask / rag_get / rag_store / rag_stats）──
        'coreToolsEnabled': True,
        'ttlSec': 604800,             # 空闲 7 天过期
        'maxLifetimeSec': 2592000,    # 绝对寿命 30 天
    },
}


def _deep_merge(base, over):
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def read_local_sk():
    """从 DSH 凭据文件读 ASPNMY_API_KEY，作为默认 SK。"""
    try:
        txt = io.open(CRED_PATH, encoding='utf-8-sig').read()
        m = re.search(r'^\s+ASPNMY_API_KEY\s*:\s*(\S+)\s*$', txt, re.M)
        if m:
            return m.group(1)
    except OSError:
        pass
    return ''


def load():
    """加载配置；不存在则创建默认配置。"""
    cfg = copy.deepcopy(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        try:
            with io.open(CONFIG_PATH, encoding='utf-8') as fh:
                cfg = _deep_merge(cfg, json.load(fh))
        except (OSError, json.JSONDecodeError):
            pass
    else:
        # 首次：用本地凭据填充 SK
        sk = read_local_sk()
        if sk:
            cfg['scoring']['sk'] = sk
            cfg['working']['sk'] = sk
        save(cfg)
    return cfg


def save(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + '.tmp'
    with io.open(tmp, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump(cfg, fh, ensure_ascii=False, indent=2)
        fh.write('\n')
    os.replace(tmp, CONFIG_PATH)
    return CONFIG_PATH


def mask_sk(sk):
    """打码显示 SK。"""
    if not sk:
        return '(未设置)'
    if len(sk) <= 10:
        return sk[:3] + '***'
    return sk[:6] + '***' + sk[-4:]


def detect_embedding_dir():
    """自动检测本机向量模型目录。"""
    # 统一由 glassbox_paths 解析：项目内 .glassbox/models 优先
    try:
        from core import paths as GP
        p = GP.model_dir()
        need = os.path.join(p, 'onnx', 'model_quantized.onnx')
        if os.path.exists(need):
            return p
        # 量化版不存在时，检查是否有其他 onnx
        onnx_dir = os.path.join(p, 'onnx')
        if os.path.isdir(onnx_dir) and any(
                f.endswith('.onnx') for f in os.listdir(onnx_dir)):
            return p
    except Exception:
        pass
    return ''


def validate(cfg):
    """校验配置，返回 (ok, 问题列表)。"""
    problems = []
    sc = cfg.get('scoring') or {}
    wk = cfg.get('working') or {}

    # ── 评分模型校验（按后端分别要求）──
    # backend=laya 时不需要 scoring.url / scoring.model：
    # 它用的是 governance.laya.url，模型是网关侧固定的决策模型。
    # 之前这里写死要求 url+model，导致用户选 laya 后
    # 保存配置永远失败（scoring.url 必须以 http 开头）。
    _sbe = str(sc.get('backend') or 'openai').lower()
    # 记录评分后端：留空时**不跟随** laya ——
    # laya 只适合工具评分。留空等价于用 openai（同一套 scoring.url/model）。
    _rbe = str(sc.get('recordsBackend') or '').lower()
    if not _rbe:
        _rbe = 'openai' if _sbe == 'laya' else _sbe
    _lay = (cfg.get('governance') or {}).get('laya') or {}

    # 工具评分后端：laya 需要 laya.url，openai 需要 scoring.url+model
    if _sbe == 'laya':
        if not str(_lay.get('url') or '').startswith('http'):
            problems.append(
                '工具评分后端为 laya 时，governance.laya.url 必须填 http 地址')
    else:
        if not str(sc.get('url') or '').startswith('http'):
            problems.append('scoring.url 必须以 http 开头')
        if not sc.get('model'):
            problems.append('scoring.model 不能为空')

    # 记录评分后端：laya 不支持，openai 需要 url+model
    if _rbe == 'laya':
        problems.append(
            'RAG 记录评分不能用 laya（实测对中文无语义区分度），'
            '请把「记录评分后端」改为 openai 或跟随工具评分后端')
    elif _rbe == 'local':
        # 本地 ONNX 模型：不依赖 scoring.url/model
        pass
    elif _rbe == 'openai':
        # 记录评分用 openai 端点时需要 url + model
        if not str(sc.get('url') or '').startswith('http'):
            problems.append(
                '记录评分需要大模型：scoring.url 必须以 http 开头'
                '（工具评分用 laya 时，这一项仍要填，供记录评分使用）')
        if not sc.get('model'):
            problems.append(
                '记录评分需要大模型：scoring.model 不能为空'
                '（工具评分用 laya 时，这一项仍要填，供记录评分使用）')

    # ── 工作模型校验 ──
    if not str(wk.get('url') or '').startswith('http'):
        problems.append('working.url 必须以 http 开头')
    if not wk.get('model'):
        problems.append('working.model 不能为空')

    try:
        c = int(sc.get('concurrency') or 6)
        if c < 1 or c > 32:
            problems.append('scoring.concurrency 应在 1-32')
    except (TypeError, ValueError):
        problems.append('scoring.concurrency 必须是数字')

    try:
        n = int(sc.get('maxPerChunk') or 25)
        if n < 5 or n > 100:
            problems.append('scoring.maxPerChunk 应在 5-100')
    except (TypeError, ValueError):
        problems.append('scoring.maxPerChunk 必须是数字')

    # 代理自身鉴权校验
    px = cfg.get('proxy') or {}
    host = str(px.get('host') or '127.0.0.1')
    if host not in ('127.0.0.1', 'localhost', '::1'):
        # 绑定非本机地址时必须设 SK
        if not px.get('sk'):
            problems.append(
                f'绑定 {host} 时 proxy.sk 必须设置（局域网暴露需鉴权）')
        if not px.get('requireSk'):
            problems.append(
                f'绑定 {host} 时 proxy.requireSk 必须为 true')

    return (len(problems) == 0, problems)


if __name__ == '__main__':
    import sys
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    c = load()
    ok, probs = validate(c)
    print('配置文件:', CONFIG_PATH)
    print('校验:', 'OK' if ok else '有问题')
    for p in probs:
        print('  -', p)
    print()
    print('评分模型  :', c['scoring']['model'], '@', c['scoring']['url'])
    print('评分 SK   :', mask_sk(c['scoring']['sk']))
    print('分片/并发 :', c['scoring']['maxPerChunk'], '/', c['scoring']['concurrency'])
    print('工作模型  :', c['working']['model'], '@', c['working']['url'])
    print('工作 SK   :', mask_sk(c['working']['sk']))
    print('向量模型  :', detect_embedding_dir() or '(未检测到)')
    print('治理场景  :', c['governance']['preset'])
    print('阈值      :', c['scoring']['threshold'])
