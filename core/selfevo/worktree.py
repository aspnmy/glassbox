#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""G-O1 worktree 副本 —— 在项目外的干净副本里改。

协议依据
========
  「全程在 git worktree 副本（项目外的干净副本）里进行，
    不在主程序运行目录上直接改。」

  为什么不用文件副本（我原来的 staging）：
    · 不带版本历史 → 无法 diff 定位、无法 bisect
    · 不能打 tag → 回滚锚点弱
    · 改坏后「回到能跑」的能力弱

  为什么不在主目录改：
    主目录是正在运行的代码。改了立刻影响进程，
    重启才发现坏了，那时已无补救执行体。

约束
====
  · worktree 必须在项目外（不得是项目子目录）
  · 建 worktree 前必须先过 G-O0 读全门禁
  · 退出码约定与协议一致
"""
import json
import os
import shutil
import subprocess
import sys

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(
    _os.path.dirname(_os.path.abspath(__file__))))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP
from core.selfevo import readall


def _proj():
    return os.path.abspath(GP.PROJECT_DIR)


def _git(*args, cwd=None, timeout=60):
    """跑 git，返回 (rc, out, err)。"""
    try:
        r = subprocess.run(['git'] + list(args), cwd=cwd or _proj(),
                           capture_output=True, text=True, timeout=timeout,
                           encoding='utf-8', errors='replace')
        return r.returncode, (r.stdout or '').strip(), (r.stderr or '').strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, '', f'{type(e).__name__}: {e}'


def default_wt_path(tag='evo'):
    """默认 worktree 路径：项目同级目录，带时间戳。"""
    import time
    base = os.path.dirname(_proj())
    name = os.path.basename(_proj())
    ts = time.strftime('%Y%m%d-%H%M%S')
    return os.path.join(base, f'{name}-wt-{tag}-{ts}')


def list_worktrees():
    """现有 worktree 列表。"""
    rc, out, _ = _git('worktree', 'list', '--porcelain')
    if rc != 0:
        return []
    out_list = []
    cur = {}
    for line in out.split('\n'):
        if line.startswith('worktree '):
            if cur:
                out_list.append(cur)
            cur = {'path': line[len('worktree '):]}
        elif line.startswith('branch '):
            cur['branch'] = line[len('branch '):]
        elif line.startswith('HEAD '):
            cur['head'] = line[len('HEAD '):]
        elif line.strip() == 'detached':
            cur['detached'] = True
    if cur:
        out_list.append(cur)
    return out_list


def base_branch():
    """当前基线分支（origin/HEAD 指向的）。"""
    rc, out, _ = _git('symbolic-ref', 'refs/remotes/origin/HEAD',
                      '--short')
    if rc == 0 and out:
        return out.replace('origin/', '')
    # 回退：当前分支
    rc2, out2, _ = _git('rev-parse', '--abbrev-ref', 'HEAD')
    return out2 if rc2 == 0 else 'main'


def base_sha(branch=None):
    """基线的最新 sha（优先 origin/）。"""
    b = branch or base_branch()
    for ref in (f'origin/{b}', b):
        rc, out, _ = _git('rev-parse', ref)
        if rc == 0 and out:
            return out
    return ''


def ensure_clean():
    """主目录必须干净（不能有未提交改动混进 worktree）。"""
    rc, out, _ = _git('status', '--porcelain')
    if rc != 0:
        return False, '无法读取 git status'
    if out.strip():
        n = len([x for x in out.split('\n') if x.strip()])
        sample = '\n'.join(out.split('\n')[:8])
        return False, f'主目录有 {n} 个未提交改动：\n{sample}'
    return True, ''


def create(evo_branch, wt_path=None, base=None, skip_guard=False):
    """建 worktree + 候选分支。

    步骤（协议 G-O1）：
      1. 过 G-O0 读全门禁（除非 skip_guard）
      2. git fetch --all --prune
      3. git worktree add -b <EVO> <WT> origin/<BASE>
      4. 校验 worktree 在项目外、分支已创建

    返回 {ok, wtPath, branch, base, baseSha, blockers}
    """
    # ① 门禁
    if not skip_guard:
        g = readall.guard_read_all(strict=True)
        if not g['ok']:
            return {'ok': False, 'stage': 'G-O0',
                    'error': '未通过全量读取门禁，禁止创建 worktree',
                    'blockers': g['blockers'],
                    'coverage': g['coverage']}

    # ② 基线
    b = base or base_branch()
    bsha = base_sha(b)
    if not bsha:
        return {'ok': False, 'stage': 'G-O1',
                'error': f'找不到基线 {b} 的 sha'}

    # ③ 路径检查：必须在项目外
    wt = os.path.abspath(wt_path or default_wt_path())
    proj = _proj()
    if wt == proj or wt.startswith(proj + os.sep):
        return {'ok': False, 'stage': 'G-O1',
                'error': f'worktree 不得在项目目录内：{wt}'}
    if os.path.exists(wt):
        return {'ok': False, 'stage': 'G-O1',
                'error': f'worktree 路径已存在：{wt}'}

    # ④ fetch
    _git('fetch', '--all', '--prune', timeout=120)

    # ⑤ 建 worktree
    rc, out, err = _git('worktree', 'add', '-b', evo_branch, wt,
                        f'origin/{b}', timeout=180)
    if rc != 0:
        return {'ok': False, 'stage': 'G-O1',
                'error': f'worktree add 失败: {err or out}',
                'branch': evo_branch, 'wtPath': wt}

    # ⑥ 校验
    rc2, cur, _ = _git('rev-parse', '--abbrev-ref', 'HEAD', cwd=wt)
    if rc2 != 0 or cur != evo_branch:
        return {'ok': False, 'stage': 'G-O1',
                'error': f'worktree 分支不符：期望 {evo_branch}，实际 {cur}',
                'wtPath': wt}

    return {
        'ok': True,
        'wtPath': wt,
        'branch': evo_branch,
        'base': b,
        'baseSha': bsha,
        'note': f'worktree 就绪，只在 {wt} 里改',
    }


def remove(wt_path, delete_branch=False, force=True):
    """删除 worktree（失败路径用）。"""
    wt = os.path.abspath(wt_path or '')
    if not os.path.isdir(wt):
        return {'ok': True, 'note': 'worktree 不存在，无需删除'}

    proj = _proj()
    if wt == proj:
        return {'ok': False, 'error': '拒绝对项目主目录执行删除'}

    args = ['worktree', 'remove', wt]
    if force:
        args.append('--force')
    rc, out, err = _git(*args, timeout=120)
    if rc != 0:
        # 兜底：手工删目录 + prune
        try:
            shutil.rmtree(wt, ignore_errors=True)
        except OSError:
            pass
        _git('worktree', 'prune')

    if delete_branch:
        _git('branch', '-D', os.path.basename(wt))

    return {'ok': not os.path.isdir(wt), 'path': wt}


def status(wt_path):
    """worktree 状态：分支、sha、改动、是否干净。"""
    wt = os.path.abspath(wt_path)
    if not os.path.isdir(wt):
        return {'ok': False, 'error': f'worktree 不存在：{wt}'}

    rc, branch, _ = _git('rev-parse', '--abbrev-ref', 'HEAD', cwd=wt)
    rc2, sha, _ = _git('rev-parse', 'HEAD', cwd=wt)
    rc3, st, _ = _git('status', '--porcelain', cwd=wt)
    changed = [x for x in (st or '').split('\n') if x.strip()]

    return {
        'ok': True,
        'path': wt,
        'branch': branch if rc == 0 else '',
        'head': sha[:12] if rc2 == 0 else '',
        'dirty': bool(changed),
        'changedCount': len(changed),
        'changed': changed[:50],
    }


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    cmd = sys.argv[1] if len(sys.argv) > 1 else 'list'

    if cmd == 'list':
        print(json.dumps(list_worktrees(), ensure_ascii=False, indent=1))
    elif cmd == 'base':
        print(json.dumps({'base': base_branch(),
                          'sha': base_sha()}, ensure_ascii=False))
    elif cmd == 'clean':
        ok, why = ensure_clean()
        print(json.dumps({'clean': ok, 'detail': why},
                         ensure_ascii=False))
    else:
        print('用法: python core/selfevo/worktree.py [list|base|clean]')
