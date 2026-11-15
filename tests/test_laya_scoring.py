#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""验证 laya score 类型给工具打分的准确性。

为什么用 score 而不是 noul
==========================
  noul   二分类，只能判断"相关/不相关"，无法分级
  score  多级打分，最接近 0-100 的连续评分

  levels = ['完全无关','边缘相关','可能有用','直接需要']
  返回 index 0-3，映射到 0/40/70/95

批量优势
========
  laya 支持一次请求多个 question，实测 28ms/问（vs 单发 186ms/问）
  35 个工具一次请求约 1 秒，远快于 27b 模型的 7-76 秒
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import json
import sys
import time
import urllib.error
import urllib.request

LAYA = 'http://10.168.3.123:58181'
SK = 'sk-test'

LEVELS = ['完全无关', '边缘相关', '可能有用', '直接需要']
MAP = {0: 0, 1: 40, 2: 70, 3: 95}

# 模拟真实工具集（本机的 305 个工具里挑有代表性的）
TOOLS = [
    ('mcp__rea__analyze_function', '逆向分析：构建函数档案，返回伪代码与汇编'),
    ('mcp__rea__open_binary', '逆向分析：打开本地可执行文件作为分析目标'),
    ('mcp__rea__search_bytes', '逆向分析：在内存中搜索字节模式'),
    ('pwsh', '执行 PowerShell 命令，用于构建、测试、文件操作'),
    ('read', '读取 UTF-8 文本文件并返回行号内容'),
    ('write', '创建或完全替换一个 UTF-8 文本文件'),
    ('edit', '在文本文件中替换指定字符串'),
    ('glob', '按路径模式查找文件'),
    ('grep', '按正则表达式搜索文件内容'),
    ('desktop_click', '在窗口内点击鼠标'),
    ('desktop_capture', '截取窗口图片'),
    ('web_search', '联网搜索当前信息'),
    ('web_fetch', '抓取网页内容并解码为文本'),
    ('mcp__voice__speak', '把文字用语音说出来'),
    ('mcp__voice__listen', '从麦克风录音并离线识别'),
    ('kb_rag', '在本机知识库中检索证据并作答'),
    ('kb_ingest', '把本地文档导入知识库并建索引'),
    ('kb_search', '在知识库中做混合检索'),
    ('image_gen', '根据文字描述生成图片'),
    ('sql_query', '对数据库执行 SQL 查询'),
    ('git_commit', '提交代码变更到 Git 仓库'),
    ('docker_build', '构建 Docker 镜像'),
    ('k8s_deploy', '部署工作负载到 Kubernetes'),
    ('task_create', '创建后台任务'),
    ('schedule_create', '创建定时任务'),
]

# 测试任务 + 期望相关的工具
TASKS = [
    ('帮我逆向分析这个 APK，找出它的加密逻辑',
     ['mcp__rea__analyze_function', 'mcp__rea__open_binary', 'mcp__rea__search_bytes'],
     ['mcp__voice__speak', 'image_gen', 'k8s_deploy']),
    ('把这个 Rust 项目编译一下然后跑测试',
     ['pwsh'],
     ['mcp__rea__analyze_function', 'mcp__voice__listen', 'k8s_deploy']),
    ('查一下本机知识库里关于 token 治理的记录',
     ['kb_search', 'kb_rag'],
     ['mcp__rea__open_binary', 'desktop_click', 'image_gen']),
    ('把这段回答朗读出来给我听',
     ['mcp__voice__speak'],
     ['mcp__rea__analyze_function', 'sql_query', 'docker_build']),
    ('读取 config.py 看看端口配置',
     ['read', 'grep', 'glob'],
     ['mcp__voice__listen', 'k8s_deploy', 'image_gen']),
]


def post(payload, timeout=120):
    req = urllib.request.Request(
        LAYA + '/v1/systemone',
        data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
        headers={'Content-Type': 'application/json',
                 'Authorization': 'Bearer ' + SK},
        method='POST')
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return time.time() - t0, json.loads(r.read().decode('utf-8', 'replace'))


