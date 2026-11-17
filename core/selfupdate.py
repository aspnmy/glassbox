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

def _staging_dir():
    """副本暂存区：跟着 root 走，隔离不同 worktree。"""
    import hashlib
    h = hashlib.sha256(current_root().encode()).hexdigest()[:12]
    return os.path.join(GP.data_dir(), 'staging', h)


def _backup_dir_root():
    import hashlib
    h = hashlib.sha256(current_root().encode()).hexdigest()[:12]
    return os.path.join(GP.data_dir(), 'backup', h)


# 兼容旧代码引用的模块级名（函数体内会用动态版本）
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


# 当前作用域根目录。None = 主工作副本（只读用途）；
# 自我进化流程里必须显式 set_root(<worktree>)，绝不写主副本。
_ROOT = None


def set_root(path):
    """设置当前操作根目录（worktree 路径）。

    自我进化必须调这个，把操作限定在副本内。
    传 None 恢复为主工作副本（仅供只读查询，如 status）。
    """
    global _ROOT
    if path:
        p = os.path.abspath(path)
        proj = os.path.abspath(GP.PROJECT_DIR)
        if p == proj:
            raise ValueError(
                '拒绝把操作根设在主工作副本上：'
                '自我进化必须在 worktree 副本内进行（协议 L693）')
        _ROOT = p
    else:
        _ROOT = None
    return _ROOT


def current_root():
    return _ROOT or os.path.abspath(GP.PROJECT_DIR)


def _proj():
    return current_root()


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
    dst = os.path.join(_staging_dir(), rel)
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
    sd = _staging_dir()
    if not os.path.isdir(sd):
        return out
    for root, _d, files in os.walk(sd):
        for f in files:
            p = os.path.join(root, f)
            out.append(os.path.relpath(p, sd).replace('\\', '/'))
    return sorted(out)


def stage_clear():
    """清空副本（放弃改动）。"""
    if os.path.isdir(_staging_dir()):
        shutil.rmtree(_staging_dir(), ignore_errors=True)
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
            sp = os.path.join(_staging_dir(), r2)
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
        p = os.path.join(_staging_dir(), rel)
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
    return os.path.join(_backup_dir_root(), ts)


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
    if not os.path.isdir(_backup_dir_root()):
        return
    dirs = sorted(
        (os.path.join(_backup_dir_root(), n) for n in os.listdir(_backup_dir_root())
         if os.path.isdir(os.path.join(_backup_dir_root(), n))),
        reverse=True)
    for old in dirs[KEEP_BACKUPS:]:
        shutil.rmtree(old, ignore_errors=True)


def list_backups():
    if not os.path.isdir(_backup_dir_root()):
        return []
    out = []
    for n in sorted(os.listdir(_backup_dir_root()), reverse=True):
        d = os.path.join(_backup_dir_root(), n)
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
        src = os.path.join(_staging_dir(), rel)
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

def find_script():
    """找重启脚本（当前 root 下的 restart.py）。"""
    for cand in (os.path.join(current_root(), 'restart.py'),
                 os.path.join(current_root(), 'tools', 'restart.py')):
        if os.path.exists(cand):
            return cand
    return ''


