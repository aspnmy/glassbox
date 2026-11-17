#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-O6 预重启 —— 在副本里真实启动，五项全绿。

协议依据
========
  L570  | 自测重启（阶段 4，默认） | 候选分支的 worktree | 用副本代码拉起自身做验证，主程序版本保持原样可回退 |
  L573  AI 不得在人工审查合并之前，把候选分支代码部署/覆盖到生产主程序目录。
        候选分支代码只允许在 worktree 副本内以独立端口/独立实例方式启动验证。

  L699  ❌ 由即将被杀的自身进程同步执行重启（必须脱离父进程）
  L700  ❌ 重启后只看"进程活着"就宣布成功（必须有运行时版本自证 + 业务冒烟）
  L702  ❌ 需重启才生效的补丁，未在副本中真实启动通过就推 tag / 上线
  L708  ❌ 自我重启测试未做/未通过就提 PR

五项检查
========
  ① 独立端口    副本用的端口不是主实例端口
  ② 启动成功    stderr/stdout 无 ERROR/FATAL/Traceback
  ③ 存活 ≥60s   不崩
  ④ 业务冒烟    核心端点真的能用（不是只看 /health）
  ⑤ 版本自证    /admin/version 的 gitSha == 候选分支 sha  ← 最关键

设计要点（修复我前一版的 6 个缺陷）
===================================
  缺陷1 等待代码在被杀进程里
    → 本模块**不重启主实例**，只启动副本实例。
      主实例进程从头到尾不被杀，等待逻辑安全。
  缺陷2 只看进程活着
    → ⑤ 版本自证：必须 gitSha 匹配候选分支，否则判定失败。
  缺陷3 _proj() 写死主目录
    → 全部以 wt 参数（worktree 路径）为准，不读 PROJECT_DIR。
  缺陷4 默认端口 8788
    → 端口由 find_free_port() 自动选，且强制校验 != 主实例端口。
  缺陷5 restart.py 用 HERE 定位
    → 直接用 sys.executable 启动 <wt>/server/main.py，不经 restart.py。
  缺陷6 无落痕/无重试
    → 落 reports/prerestart-<时间>.json；启动最多重试 3 次。
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(
    _os.path.dirname(_os.path.abspath(__file__))))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP

# 主实例端口（绝不能被副本占用或杀掉）
MAIN_PORT = 8788
# 冒烟测试的端点（都是只读，安全）
SMOKE_EPS = ('/health', '/admin', '/admin/version',
             '/admin/tool/list', '/admin/permissions')


def _run_git(wt, *args, timeout=60):
    try:
        r = subprocess.run(['git'] + list(args), cwd=wt,
                           capture_output=True, text=True, timeout=timeout,
                           encoding='utf-8', errors='replace')
        return (r.stdout or '').strip() if r.returncode == 0 else ''
    except (OSError, subprocess.TimeoutExpired):
        return ''


def find_free_port(exclude=(MAIN_PORT,)):
    """找一个空闲端口，且不在 exclude 里。"""
    import socket
    for _ in range(30):
        s = socket.socket()
        try:
            s.bind(('127.0.0.1', 0))
            p = s.getsockname()[1]
        finally:
            s.close()
        if p not in exclude and p > 1024:
            return p
    return 0


def _http(port, path, timeout=20):
    """GET 一个端点，返回 (code, body_text)。"""
    try:
        with urllib.request.urlopen(
                f'http://127.0.0.1:{port}{path}', timeout=timeout) as r:
            return r.status, r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode('utf-8', 'replace')
    except (urllib.error.URLError, OSError):
        return 0, ''


def _wait_http(port, path='/health', timeout=60):
    """等端点可用。"""
    t0 = time.time()
    while time.time() - t0 < timeout:
        code, _ = _http(port, path, timeout=3)
        if code == 200:
            return True, time.time() - t0
        time.sleep(0.8)
    return False, time.time() - t0


def _kill_tree(proc):
    """杀进程及其子进程。"""
    if not proc:
        return
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                           capture_output=True, timeout=15)
        else:
            proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _scan_log_for_errors(text):
    """扫日志里的错误信号。"""
    bad = []
    for line in str(text or '').split('\n'):
        u = line.upper()
        if ('ERROR' in u or 'FATAL' in u or 'TRACEBACK' in u
                or 'EXCEPTION' in u):
            # 排除已知的无害警告
            if 'WARNING' in u or 'WARN ' in u:
                continue
            bad.append(line.strip()[:200])
    return bad[:20]


