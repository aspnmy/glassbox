#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-O2 六类测试 —— 全绿才能进下一阶段。

协议依据
========
  「六类全绿，缺一不可；测试结果留证据，写进报告，
    不接受我测过了这种口头结论。」

  ① 构建 / 编译     全部 .py 能编译
  ② 单元测试        tests/ 下的 pytest
  ③ 集成 / 端到端   起服务打核心端点
  ④ 回归           改动前后核心端点响应结构一致
  ⑤ 门禁脚本       项目既有门禁（若有）
  ⑥ 启动 dry-run    重启脚本自检

为什么在 worktree 里跑
======================
  在副本里测，测不过就删副本，线上零影响。
  主目录测试会把临时文件污染到生产代码。

证据
====
  每类结果落 reports/selfevo-<业务>-<日期>.json
  含：类别 / 状态 / 耗时 / 输出摘要 / 失败原因
"""
import json
import os
import subprocess
import sys
import time

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(
    _os.path.dirname(_os.path.abspath(__file__))))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP


def _proj():
    return os.path.abspath(GP.PROJECT_DIR)


def _py():
    return sys.executable


def _run(cmd, cwd, timeout=300, env_extra=None):
    """跑命令，返回 {ok, rc, out, ms}。"""
    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'
    if env_extra:
        env.update(env_extra)
    t0 = time.time()
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True,
                           timeout=timeout, encoding='utf-8',
                           errors='replace', env=env)
        return {'ok': r.returncode == 0, 'rc': r.returncode,
                'out': (r.stdout or '') + (r.stderr or ''),
                'ms': int((time.time() - t0) * 1000)}
    except subprocess.TimeoutExpired:
        return {'ok': False, 'rc': -1, 'out': f'超时 {timeout}s',
                'ms': int((time.time() - t0) * 1000)}
    except OSError as e:
        return {'ok': False, 'rc': -1, 'out': f'{type(e).__name__}: {e}',
                'ms': int((time.time() - t0) * 1000)}


# ══════════ ① 构建 / 编译 ══════════

def t_build(wt):
    """全部 .py 编译。"""
    bad = []
    n = 0
    for root, dirs, files in os.walk(wt):
        dirs[:] = [d for d in dirs if d not in (
            '__pycache__', '.git', '.glassbox', 'node_modules', 'smolvm')]
        for f in files:
            if not f.endswith('.py'):
                continue
            n += 1
            p = os.path.join(root, f)
            r = _run([_py(), '-m', 'py_compile', p], wt, timeout=60)
            if not r['ok']:
                rel = os.path.relpath(p, wt).replace('\\', '/')
                bad.append({'path': rel, 'error': r['out'][-400:]})
    return {
        'name': 'build',
        'label': '① 构建/编译',
        'ok': not bad,
        'checked': n,
        'failed': len(bad),
        'detail': bad[:10],
    }


# ══════════ ② 单元测试 ══════════

def t_unit(wt):
    """tests/ 下的 pytest。"""
    tdir = os.path.join(wt, 'tests')
    if not os.path.isdir(tdir):
        return {'name': 'unit', 'label': '② 单元测试',
                'ok': True, 'skipped': '无 tests/ 目录'}

    # 检查 pytest 可用
    r0 = _run([_py(), '-m', 'pytest', '--version'], wt, timeout=30)
    if not r0['ok']:
        return {'name': 'unit', 'label': '② 单元测试',
                'ok': False,
                'error': 'pytest 不可用（需 pip install pytest）',
                'detail': r0['out'][-300:]}

    # 只跑 test_*.py，排除需要外部服务的
    SKIP = {'test_embed_11888.py', 'test_laya_batch.py',
            'test_laya_compare.py', 'test_laya_loadmode.py',
            'test_laya_nodes.py', 'test_laya_scoring.py',
            'test_laya_stability.py', 'test_int8.py',
            'test_quadrant.py', 'test_correctness.py',
            'test_modes.py', 'test_diff_variants.py'}
    files = [f for f in sorted(os.listdir(tdir))
             if f.startswith('test_') and f.endswith('.py')
             and f not in SKIP]
    if not files:
        return {'name': 'unit', 'label': '② 单元测试',
                'ok': True, 'skipped': '无离线可跑的测试'}

    # 项目里的测试是「脚本式」（main() + __main__），不是 pytest 风格。
    # 分开处理：有 test_ 函数的走 pytest，其余按脚本跑（看退出码）。
    script_files = []
    pytest_files = []
    for f in files:
        p = os.path.join(tdir, f)
        try:
            with open(p, encoding='utf-8', errors='replace') as fh:
                head = fh.read(20000)
        except OSError:
            continue
        has_pytest_fn = ('def test_' in head) and ('import pytest' in head
                                                   or 'def test_' in head
                                                   and 'assert ' in head)
        if has_pytest_fn:
            pytest_files.append(f)
        else:
            script_files.append(f)

    results = []
    allok = True

    # pytest 风格
    if pytest_files:
        abs_files = [os.path.join('tests', f) for f in pytest_files]
        r = _run([_py(), '-m', 'pytest'] + abs_files +
                 ['-q', '--no-header', '-p', 'no:cacheprovider'],
                 wt, timeout=600)
        allok = allok and r['ok']
        results.append({'kind': 'pytest', 'files': pytest_files,
                        'ok': r['ok'], 'ms': r['ms'],
                        'out': r['out'][-1200:]})

    # 脚本式（只跑明确标注可离线自测的）
    OFFLINE_OK = {'test_selfevolve.py'}
    for f in script_files:
        if f not in OFFLINE_OK:
            results.append({'kind': 'script', 'file': f, 'ok': True,
                            'skipped': '需外部服务或耗时长，未自动执行'})
            continue
        r = _run([_py(), os.path.join('tests', f)], wt, timeout=600)
        allok = allok and r['ok']
        results.append({'kind': 'script', 'file': f,
                        'ok': r['ok'], 'ms': r['ms'],
                        'out': r['out'][-1200:]})

    return {
        'name': 'unit', 'label': '② 单元测试',
        'ok': allok, 'files': files,
        'results': results,
    }


# ══════════ ③ 集成 / 端到端 ══════════

def _find_free_port():
    import socket
    s = socket.socket()
    try:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]
    finally:
        s.close()


def t_integration(wt):
    """在 worktree 里独立端口起服务，打核心端点。"""
    import urllib.error
    import urllib.request

    main_py = os.path.join(wt, 'server', 'main.py')
    if not os.path.exists(main_py):
        return {'name': 'integration', 'label': '③ 集成/E2E',
                'ok': False, 'error': '找不到 server/main.py'}

    port = _find_free_port()
    log = os.path.join(wt, '.glassbox', 'itest.log')
    os.makedirs(os.path.dirname(log), exist_ok=True)

    kwargs = {
        'args': [_py(), main_py, '--port', str(port)],
        'cwd': wt,
        'stdin': subprocess.DEVNULL,
        'stdout': open(log, 'wb'),
        'stderr': subprocess.STDOUT,
        'env': {**os.environ, 'PYTHONIOENCODING': 'utf-8',
                'GLASSBOX_WT_TEST': '1'},
    }
    if os.name == 'nt':
        kwargs['creationflags'] = 0x00000008

    proc = None
    try:
        proc = subprocess.Popen(**kwargs)

        # 等健康
        eps = ['/health', '/admin', '/admin/version',
               '/admin/tool/list', '/admin/runtime']
        t0 = time.time()
        up = False
        while time.time() - t0 < 45:
            try:
                with urllib.request.urlopen(
                        f'http://127.0.0.1:{port}/health',
                        timeout=3) as r:
                    if r.status == 200:
                        up = True
                        break
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(1)

        if not up:
            tail = ''
            try:
                with open(log, encoding='utf-8', errors='replace') as f:
                    tail = f.read()[-1500:]
            except OSError:
                pass
            return {'name': 'integration', 'label': '③ 集成/E2E',
                    'ok': False, 'port': port,
                    'error': f'45s 内未通过健康检查',
                    'log': tail}

        # 打端点
        results = []
        allok = True
        for ep in eps:
            try:
                with urllib.request.urlopen(
                        f'http://127.0.0.1:{port}{ep}',
                        timeout=20) as r:
                    code = r.status
                    body = r.read(400)
            except urllib.error.HTTPError as e:
                code = e.code
                body = e.read(200)
            except (urllib.error.URLError, OSError) as e:
                code = 0
                body = str(e).encode()
            ok = code == 200
            allok = allok and ok
            results.append({'ep': ep, 'code': code, 'ok': ok,
                            'head': body[:120].decode('utf-8', 'replace')})

        return {'name': 'integration', 'label': '③ 集成/E2E',
                'ok': allok, 'port': port, 'endpoints': results}
    finally:
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        # 清测试日志
        try:
            os.remove(log)
        except OSError:
            pass


# ══════════ ④ 回归 ══════════

def t_regression(wt, baseline_snapshot=None):
    """核心端点的响应结构对比（与基线快照比）。

    第一次跑没快照则只记录当前结构，不算失败。
    """
    import urllib.error
    import urllib.request

    snap_file = os.path.join(GP.data_dir(), 'selfevo',
                             'regression-baseline.json')
    main_py = os.path.join(wt, 'server', 'main.py')
    if not os.path.exists(main_py):
        return {'name': 'regression', 'label': '④ 回归',
                'ok': False, 'error': '找不到 server/main.py'}

    port = _find_free_port()
    log = os.path.join(wt, '.glassbox', 'rtest.log')
    os.makedirs(os.path.dirname(log), exist_ok=True)

    kwargs = {
        'args': [_py(), main_py, '--port', str(port)],
        'cwd': wt,
        'stdin': subprocess.DEVNULL,
        'stdout': open(log, 'wb'),
        'stderr': subprocess.STDOUT,
        'env': {**os.environ, 'PYTHONIOENCODING': 'utf-8'},
    }
    if os.name == 'nt':
        kwargs['creationflags'] = 0x00000008

    proc = None
    try:
        proc = subprocess.Popen(**kwargs)
        t0 = time.time()
        up = False
        while time.time() - t0 < 45:
            try:
                with urllib.request.urlopen(
                        f'http://127.0.0.1:{port}/health', timeout=3) as r:
                    if r.status == 200:
                        up = True
                        break
            except (urllib.error.URLError, OSError):
                pass
            time.sleep(1)
        if not up:
            return {'name': 'regression', 'label': '④ 回归',
                    'ok': False, 'error': '服务未起'}

        # 采集结构签名（只取 key 集合，不比具体值）
        def shape(obj, depth=0):
            if depth > 2:
                return '...'
            if isinstance(obj, dict):
                return {k: shape(v, depth + 1) for k, v in
                        sorted(obj.items())[:30]}
            if isinstance(obj, list):
                return [shape(obj[0], depth + 1)] if obj else []
            return type(obj).__name__

        cur = {}
        for ep in ('/admin/version', '/admin/tool/list',
                   '/admin/runtime', '/admin/permissions'):
            try:
                with urllib.request.urlopen(
                        f'http://127.0.0.1:{port}{ep}', timeout=30) as r:
                    cur[ep] = shape(json.loads(r.read()))
            except Exception as e:
                cur[ep] = f'ERR:{type(e).__name__}'

        # 比基线
        base = None
        try:
            with open(snap_file, encoding='utf-8') as f:
                base = json.load(f)
        except (OSError, json.JSONDecodeError):
            pass

        if not base:
            os.makedirs(os.path.dirname(snap_file), exist_ok=True)
            with open(snap_file, 'w', encoding='utf-8',
                      newline='\n') as f:
                json.dump(cur, f, ensure_ascii=False, indent=1)
            return {'name': 'regression', 'label': '④ 回归',
                    'ok': True, 'note': '首次运行，已记录基线结构',
                    'snapshot': snap_file}

        # 对比顶层 key
        diffs = []
        for ep, sh in cur.items():
            b = base.get(ep)
            if b == sh:
                continue
            if isinstance(b, dict) and isinstance(sh, dict):
                lost = set(b) - set(sh)
                added = set(sh) - set(b)
                if lost:
                    diffs.append(f'{ep} 缺字段: {sorted(lost)}')
                if added:
                    diffs.append(f'{ep} 新字段: {sorted(added)}')
            elif b != sh:
                diffs.append(f'{ep} 结构变化')

        return {'name': 'regression', 'label': '④ 回归',
                'ok': not diffs, 'diffs': diffs[:10],
                'note': '' if not diffs else '结构变化需人工确认'}
    finally:
        if proc:
            try:
                proc.terminate()
                proc.wait(timeout=8)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        try:
            os.remove(log)
        except OSError:
            pass


# ══════════ ⑤ 门禁脚本 ══════════

def t_gates(wt):
    """项目既有门禁（若配置了）。"""
    cands = [
        os.path.join(wt, 'rules', 'gates', 'gate.py'),
        os.path.join(wt, 'scripts', 'gate.py'),
        os.path.join(wt, 'tools', 'gate.py'),
    ]
    found = [c for c in cands if os.path.exists(c)]
    if not found:
        return {'name': 'gates', 'label': '⑤ 门禁脚本',
                'ok': True, 'skipped': '项目未定义门禁脚本'}

    results = []
    allok = True
    for g in found:
        r = _run([_py(), g], wt, timeout=300)
        allok = allok and r['ok']
        results.append({
            'script': os.path.relpath(g, wt).replace('\\', '/'),
            'ok': r['ok'], 'ms': r['ms'],
            'out': r['out'][-800:],
        })
    return {'name': 'gates', 'label': '⑤ 门禁脚本',
            'ok': allok, 'results': results}


# ══════════ ⑥ 启动 dry-run ══════════

def t_startup(wt):
    """启动脚本自检。"""
    rs = os.path.join(wt, 'restart.py')
    if not os.path.exists(rs):
        # 没有 restart.py 就退化为检查 server/main.py 能否 --help
        main_py = os.path.join(wt, 'server', 'main.py')
        if not os.path.exists(main_py):
            return {'name': 'startup', 'label': '⑥ 启动 dry-run',
                    'ok': False, 'error': '既无 restart.py 也无 main.py'}
        r = _run([_py(), '-m', 'py_compile', main_py], wt, timeout=60)
        return {'name': 'startup', 'label': '⑥ 启动 dry-run',
                'ok': r['ok'], 'note': '无 restart.py，退化为编译检查',
                'detail': r['out'][-400:]}

    # restart.py --help / --check（--check 需要服务在跑，改用 --help）
    r = _run([_py(), rs, '--help'], wt, timeout=60)
    return {'name': 'startup', 'label': '⑥ 启动 dry-run',
            'ok': r['ok'], 'ms': r['ms'],
            'detail': r['out'][-600:]}


# ══════════ 汇总 ══════════

def run_all(wt, business='selfevo', extra_skip=()):
    """跑六类测试，返回报告。"""
    wt = os.path.abspath(wt)
    if not os.path.isdir(wt):
        return {'ok': False, 'error': f'worktree 不存在：{wt}'}

    t0 = time.time()
    results = []

    for fn in (t_build, t_unit, t_integration, t_regression,
               t_gates, t_startup):
        name = fn.__name__
        if name in extra_skip:
            results.append({'name': name, 'ok': True,
                            'skipped': '调用方跳过'})
            continue
        try:
            results.append(fn(wt))
        except Exception as e:
            results.append({
                'name': name, 'label': name,
                'ok': False,
                'error': f'{type(e).__name__}: {e}',
            })

    allok = all(r.get('ok') for r in results)
    report = {
        'business': business,
        'worktree': wt,
        'at': int(time.time()),
        'date': time.strftime('%Y-%m-%d %H:%M:%S'),
        'elapsedMs': int((time.time() - t0) * 1000),
        'ok': allok,
        'results': results,
    }

    # 落报告
    rdir = os.path.join(wt, 'reports')
    os.makedirs(rdir, exist_ok=True)
    fname = f"selfevo-{business}-{time.strftime('%Y%m%d-%H%M%S')}.json"
    path = os.path.join(rdir, fname)
    try:
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(report, f, ensure_ascii=False, indent=1)
        report['reportPath'] = os.path.relpath(
            path, wt).replace('\\', '/')
    except OSError as e:
        report['reportError'] = str(e)

    return report


def format_report(rep):
    """人类可读的汇总。"""
    lines = []
    for r in rep.get('results', []):
        mark = '✓' if r.get('ok') else '✗'
        label = r.get('label') or r.get('name')
        extra = ''
        if r.get('skipped'):
            extra = f"（跳过：{r['skipped']}）"
        elif r.get('error'):
            extra = f"  {str(r['error'])[:120]}"
        elif r.get('failed'):
            extra = f"  失败 {r['failed']}/{r['checked']}"
        elif r.get('diffs'):
            extra = f"  {len(r['diffs'])} 处结构变化"
        lines.append(f'  {mark} {label}{extra}')
    return '\n'.join(lines)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    target = sys.argv[1] if len(sys.argv) > 1 else _proj()
    rep = run_all(target)
    print(format_report(rep))
    print()
    print(json.dumps({k: v for k, v in rep.items() if k != 'results'},
                     ensure_ascii=False, indent=1))
    sys.exit(0 if rep.get('ok') else 1)