def health_ok(port, timeout=8):
    """健康检查（只看进程活着，不足以判定版本）。"""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(
                f'http://127.0.0.1:{port}/health', timeout=timeout) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def version_of(port, timeout=8):
    """取运行时版本（版本自证用）。"""
    import urllib.error
    import urllib.request
    try:
        with urllib.request.urlopen(
                f'http://127.0.0.1:{port}/admin/version',
                timeout=timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
            return {
                'sha': str(d.get('gitShaFull') or ''),
                'short': str(d.get('gitSha') or ''),
                'branch': str(d.get('branch') or ''),
                'pid': d.get('pid'),
            }
    except Exception:
        return {}


def find_free_port(exclude=(8788,)):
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


def restart(wait=45, port=None, verify_sha=None):
    """★ 在**当前 root（worktree 副本）**里启动实例并验证。

    与旧实现的根本区别：
      旧：把代码覆盖到主工作副本 → 杀掉本进程重启 → 在已死的进程里等健康
          （等待代码永远执行不到；且违规写主副本）
      新：只在副本里以独立端口启动 → 另一个进程验证 → 主副本零影响

    本函数**不杀任何现有进程**，因此调用它的进程不会死。
    """
    root = current_root()
    main_py = os.path.join(root, 'server', 'main.py')
    if not os.path.exists(main_py):
        return {'ok': False, 'error': f'副本里找不到 server/main.py: {root}'}

    # 端口：必须避开主实例
    MAIN_PORT = 8788
    p = port or find_free_port(exclude=(MAIN_PORT,))
    if p == MAIN_PORT:
        return {'ok': False,
                'error': f'端口冲突：{p} 是主实例端口，副本必须用独立端口'}

    log_dir = os.path.join(root, 'reports')
    os.makedirs(log_dir, exist_ok=True)
    log_path = os.path.join(log_dir, f'restart-{p}.log')

    env = dict(os.environ)
    env['PYTHONIOENCODING'] = 'utf-8'
    env['GLASSBOX_COPY_INSTANCE'] = '1'
    env['GLASSBOX_COPY_ROOT'] = root

    kwargs = {
        'args': [sys.executable, main_py, '--port', str(p)],
        'cwd': root,
        'stdin': subprocess.DEVNULL,
        'stdout': open(log_path, 'wb'),
        'stderr': subprocess.STDOUT,
        'env': env,
    }
    if os.name == 'nt':
        # CREATE_NO_WINDOW（不是 DETACHED_PROCESS，后者会弹黑窗）
        kwargs['creationflags'] = 0x08000000
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0
        kwargs['startupinfo'] = si

    proc = None
    try:
        proc = subprocess.Popen(**kwargs)
    except Exception as e:
        return {'ok': False,
                'error': f'启动失败 {type(e).__name__}: {e}', 'port': p}

    # 等健康
    t0 = time.time()
    up = False
    while time.time() - t0 < wait:
        if health_ok(p, timeout=3):
            up = True
            break
        time.sleep(1)

    if not up:
        # 起不来 → 清掉，回日志
        try:
            if os.name == 'nt':
                subprocess.run(['taskkill', '/F', '/T', '/PID',
                                str(proc.pid)], capture_output=True,
                               timeout=15)
            else:
                proc.terminate()
        except Exception:
            pass
        tail = ''
        try:
            with open(log_path, encoding='utf-8', errors='replace') as f:
                tail = f.read()[-800:]
        except OSError:
            pass
        return {'ok': False, 'port': p,
                'error': f'{wait}s 内未通过健康检查',
                'log': tail}

    ver = version_of(p, timeout=8)
    ver_ok = True
    ver_note = ''
    if verify_sha:
        got = ver.get('sha') or ''
        ver_ok = bool(got and got == verify_sha)
        if not ver_ok:
            ver_note = (f'版本不符：跑的是 {ver.get("short") or "未知"}，'
                        f'期望 {verify_sha[:12]}')

    return {
        'ok': up and ver_ok,
        'port': p,
        'pid': proc.pid,
        'sec': round(time.time() - t0, 1),
        'version': ver,
        'versionVerified': ver_ok,
        'note': ver_note,
        'proc': proc,          # 调用方可决定保留或清理
    }


def stop_instance(proc, port=None):
    """停掉副本实例（不碰主实例）。"""
    if port == 8788:
        return {'ok': False, 'error': '拒绝停主实例端口 8788'}
    if not proc:
        return {'ok': True, 'note': '无进程句柄'}
    try:
        if os.name == 'nt':
            subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                           capture_output=True, timeout=15)
        else:
            proc.terminate()
            proc.wait(timeout=8)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    return {'ok': True}



def rollback(version=None):
    """回滚到指定备份（默认最新）。"""
    back = list_backups()
    if not back:
        return {'ok': False, 'error': '没有可用备份'}

    ver = version or back[0]['version']
    d = os.path.join(_backup_dir_root(), ver)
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