def start_copy(wt, port=None, env_extra=None):
    """在 worktree 副本里启动一个实例（独立端口，绝不碰主实例）。

    返回 {ok, port, proc, logPath, pid}
    """
    wt = os.path.abspath(wt)
    main_py = os.path.join(wt, 'server', 'main.py')
    if not os.path.exists(main_py):
        return {'ok': False, 'error': f'副本里找不到 server/main.py: {wt}'}

    p = port or find_free_port()
    if p == MAIN_PORT:
        return {'ok': False, 'error': f'端口冲突：{p} 是主实例端口'}

    log_dir = os.path.join(wt, 'reports')
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f'prerestart-{p}.log')

    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'
    # 标记：让服务知道自己跑在副本里（便于诊断）
    env['GLASSBOX_COPY_INSTANCE'] = '1'
    env['GLASSBOX_COPY_WT'] = wt
    if env_extra:
        env.update(env_extra)

    kwargs = {
        'args': [sys.executable, main_py, '--port', str(p)],
        'cwd': wt,
        'stdin': subprocess.DEVNULL,
        'stdout': open(log_path, 'wb'),
        'stderr': subprocess.STDOUT,
        'env': env,
    }
    if os.name == 'nt':
        # ★ 必须用 CREATE_NO_WINDOW，不能用 DETACHED_PROCESS：
        #   DETACHED_PROCESS 会为每个子进程创建新控制台窗口，
        #   连续验证几次就会攒出一堆黑框。
        #   CREATE_NO_WINDOW 完全不创建窗口。
        kwargs['creationflags'] = 0x08000000        # CREATE_NO_WINDOW
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0                          # SW_HIDE
        kwargs['startupinfo'] = si

    try:
        proc = subprocess.Popen(**kwargs)
    except Exception as e:
        return {'ok': False, 'error': f'启动失败 {type(e).__name__}: {e}',
                'port': p}

    return {'ok': True, 'port': p, 'proc': proc, 'pid': proc.pid,
            'logPath': log_path, 'wt': wt}


