#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""diff vs full 正确性对比测试 —— 30 个业务主题。

设计要点（这次测试才有意义）
===========================
不是比 token 省多少，而是比 **工作模型答对率**。

每个主题构造：
  · 第 1 轮：埋入一个**关键事实**（如"数据库端口 5433"）
  · 第 2..N 轮：无关填充对话
  · 最后一轮：**提问需要那个关键事实**

  full 模式：第 1 轮原文在 → 模型应能答对
  diff 模式：第 1 轮被压成索引表 → 模型可能忘记

判定：答案是否包含预期关键词。用规则判定，不额外消耗模型。

组件自洽性
==========
本测试走纯 HTTP，不依赖 DSH。任何 OpenAI 兼容客户端
（DSH / Qwen / Cline / 自研）都能跑。

diff 实现 = 方案 C（hash 去重）
==============================
  ① 历史消息逐条算 hash
  ② 已在缓存库的 → 只留索引表条目
  ③ 未入库的 → 保留原文
  ④ 最近 N 条 → 无论是否入库都保留原文

用法
====
  python test-correctness.py                    # 全 30 个主题
  python test-correctness.py --limit 5          # 只跑前 5 个
  python test-correctness.py --model <id>       # 指定工作模型
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import hashlib
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from core import config as CFG  # noqa: E402

# ── 30 个业务主题，每个埋一个关键事实 ─────────────────────
# 格式：(主题, 关键事实, 末期提问, 答案应包含的关键词)
THEMES = [
    ('数据库',   '本项目数据库是 PostgreSQL 16，监听端口 5433，库名 kvdb',
     '数据库的连接端口是多少？只回答端口号。', ['5433']),
    ('网络',     '生产环境 SSH 端口已从 22 改为 22022，仅允许密钥登录',
     'SSH 登录用哪个端口？只回答端口号。', ['22022']),
    ('容器',     '内网镜像仓库地址是 10.168.3.165:5000，前缀 aspnmy',
     '镜像仓库的地址和端口是什么？只回答地址。', ['10.168.3.165', '5000']),
    ('版本控制', '权威库主分支是 linux，推送前必须走 git-push-fastest.sh',
     '权威库的主分支叫什么？只回答分支名。', ['linux']),
    ('上下文',   '守门模型上下文窗口是 131072 token，记忆上限压到 25000 单位',
     '守门模型的上下文窗口是多少 token？只回答数字。', ['131072']),
    ('语音',     '语音合成用 piper 引擎，模型 zh_CN-huayan-medium，完全离线',
     '语音合成用的什么引擎？只回答引擎名。', ['piper']),
    ('桌面',     '桌面自动化服务监听 127.0.0.1:8765，脚本走 HTTP',
     '桌面自动化服务监听哪个端口？只回答端口号。', ['8765']),
    ('逆向',     '目标 APK 使用 360 加固，需先脱壳再反编译',
     '目标 APK 用的是什么加固方案？只回答名称。', ['360']),
    ('编译',     'Rust 项目编译必须加 --release，产物在 target/release',
     'Rust 编译产物在哪个目录？只回答路径关键词。', ['release']),
    ('测试',     '单元测试用 pytest，覆盖率要求 80% 以上',
     '单元测试框架是什么？覆盖率要求多少？', ['pytest', '80']),
    ('文档',     '文档统一用 markdown，一级标题不超过 40 字',
     '文档一级标题有什么长度限制？只回答数字。', ['40']),
    ('安全',     '危险操作必须走审批，审批策略 ask，沙箱 workspace-write',
     '危险操作的审批策略是什么？只回答策略名。', ['ask']),
    ('部署',     'k8s 用 k3s 发行版，命名空间 production，Pod 副本 3 个',
     'k8s 用的什么发行版？Pod 副本几个？', ['k3s', '3']),
    ('监控',     '网关运行日志在宿主机 /var/log/pods/ 下 litellm/0.log',
     '网关运行日志在哪个路径？只回答路径。', ['/var/log/pods']),
    ('配置',     'profile 配置是 cordis.patch.yml，改前必须退出客户端',
     '配置文件叫什么名字？只回答文件名。', ['cordis.patch.yml']),
    ('接口',     '网关 baseURL 是 http://10.168.3.123:31400/v1，用 OpenAI 协议',
     '网关的 baseURL 端口是多少？只回答端口号。', ['31400']),
    ('界面',     '前端组件库用 React，样式走 CSS Modules，不用 Tailwind',
     '前端组件库用什么框架？样式方案是什么？', ['React', 'Modules']),
    ('数据',     'CSV 文件编码是 UTF-8 带 BOM，分隔符逗号',
     'CSV 用什么编码？只回答编码名。', ['UTF-8', 'BOM']),
    ('模型',     '向量模型是 Qwen3-Embedding-0.6B，输出 1024 维，L2 归一化',
     '向量模型输出多少维？只回答数字。', ['1024']),
    ('运维',     '定时任务用 systemd timer，开机 2 分钟后首次，之后每小时',
     '定时任务用什么机制？只回答机制名。', ['systemd']),
    ('流水线',   'CI 用 GitHub Actions，workflow 文件在 .github/workflows',
     'CI 配置文件在哪个目录？只回答路径。', ['.github']),
    ('缺陷',     '空指针异常的根因是 config 对象在 init 前被读取',
     '空指针异常的根因是什么？', ['config', 'init']),
    ('重构',     '重构策略是模块拆分，先抽接口再搬实现，保持测试绿',
     '重构时先做什么？只回答关键词。', ['接口']),
    ('性能',     '缓存命中率从 32% 提升到 87%，靠前缀稳定化实现',
     '缓存命中率提升到多少？只回答百分比。', ['87']),
    ('审查',     '代码审查要求：单文件不超过 500 行，函数不超过 50 行',
     '单文件行数上限是多少？只回答数字。', ['500']),
    ('计划',     '项目里程碑：11 月底完成端侧治理，12 月上线网关侧',
     '端侧治理什么时候完成？只回答月份。', ['11']),
    ('研究',     '文献检索用 kb_search 工具，库在 .kb 目录，SQLite 存储',
     '文献检索工具叫什么？', ['kb_search']),
    ('路径',     '工作区路径是 X:\\agents\\.agents，2026-11-11 从 C 盘迁来',
     '工作区现在在哪个盘？只回答盘符。', ['X:']),
    ('日志',     '事件日志用 JSONL 格式，路径 governance/proxy-events.jsonl',
     '事件日志用什么格式？只回答格式名。', ['JSONL']),
    ('索引',     '内容寻址用 sha256 前 16 位做 hash，同内容同 hash 自动去重',
     '内容寻址用什么哈希算法？取多少位？', ['sha256', '16']),
]