def score_all(task, tools, one_by_one=False):
    """给全部工具打分。返回 {name: score}。"""
    qs = {}
    for i, (name, desc) in enumerate(tools):
        qs[f't{i}'] = {
            'type': 'score',
            'instructions': (
                f'用户任务：{task}\n\n'
                f'工具 {name}：{desc}\n\n'
                f'这个工具对完成该任务有多大用处？'),
            'criteria': LEVELS,
        }

    out = {}
    if one_by_one:
        for i, (name, _d) in enumerate(tools):
            el, d = post({'state': 'default',
                          'questions': {f't{i}': qs[f't{i}']}})
            ans = (d.get('answers') or {}).get(f't{i}') or {}
            out[name] = MAP.get(int(ans.get('score') or 0), 0)
        return out

    el, d = post({'state': 'default', 'questions': qs})
    answers = d.get('answers') or {}
    for i, (name, _d) in enumerate(tools):
        ans = answers.get(f't{i}') or {}
        out[name] = MAP.get(int(ans.get('score') or 0), 0)
    return out


def main():
    print('=' * 76)
    print('laya score 给工具打分 —— 准确性验证')
    print('=' * 76)
    print(f'工具数 {len(TOOLS)}  等级 {LEVELS}  映射 {MAP}')
    print()

    # 预热
    try:
        post({'state': 'default',
              'questions': {'q1': {'type': 'noul', 'instructions': '预热'}}})
    except Exception as e:
        print(f'✗ 连接失败: {e}')
        return 1

    total_ok = 0
    total_rel = 0
    total_unrel = 0
    all_times = []

    for task, should_high, should_low in TASKS:
        print(f'任务: {task}')
        t0 = time.time()
        scores = score_all(task, TOOLS)
        el = time.time() - t0
        all_times.append(el)

        # 排序看 top5
        ranked = sorted(scores.items(), key=lambda x: -x[1])
        print(f'  耗时 {el*1000:.0f}ms（{len(TOOLS)} 个工具一次请求，'
              f'{el/len(TOOLS)*1000:.0f}ms/个）')
        print(f'  Top5: {[(n.replace("mcp__",""),s) for n,s in ranked[:5]]}')

        # 检查应高分的
        print(f'  应高分工具:')
        hit = 0
        for name in should_high:
            s = scores.get(name, -1)
            ok = s >= 70
            if ok:
                hit += 1
            print(f'    {"✓" if ok else "✗"} {name.replace("mcp__",""):<32} {s}')
        total_ok += hit
        total_rel += len(should_high)

        # 检查应低分的
        print(f'  应低分工具:')
        low_ok = 0
        for name in should_low:
            s = scores.get(name, -1)
            ok = s < 70
            if ok:
                low_ok += 1
            print(f'    {"✓" if ok else "✗"} {name.replace("mcp__",""):<32} {s}')
        total_ok += low_ok
        total_unrel += len(should_low)
        print()

    print('=' * 76)
    print('总结')
    print('=' * 76)
    total = total_rel + total_unrel
    print(f'  判定正确: {total_ok}/{total} = {total_ok/total*100:.1f}%')
    print(f'  应高分命中: {total_rel} 项')
    print(f'  应低分命中: {total_unrel} 项')
    print(f'  平均耗时: {sum(all_times)/len(all_times)*1000:.0f}ms'
          f'（{len(TOOLS)} 工具）')
    print()

    # 对比逐条
    print('对比：逐条请求 vs 一次请求')
    task = TASKS[0][0]
    t0 = time.time()
    s_batch = score_all(task, TOOLS, one_by_one=False)
    t_batch = time.time() - t0
    t0 = time.time()
    s_one = score_all(task, TOOLS[:8], one_by_one=True)
    t_one = time.time() - t0
    print(f'  一次请求 {len(TOOLS)} 个: {t_batch*1000:.0f}ms'
          f'  ({t_batch/len(TOOLS)*1000:.0f}ms/个)')
    print(f'  逐条请求 8 个    : {t_one*1000:.0f}ms'
          f'  ({t_one/8*1000:.0f}ms/个)')
    print(f'  一次请求比逐条快 {t_one/8 / (t_batch/len(TOOLS)):.1f} 倍')
    print()
    print('  一致性检查（前 8 个工具两种方式是否同分）:')
    same = 0
    for (name, _d) in TOOLS[:8]:
        a, b = s_batch.get(name), s_one.get(name)
        ok = a == b
        if ok:
            same += 1
        print(f'    {"✓" if ok else "✗"} {name.replace("mcp__",""):<32} 批={a} 单={b}')
    print(f'  一致 {same}/8')
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass
    sys.exit(main())