def prerestart(wt, port=None, alive_sec=60, retries=3,
               progress=None, keep_alive=False):
    """副本五项检查。全绿才返回 ok=True。

    @param wt         worktree 路径
    @param port       指定端口（None 自动选）
    @param alive_sec  存活观察秒数（协议要求 ≥60）
    @param retries    启动重试上限（协议要求 ≤3）
    @param progress   进度回调 fn(dict)
    @param keep_alive ★ 验证通过后**不杀副本实例**，留给人工审查测试。
                      提 PR 前必须用 True —— 审查方要能访问副本做人工测试，
                      同时主实例保持运行以便对比。
    """
    wt = os.path.abspath(wt)
    def _p(step, ok, note='', **kw):
        if progress:
            try:
                progress({'step': step, 'ok': ok, 'note': note, **kw})
            except Exception:
                pass

    report = {
        'worktree': wt,
        'mainPort': MAIN_PORT,
        'at': int(time.time()),
        'checks': {},
        'ok': False,
    }

    # ── 前置：确认这是 worktree，不是主工作副本 ──
    # ⚠ 不能用 GP.PROJECT_DIR 判断：从 worktree 内部调用时，
    #   它按 core/paths.py 的 __file__ 推导，会解析成 worktree 自身，
    #   于是 wt == proj 成立、永远拒绝自己。
    #   改用 git 的物理事实：
    #     · 主工作副本：<root>/.git 是**目录**
    #     · worktree   ：<root>/.git 是**文件**（内容 gitdir: ...）
    def _is_worktree_dir(path):
        gi = os.path.join(path, '.git')
        return os.path.isfile(gi)

    if not _is_worktree_dir(wt):
        report['error'] = ('这不是 git worktree（.git 不是指针文件）：'
                           f'{wt}。副本验证必须在 worktree 里进行'
                           '（协议 L693：审查合并前不得部署到主工作副本）')
        _p('worktree', False, report['error'])
        return report
    if not os.path.isdir(wt):
        report['error'] = f'worktree 不存在：{wt}'
        _p('worktree', False, report['error'])
        return report

    # ── 前置：确保副本有完整运行环境 ──
    # worktree 只 checkout git 跟踪的文件，不含 .glassbox/
    # 缺 models/ 会让模型回退到用户目录（迁移会丢），
    # 缺 pkgs/ 会让依赖报「项目外」，缺 rag.db 会是空库。
    try:
        from core.selfevo import prepare as PREP
        # source_root 显式传主副本：从 worktree 内调用时
        # GP.PROJECT_DIR 会解析成 worktree 自身，导致源目录错误
        # 主副本路径：环境变量 GLASSBOX_SOURCE_ROOT 优先
        # （从 worktree 内调用时 PROJECT_DIR 会指向 worktree 自身）
        _src = os.environ.get('GLASSBOX_SOURCE_ROOT') or None
        pr = PREP.ensure(
            wt, source_root=_src,
            progress=lambda x: _p('prepare', x.get('ok', True),
                                  x.get('note', '')))
        report['prepare'] = {
            'ok': pr.get('ok'),
            'shared': [x['name'] for x in pr.get('shared') or []],
            'copied': pr.get('copied') or [],
            'verify': pr.get('verify') or {},
        }
        if not pr.get('ok'):
            report['error'] = ('副本运行环境不完整: '
                               + '; '.join(
                                   (pr.get('verify') or {}).get('issues')
                                   or ['未知'])[:200])
            _p('prepare', False, report['error'])
            return report
    except Exception as e:
        _p('prepare', False, f'准备失败 {type(e).__name__}: {e}')
        report['prepare'] = {'ok': False, 'error': str(e)}

    # ── 候选分支 sha（版本自证的比对基准）──
    cand_sha = _run_git(wt, 'rev-parse', 'HEAD')
    cand_branch = _run_git(wt, 'rev-parse', '--abbrev-ref', 'HEAD')
    report['candSha'] = cand_sha[:12]
    report['candShaFull'] = cand_sha
    report['candBranch'] = cand_branch
    if not cand_sha:
        report['error'] = '无法读取副本 HEAD sha'
        _p('sha', False, report['error'])
        return report

    proc = None
    port_used = 0
    try:
        # ══ ① 独立端口 + 启动（含重试）══
        attempt = 0
        started = None
        kick_errors = []
        while attempt < retries:
            attempt += 1
            p = port or find_free_port()
            st = start_copy(wt, port=p)
            if not st.get('ok'):
                kick_errors.append(f'第{attempt}次: {st.get("error")}')
                time.sleep(2)
                continue
            proc = st['proc']
            port_used = st['port']
            log_path = st['logPath']
            report['port'] = port_used
            report['pid'] = st['pid']
            report['logPath'] = log_path

            ok_up, secs = _wait_http(port_used, '/health', timeout=60)
            if ok_up:
                started = st
                report['checks']['port'] = {
                    'ok': port_used != MAIN_PORT,
                    'value': port_used,
                    'note': f'独立端口（主实例 {MAIN_PORT}）',
                }
                report['checks']['start'] = {
                    'ok': True, 'ms': int(secs * 1000),
                    'attempt': attempt,
                }
                _p('start', True, f'端口 {port_used}，{secs:.1f}s 就绪')
                break
            # 起不来 → 杀干净再试
            _kill_tree(proc)
            proc = None
            tail = ''
            try:
                with open(log_path, encoding='utf-8',
                          errors='replace') as f:
                    tail = f.read()[-800:]
            except OSError:
                pass
            kick_errors.append(f'第{attempt}次: 60s 内 /health 未通 {tail[:200]}')

        if not started:
            report['checks']['start'] = {
                'ok': False, 'attempts': kick_errors,
            }
            report['error'] = '副本启动失败（重试 %d 次）' % retries
            _p('start', False, report['error'])
            return report

        # ══ ② 启动日志无 ERROR ══
        time.sleep(1)
        log_text = ''
        try:
            with open(log_path, encoding='utf-8', errors='replace') as f:
                log_text = f.read()
        except OSError:
            pass
        errs = _scan_log_for_errors(log_text)
        report['checks']['log'] = {
            'ok': not errs, 'errors': errs,
            'logBytes': len(log_text),
        }
        _p('log', not errs,
           '日志干净' if not errs else f'{len(errs)} 条错误')

        # ══ ③ 存活 ≥alive_sec 不崩 ══
        t0 = time.time()
        alive_ok = True
        while time.time() - t0 < alive_sec:
            if proc.poll() is not None:
                alive_ok = False
                break
            code, _ = _http(port_used, '/health', timeout=3)
            if code != 200:
                alive_ok = False
                break
            time.sleep(3)
        actual_alive = int(time.time() - t0)
        report['checks']['alive'] = {
            'ok': alive_ok, 'sec': actual_alive,
            'required': alive_sec,
        }
        _p('alive', alive_ok, f'存活 {actual_alive}s / 要求 {alive_sec}s')
        if not alive_ok:
            report['error'] = f'副本在 {actual_alive}s 内崩溃'
            return report

        # ══ ④ 业务冒烟（核心端点真的能用）══
        smoke = []
        smoke_ok = True
        for ep in SMOKE_EPS:
            code, body = _http(port_used, ep, timeout=20)
            good = code == 200 and len(body) > 2
            # /admin 返回 HTML，其余返回 JSON
            if good and ep.startswith('/admin/') and ep != '/admin':
                try:
                    json.loads(body)
                except json.JSONDecodeError:
                    good = False
            smoke.append({'ep': ep, 'code': code, 'ok': good,
                          'bytes': len(body)})
            smoke_ok = smoke_ok and good
        report['checks']['smoke'] = {'ok': smoke_ok, 'endpoints': smoke}
        _p('smoke', smoke_ok,
           f'{sum(1 for x in smoke if x["ok"])}/{len(smoke)} 端点正常')

        # ══ ⑤ 版本自证（最关键）══
        code, body = _http(port_used, '/admin/version', timeout=20)
        ver_ok = False
        ver_detail = {}
        if code == 200:
            try:
                v = json.loads(body)
                got_full = str(v.get('gitShaFull') or '')
                got_short = str(v.get('gitSha') or '')
                got_branch = str(v.get('branch') or '')
                ver_detail = {
                    'runningSha': got_short,
                    'runningShaFull': got_full,
                    'runningBranch': got_branch,
                    'expectedSha': cand_sha[:12],
                    'expectedBranch': cand_branch,
                    'pid': v.get('pid'),
                }
                # 版本自证：三条独立判据都必须成立，任一不符即失败
                # ① gitShaFull 与候选全 sha 相等（主判据）
                # ② gitSha 必须是 gitShaFull 的前缀（内部一致性）
                # ③ gitSha 与候选短 sha 相等（交叉校验）
                #
                # 为什么要三条：单独信任任一字段都可能被伪造或写错。
                # 实测发现「只改 gitSha 不改 gitShaFull」能骗过单字段判定，
                # 所以字段间一致性本身也要检查。
                consistent = True
                if got_full and got_short:
                    consistent = got_full.startswith(got_short)

                full_match = bool(got_full and cand_sha and
                                  got_full == cand_sha)
                short_match = bool(got_short and cand_sha and
                                   (cand_sha.startswith(got_short) or
                                    got_short == cand_sha[:12]))

                ver_ok = consistent and full_match and short_match

                ver_detail['consistent'] = consistent
                ver_detail['fullMatch'] = full_match
                ver_detail['shortMatch'] = short_match
                if not consistent:
                    ver_detail['reason'] = (
                        f'响应字段不一致：gitSha={got_short} 不是 '
                        f'gitShaFull={got_full[:12]} 的前缀')
                elif not full_match:
                    ver_detail['reason'] = (
                        f'gitShaFull={got_full[:12]} ≠ 候选 {cand_sha[:12]}')
                elif not short_match:
                    ver_detail['reason'] = (
                        f'gitSha={got_short} ≠ 候选 {cand_sha[:12]}')
            except json.JSONDecodeError as e:
                ver_detail = {'error': f'返回非 JSON: {e}'}
        else:
            ver_detail = {'error': f'/admin/version 返回 {code}'}

        report['checks']['version'] = {
            'ok': ver_ok, 'detail': ver_detail,
        }
        _p('version', ver_ok,
           (f'gitSha {ver_detail.get("runningSha")} == 候选 '
            f'{cand_sha[:12]}') if ver_ok
           else f'版本不符：跑的是 {ver_detail.get("runningSha")}，'
                f'期望 {cand_sha[:12]}')

        # ══ 汇总 ══
        allok = all(c.get('ok') for c in report['checks'].values())
        report['ok'] = allok
        if not allok:
            failed = [k for k, v in report['checks'].items()
                      if not v.get('ok')]
            report['error'] = f'未通过：{", ".join(failed)}'
        return report

    finally:
        # 验证通过且要求保留 → 留下副本实例供人工审查；
        # 否则杀掉（不碰主实例）。
        if proc:
            if keep_alive and report.get('ok'):
                report['keptAlive'] = True
                report['reviewUrl'] = (
                    f'http://127.0.0.1:{port_used}/admin')
                report['reviewApi'] = (
                    f'http://127.0.0.1:{port_used}/v1')
                _register_review_instance(wt, port_used, proc.pid,
                                          report)
                _p('keepalive', True,
                   f'副本实例已保留：{report["reviewUrl"]}')
            else:
                _kill_tree(proc)
                report['cleanedUp'] = True


