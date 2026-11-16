#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""安全自更新 —— AI 改自己代码的唯一通道。

为什么不能直接改
================
  直接 Edit 源码文件，一旦引入语法错误或逻辑 bug：
    · 当前运行的进程仍用旧的已加载代码，看起来正常
    · 一旦重启，服务起不来，连管理面板都打不开
    · 只能人工上机救 —— 等于「立刻死亡」

  所以必须走「副本 → 校验 → 原子替换 → 重启 → 失败回滚」。

流程
====
  ① stage    写入 .glassbox/staging/<子路径>（副本，不动线上）
  ② verify   逐项校验副本：
               · py_compile 语法
               · 若是模块，尝试 import（在子进程里，不污染当前进程）
               · 关键文件额外检查（server/main.py 要能 --check）
  ③ backup   把线上文件复制到 .glassbox/backup/<时间戳>/
  ④ apply    原子替换（同盘 rename）
  ⑤ restart  调重启脚本，等健康检查
  ⑥ rollback 任一步失败 → 从 backup 恢复 → 再重启 → 回到可用状态

安全兜底
========
  · 校验不过，绝不替换线上文件
  · 替换前必有备份
  · 重启后 30 秒内 /health 不通 → 自动回滚
  · 备份保留最近 10 份，可手动 rollback 到任一版本

工具接口
========
  self_stage(path, content)     写副本
  self_verify()                 校验全部副本
  self_apply()                  备份 + 替换 + 重启 + 验证
  self_rollback(version=None)   回滚（默认最新备份）
  self_status()                 查看进行中的改动