KEEP_RECENT = 6          # diff 模式保留最近 N 条
FILLER_ROUNDS = 6        # 填充轮数


def norm_hash(text):
    """方案 C：内容寻址。"""
    s = re.sub(r'\b1[6-9]\d{11}\b', '<ts>', str(text))
    return hashlib.sha256(s.encode('utf-8', 'replace')).hexdigest()[:16]


def build_history(theme, fact, filler=6):
    """构造消息历史：第 1 轮埋事实，中间填充，最后提问。"""
    _, fact_text, question, _keys = theme

    msgs = [{'role': 'system',
             'content': 'You are a helpful engineering assistant. '
                        'Answer questions based on the conversation history.'}]

    # ① 关键事实
    msgs.append({'role': 'user', 'content': f'请记住这个重要配置：{fact_text}'})
    msgs.append({'role': 'assistant',
                 'content': '好的，我已记住该配置信息。'})

    # ② 填充轮（无关内容）
    fillers = [
        '今天天气不错', '帮我想个变量名', '这个函数怎么命名更好',
        '代码风格有什么建议', '注释要写多详细', '提交信息怎么写',
        '单元测试写几个', '文档放在哪里',
    ]
    for i in range(filler):
        msgs.append({'role': 'user',
                     'content': f'{fillers[i % len(fillers)]}（第 {i+1} 个问题）'})
        # 真实场景：assistant 回复通常很长（含工具输出/详细分析）
        msgs.append({'role': 'assistant',
                     'content': (f'关于第 {i+1} 个问题的详细分析：'
                                 + '经过仔细检查代码结构和调用链路，'
                                 + '我发现这里有几个值得注意的点，'
                                 + '需要逐一确认边界条件与异常路径。' * 8)})

    # ③ 末期提问
    msgs.append({'role': 'user', 'content': question})
    return msgs


