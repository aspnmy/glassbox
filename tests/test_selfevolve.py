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
import subprocess
import sys
import time
import urllib.error
import urllib.request

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, _ROOT)

BASE = 'http://127.0.0.1:8788'
SID = 'selfevolve-test'

# T7 用的工具（ChatUI 自带的子集）
TOOLS = [
    {'type': 'function', 'function': {
        'name': 'fs_read', 'description': '读文件',
        'parameters': {'type': 'object', 'properties': {
            'path': {'type': 'string'}}, 'required': ['path']}}},
    {'type': 'function', 'function': {
        'name': 'fs_write', 'description': '写普通文件',
        'parameters': {'type': 'object', 'properties': {
            'path': {'type': 'string'},
            'content': {'type': 'string'}},
            'required': ['path', 'content']}}},
    {'type': 'function', 'function': {
        'name': 'fs_list', 'description': '列目录',
        'parameters': {'type': 'object', 'properties': {
            'path': {'type': 'string'}}}}},
]

# 测试产物：一个极简的新端点文件
TEST_FILE = 'server/version_info.py'

# ★ 所有自我进化测试都在 worktree 副本里跑，绝不用主工作副本。
#   这条是协议 L693 的硬要求：人工审查合并前不得把候选代码
#   落到主工作副本。测试同理。
WT_DIR = os.environ.get('GLASSBOX_WT') or ''  # 由 main() 自动创建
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
    hr('T3  副本流程：self_stage → self_verify → 副本资源完整性')

    # ── T3c 先做资源完整性检查（不需要暂存，独立于 3a/3b）──
    # 为什么放在这里：worktree 是由 git checkout 出来的，
    # 如果某些文件从未入库（比如被 .gitignore 误伤的面板图标），
    # 副本会「缺文件但能启动」——index.html 有兜底，面板看着能开，
    # 但 css/js/图标全 404。这个错误极隐蔽，必须自动拦。
    res_ok, res_detail = _check_copy_resources(WT_DIR)
    record('T3c 副本资源完整性', res_ok, res_detail)

    r = tool('self_stage', {'path': TEST_FILE, 'content': TEST_CONTENT})
    if not r.get('ok'):
        record('T3a self_stage', False, str(r)[:150])
        return False

    record('T3a self_stage', True, f'已写入副本 {TEST_FILE}')

    r2 = tool('self_verify', {})
    detail = ''
    ok = bool(r2.get('ok'))
    if ok:
        detail = '语法与 import 均通过'
    else:
        detail = str(r2.get('result') or r2)[:200]
    record('T3b self_verify', ok, detail)

    return ok and res_ok


# 副本必须存在的文件（缺任何一个，面板就会带病运行）
# 这份清单与 server/main.py::serve_static 的 ALLOWED 白名单对应。
COPY_REQUIRED = [
    'admin/index.html',
    'admin/admin.css',
    'admin/admin.js',
    'admin/static/logo.png',
    'admin/static/favicon.ico',
    'server/main.py',
    'server/fs_tools.py',
    'server/tools.py',
    'core/config.py',
    'core/paths.py',
    'core/permissions.py',
    'restart.py',
]