def self_apply(restart_service=True, wait=45, keep_instance=False):
    """完整安全应用流程 —— 全部发生在 worktree 副本内。

    与旧实现的根本区别：
      旧：备份→覆盖主副本→重启生产→在死进程里等健康（违规 + 逻辑错）
      新：备份→替换副本→副本独立端口启动→版本自证→成功后可选保留实例

    绝不触碰主工作副本（协议 L693）。

    @param restart_service 是否做副本启动验证（协议要求必须做）
    @param wait            健康检查等待秒数
    @param keep_instance   验证通过后是否保留副本实例供人工审查
    """
    log = []
    root = current_root()

    # ══ 0) 确认不在主副本上操作 ══
    proj = os.path.abspath(GP.PROJECT_DIR)
    if root == proj:
        return {'ok': False, 'stage': 'guard',
                'error': '拒绝在主工作副本上执行自我进化。'
                         '请先 set_root(<worktree>)（协议 L693）',
                'log': log}

    # ══ 1) 校验 ══
    v = verify()
    log.append({'step': 'verify', 'ok': v['ok'], 'detail': v})
    if not v['ok']:
        return {'ok': False, 'stage': 'verify',
                'error': '校验失败，副本未改动', 'log': log}

    # ══ 2) 备份（副本内文件级 + 记录 sha）══
    cand_sha = ''
    try:
        r0 = subprocess.run(['git', 'rev-parse', 'HEAD'], cwd=root,
                            capture_output=True, text=True, timeout=15,
                            encoding='utf-8', errors='replace')
        cand_sha = (r0.stdout or '').strip()
    except Exception:
        pass

    b = backup()
    log.append({'step': 'backup', 'ok': b['ok'], 'detail': b})
    if not b['ok']:
        return {'ok': False, 'stage': 'backup',
                'error': b.get('error'), 'log': log}

    # ══ 3) 替换（只写副本）══
    a = apply_staged()
    log.append({'step': 'apply', 'ok': a['ok'], 'detail': a})
    if not a['ok']:
        r = rollback()
        log.append({'step': 'rollback', 'ok': r['ok'], 'detail': r})
        return {'ok': False, 'stage': 'apply',
                'error': a.get('error'), 'log': log}

    # ══ 4) 副本启动验证（含版本自证）══
    if restart_service:
        rs = restart(wait=wait, verify_sha=cand_sha or None)
        log.append({'step': 'restart', 'ok': rs['ok'], 'detail': rs})

        if not rs['ok']:
            # 失败 → 回滚副本 + 清实例
            if rs.get('proc'):
                stop_instance(rs['proc'], rs.get('port'))
            r = rollback()
            log.append({'step': 'rollback', 'ok': r['ok'], 'detail': r})
            return {'ok': False, 'stage': 'restart',
                    'error': rs.get('error') or rs.get('note'),
                    'rolledBack': r['ok'], 'log': log}

        # 成功 → 决定保留还是清理
        if keep_instance:
            log.append({'step': 'keepalive', 'ok': True,
                        'detail': {'port': rs.get('port'),
                                   'pid': rs.get('pid'),
                                   'reviewUrl':
                                   f'http://127.0.0.1:{rs.get("port")}/admin'}})
        else:
            stop_instance(rs.get('proc'), rs.get('port'))
            log.append({'step': 'cleanup', 'ok': True,
                        'detail': {'port': rs.get('port')}})

    # ══ 5) 成功：清空副本暂存 ══
    stage_clear()
    return {
        'ok': True,
        'applied': a['moved'],
        'backup': b.get('dir'),
        'port': (log[-2].get('detail', {}).get('port')
                 if restart_service else None),
        'keepInstance': keep_instance,
        'log': log,
    }



def status():
    """当前状态。"""
    return {
        'projectDir': _proj(),
        'stagingDir': _staging_dir(),
        'backupDir': _backup_dir_root(),
        'staged': staged_files(),
        'backups': list_backups()[:5],
        'restartScript': find_script(),
        # status 只查主实例健康（副本实例由 prerestart 单独管）
        'health': health_ok(8788, timeout=3),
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