def _register_review_instance(wt, port, pid, report):
    """登记「审查用副本实例」，供人工测试与管理。

    协议要求：提 PR 前副本服务必须本地拉起、可访问、可人工测试，
    同时主服务不能取消以便对比。
    """
    reg_file = os.path.join(GP.data_dir(), 'selfevo',
                            'review-instances.json')
    os.makedirs(os.path.dirname(reg_file), exist_ok=True)

    try:
        with open(reg_file, encoding='utf-8') as f:
            items = json.load(f)
    except (OSError, json.JSONDecodeError):
        items = []

    # 清掉同路径的旧记录
    items = [x for x in items if x.get('worktree') != wt]
    items.append({
        'worktree': wt,
        'port': port,
        'pid': pid,
        'branch': report.get('candBranch', ''),
        'sha': report.get('candSha', ''),
        'reviewUrl': f'http://127.0.0.1:{port}/admin',
        'apiUrl': f'http://127.0.0.1:{port}/v1',
        'startedAt': int(time.time()),
        'mainPort': MAIN_PORT,
        'mainUrl': f'http://127.0.0.1:{MAIN_PORT}/admin',
    })

    tmp = reg_file + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(items, f, ensure_ascii=False, indent=1)
        os.replace(tmp, reg_file)
    except OSError:
        pass