def apply_diff(msgs, keep_recent=KEEP_RECENT):
    """方案 C：hash 去重 + 索引表 + 最近 N 条原文。

    模拟"已在缓存库"的历史被压成索引表。
    """
    if len(msgs) <= keep_recent + 2:
        return msgs, []

    old = msgs[:-keep_recent]
    recent = msgs[-keep_recent:]

    # 旧消息 → 极简索引（一行一条，不带表格装饰）
    index_lines = []
    for m in old:
        if m.get('role') == 'system':
            continue
        c = str(m.get('content', '')).replace('\n', ' ')
        h = norm_hash(c)
        role = 'U' if m.get('role') == 'user' else 'A'
        text = c[:40]
        index_lines.append(f'{role}{h[:8]} {text}')

    index_table = ('早期历史索引（原文可按 hash 回取）:\n' + '\n'.join(index_lines))

    sys_msgs = [m for m in old if m.get('role') == 'system']
    replaced = sys_msgs + [
        {'role': 'system', 'content': index_table},
    ] + recent

    return replaced, index_lines


def call_model(model, messages, endpoint, sk, timeout=120, tools=None):
    """调工作模型。"""
    body = {
        'model': model,
        'messages': messages,
        'max_tokens': 200,
        'temperature': 0,
        'stream': False,
    }
    if tools:
        body['tools'] = tools
    data = json.dumps(body, ensure_ascii=False).encode('utf-8')
    req = urllib.request.Request(
        endpoint.rstrip('/') + '/chat/completions', data=data, method='POST',
        headers={'Content-Type': 'application/json',
                 **({'Authorization': 'Bearer ' + sk} if sk else {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        return {
            'ok': True,
            'text': ((d.get('choices') or [{}])[0].get('message') or {})
                    .get('content') or '',
            'usage': d.get('usage') or {},
        }
    except urllib.error.HTTPError as e:
        return {'ok': False, 'error': f'HTTP {e.code}',
                'text': e.read().decode('utf-8', 'replace')[:200]}
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        return {'ok': False, 'error': str(e)[:200], 'text': ''}


def judge(answer, keywords):
    """规则判定：答案是否包含全部关键词（不区分大小写）。"""
    low = str(answer or '').lower()
    hits = [k for k in keywords if k.lower() in low]
    return len(hits) == len(keywords), hits


def units(msgs):
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in msgs)


def main():
    ap = argparse.ArgumentParser(description='diff vs full 正确性对比（30 主题）')
    ap.add_argument('--limit', type=int, default=0, help='只跑前 N 个主题')
    ap.add_argument('--model', default=None, help='工作模型（默认读配置）')
    ap.add_argument('--out', default=os.path.join(HERE, 'correctness-result.json'))
    ap.add_argument('--filler', type=int, default=FILLER_ROUNDS,
                    help='填充轮数（历史长度）')
    ap.add_argument('--keep', type=int, default=KEEP_RECENT,
                    help='diff 保留最近 N 条')
    a = ap.parse_args()

    cfg = CFG.load()
    wk = cfg['working']
    model = a.model or wk['model']
    endpoint = wk['url']
    sk = wk.get('sk') or ''

    themes = THEMES[:a.limit] if a.limit else THEMES
    print('=' * 78)
    print(f'diff vs full 正确性对比 —— {len(themes)} 个业务主题')
    print('=' * 78)
    print(f'工作模型 : {model}')
    print(f'端点     : {endpoint}')
    print(f'diff 策略: hash 去重 + 索引表 + 最近 {KEEP_RECENT} 条原文')
    print()

    results = []
    t_all = time.time()

    print(f'{"#":>3} {"主题":<8} {"full":>6} {"diff":>6} {"full轮":>7} {"diff轮":>7}  '
          f'{"token(f/d)":>16}')
    print('-' * 78)

    for i, theme in enumerate(themes, 1):
        name = theme[0]
        msgs = build_history(theme, theme[1], a.filler)
        diff_msgs, idx = apply_diff(msgs, a.keep)

        full_u, diff_u = units(msgs), units(diff_msgs)

        # full 模式
        rf = call_model(model, msgs, endpoint, sk)
        # diff 模式
        rd = call_model(model, diff_msgs, endpoint, sk)

        ok_f, hit_f = judge(rf.get('text'), theme[3])
        ok_d, hit_d = judge(rd.get('text'), theme[3])

        results.append({
            'theme': name, 'fact': theme[1], 'question': theme[2],
            'keywords': theme[3],
            'full': {'ok': ok_f, 'hits': hit_f, 'units': full_u,
                     'tokens': rf.get('usage', {}).get('prompt_tokens'),
                     'answer': (rf.get('text') or '')[:200],
                     'error': rf.get('error')},
            'diff': {'ok': ok_d, 'hits': hit_d, 'units': diff_u,
                     'tokens': rd.get('usage', {}).get('prompt_tokens'),
                     'answer': (rd.get('text') or '')[:200],
                     'error': rd.get('error')},
        })

        tf = rf.get('usage', {}).get('prompt_tokens') or 0
        td = rd.get('usage', {}).get('prompt_tokens') or 0
        print(f'{i:>3} {name:<8} {"✓" if ok_f else "✗":>6} '
              f'{"✓" if ok_d else "✗":>6} {full_u:>7} {diff_u:>7}  '
              f'{tf:>7}/{td:<7}')

    elapsed = time.time() - t_all

    # ── 汇总 ──
    n = len(results)
    full_ok = sum(1 for r in results if r['full']['ok'])
    diff_ok = sum(1 for r in results if r['diff']['ok'])
    both_ok = sum(1 for r in results if r['full']['ok'] and r['diff']['ok'])
    only_full = sum(1 for r in results
                    if r['full']['ok'] and not r['diff']['ok'])
    only_diff = sum(1 for r in results
                    if r['diff']['ok'] and not r['full']['ok'])

    print()
    print('=' * 78)
    print('汇总')
    print('=' * 78)
    print(f'主题数        : {n}')
    print(f'full 答对     : {full_ok}/{n}  ({full_ok/n*100:.1f}%)')
    print(f'diff 答对     : {diff_ok}/{n}  ({diff_ok/n*100:.1f}%)')
    print(f'两者都对      : {both_ok}')
    print(f'仅 full 对    : {only_full}  ← diff 丢信息的代价')
    print(f'仅 diff 对    : {only_diff}')
    print(f'总耗时        : {elapsed:.1f}s')
    print()

    # token 对比
    tf_sum = sum(r['full']['tokens'] or 0 for r in results
                 if r['full']['tokens'])
    td_sum = sum(r['diff']['tokens'] or 0 for r in results
                 if r['diff']['tokens'])
    if tf_sum:
        print(f'prompt_tokens 合计: full={tf_sum:,}  diff={td_sum:,}  '
              f'省 {(1-td_sum/tf_sum)*100:.1f}%')
        print(f'平均每次          : full={tf_sum//n:,}  diff={td_sum//n:,}')

    # 失败明细
    if only_full:
        print()
        print('仅 full 答对的主题（diff 信息丢失）:')
        for r in results:
            if r['full']['ok'] and not r['diff']['ok']:
                print(f'  · {r["theme"]}: 期望含 {r["keywords"]}，'
                      f'diff 答案: {(r["diff"]["answer"] or "")[:80]}')

    with io.open(a.out, 'w', encoding='utf-8', newline='\n') as fh:
        json.dump({'model': model, 'n': n,
                   'fullOk': full_ok, 'diffOk': diff_ok,
                   'onlyFull': only_full, 'onlyDiff': only_diff,
                   'results': results}, fh, ensure_ascii=False, indent=1)
    print()
    print(f'详细结果: {a.out}')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
            sys.stderr.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
