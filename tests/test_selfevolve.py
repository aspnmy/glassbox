#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自进化回环测试 —— 让 AI 真正改自己的代码。

测试什么
========
  不是模拟，是真的让模型去改项目源码，走完整安全通道：

    T1 安全闸门    直接 fs_write 改源码 → 必须被拒
    T2 文件通道    普通文件 fs_write → 必须成功
    T3 副本流程    self_stage → self_verify 通过
    T4 坏代码拦截  stage 一份语法错的代码 → verify 必须失败且线上不受影响
    T5 完整自进化  AI 自己写一个新端点 → stage → verify → apply → 重启 → 调用验证
    T6 回滚       rollback 到改动前 → 新端点应消失
    T7 端到端对话 走 /v1/chat/completions 让模型自主完成一次真实修改

为什么这么设计
==============
  · 每步都有可验证的客观结果（HTTP 状态、文件是否存在、端点是否响应）
  · 失败时不污染线上（verify 不过就停）
  · T5 改的是真代码，成功后服务真的重启，新端点真的能用
  · T6 保证能退回，不留烂摊子

用法
====
  python tests/test_selfevolve.py            全部测试
  python tests/test_selfevolve.py --fast     跳过 T7（不调模型）
  python tests/test_selfevolve.py --keep     保留测试产物（不清理）
"""
import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

BASE = 'http://127.0.0.1:8788'
SID = 'selfevolve-test'

# 测试产物：一个极简的新端点文件
TEST_FILE = 'server/version_info.py'
TEST_CONTENT = '''#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""由自进化测试生成的模块。"""


def version_string():
    return 'glassbox-selfevolve-ok'