def list_python_procs():
    """枚举所有 python 进程的 (pid, cmdline)。

    ⚠ 不要用 wmic —— Windows 11 已移除该命令，调用会直接失败，
      导致「按路径匹配杀进程」静默失效（实测踩过：清理时报
      「目录仍残留」，因为进程根本没被杀掉）。

    优先 powershell Get-CimInstance，退回 tasklist。
    """
    import subprocess as _sp
    procs = []
    if os.name == 'nt':
        # ① powershell（Win11 稳定可用）
        try:
            ps = ('Get-CimInstance Win32_Process '
                  "-Filter \"Name='python.exe'\" | "
                  'Select-Object ProcessId,CommandLine | '
                  'ConvertTo-Json -Compress')
            r = _sp.run(['powershell', '-NoProfile', '-Command', ps],
                        capture_output=True, text=True, timeout=40,
                        encoding='utf-8', errors='replace')
            txt = (r.stdout or '').strip()
            if txt:
                import json as _j
                data = _j.loads(txt)
                if isinstance(data, dict):
                    data = [data]
                for d in data:
                    if not isinstance(d, dict):
                        continue
                    pid = str(d.get('ProcessId') or '')
                    cmd = str(d.get('CommandLine') or '')
                    if pid.isdigit():
                        procs.append({'pid': pid, 'cmd': cmd})
                if procs:
                    return procs
        except Exception:
            pass
        # ② 退回 tasklist（只给 pid，没有命令行）
        try:
            r = _sp.run(['tasklist', '/FI', 'IMAGENAME eq python.exe',
                         '/FO', 'CSV', '/NH'],
                        capture_output=True, text=True, timeout=20,
                        encoding='utf-8', errors='replace')
            for line in (r.stdout or '').split('\n'):
                parts = [x.strip('"') for x in line.split('","')]
                if len(parts) >= 2 and parts[1].isdigit():
                    procs.append({'pid': parts[1], 'cmd': ''})
        except Exception:
            pass
    else:
        try:
            r = _sp.run(['ps', '-eo', 'pid=,args='],
                        capture_output=True, text=True, timeout=20)
            for line in (r.stdout or '').split('\n'):
                line = line.strip()
                if not line or 'python' not in line:
                    continue
                parts = line.split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    procs.append({'pid': parts[0], 'cmd': parts[1]})
        except Exception:
            pass
    return procs