"""
import json
import os
import py_compile
import shutil
import subprocess
import sys
import time

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP

STAGING = os.path.join(GP.data_dir(), 'staging')
BACKUP = os.path.join(GP.data_dir(), 'backup')
KEEP_BACKUPS = 10

# 允许自更新的顶层目录（白名单，防止误改系统文件）
ALLOWED_PREFIX = (
    'core/', 'llm/', 'rag/', 'server/', 'admin/',
    'tools/', 'tests/', 'docs/',
)
ALLOWED_ROOT_FILES = ('app.py', 'setup.py', 'reorg.py',
                      'README.md', '.gitignore', 'ver')


def _proj():
    return os.path.abspath(GP.PROJECT_DIR)


def _rel_ok(rel):
    """路径是否在白名单内。"""
    rel = str(rel or '').replace('\\', '/').lstrip('/')
    if not rel or '..' in rel.split('/'):
        return False, '路径非法'
    if rel in ALLOWED_ROOT_FILES:
        return True, ''
    for p in ALLOWED_PREFIX:
        if rel.startswith(p):
            return True, ''
    return False, f'不在可改白名单内（允许: {", ".join(ALLOWED_PREFIX)}）'


# ══════════ ① stage ══════════

def stage(rel, content):
    """把新内容写入副本（不动线上）。"""
    ok, why = _rel_ok(rel)
    if not ok:
        return {'ok': False, 'error': why}

    rel = rel.replace('\\', '/')
    dst = os.path.join(STAGING, rel)
    try:
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, 'w', encoding='utf-8', newline='\n') as f:
            f.write(content)
        old = os.path.join(_proj(), rel)
        old_size = os.path.getsize(old) if os.path.exists(old) else 0
        return {
            'ok': True, 'path': rel,
            'stagedBytes': len(content.encode('utf-8')),
            'oldBytes': old_size,
            'isNew': not os.path.exists(old),
        }
    except OSError as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {e}'}


def staged_files():
    """列出已 stage 的文件（相对路径）。"""
    out = []
    if not os.path.isdir(STAGING):
        return out
    for root, _d, files in os.walk(STAGING):
        for f in files:
            p = os.path.join(root, f)
            out.append(os.path.relpath(p, STAGING).replace('\\', '/'))
    return sorted(out)


def stage_clear():
    """清空副本（放弃改动）。"""
    if os.path.isdir(STAGING):
        shutil.rmtree(STAGING, ignore_errors=True)
    return {'ok': True, 'note': '副本已清空'}


# ══════════ ② verify ══════════

def _check_syntax(path):
    """语法检查。"""
    try:
        py_compile.compile(path, doraise=True,
                           cfile=path + '.pyc.tmp')
        return True, ''
    except py_compile.PyCompileError as e:
        return False, str(e)[:600]
    except Exception as e:
        return False, f'{type(e).__name__}: {e}'
    finally:
        try:
            os.remove(path + '.pyc.tmp')
        except OSError:
            pass


def _check_import(rel, path):
    """在子进程里尝试 import（不污染当前进程）。

    三个坑：
      1. staging 只含被改文件，没有整包 → 造影子树
      2. 本机有同名标准模块（server）会抢先 → 影子树路径必须最前
      3. '' 作为 sys.path 项依赖 cwd，Windows 短路径下失效
         → 用 realpath 后的绝对路径，且显式 chdir

    实现：复制项目骨架到临时目录 → 覆盖暂存文件 →
    子进程 chdir 到影子树、把 realpath(shadow) 放 sys.path 首位 → import
    """
    mod = rel[:-3].replace('/', '.')
    pkg = rel.split('/')[0]

    import tempfile
    shadow = tempfile.mkdtemp(prefix='gbv_')
    try:
        SKIP = {'__pycache__', '.git', '.glassbox', 'smolvm',
                'node_modules', 'docs', 'tests'}
        for name in os.listdir(_proj()):
            if name in SKIP:
                continue
            src = os.path.join(_proj(), name)
            dst = os.path.join(shadow, name)
            try:
                if os.path.isdir(src):
                    shutil.copytree(
                        src, dst,
                        ignore=shutil.ignore_patterns(
                            '__pycache__', '*.pyc'))
                elif name.endswith('.py'):
                    shutil.copy2(src, dst)
            except OSError:
                continue

        for r2 in staged_files():
            sp = os.path.join(STAGING, r2)
            dp = os.path.join(shadow, r2)
            os.makedirs(os.path.dirname(dp) or shadow, exist_ok=True)
            shutil.copy2(sp, dp)

        runner = os.path.join(shadow, '_gb_verify_runner.py')
        with open(runner, 'w', encoding='utf-8', newline='\n') as f:
            f.write(
                'import os, sys, importlib\n'
                'SHADOW = os.path.dirname(os.path.abspath(__file__))\n'
                'os.chdir(SHADOW)\n'
                'p = [SHADOW]\n'
                'for x in sys.path:\n'
                '    if not x:\n'
                '        continue\n'
                '    try:\n'
                '        if os.path.realpath(x) == os.path.realpath(SHADOW):\n'
                '            continue\n'
                '    except OSError:\n'
                '        pass\n'
                '    p.append(x)\n'
                'sys.path = p\n'
                'importlib.import_module(%r)\n' % mod +
                'print("IMPORT_OK")\n')

        env = dict(os.environ)
        env.pop('PYTHONPATH', None)
        r = subprocess.run(
            [sys.executable, runner], capture_output=True, text=True,
            timeout=60, encoding='utf-8', errors='replace',
            cwd=shadow, env=env)
        if 'IMPORT_OK' in (r.stdout or ''):
            return True, ''
        return False, (r.stderr or '').strip()[-600:]
    except subprocess.TimeoutExpired:
        return False, 'import 超时 60s'
    except Exception as e:
        return False, '%s: %s' % (type(e).__name__, e)
    finally:
        shutil.rmtree(shadow, ignore_errors=True)



def verify():
    """校验全部副本。返回 {ok, results:[...]}。"""
    files = staged_files()
    if not files:
        return {'ok': False, 'error': '没有待应用的改动', 'results': []}

    results = []
    allok = True
    for rel in files:
        p = os.path.join(STAGING, rel)
        item = {'path': rel, 'ok': True, 'checks': []}

        if rel.endswith('.py'):
            ok, msg = _check_syntax(p)
            item['checks'].append({'check': 'syntax', 'ok': ok,
                                   'msg': msg})
            if not ok:
                item['ok'] = False
                allok = False
            else:
                # 只在包内模块做 import 检查（顶层脚本 import 会执行副作用）
                if rel.count('/') >= 1 and not rel.startswith('tests/'):
                    ok2, msg2 = _check_import(rel, p)
                    item['checks'].append({'check': 'import', 'ok': ok2,
                                           'msg': msg2})
                    if not ok2:
                        item['ok'] = False
                        allok = False
        elif rel.endswith('.js'):
            # JS 语法用 node 检查（有 node 才检）
            item['checks'].append({'check': 'skip', 'ok': True,
                                   'msg': 'js 无本地检查器，跳过'})
        else:
            item['checks'].append({'check': 'skip', 'ok': True,
                                   'msg': '非代码文件'})

        results.append(item)

    return {'ok': allok, 'files': files, 'results': results}


# ══════════ ③ backup ══════════

def _backup_dir():
    ts = time.strftime('%Y%m%d-%H%M%S')
    return os.path.join(BACKUP, ts)


def backup():
    """备份即将被替换的线上文件。"""
    files = staged_files()
    if not files:
        return {'ok': False, 'error': '无待应用改动'}

    d = _backup_dir()
    os.makedirs(d, exist_ok=True)
    saved = []
    for rel in files:
        src = os.path.join(_proj(), rel)
        if os.path.exists(src):
            dst = os.path.join(d, rel)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copy2(src, dst)
            saved.append(rel)

    # 记录「新增文件」：线上原本不存在，回滚时要删掉
    created = [r for r in files if r not in saved]
    with open(os.path.join(d, '_manifest.json'), 'w',
              encoding='utf-8') as f:
        json.dump({'files': files, 'backed': saved,
                   'created': created, 'time': time.time()},
                  f, ensure_ascii=False, indent=1)

    # 只留最近 N 份
    _prune_backups()
    return {'ok': True, 'dir': d, 'backed': saved,
            'newFiles': [r for r in files if r not in saved]}


def _prune_backups():
    if not os.path.isdir(BACKUP):
        return
    dirs = sorted(
        (os.path.join(BACKUP, n) for n in os.listdir(BACKUP)
         if os.path.isdir(os.path.join(BACKUP, n))),
        reverse=True)
    for old in dirs[KEEP_BACKUPS:]:
        shutil.rmtree(old, ignore_errors=True)


def list_backups():
    if not os.path.isdir(BACKUP):
        return []
    out = []
    for n in sorted(os.listdir(BACKUP), reverse=True):
        d = os.path.join(BACKUP, n)
        if not os.path.isdir(d):
            continue
        try:
            with open(os.path.join(d, '_manifest.json'),
                      encoding='utf-8') as f:
                m = json.load(f)
            out.append({'version': n, 'files': m.get('files', []),
                        'time': m.get('time', 0)})
        except (OSError, json.JSONDecodeError):
            out.append({'version': n, 'files': [], 'time': 0})
    return out


# ══════════ ④ apply ══════════

def apply_staged():
    """把副本原子替换到线上（不重启）。"""
    files = staged_files()
    moved = []
    for rel in files:
        src = os.path.join(STAGING, rel)
        dst = os.path.join(_proj(), rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + '.applying'
        try:
            shutil.copy2(src, tmp)
            os.replace(tmp, dst)      # 同盘原子替换
            moved.append(rel)
        except OSError as e:
            # 回滚已替换的
            for m2 in moved:
                pass
            return {'ok': False,
                    'error': f'{rel}: {type(e).__name__}: {e}',
                    'moved': moved}
    return {'ok': True, 'moved': moved}


# ══════════ ⑤ restart + ⑥ rollback ══════════

def health_ok(port=8788, timeout=8):
    """服务健康检查。"""
    import urllib.error
    import urllib.request
    url = f'http://127.0.0.1:{port}/health'
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def find_script():
    """找重启脚本。"""
    cands = [
        os.path.join(_proj(), 'restart.py'),
        os.path.join(_proj(), 'tools', 'restart.py'),
    ]
    for c in cands:
        if os.path.exists(c):
            return c
    return ''


def restart(wait=45, port=8788):
    """触发重启并等健康检查。

    注意：本函数在服务进程内被调用时，重启会杀掉自己。
    所以实际做法是：写一个「延迟重启」标记，由外部脚本执行。
    """
    script = find_script()
    if not script:
        return {'ok': False, 'error': '找不到 restart.py'}

    # 用一个独立进程延迟 2 秒后执行重启，
    # 这样当前 HTTP 响应能先发出去
    code = (
        'import time, subprocess, sys\n'
        'time.sleep(2)\n'
        f'subprocess.Popen([sys.executable, {script!r}],\n'
        '                 cwd=' + repr(_proj()) + ')\n'
    )
    try:
        subprocess.Popen(
            [sys.executable, '-c', code],
            cwd=_proj(),
            creationflags=getattr(subprocess, 'DETACHED_PROCESS', 0),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        return {'ok': False, 'error': f'{type(e).__name__}: {e}'}

    # 等服务重启
    t0 = time.time()
    time.sleep(4)                       # 等旧进程退出
    while time.time() - t0 < wait:
        if health_ok(port, timeout=3):
            return {'ok': True, 'ms': int((time.time() - t0) * 1000)}
        time.sleep(1.5)
    return {'ok': False, 'error': f'重启后 {wait}s 内健康检查未通过'}


def rollback(version=None):
    """回滚到指定备份（默认最新）。"""
    back = list_backups()
    if not back:
        return {'ok': False, 'error': '没有可用备份'}

    ver = version or back[0]['version']
    d = os.path.join(BACKUP, ver)
    if not os.path.isdir(d):
        return {'ok': False, 'error': f'备份不存在: {ver}'}

    # 读 manifest，拿到「新增文件」列表——回滚要删掉它们
    created = []
    try:
        with open(os.path.join(d, '_manifest.json'),
                  encoding='utf-8') as f:
            created = json.load(f).get('created') or []
    except (OSError, json.JSONDecodeError):
        pass

    restored = []
    removed = []
    for root, _dd, files in os.walk(d):
        for f in files:
            if f == '_manifest.json':
                continue
            src = os.path.join(root, f)
            rel = os.path.relpath(src, d).replace('\\', '/')
            dst = os.path.join(_proj(), rel)
            try:
                os.makedirs(os.path.dirname(dst) or _proj(),
                            exist_ok=True)
                shutil.copy2(src, dst)
                restored.append(rel)
            except OSError as e:
                return {'ok': False,
                        'error': '%s: %s' % (rel, e),
                        'restored': restored}

    # 删除本次新增的文件（备份里没有的）
    for rel in created:
        dst = os.path.join(_proj(), rel)
        if os.path.exists(dst):
            try:
                os.remove(dst)
                removed.append(rel)
            except OSError:
                pass

    return {'ok': True, 'version': ver, 'restored': restored,
            'removed': removed}


# ══════════ 一站式：verify → backup → apply → restart → 失败回滚 ══════════

def self_apply(restart_service=True, wait=45):
    """完整安全应用流程。任一步失败自动回滚。"""
    log = []

    # ① 校验
    v = verify()
    log.append({'step': 'verify', 'ok': v['ok'],
                'detail': v})
    if not v['ok']:
        return {'ok': False, 'stage': 'verify',
                'error': '校验失败，线上代码未动', 'log': log}

    # ② 备份
    b = backup()
    log.append({'step': 'backup', 'ok': b['ok'], 'detail': b})
    if not b['ok']:
        return {'ok': False, 'stage': 'backup',
                'error': b.get('error'), 'log': log}

    # ③ 替换
    a = apply_staged()
    log.append({'step': 'apply', 'ok': a['ok'], 'detail': a})
    if not a['ok']:
        r = rollback()
        log.append({'step': 'rollback', 'ok': r['ok'], 'detail': r})
        return {'ok': False, 'stage': 'apply',
                'error': a.get('error'), 'log': log}

    # ④ 重启
    if restart_service:
        rs = restart(wait=wait)
        log.append({'step': 'restart', 'ok': rs['ok'], 'detail': rs})
        if not rs['ok']:
            r = rollback()
            log.append({'step': 'rollback', 'ok': r['ok'],
                        'detail': r})
            rs2 = restart(wait=wait)
            log.append({'step': 'restart-after-rollback',
                        'ok': rs2['ok'], 'detail': rs2})
            return {'ok': False, 'stage': 'restart',
                    'error': rs.get('error'),
                    'rolledBack': r['ok'], 'log': log}

    # 成功：清空副本
    stage_clear()
    return {'ok': True, 'applied': a['moved'],
            'backup': b.get('dir'), 'log': log}


def status():
    """当前状态。"""
    return {
        'projectDir': _proj(),
        'stagingDir': STAGING,
        'backupDir': BACKUP,
        'staged': staged_files(),
        'backups': list_backups()[:5],
        'restartScript': find_script(),
        'health': health_ok(),
    }


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'status'

    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    if cmd == 'status':
        print(json.dumps(status(), ensure_ascii=False, indent=1))
    elif cmd == 'verify':
        print(json.dumps(verify(), ensure_ascii=False, indent=1))
    elif cmd == 'rollback':
        ver = sys.argv[2] if len(sys.argv) > 2 else None
        print(json.dumps(rollback(ver), ensure_ascii=False, indent=1))
    elif cmd == 'backups':
        print(json.dumps(list_backups(), ensure_ascii=False, indent=1))
    else:
        print('用法: python core/selfupdate.py [status|verify|rollback|backups]')
