#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自我进化审查 —— 给人看的界面层。

为什么必须有界面
================
  协议要求「人工审查」，但如果审查员只能：
    · 在命令行敲 git 命令
    · 读 reports/*.json
    · 手工 curl 对比两个端口
  那这套东西没人会用，最终被下线。

  所以中间环节必须变成界面：
    · 一句话说清「这个 PR 想干什么」
    · 一屏看到「六类测试过没过、副本跑没跑起来」
    · 一键点开「副本服务」和「主服务」做对比
    · 一个按钮「通过 / 驳回 / 要求修改」

给谁看
======
  审查员 = 人。不懂 worktree、不看 JSON、不知道 gitSha 是什么。

  所以界面上的话要说人话：
    ✗ 「preSha 校验通过」        → ✓ 「确认跑的是新代码」
    ✗ 「prerestart 五项全绿」     → ✓ 「副本启动测试 4/4 通过」
    ✗ 「自我进化-202611161430」  → ✓ 「给执行流程加六类测试」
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
from core.selfevo import prerestart as PR

SELF_DIR = os.path.join(GP.data_dir(), 'selfevo')
STATE_FILE = os.path.join(SELF_DIR, 'review-state.json')


def _proj():
    return os.path.abspath(GP.PROJECT_DIR)


def _git(*args, cwd=None, timeout=30):
    try:
        r = subprocess.run(['git'] + list(args), cwd=cwd or _proj(),
                           capture_output=True, text=True, timeout=timeout,
                           encoding='utf-8', errors='replace')
        return (r.stdout or '').strip() if r.returncode == 0 else ''
    except (OSError, subprocess.TimeoutExpired):
        return ''


def _load_state():
    try:
        with open(STATE_FILE, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError):
        return {'items': {}}


def _save_state(st):
    os.makedirs(SELF_DIR, exist_ok=True)
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8', newline='\n') as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


# ══════════ 报告读取 ══════════

def _read_reports(wt, kind):
    """读 worktree 里的报告文件。"""
    d = os.path.join(wt, 'reports')
    if not os.path.isdir(d):
        return []
    out = []
    for f in sorted(os.listdir(d), reverse=True):
        if not f.startswith(kind) or not f.endswith('.json'):
            continue
        p = os.path.join(d, f)
        try:
            with open(p, encoding='utf-8') as fh:
                data = json.load(fh)
            out.append({'file': f, 'path': p, 'data': data,
                        'mtime': os.path.getmtime(p)})
        except (OSError, json.JSONDecodeError):
            continue
    return out


def _human_duration(sec):
    sec = int(sec or 0)
    if sec < 60:
        return f'{sec} 秒'
    if sec < 3600:
        return f'{sec // 60} 分 {sec % 60} 秒'
    return f'{sec // 3600} 小时 {(sec % 3600) // 60} 分'


def _human_ago(ts):
    if not ts:
        return ''
    d = time.time() - ts
    if d < 60:
        return '刚刚'
    if d < 3600:
        return f'{int(d // 60)} 分钟前'
    if d < 86400:
        return f'{int(d // 3600)} 小时前'
    return f'{int(d // 86400)} 天前'


# ══════════ 候选分支转成人话 ══════════

def humanize_branch(branch):
    """自我进化-202611161430-selfevo-pipeline → 可读标题。"""
    b = str(branch or '')
    parts = b.split('-')
    # 去掉「自我进化」和时间戳
    if b.startswith('自我进化-'):
        rest = b[len('自我进化'):]
        segs = [x for x in rest.split('-')
                if x and not x.isdigit()]
        slug = '-'.join(segs).strip('-')
    else:
        slug = b

    # 常见词映射
    WORDMAP = {
        'selfevo': '', 'pipeline': '流水线', 'g-o0': '全量读取',
        'g-o1': '副本隔离', 'g-o2': '六类测试', 'g-o3': '备份与分支',
        'g-o6': '启动验证', 'prerestart': '启动验证', 'tagging': '备份与分支',
        'worktree': '副本隔离', 'readall': '全量读取', 'verify': '验证',
        'prepr': '提交审查', 'rollback': '回滚',
        'fix': '修复', 'feat': '新增', 'docs': '文档',
    }
    words = [WORDMAP.get(x.lower(), x) for x in slug.split('-')]
    words = [w for w in words if w]
    return ' '.join(words) if words else b


def humanize_check(name):
    """检查项 → 人话。"""
    M = {
        'port': '副本用独立端口（不占主服务端口）',
        'start': '副本能正常启动',
        'log': '启动日志没有报错',
        'alive': '副本持续运行不崩溃',
        'smoke': '主要功能能用',
        'version': '确认跑的是新代码',
        'build': '代码能编译',
        'unit': '单元测试',
        'integration': '整体能跑通',
        'regression': '旧功能没被改坏',
        'gates': '项目规范检查',
        'startup': '启动脚本正常',
    }
    return M.get(name, name)


# ══════════ 主数据组装 ══════════

def list_candidates():
    """列出所有待审查的候选（含验证证据）。"""
    proj = _proj()
    st = _load_state()
    instances = {x['worktree']: x
                 for x in PR.list_review_instances()}

    # 找所有 worktree
    raw = _git('worktree', 'list', '--porcelain')
    wts = []
    cur = {}
    for line in raw.split('\n'):
        if line.startswith('worktree '):
            if cur:
                wts.append(cur)
            cur = {'path': line[9:]}
        elif line.startswith('branch '):
            cur['branch'] = line[7:].replace('refs/heads/', '')
        elif line.startswith('HEAD '):
            cur['head'] = line[5:]
    if cur:
        wts.append(cur)

    out = []
    for w in wts:
        path = w.get('path', '')
        if path == proj:
            continue            # 主工作副本不算候选
        if not os.path.isdir(path):
            continue

        branch = w.get('branch', '')
        head = w.get('head', '')
        if not branch and not head:
            continue

        # 只关心「自我进化-*」分支（或用户命名的候选）
        is_cand = (branch.startswith('自我进化-')
                   or branch.startswith('verify-')
                   or branch.startswith('test-'))

        item = {
            'path': path,
            'branch': branch,
            'head': head[:12],
            'headFull': head,
            'title': humanize_branch(branch),
            'isCandidate': is_cand,
            'reports': {},
            'checks': [],
            'instance': instances.get(path),
            'state': (st.get('items') or {}).get(path, {}),
        }

        # 六类测试报告
        tr = _read_reports(path, 'selfevo-')
        if tr:
            latest = tr[0]
            item['reports']['tests'] = {
                'file': latest['file'],
                'ok': latest['data'].get('ok'),
                'elapsedMs': latest['data'].get('elapsedMs'),
                'at': latest['data'].get('at'),
                'results': [
                    {
                        'key': r.get('name'),
                        'label': humanize_check(r.get('name')),
                        'ok': r.get('ok'),
                        'skipped': r.get('skipped'),
                        'error': r.get('error'),
                    }
                    for r in (latest['data'].get('results') or [])
                ],
            }

        # 预重启报告
        pr = _read_reports(path, 'prerestart-')
        if pr:
            latest = pr[0]
            d = latest['data']
            item['reports']['prerestart'] = {
                'file': latest['file'],
                'ok': d.get('ok'),
                'port': d.get('port'),
                'at': d.get('at'),
                'keptAlive': d.get('keptAlive'),
                'checks': [
                    {
                        'key': k,
                        'label': humanize_check(k),
                        'ok': (v or {}).get('ok'),
                        'note': _check_note(k, v),
                    }
                    for k, v in (d.get('checks') or {}).items()
                ],
            }

        # 改动统计（相对基线）
        base = 'main'
        diff_stat = _git('diff', '--stat', f'origin/{base}...HEAD',
                         cwd=path)
        if diff_stat:
            lines = [x for x in diff_stat.split('\n') if x.strip()]
            item['diffSummary'] = lines[-1] if lines else ''
            item['diffFiles'] = len([
                x for x in lines[:-1] if '|' in x])
        else:
            # 退化为与 glassbox 比
            diff_stat = _git('diff', '--stat', 'origin/glassbox...HEAD',
                             cwd=path)
            if diff_stat:
                lines = [x for x in diff_stat.split('\n') if x.strip()]
                item['diffSummary'] = lines[-1] if lines else ''
                item['diffFiles'] = len([
                    x for x in lines[:-1] if '|' in x])

        # 汇总「能不能审」
        item['readyForReview'] = _judge_ready(item)
        out.append(item)

    # 候选优先，其余在后
    out.sort(key=lambda x: (not x['isCandidate'], x['title']))
    return out


def _check_note(key, v):
    """把检查项的细节翻成人话。"""
    if not isinstance(v, dict):
        return ''
    if key == 'alive':
        return f'已运行 {v.get("sec", 0)} 秒（要求 {v.get("required", 0)} 秒）'
    if key == 'smoke':
        eps = v.get('endpoints') or []
        okn = sum(1 for x in eps if x.get('ok'))
        return f'{okn}/{len(eps)} 个主要功能正常' if eps else ''
    if key == 'version':
        d = v.get('detail') or {}
        if v.get('ok'):
            return f'运行的代码版本 {d.get("runningSha")} 与候选一致'
        return (f'版本不符：实际跑的 {d.get("runningSha")}，'
                f'期望 {d.get("expectedSha")}')
    if key == 'port':
        return f'端口 {v.get("value")}（主服务是 {PR.MAIN_PORT}）'
    if key == 'log':
        errs = v.get('errors') or []
        return ('日志干净' if not errs
                else f'{len(errs)} 条错误：{errs[0][:60]}')
    if key == 'start':
        ms = v.get('ms')
        return f'{ms}ms 内就绪' if ms else ''
    return ''


def _judge_ready(item):
    """判断是否「可提交审查」。返回 {ready, blockers, warnings}。"""
    blockers = []
    warnings = []

    t = item['reports'].get('tests')
    if not t:
        blockers.append('还没跑六类测试')
    elif not t.get('ok'):
        bad = [r for r in (t.get('results') or []) if not r.get('ok')]
        blockers.append(f'六类测试有 {len(bad)} 项没过：'
                        + '、'.join(r['label'] for r in bad[:3]))

    p = item['reports'].get('prerestart')
    if not p:
        warnings.append('还没做副本启动验证（人工测试会缺少依据）')
    elif not p.get('ok'):
        bad = [r for r in (p.get('checks') or []) if not r.get('ok')]
        blockers.append(f'副本启动验证有 {len(bad)} 项没过：'
                        + '、'.join(r['label'] for r in bad[:3]))
    elif not p.get('keptAlive'):
        warnings.append('副本服务没保持运行（审查员无法上手测试）')

    inst = item.get('instance')
    if not inst:
        warnings.append('没有可访问的副本服务')
    elif not inst.get('alive'):
        warnings.append('登记了副本服务但已停止')

    return {
        'ready': not blockers,
        'blockers': blockers,
        'warnings': warnings,
    }


# ══════════ 接入审查动作 ══════════

def _st():
    return _load_state()


def start_review_service(wt, port=None):
    """为审查拉起副本服务（保留，供人工测试）。"""
    return PR.prerestart(wt, port=port, alive_sec=60,
                         keep_alive=True)


def stop_review_service(wt=None, port=None):
    """停掉审查用副本服务。"""
    return PR.stop_review_instance(wt=wt, port=port)


def mark_decision(wt, decision, note=''):
    """记录审查决定（供界面显示「已审」「已驳回」）。

    注意：这里不改任何 git 状态，也不合并。只记一条人工意见。
    """
    st = _st()
    items = st.setdefault('items', {})
    items[wt] = {
        'decision': decision,           # approved / rejected / changes
        'note': str(note or '')[:2000],
        'at': int(time.time()),
    }
    _save_state(st)
    return {'ok': True, 'decision': decision}


# ══════════ 统计 ══════════

def overview():
    """面板顶部概览。"""
    cands = list_candidates()
    ready = [c for c in cands if c['isCandidate']
             and c['readyForReview']['ready']]
    waiting = [c for c in cands if c['isCandidate']
               and not c['readyForReview']['ready']]
    decided = [c for c in cands
               if (c.get('state') or {}).get('decision')]

    # 孤儿实例检查：进程在跑但代码目录残缺 → 面板会 css/js 404
    orphans = []
    try:
        orphans = PR.scan_orphans()
    except Exception:
        pass

    return {
        'ok': True,
        'orphans': orphans,
        'orphanCount': len(orphans),
        'total': len(cands),
        'readyCount': len(ready),
        'waitingCount': len(waiting),
        'decidedCount': len(decided),
        'mainPort': PR.MAIN_PORT,
        'mainUrl': f'http://127.0.0.1:{PR.MAIN_PORT}/admin',
        'candidates': cands,
    }


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    cmd = sys.argv[1] if len(sys.argv) > 1 else 'overview'

    if cmd == 'overview':
        o = overview()
        print(f"候选 {o['total']} 个：{o['readyCount']} 个可审、"
              f"{o['waitingCount']} 个验证中")
        print()
        for c in o['candidates']:
            mark = '✓' if c['readyForReview']['ready'] else '○'
            print(f"  {mark} {c['title']}")
            print(f"     分支 {c['branch'][:40]}  {c['diffSummary']}")
            if c['readyForReview']['blockers']:
                for b in c['readyForReview']['blockers']:
                    print(f"     ✗ {b}")
            if c['readyForReview']['warnings']:
                for w in c['readyForReview']['warnings']:
                    print(f"     ! {w}")
    elif cmd == 'json':
        print(json.dumps(overview(), ensure_ascii=False, indent=1,
                         default=str))
    else:
        print('用法: python core/selfevo/review.py [overview|json]')