def _kill_pid(pid):
    """杀进程（含子进程）。"""
    import subprocess as _sp
    try:
        if os.name == 'nt':
            _sp.run(['taskkill', '/F', '/T', '/PID', str(pid)],
                    capture_output=True, timeout=15)
        else:
            os.kill(int(pid), 15)
        return True
    except Exception:
        return False


def purge_worktree(wt_path, ui_print=None):
    """安全移除 worktree —— 严格按「先杀进程，再删目录」顺序。

    血泪教训（两条）：
      ① 先删目录、后杀进程 → Windows 文件锁让部分文件删不掉
         （admin/ 删了、server/ 留下），进程还在跑，
         面板能开但 css/js 全 404。
      ② 用 wmic 找进程 → Win11 已移除 wmic，命令直接失败，
         导致「按路径杀进程」静默失效，清理永远报「目录仍残留」。

    正确顺序：
      ① 按命令行匹配路径，杀该 worktree 下所有 python 进程
      ② 按端口再杀一遍（兜底）
      ③ 等文件锁释放
      ④ git worktree remove --force
      ⑤ 残留则 rmtree 重试
      ⑥ worktree prune
    """
    import shutil
    import subprocess as _sp

    wt = os.path.abspath(wt_path or '')
    if not wt or not os.path.isdir(wt):
        return {'ok': True, 'note': '目录不存在'}

    def _log(msg):
        if ui_print:
            try:
                ui_print(msg)
            except Exception:
                pass

    # ① 按路径匹配杀进程
    killed = []
    wt_norm = wt.replace('\\', '/').lower()
    for p in list_python_procs():
        cmd = (p.get('cmd') or '').replace('\\', '/').lower()
        if not cmd:
            continue
        if 'main.py' not in cmd:
            continue
        if wt_norm not in cmd:
            continue
        if _kill_pid(p['pid']):
            killed.append(p['pid'])

    if killed:
        _log(f'  已停止 {len(killed)} 个实例: {", ".join(killed)}')

    # ② 按端口兜底（登记表里有端口记录时）
    try:
        for x in list_review_instances():
            if os.path.abspath(x.get('worktree') or '') != wt:
                continue
            port = x.get('port')
            if port and port != MAIN_PORT:
                for pid in _find_pids_by_port(port):
                    if _kill_pid(pid):
                        killed.append(pid)
    except Exception:
        pass

    # ③ 等文件锁释放
    time.sleep(1.5 if killed else 0.3)

    # ④ git worktree remove
    proj = os.path.abspath(GP.PROJECT_DIR)
    try:
        _sp.run(['git', 'worktree', 'remove', wt, '--force'],
                cwd=proj, capture_output=True, timeout=120)
    except Exception:
        pass

    # ⑤ 兜底 rmtree（重试 3 次）
    for _ in range(3):
        if not os.path.isdir(wt):
            break
        try:
            shutil.rmtree(wt, ignore_errors=False)
        except OSError:
            time.sleep(1.5)

    # ⑥ prune
    try:
        _sp.run(['git', 'worktree', 'prune'], cwd=proj,
                capture_output=True, timeout=30)
    except Exception:
        pass

    gone = not os.path.isdir(wt)
    return {'ok': gone, 'path': wt,
            'killedPids': list(set(killed)),
            'note': '已彻底移除' if gone else '目录仍残留'}