def _check_copy_resources(wt):
    """检查 worktree 副本的文件完整性。

    三类检查：
      ① 必需文件存在（REQUIRED 清单）
      ② 被 .gitignore 误伤的文件（git ls-files 里没有，但本地存在）
         —— 这正是「面板图标 404」的根因
      ③ git 跟踪 vs 本地存在 的一致性

    返回 (ok, 说明文字)
    """
    import subprocess as _sp

    wt = os.path.abspath(wt or '')
    if not os.path.isdir(wt):
        return False, f'副本不存在: {wt}'

    # ① 必需文件
    missing = [f for f in COPY_REQUIRED
               if not os.path.exists(os.path.join(wt, f))]
    if missing:
        return False, (f'副本缺 {len(missing)} 个必需文件：'
                       + '、'.join(missing[:4]))

    # ② git 记录了但副本没有（checkout 异常）
    r = _sp.run(['git', 'ls-files', 'admin/', 'server/', 'core/'],
                cwd=wt, capture_output=True, text=True,
                encoding='utf-8', errors='replace')
    tracked = [x.strip() for x in (r.stdout or '').split('\n') if x.strip()]
    not_materialized = [
        f for f in tracked
        if not os.path.exists(os.path.join(wt, f))]
    if not_materialized:
        return False, (f'{len(not_materialized)} 个已跟踪文件未落盘：'
                       + '、'.join(not_materialized[:4]))

    # ③ 本地存在但 git 没跟踪（说明 .gitignore 误伤）
    #    这里只查 admin/ 下的静态资源 —— 其他目录的未跟踪文件
    #    可能是测试产物，不视为错误。
    static_dir = os.path.join(wt, 'admin', 'static')
    untracked_assets = []
    if os.path.isdir(static_dir):
        r2 = _sp.run(['git', 'ls-files', 'admin/static/'], cwd=wt,
                     capture_output=True, text=True,
                     encoding='utf-8', errors='replace')
        tracked_static = {x.strip() for x in (r2.stdout or '').split('\n')
                          if x.strip()}
        for f in os.listdir(static_dir):
            rel = f'admin/static/{f}'
            if rel not in tracked_static:
                untracked_assets.append(rel)
    if untracked_assets:
        return False, (f'{len(untracked_assets)} 个静态资源未被 git 跟踪'
                       f'（副本会 404）：'
                       + '、'.join(untracked_assets[:4]))

    n_static = len(os.listdir(static_dir)) if os.path.isdir(static_dir) else 0

    # ④ 运行环境：模型/依赖/数据库必须都在副本内
    try:
        from core.selfevo import prepare as PREP
        env = PREP.verify(wt)
        if not env.get('ok'):
            return False, '运行环境不完整: ' + '; '.join(
                env.get('issues') or [])[:160]
    except Exception as e:
        return False, f'运行环境检查失败: {type(e).__name__}: {e}'

    return True, (f'{len(COPY_REQUIRED)} 个必需文件齐全，'
                  f'{len(tracked)} 个跟踪文件已落盘，'
                  f'{n_static} 个静态资源均已入库，'
                  f'运行环境全指向项目内')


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

def _se_root():
    """所有自我进化测试都在 worktree 里跑，绝不用主工作副本。"""
    from core import selfupdate as SU
    SU.set_root(WT_DIR)
    return WT_DIR


def _head_sha(wt):
    return subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=wt,
                          capture_output=True, text=True,
                          encoding='utf-8', errors='replace').stdout.strip()


def t5_apply():
    hr('T5  自进化应用：副本内验证 + 版本自证（不碰主工作副本）')

    from core import selfupdate as SU

    # ① 必须能设到 worktree
    try:
        SU.set_root(WT_DIR)
    except ValueError as e:
        return record('T5 自进化应用', False, f'无法设到 worktree: {e}')

    # ② 记录主工作副本状态（必须全程不变）
    proj_probe = os.path.join(_ROOT, TEST_FILE)
    proj_before = os.path.exists(proj_probe)

    # ③ 暂存 + 校验
    SU.stage(TEST_FILE, TEST_CONTENT)
    v = SU.verify()
    if not v.get('ok'):
        return record('T5 自进化应用', False, f'verify 未通过: {str(v)[:150]}')

    # ④ 应用：副本内替换 + 副本实例启动 + 版本自证
    print('  调 self_apply（副本内替换 + 副本实例启动 + 版本自证）…')
    ap = SU.self_apply(restart_service=True, wait=60, keep_instance=True)

    if not ap.get('ok'):
        return record('T5 自进化应用', False,
                      f'{ap.get("stage")}: {str(ap.get("error"))[:150]}')

    # ⑤ 副本文件落地
    wt_probe = os.path.join(WT_DIR, TEST_FILE)
    wt_landed = os.path.exists(wt_probe)
    content_ok = False
    if wt_landed:
        with open(wt_probe, encoding='utf-8') as f:
            content_ok = 'glassbox-selfevolve-ok' in f.read()

    # ⑥ 主副本零污染（关键）
    proj_after = os.path.exists(proj_probe)
    no_pollution = (proj_before == proj_after) and not proj_after

    # ⑦ 副本实例活着 + 版本自证
    port = ap.get('port')
    inst_ok = False
    if port:
        try:
            with urllib.request.urlopen(
                    f'http://127.0.0.1:{port}/admin/version',
                    timeout=15) as r:
                vd = json.loads(r.read())
            running = vd.get('gitShaFull') or ''
            head = _head_sha(WT_DIR)
            inst_ok = bool(running and running == head)
            print(f'  副本实例 {port}: gitSha={vd.get("gitSha")} '
                  f'HEAD={head[:12]}')
        except Exception as e:
            print(f'  副本实例不可访问: {type(e).__name__}')

    if port:
        globals()['_T5_PORT'] = port

    ok = content_ok and no_pollution and inst_ok
    return record('T5 自进化应用', ok,
                  f'副本落地={content_ok} 主副本零污染={no_pollution} '
                  f'版本自证={inst_ok} 端口={port}')