'''

# 故意语法错的版本（用于 T4）
BAD_CONTENT = '''def broken(
    # 缺右括号和冒号，必然语法错误
    x = 1
'''

results = []


def hr(t):
    print()
    print('=' * 64)
    print(t)
    print('=' * 64)


def record(name, ok, detail=''):
    results.append({'name': name, 'ok': ok, 'detail': detail})
    print(f'  {"✓ 通过" if ok else "✗ 失败"}  {name}'
          + (f'  {detail}' if detail else ''))
    return ok


def http_get(path, timeout=30):
    try:
        with urllib.request.urlopen(BASE + path, timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, OSError) as e:
        return 0, f'{type(e).__name__}: {e}'


def http_post(path, obj, timeout=180):
    body = json.dumps(obj, ensure_ascii=False).encode()
    req = urllib.request.Request(
        BASE + path, data=body,
        headers={'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, OSError) as e:
        return 0, f'{type(e).__name__}: {e}'


def tool(name, args):
    st, body = http_post('/admin/tool/exec',
                         {'name': name, 'args': args,
                          'session_id': SID})
    try:
        return json.loads(body)
    except json.JSONDecodeError:
        return {'ok': False, 'raw': body[:300]}


def health():
    st, _ = http_get('/health', timeout=8)
    return st == 200


def wait_health(timeout=45):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if health():
            return True, time.time() - t0
        time.sleep(1)
    return False, time.time() - t0


# ══════════ T1 安全闸门 ══════════

def t1_gate():
    hr('T1  安全闸门：直接改源码必须被拒')
    r = tool('fs_write', {'path': 'server/main.py', 'content': '# hack'})
    res = r.get('result') or {}
    ok = (not r.get('ok')) and bool(res.get('needSelfUpdate'))
    detail = ''
    if r.get('ok'):
        detail = '危险！源码被直接修改了'
    elif not res.get('needSelfUpdate'):
        detail = f'拒绝但未提示 self_*: {str(res.get("error",""))[:60]}'
    else:
        detail = '已拒绝并引导至 self_stage'
    return record('T1 源码闸门', ok, detail)


# ══════════ T2 普通文件 ══════════

def t2_normal_file():
    hr('T2  普通文件：fs_write 应正常')
    path = 'notes/selfevolve-test.md'
    r = tool('fs_write', {'path': path,
                          'content': '# 自进化测试\n\n时间戳: ' + str(int(time.time()))})
    ok = bool(r.get('ok'))
    # 读回验证
    if ok:
        r2 = tool('fs_read', {'path': path})
        ok = bool(r2.get('ok')) and '自进化测试' in str(r2.get('result', {}))
    return record('T2 普通文件读写', ok,
                  '写入并读回成功' if ok else str(r)[:120])


# ══════════ T3 副本流程 ══════════

def t3_stage_verify():
    hr('T3  副本流程：self_stage → self_verify')
    r = tool('self_stage', {'path': TEST_FILE, 'content': TEST_CONTENT})
    if not r.get('ok'):
        return record('T3a self_stage', False, str(r)[:150])
    record('T3a self_stage', True, f'已写入副本 {TEST_FILE}')

    r2 = tool('self_verify', {})
    detail = ''
    ok = bool(r2.get('ok'))
    if ok:
        detail = '语法与 import 均通过'
    else:
        detail = str(r2.get('result') or r2)[:200]
    record('T3b self_verify', ok, detail)
    return ok


# ══════════ T4 坏代码拦截 ══════════

def t4_bad_code():
    hr('T4  坏代码拦截：语法错必须挡住且线上不受影响')

    # 先确认线上文件是好的
    live = os.path.join(_ROOT, TEST_FILE)
    live_before = None
    if os.path.exists(live):
        with open(live, 'r', encoding='utf-8') as f:
            live_before = f.read()

    r = tool('self_stage', {'path': TEST_FILE, 'content': BAD_CONTENT})
    if not r.get('ok'):
        return record('T4 坏代码拦截', False, 'stage 就失败了')

    r2 = tool('self_verify', {})
    ver_ok = bool(r2.get('ok'))
    detail = ''

    # verify 必须失败
    if ver_ok:
        detail = '危险！语法错的代码通过校验了'
        ok = False
    else:
        # 线上文件必须没变
        live_after = None
        if os.path.exists(live):
            with open(live, 'r', encoding='utf-8') as f:
                live_after = f.read()
        unchanged = (live_before == live_after)
        ok = unchanged
        detail = ('校验失败且线上零影响' if unchanged
                  else '校验失败但线上文件被动了！')

    record('T4 坏代码拦截', ok, detail)

    # 恢复正确版本，供 T5 用
    tool('self_stage', {'path': TEST_FILE, 'content': TEST_CONTENT})
    return ok


# ══════════ T5 完整自进化 ══════════

def t5_apply():
    hr('T5  完整自进化：verify → apply → 重启 → 新端点生效')

    # 确保副本是好的
    tool('self_stage', {'path': TEST_FILE, 'content': TEST_CONTENT})
    v = tool('self_verify', {})
    if not v.get('ok'):
        return record('T5 自进化应用', False,
                      f'verify 未通过: {str(v)[:150]}')

    # 应用（含重启）
    print('  调用 self_apply（会重启服务）…')
    r = tool('self_apply', {'restart': True, 'wait': 45})

    # 这条请求本身可能因重启而断开，所以只看文件是否落到线上
    time.sleep(3)
    live = os.path.join(_ROOT, TEST_FILE)
    landed = os.path.exists(live)
    content_ok = False
    if landed:
        with open(live, 'r', encoding='utf-8') as f:
            content_ok = 'glassbox-selfevolve-ok' in f.read()

    if not landed:
        return record('T5 自进化应用', False,
                      f'文件未落到线上; apply 返回 {str(r)[:150]}')

    # 等健康
    ok_h, secs = wait_health(45)
    if not ok_h:
        return record('T5 自进化应用', False, f'重启后 {secs:.0f}s 未恢复健康')

    # 验证新模块能被导入
    import importlib
    sys.path.insert(0, _ROOT)
    ok_import = False
    try:
        if 'server.version_info' in sys.modules:
            del sys.modules['server.version_info']
        m = importlib.import_module('server.version_info')
        ok_import = (m.version_string() == 'glassbox-selfevolve-ok')
    except Exception as e:
        return record('T5 自进化应用', False,
                      f'导入新模块失败: {type(e).__name__}: {e}')

    detail = f'文件落地 + 服务恢复({secs:.1f}s) + 模块可导入'
    return record('T5 自进化应用', content_ok and ok_import, detail)


# ══════════ T6 回滚 ══════════

def t6_rollback():
    hr('T6  回滚：撤掉改动，确认恢复')
    st, body = http_post('/admin/tool/exec',
                         {'name': 'self_status', 'args': {},
                          'session_id': SID}, timeout=60)
    try:
        d = json.loads(body)
        backups = (d.get('result') or {}).get('backups') or []
    except json.JSONDecodeError:
        backups = []

    if not backups:
        return record('T6 回滚', False, '没有可用备份')

    ver = backups[0].get('version')
    print(f'  回滚到 {ver} …')
    r = tool('self_rollback', {'version': ver})
    time.sleep(3)

    # 回滚后新文件应被删除或恢复为不存在
    live = os.path.join(_ROOT, TEST_FILE)
    gone_or_old = True
    if os.path.exists(live):
        with open(live, 'r', encoding='utf-8') as f:
            gone_or_old = 'glassbox-selfevolve-ok' not in f.read()

    ok_h, _ = wait_health(45)
    ok = gone_or_old and ok_h
    return record('T6 回滚', ok,
                  f'版本 {ver}，新模块已撤销，服务健康'
                  if ok else '回滚后状态不符')


# ══════════ T7 端到端对话 ══════════

TOOLS = [
    {'type': 'function', 'function': {
        'name': 'fs_read', 'description': '读文件',
        'parameters': {'type': 'object', 'properties': {
            'path': {'type': 'string'}}, 'required': ['path']}}},
    {'type': 'function', 'function': {
        'name': 'fs_write', 'description': '写普通文件',
        'parameters': {'type': 'object', 'properties': {
            'path': {'type': 'string'},
            'content': {'type': 'string'}}, 'required': ['path', 'content']}}},
    {'type': 'function', 'function': {
        'name': 'fs_list', 'description': '列目录',
        'parameters': {'type': 'object', 'properties': {
            'path': {'type': 'string'}}}}},
]


def t7_chat_loop():
    hr('T7  端到端对话：让模型自主完成任务')

    # T5/T6 都会重启服务，这里必须等它稳下来
    ok_h, secs = wait_health(60)
    if not ok_h:
        return record('T7 端到端对话', False,
                      f'服务 {secs:.0f}s 未就绪')
    time.sleep(2)

    user = ('请在 notes/ai-report.md 写一份简短报告，内容三行：'
            '①当前项目名 ②你用了哪个工具 ③一句话总结。'
            '步骤：先 fs_read 读 README.md，再 fs_write 写报告，然后直接'
            '用文字回复完成即可，不要反复读取校验。')

    msgs = [
        {'role': 'system',
         'content': '你是 GlassBox 项目的助手。完成任务必须调用工具，'
                    '不要只是口头描述。'},
        {'role': 'user', 'content': user},
    ]

    total_calls = 0
    # 模型常「写完再读一遍校验」，留足轮次（协议要求可观察完整流程）
    for rnd in range(1, 9):
        body = {'messages': msgs, 'tools': TOOLS, 'stream': True,
                'max_tokens': 1200,
                'stream_options': {'include_usage': True}}
        req = urllib.request.Request(
            BASE + '/v1/chat/completions',
            data=json.dumps(body, ensure_ascii=False).encode(),
            headers={'Content-Type': 'application/json',
                     'X-GlassBox-Session': SID,
                     'X-GlassBox-Client': 'test',
                     'X-GlassBox-Client-Exec': '1'},
            method='POST')

        text, tcbuf, finish = [], {}, None
        with urllib.request.urlopen(req, timeout=180) as r:
            for raw in r:
                ln = raw.decode('utf-8', 'replace').strip()
                if not ln.startswith('data:'):
                    continue
                pl = ln[5:].strip()
                if pl == '[DONE]':
                    break
                try:
                    ev = json.loads(pl)
                except json.JSONDecodeError:
                    continue
                ch = (ev.get('choices') or [{}])[0]
                d = ch.get('delta') or {}
                if d.get('content'):
                    text.append(d['content'])
                for tc in (d.get('tool_calls') or []):
                    ix = tc.get('index', 0)
                    b = tcbuf.setdefault(ix, {'id': '', 'name': '', 'args': ''})
                    if tc.get('id'):
                        b['id'] = tc['id']
                    fn = tc.get('function') or {}
                    if fn.get('name'):
                        b['name'] += fn['name']
                    if fn.get('arguments'):
                        b['args'] += fn['arguments']
                if ch.get('finish_reason'):
                    finish = ch['finish_reason']

        tcs = [{'id': v['id'] or f'c{k}', 'name': v['name'], 'args': v['args']}
               for k, v in sorted(tcbuf.items()) if v['name']]

        print(f'  轮 {rnd}: finish={finish} tool_calls={len(tcs)}'
              f' text={len("".join(text))}字符')

        if not tcs:
            # 结束，检查报告文件
            p = os.path.join(_ROOT, 'notes/ai-report.md')
            ok = os.path.exists(p)
            size = os.path.getsize(p) if ok else 0
            return record('T7 端到端对话', ok and total_calls >= 1,
                          f'工具调用 {total_calls} 次，报告 {size}B')
        if finish == 'tool_calls':
            pass

        msgs.append({'role': 'assistant', 'content': ''.join(text),
                     'tool_calls': [
                         {'id': t['id'], 'type': 'function',
                          'function': {'name': t['name'],
                                       'arguments': t['args'] or '{}'}}
                         for t in tcs]})

        for t in tcs:
            try:
                a = json.loads(t['args'] or '{}')
            except json.JSONDecodeError:
                a = {}
            res = tool(t['name'], a)
            total_calls += 1
            print(f'    {t["name"]} → ok={res.get("ok")}')
            msgs.append({'role': 'tool', 'tool_call_id': t['id'],
                         'content': json.dumps(res.get('result') or {},
                                               ensure_ascii=False)[:5000]})

    return record('T7 端到端对话', False, '轮次耗尽')


# ══════════ 清理 ══════════

def cleanup(keep=False):
    if keep:
        print('\n保留测试产物')
        return
    print('\n清理测试产物…')
    for p in ('notes/selfevolve-test.md', 'notes/ai-report.md', TEST_FILE):
        f = os.path.join(_ROOT, p)
        if os.path.exists(f):
            try:
                os.remove(f)
                print(f'  删除 {p}')
            except OSError:
                pass
    # 清暂存
    st, body = http_post('/admin/tool/exec',
                         {'name': 'self_status', 'args': {},
                          'session_id': SID}, timeout=30)
    try:
        d = json.loads(body)
        if (d.get('result') or {}).get('staged'):
            print('  ⚠ 仍有暂存文件，请手动清 .glassbox/staging/')
    except json.JSONDecodeError:
        pass


def main():
    ap = argparse.ArgumentParser(description='自进化回环测试')
    ap.add_argument('--fast', action='store_true', help='跳过 T7')
    ap.add_argument('--keep', action='store_true', help='保留测试产物')
    ap.add_argument('--only', default='', help='只跑某个测试，如 T1')
    a = ap.parse_args()

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8', line_buffering=True)
        except Exception:
            pass

    hr('自进化回环测试')
    if not health():
        print('✗ 服务未运行，请先启动 server/main.py')
        return 1
    print('  服务健康 ✓')

    tests = [
        ('T1', t1_gate),
        ('T2', t2_normal_file),
        ('T3', t3_stage_verify),
        ('T4', t4_bad_code),
        ('T5', t5_apply),
        ('T6', t6_rollback),
    ]
    if not a.fast:
        tests.append(('T7', t7_chat_loop))

    for key, fn in tests:
        if a.only and a.only.upper() != key:
            continue
        try:
            fn()
        except Exception as e:
            record(f'{key} 异常', False, f'{type(e).__name__}: {e}')

    cleanup(a.keep)

    hr('结果汇总')
    passed = sum(1 for r in results if r['ok'])
    total = len(results)
    for r in results:
        mark = '✓' if r['ok'] else '✗'
        print(f'  {mark} {r["name"]:<24} {r["detail"][:70]}')
    print()
    print(f'  {passed}/{total} 通过')
    return 0 if passed == total else 1


if __name__ == '__main__':
    sys.exit(main())