def scan_orphans():
    """扫描孤儿实例：进程在跑，但代码目录已残缺/不存在。

    这类实例会导致「面板能打开但 css/js 全 404」。
    """
    import re as _re
    out = []
    for p in list_python_procs():
        cmd = p.get('cmd') or ''
        if 'main.py' not in cmd:
            continue
        m = _re.search(
            r'([A-Za-z]:[\\/][^"\s]*)[\\/]server[\\/]main\.py', cmd)
        if not m:
            continue
        root = m.group(1).replace('/', os.sep)
        port = ''
        pm = _re.search(r'--port\s+(\d+)', cmd)
        if pm:
            port = pm.group(1)

        issues = []
        if not os.path.isdir(root):
            issues.append('代码目录不存在')
        else:
            for need in ('admin', 'server', 'core'):
                if not os.path.isdir(os.path.join(root, need)):
                    issues.append(f'缺 {need}/')
        if issues:
            out.append({'pid': p['pid'], 'root': root, 'port': port,
                        'issues': issues, 'cmd': cmd[:120]})
    return out


def list_review_instances():
    """列出所有登记中的审查实例（并检查是否真的活着）。"""
    reg_file = os.path.join(GP.data_dir(), 'selfevo',
                            'review-instances.json')
    try:
        with open(reg_file, encoding='utf-8') as f:
            items = json.load(f)
    except (OSError, json.JSONDecodeError):
        return []

    alive_items = []
    for x in items:
        code, _ = _http(x.get('port', 0), '/health', timeout=3)
        x['alive'] = code == 200
        alive_items.append(x)
    return alive_items


def stop_review_instance(wt=None, port=None):
    """停掉审查实例（审查结束或要重建时用）。"""
    reg_file = os.path.join(GP.data_dir(), 'selfevo',
                            'review-instances.json')
    try:
        with open(reg_file, encoding='utf-8') as f:
            items = json.load(f)
    except (OSError, json.JSONDecodeError):
        return {'ok': True, 'note': '无登记'}

    stopped = []
    remain = []
    for x in items:
        hit = ((wt and x.get('worktree') == wt) or
               (port and x.get('port') == port))
        if not hit:
            remain.append(x)
            continue
        p = x.get('port')
        if p == MAIN_PORT:
            # 绝不允许通过这里杀主实例
            remain.append(x)
            continue
        # 按端口找进程并杀
        pids = _find_pids_by_port(p)
        for pid in pids:
            try:
                if os.name == 'nt':
                    subprocess.run(['taskkill', '/F', '/T', '/PID', pid],
                                   capture_output=True, timeout=15)
                else:
                    os.kill(int(pid), 15)
            except Exception:
                pass
        stopped.append(x)

    try:
        tmp = reg_file + '.tmp'
        with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
            json.dump(remain, f, ensure_ascii=False, indent=1)
        os.replace(tmp, reg_file)
    except OSError:
        pass

    return {'ok': True, 'stopped': stopped}


def describe(report):
    """人类可读汇总。"""
    if not report:
        return '（无报告）'
    lines = []
    names = {
        'port': '① 独立端口',
        'start': '② 启动成功',
        'log': '③ 日志无 ERROR',
        'alive': '④ 存活达标',
        'smoke': '⑤ 业务冒烟',
        'version': '⑥ 版本自证',
    }
    for k in ('port', 'start', 'log', 'alive', 'smoke', 'version'):
        c = report.get('checks', {}).get(k)
        if not c:
            continue
        label = names.get(k, k)
        if k == 'alive':
            label = (f'④ 存活 {c.get("sec", 0)}s / '
                     f'要求 {c.get("required", 0)}s')
            lines.append(f'  {"✓" if c.get("ok") else "✗"} {label}')
        elif k == 'smoke':
            okn = sum(1 for x in c.get('endpoints') or [] if x.get('ok'))
            tot = len(c.get('endpoints') or [])
            lines.append(f'  {"✓" if c.get("ok") else "✗"} {label}'
                         f'（{okn}/{tot}）')
        elif k == 'version':
            d = c.get('detail') or {}
            note = (f'跑的是 {d.get("runningSha")}，'
                    f'期望 {d.get("expectedSha")}')
            if d.get('reason'):
                note += f'｜{d["reason"]}'
            lines.append(f'  {"✓" if c.get("ok") else "✗"} {label}：{note}')
        else:
            lines.append(f'  {"✓" if c.get("ok") else "✗"} {label}')
    if report.get('error'):
        lines.append(f'  错误：{report["error"]}')
    if report.get('keptAlive'):
        lines.append(f'  副本实例保留供审查：{report.get("reviewUrl")}')
        lines.append(f'  主实例对照（未动）：http://127.0.0.1:'
                     f'{report.get("mainPort")}/admin')
    return chr(10).join(lines)


