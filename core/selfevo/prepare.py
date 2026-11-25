#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""准备 worktree 副本的运行环境 —— 让副本能真正独立运行。

问题
====
  worktree 只 checkout 了 git 跟踪的文件，不含 .glassbox/（被 gitignore）。
  于是副本缺：
    · models/   向量模型 596MB   → 模型解析回退到 C:\\Users\\...\\legacy
    · pkgs/     依赖包   141MB   → 依赖报「项目外」，迁移会丢
    · vm/       VM 数据  137MB
    · rag.db    知识库   5MB     → 副本是空库

  用户要求：「所有依赖都应该在项目内，包括数据库也应该有副本」

直接全量复制要 916MB × 每个 worktree，太浪费。

策略：按「可写性」分两类
========================
  只读共享（junction，零额外空间）
    models/  pkgs/  vm/  smolvm.zip
    —— 这些是资源，运行时只读。共享不会互相污染。
    —— Windows 用 mklink /J（目录联结），不需要管理员权限。

  可写独立（真实复制）
    rag.db   proxy-config.json   日志目录
    —— 这些会被写入。必须各副本独立，否则并发写坏库。

验证
====
  prepare() 完成后调 paths.describe() 检查：
    modelSource 必须是 'project'（不是 legacy）
    projectModelReady 必须是 True
    dbExists 必须是 True

用法
====
  from core.selfevo import prepare
  prepare.ensure(worktree_path)     # 幂等，可反复调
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

# 只读共享的大目录（相对 .glassbox）
SHARED_DIRS = ('models', 'pkgs', 'vm')

# 只读共享的单文件
SHARED_FILES = ('smolvm.zip',)

# 可写独立（真实复制）
COPIED_FILES = ('rag.db',)

# 可写独立但缺失可自动生成的（不强制复制）
OPTIONAL_COPIED = ('proxy-config.json',)


def _proj():
    return os.path.abspath(GP.PROJECT_DIR)


def _glassbox(root):
    return os.path.join(root, '.glassbox')


def _is_junction(path):
    """是否为目录联结/符号链接。"""
    if not os.path.exists(path):
        return False
    try:
        # Windows: reparse point
        st = os.lstat(path)
        if hasattr(st, 'st_file_attributes'):
            # FILE_ATTRIBUTE_REPARSE_POINT = 0x400
            return bool(st.st_file_attributes & 0x400)
        return os.path.islink(path)
    except OSError:
        return False


def _make_junction(link_path, target):
    """建目录联结（Windows mklink /J，无需管理员）。"""
    os.makedirs(os.path.dirname(link_path), exist_ok=True)
    if os.path.exists(link_path):
        return {'ok': True, 'note': '已存在'}
    try:
        if os.name == 'nt':
            r = subprocess.run(
                ['cmd', '/c', 'mklink', '/J', link_path, target],
                capture_output=True, text=True, timeout=60,
                encoding='utf-8', errors='replace')
            ok = r.returncode == 0 or 'already exists' in (
                (r.stdout or '') + (r.stderr or '')).lower()
            return {'ok': ok, 'note': (r.stdout or r.stderr or '')[:150]}
        else:
            os.symlink(target, link_path, target_is_directory=True)
            return {'ok': True, 'note': 'symlink'}
    except Exception as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {e}'}


def _dir_size_mb(path):
    total = 0
    for root, _d, files in os.walk(path):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return round(total / 1048576, 1)