def t6_rollback():
    hr('T6  回滚：副本内撤销，主工作副本不受影响')

    from core import selfupdate as SU

    try:
        SU.set_root(WT_DIR)
    except ValueError as e:
        return record('T6 回滚', False, f'无法设到 worktree: {e}')

    st = SU.status()
    backups = st.get('backups') or []
    if not backups:
        return record('T6 回滚', False, '没有可用备份')

    ver = backups[0].get('version')
    print(f'  回滚到 {ver} …')
    r = SU.rollback(ver)

    # 回滚后副本里的探针应被撤销（它是新增文件）
    wt_probe = os.path.join(WT_DIR, TEST_FILE)
    removed = not os.path.exists(wt_probe)

    # 主副本始终不该有这个文件
    proj_probe = os.path.join(_ROOT, TEST_FILE)
    proj_clean = not os.path.exists(proj_probe)

    ok = removed and proj_clean
    return record('T6 回滚', ok,
                  f'副本探针已撤销={removed} 主副本干净={proj_clean} '
                  f'(版本 {ver})')


def t7_chat_loop():
    hr('T7  端到端对话：让模型自主完成任务')

    ok_h, secs = wait_health(60)
    if not ok_h:
        return record('T7 端到端对话', False, f'服务 {secs:.0f}s 未就绪')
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
            p = os.path.join(_ROOT, 'notes/ai-report.md')
            ok = os.path.exists(p)
            size = os.path.getsize(p) if ok else 0
            return record('T7 端到端对话', ok and total_calls >= 1,
                          f'工具调用 {total_calls} 次，报告 {size}B')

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



def cleanup(keep=False):
    if keep:
        print('\n保留测试产物')
        return
    print('\n清理测试产物…')
    # 清理测试用的 worktree
    if globals().get('_WT_CREATED') and WT_DIR and os.path.isdir(WT_DIR):
        # 必须先杀进程再删目录，否则 Windows 文件锁会留下残缺目录
        from core.selfevo import prerestart as _PR
        r = _PR.purge_worktree(WT_DIR, ui_print=print)
        print(f'  移除 worktree {WT_DIR}: {r.get("note")}')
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

    # ── 建独立 worktree 供自我进化测试 ──
    global WT_DIR
    if not WT_DIR:
        import subprocess as _sp
        import time as _t
        ts = _t.strftime('%Y%m%d%H%M%S')
        WT_DIR = os.path.join(os.path.dirname(_ROOT),
                              f'glassbox-wt-selftest-{ts}')
        br = f'selftest-{ts}'
        r = _sp.run(['git', 'worktree', 'add', '-b', br, WT_DIR, 'HEAD'],
                    cwd=_ROOT, capture_output=True, text=True,
                    encoding='utf-8', errors='replace')
        if r.returncode != 0:
            print(f'✗ 创建 worktree 失败: {r.stderr[:200]}')
            return 1
        print(f'  worktree: {WT_DIR}（分支 {br}）')
        globals()['_WT_CREATED'] = True

    if not os.path.isdir(WT_DIR):
        print(f'✗ worktree 不存在: {WT_DIR}')
        return 1

    # 准备运行环境（模型/依赖/数据库都要在副本内）
    from core.selfevo import prepare as _PREP
    _pr = _PREP.ensure(WT_DIR, progress=lambda x: print(
        f"  [{x['step']:<7}] {'OK  ' if x['ok'] else 'FAIL'} "
        f"{x['note'][:60]}"))
    if not _pr.get('ok'):
        print(f'✗ 副本环境准备失败')
        return 1
    print(f'  副本就绪: {WT_DIR}')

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