def _find_pids_by_port(port):
    """按端口找进程 pid 列表。"""
    pids = []
    if os.name == 'nt':
        try:
            r = subprocess.run(['netstat', '-ano'], capture_output=True,
                               text=True, timeout=15)
            for line in (r.stdout or '').split('\n'):
                if f':{port} ' in line and 'LISTENING' in line.upper():
                    parts = line.split()
                    if parts and parts[-1].isdigit():
                        pids.append(parts[-1])
        except Exception:
            pass
    else:
        try:
            r = subprocess.run(['lsof', '-ti', f':{port}'],
                               capture_output=True, text=True, timeout=15)
            pids = [x.strip() for x in (r.stdout or '').split('\n')
                    if x.strip().isdigit()]
        except Exception:
            pass
    return list(set(pids))
    if not report:
        return '（无报告）'
    lines = []
    names = {
        'port': '① 独立端口',
        'start': '② 启动成功',
        'log': '③ 日志无 ERROR',
        'alive': '④ 存活达标',
        'smoke': '⑤ 业务冒烟',
        'version': '⑥ 版本自证',
    }
    for k in ('port', 'start', 'log', 'alive', 'smoke', 'version'):
        c = report.get('checks', {}).get(k)
        if not c:
            continue
        label = names.get(k, k)
        if k == 'alive':
            label = f'③ 存活 {c.get("sec", 0)}s / 要求 {c.get("required", 0)}s'
            lines.append(f'  {"✓" if c.get("ok") else "✗"} {label}')
        elif k == 'smoke':
            okn = sum(1 for x in c.get('endpoints') or [] if x.get('ok'))
            tot = len(c.get('endpoints') or [])
            lines.append(f'  {"✓" if c.get("ok") else "✗"} {label}'
                         f'（{okn}/{tot}）')
        elif k == 'version':
            d = c.get('detail') or {}
            note = (f'跑的是 {d.get("runningSha")}，'
                    f'期望 {d.get("expectedSha")}')
            lines.append(f'  {"✓" if c.get("ok") else "✗"} {label}：{note}')
        else:
            lines.append(f'  {"✓" if c.get("ok") else "✗"} {label}')
    if report.get('error'):
        lines.append(f'  错误：{report["error"]}')
    return '\n'.join(lines)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    if len(sys.argv) < 2:
        print('用法: python core/selfevo/prerestart.py <worktree路径> '
              '[--port N] [--alive 60]')
        sys.exit(2)

    wt_path = sys.argv[1]
    p = None
    alive = 60
    for i, a in enumerate(sys.argv):
        if a == '--port' and i + 1 < len(sys.argv):
            p = int(sys.argv[i + 1])
        if a == '--alive' and i + 1 < len(sys.argv):
            alive = int(sys.argv[i + 1])

    rep = prerestart(wt_path, port=p, alive_sec=alive,
                     progress=lambda r: print(
                         f"  [{r['step']:<8}] "
                         f"{'OK  ' if r['ok'] else 'FAIL'} {r['note'][:70]}"))
    print()
    print(describe(rep))

    # 落报告
    if rep.get('worktree'):
        rdir = os.path.join(rep['worktree'], 'reports')
        if os.path.isdir(rdir):
            fp = os.path.join(
                rdir, f"prerestart-{time.strftime('%Y%m%d-%H%M%S')}.json")
            try:
                with open(fp, 'w', encoding='utf-8', newline='\n') as f:
                    json.dump(rep, f, ensure_ascii=False, indent=1,
                              default=str)
                print(f"\n  报告: {fp}")
            except OSError:
                pass

    sys.exit(0 if rep.get('ok') else 1)