def _is_default_config(path):
    """判断副本配置是否还是「未改动过的默认值」。

    做法：与 core/config.py 里的 DEFAULTS 比对关键字段。
    全部一致 → 认为没人改过 → 可以安全覆盖。
    """
    try:
        with open(path, encoding='utf-8') as f:
            cur = json.load(f)
    except (OSError, json.JSONDecodeError):
        return True         # 读不出来就当默认，可覆盖

    # 在子进程里拿 DEFAULTS，避免污染当前进程配置缓存
    code = (
        'import sys, json\n'
        f'sys.path.insert(0, {_proj()!r})\n'
        'from core import config as CFG\n'
        'd = CFG.DEFAULTS if hasattr(CFG, "DEFAULTS") else {}\n'
        'print(json.dumps(d, ensure_ascii=False))\n'
    )
    try:
        r = subprocess.run(
            [sys.executable, '-c', code], cwd=_proj(),
            capture_output=True, text=True, timeout=30,
            encoding='utf-8', errors='replace',
            env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        defaults = json.loads(r.stdout) if r.stdout.strip() else {}
    except Exception:
        return False        # 拿不到默认值 → 保守不覆盖

    if not defaults:
        return False

    # 比对几个能反映「是否被配置过」的关键字段
    for sec in ('working', 'scoring', 'embedding'):
        dv = defaults.get(sec) or {}
        cv = cur.get(sec) or {}
        for k in ('model', 'url'):
            if k in dv and dv.get(k) != cv.get(k):
                return False    # 有差异 = 被配置过
    return True


def ensure(wt, force_copy_db=False, progress=None, source_root=None):
    """确保副本有完整的运行环境。

    @param wt              worktree 路径
    @param force_copy_db   强制重新复制 rag.db（默认已存在则跳过）
    @param progress        进度回调 fn(dict)
    """
    wt = os.path.abspath(wt or '')
    # ★ 源目录必须显式给，不能靠 GP.PROJECT_DIR：
    #   从副本内部调用时 PROJECT_DIR 会解析成副本自身，
    #   导致 wt == _proj() 成立、直接提前返回「这是主工作副本」。
    #   调用方（在基线主副本里跑）应传 source_root=<主副本路径>。
    # 源目录优先级：显式参数 > 环境变量 > GP.PROJECT_DIR
    # （从 worktree 内调用时 PROJECT_DIR 会解析成 worktree 自身，
    #   所以调用方应设 GLASSBOX_SOURCE_ROOT 或显式传参）
    _src = (source_root
            or os.environ.get('GLASSBOX_SOURCE_ROOT')
            or _proj())
    src_root = os.path.abspath(_src)
    src_gb = _glassbox(src_root)
    dst_gb = _glassbox(wt)

    def _p(step, ok, note, **kw):
        if progress:
            try:
                progress({'step': step, 'ok': ok, 'note': note, **kw})
            except Exception:
                pass

    result = {
        'ok': False,
        'worktree': wt,
        'source': src_gb,
        'target': dst_gb,
        'shared': [],
        'copied': [],
        'skipped': [],
        'errors': [],
    }

    if wt == src_root:
        result['error'] = ('wt 与源目录相同（这是主工作副本），无需准备。'
                           '若要把主副本的环境共享给 worktree，'
                           '请显式传 source_root=<主副本路径>')
        return result
    if not os.path.isdir(wt):
        result['error'] = f'副本不存在: {wt}'
        return result

    os.makedirs(dst_gb, exist_ok=True)

    # ══ ① 只读大目录 → junction ══
    for name in SHARED_DIRS:
        src = os.path.join(src_gb, name)
        dst = os.path.join(dst_gb, name)
        if not os.path.isdir(src):
            result['skipped'].append(f'{name}/（源不存在）')
            continue
        if os.path.exists(dst):
            if _is_junction(dst):
                result['skipped'].append(f'{name}/（已是联结）')
            else:
                result['skipped'].append(f'{name}/（本地已存在）')
            continue

        r = _make_junction(dst, src)
        if r['ok']:
            mb = _dir_size_mb(src)
            result['shared'].append({'name': name, 'sizeMB': mb})
            _p('share', True, f'{name}/ 联结共享 {mb}MB（不占额外空间）')
        else:
            result['errors'].append(f'{name}: {r}')
            _p('share', False, f'{name}/ 失败: {r.get("error") or r.get("note")}')

    # ══ ② 只读单文件 → junction ══
    for name in SHARED_FILES:
        src = os.path.join(src_gb, name)
        dst = os.path.join(dst_gb, name)
        if not os.path.exists(src):
            result['skipped'].append(f'{name}（源不存在）')
            continue
        if os.path.exists(dst):
            result['skipped'].append(f'{name}（已存在）')
            continue
        try:
            os.link(src, dst)      # 硬链接：同盘、零空间
            result['shared'].append(
                {'name': name,
                 'sizeMB': round(os.path.getsize(src) / 1048576, 1)})
            _p('share', True, f'{name} 硬链接共享')
        except OSError:
            # 跨盘或不支持硬链接 → 复制
            try:
                shutil.copy2(src, dst)
                result['copied'].append(name)
                _p('copy', True, f'{name} 复制完成')
            except OSError as e:
                result['errors'].append(f'{name}: {e}')

    # ══ ③ 可写数据 → 真实复制 ══
    #    副本必须有自己的库（用户要求「数据库也应该有副本」）。
    #    但空库没意义 —— 如果副本的 rag.db 明显小于源库，
    #    视为「未初始化」，用源库覆盖，这样副本有真实数据可查。
    for name in COPIED_FILES:
        src = os.path.join(src_gb, name)
        dst = os.path.join(dst_gb, name)
        if not os.path.exists(src):
            result['skipped'].append(f'{name}（源不存在）')
            continue

        src_mb = round(os.path.getsize(src) / 1048576, 1)
        dst_mb = (round(os.path.getsize(dst) / 1048576, 1)
                  if os.path.exists(dst) else -1)

        need = force_copy_db
        if not os.path.exists(dst):
            need = True
        elif dst_mb < src_mb * 0.5:
            # 副本库明显偏小 → 认为未初始化（git checkout 出来的空库）
            need = True
            _p('copy', True,
               f'{name} 副本仅 {dst_mb}MB（源 {src_mb}MB），重新复制')

        if not need:
            result['skipped'].append(f'{name}（已存在 {dst_mb}MB）')
            continue

        try:
            # 先删旧文件（Windows 下不能覆盖被占用的 sqlite）
            if os.path.exists(dst):
                try:
                    os.remove(dst)
                except OSError:
                    pass
            shutil.copy2(src, dst)
            mb = round(os.path.getsize(dst) / 1048576, 1)
            result['copied'].append(name)
            _p('copy', True, f'{name} 独立副本 {mb}MB')
        except OSError as e:
            result['errors'].append(f'{name}: {e}')
            _p('copy', False, f'{name} 复制失败: {e}')

    # ══ ④ 配置文件 → 继承主副本 ══
    #    副本必须与主副本行为一致，否则审查没有意义。
    #    但服务器首次启动若没配置会自动生成「默认配置」
    #    （默认 working.model 可能是余额不足的型号），
    #    所以：只要副本配置看起来还是默认值，就用主副本的覆盖。
    #    用户若在副本面板改过配置，就不再覆盖。
    for name in OPTIONAL_COPIED:
        src = os.path.join(src_gb, name)
        dst = os.path.join(dst_gb, name)
        if not os.path.exists(src):
            continue
        if not os.path.exists(dst):
            try:
                shutil.copy2(src, dst)
                result['copied'].append(name)
                _p('config', True, f'{name} 已继承主副本')
            except OSError as e:
                result['errors'].append(f'{name}: {e}')
            continue

        # 已存在 → 判断是否还是默认值
        if _is_default_config(dst):
            try:
                shutil.copy2(src, dst)
                result['copied'].append(f'{name}（覆盖默认值）')
                _p('config', True, f'{name} 是默认值，已用主副本配置覆盖')
            except OSError as e:
                result['errors'].append(f'{name}: {e}')
        else:
            result['skipped'].append(f'{name}（副本已自定义，保留）')

    # ══ ⑤ 验证：副本的路径解析必须全指向项目内 ══
    ver = verify(wt)
    result['verify'] = ver
    result['ok'] = ver.get('ok') and not result['errors']
    if result['ok']:
        _p('verify', True, '副本环境完整，全部指向项目内')
    else:
        _p('verify', False,
           '验证未通过: ' + '; '.join(ver.get('issues') or [])[:120])

    return result


def verify(wt):
    """验证副本的路径解析是否全在项目内。"""
    wt = os.path.abspath(wt or '')
    issues = []

    # 在子进程里跑，避免污染当前进程的模块缓存
    code = (
        'import sys, json\n'
        f'sys.path.insert(0, {wt!r})\n'
        'from core import paths as GP\n'
        'print(json.dumps(GP.describe(), ensure_ascii=False))\n'
    )
    try:
        r = subprocess.run(
            [sys.executable, '-c', code], cwd=wt,
            capture_output=True, text=True, timeout=60,
            encoding='utf-8', errors='replace',
            env={**os.environ, 'PYTHONIOENCODING': 'utf-8'})
        info = json.loads(r.stdout) if r.stdout.strip() else {}
    except Exception as e:
        return {'ok': False, 'issues': [f'探测失败: {e}']}

    if not info:
        return {'ok': False, 'issues': ['路径探测返回空']}

    # ① 数据目录必须在副本内
    dd = str(info.get('dataDir') or '')
    if not dd.startswith(wt):
        issues.append(f'数据目录在副本外: {dd}')

    # ② 数据库必须存在
    if not info.get('dbExists'):
        issues.append('数据库不存在')

    # ③ 模型来源必须是 project（不能是 legacy）
    src = str(info.get('modelSource') or '')
    if not src.startswith('project'):
        issues.append(f'模型来自项目外: {src[:60]}')
    if not info.get('projectModelReady'):
        issues.append('项目内模型未就绪')

    # ④ 模型目录必须在副本内
    md = str(info.get('modelDir') or '')
    if md and not md.startswith(wt):
        issues.append(f'模型目录在副本外: {md[:60]}')

    return {'ok': not issues, 'issues': issues,
            'dataDir': dd, 'dbExists': bool(info.get('dbExists')),
            'modelSource': src,
            'modelReady': bool(info.get('modelReady')),
            'projectModelReady': bool(info.get('projectModelReady'))}


def describe(info):
    """人类可读。"""
    if not info:
        return '（无结果）'
    lines = []
    v = info.get('verify') or {}
    lines.append(f"  {'✓' if info.get('ok') else '✗'} 副本环境"
                 f"{'完整' if info.get('ok') else '不完整'}")
    if info.get('shared'):
        for s in info['shared']:
            lines.append(f"    共享 {s['name']:<12} {s.get('sizeMB', 0):>7}MB"
                         f"（不占额外空间）")
    if info.get('copied'):
        lines.append(f"    独立复制: {', '.join(info['copied'])}")
    if info.get('skipped'):
        lines.append(f"    跳过: {', '.join(info['skipped'][:6])}")
    if v.get('issues'):
        for i in v['issues']:
            lines.append(f"    ✗ {i}")
    if info.get('errors'):
        for e in info['errors'][:3]:
            lines.append(f"    错误: {str(e)[:100]}")
    return '\n'.join(lines)


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    if len(sys.argv) < 2:
        print('用法: python core/selfevo/prepare.py <worktree路径>')
        sys.exit(2)

    r = ensure(sys.argv[1],
               progress=lambda x: print(
                   f"  [{x['step']:<7}] "
                   f"{'OK  ' if x['ok'] else 'FAIL'} {x['note'][:70]}"))
    print()
    print(describe(r))
    print()
    print(json.dumps(r.get('verify') or {}, ensure_ascii=False, indent=1))
    sys.exit(0 if r.get('ok') else 1)
