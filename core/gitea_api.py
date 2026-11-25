#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Gitea API 客户端 —— 用于预 PR 自动提交。

为什么用 API 而不是 gh CLI
==========================
  · 本项目 remote 是内网 Gitea（10.168.3.165:3000），没有 gh
  · 不引入新依赖（纯 urllib）
  · Gitea API 完整支持 PR 创建、评论、合并状态查询

凭据来源（优先级）
==================
  1. 环境变量 GLASSBOX_GITEA_USER / GLASSBOX_GITEA_PASS
  2. 从 git remote URL 解析（本项目把凭据写在 remote 里）
  3. 配置文件 governance.giteaUser / giteaPass

安全
====
  · 凭据只在内存，不落日志
  · 所有请求走内网 HTTP（该项目既有约定）
  · 只做 PR 相关操作，不做合并（G-O8：合并权在人工）
"""
import base64
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

from core import paths as GP


def _proj():
    return os.path.abspath(GP.PROJECT_DIR)


def _git(*args, cwd=None):
    import subprocess
    r = subprocess.run(['git'] + list(args), cwd=cwd or _proj(),
                       capture_output=True, text=True, timeout=30,
                       encoding='utf-8', errors='replace')
    return r.stdout.strip() if r.returncode == 0 else ''


def parse_remote(url):
    """从 remote URL 解析 (host, owner, repo, user, pass)。

    支持：
      http://user:pass@host:port/owner/repo.git
      https://host/owner/repo.git
    """
    u = str(url or '').strip()
    if not u:
        return None

    # 取 userinfo
    user = pwd = ''
    m = re.match(r'^https?://([^@/]+)@', u)
    if m:
        ui = m.group(1)
        if ':' in ui:
            user, pwd = ui.split(':', 1)
            user = urllib.parse.unquote(user)
            pwd = urllib.parse.unquote(pwd)

    # 去掉 userinfo
    clean = re.sub(r'^(https?://)[^@/]+@', r'\1', u)

    m2 = re.match(r'^https?://([^/:]+)(?::(\d+))?/(.+?)(?:\.git)?/?$',
                  clean)
    if not m2:
        return None
    host, port, path = m2.group(1), m2.group(2), m2.group(3)
    parts = [x for x in path.split('/') if x]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]

    base = f'http://{host}' + (f':{port}' if port else '')
    return {
        'base': base,
        'api': base + '/api/v1',
        'owner': owner,
        'repo': repo,
        'user': user,
        'pass': pwd,
        'full': f'{owner}/{repo}',
    }


def _credentials():
    """取凭据。"""
    user = os.environ.get('GLASSBOX_GITEA_USER', '')
    pwd = os.environ.get('GLASSBOX_GITEA_PASS', '')

    info = parse_remote(_git('remote', 'get-url', 'origin'))
    if info:
        user = user or info.get('user', '')
        pwd = pwd or info.get('pass', '')

    if not user or not pwd:
        try:
            from core import config as CFG
            g = (CFG.load().get('governance') or {})
            user = user or str(g.get('giteaUser') or '')
            pwd = pwd or str(g.get('giteaPass') or '')
        except Exception:
            pass

    return user, pwd


class Gitea:
    """最小可用的 Gitea API 客户端。"""

    def __init__(self, remote_url=None):
        info = parse_remote(remote_url or
                            _git('remote', 'get-url', 'origin'))
        if not info:
            raise ValueError('无法解析 git remote，请检查 origin')
        self.info = info
        self.api = info['api']
        u, p = _credentials()
        self._auth = ''
        if u and p:
            b = base64.b64encode(f'{u}:{p}'.encode()).decode()
            self._auth = 'Basic ' + b

    # ── 底层请求 ──

    def _req(self, method, path, body=None, timeout=30):
        url = self.api + path
        data = None
        headers = {'Accept': 'application/json'}
        if self._auth:
            headers['Authorization'] = self._auth
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode()
            headers['Content-Type'] = 'application/json'

        req = urllib.request.Request(url, data=data, method=method,
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
                txt = raw.decode('utf-8', 'replace')
                try:
                    return r.status, json.loads(txt) if txt else {}
                except json.JSONDecodeError:
                    return r.status, {'raw': txt}
        except urllib.error.HTTPError as e:
            txt = e.read().decode('utf-8', 'replace')
            try:
                return e.code, json.loads(txt)
            except json.JSONDecodeError:
                return e.code, {'raw': txt}
        except (urllib.error.URLError, OSError) as e:
            return 0, {'error': f'{type(e).__name__}: {e}'}

    # ── 读 ──

    def version(self):
        st, d = self._req('GET', '/version')
        return d if st == 200 else {'error': d}

    def repo(self):
        st, d = self._req('GET', f"/repos/{self.info['full']}")
        return d if st == 200 else {'error': d, 'status': st}

    def branches(self):
        st, d = self._req(
            'GET', f"/repos/{self.info['full']}/branches?limit=50")
        return d if st == 200 and isinstance(d, list) else []

    def branch_sha(self, name):
        for b in self.branches():
            if b.get('name') == name:
                return (b.get('commit') or {}).get('id', '')
        return ''

    def pulls(self, state='open', limit=20):
        st, d = self._req(
            'GET',
            f"/repos/{self.info['full']}/pulls?state={state}&limit={limit}")
        return d if st == 200 and isinstance(d, list) else []

    def pull(self, number):
        st, d = self._req(
            'GET', f"/repos/{self.info['full']}/pulls/{number}")
        return d if st == 200 else {'error': d, 'status': st}

    # ── 写（仅 PR 相关，不做合并）──

    def create_pull(self, head, base, title, body, timeout=60):
        """创建 PR。head/base 都是分支名。"""
        st, d = self._req(
            'POST', f"/repos/{self.info['full']}/pulls",
            body={'head': head, 'base': base,
                  'title': title, 'body': body},
            timeout=timeout)
        return {'ok': st in (200, 201), 'status': st, 'data': d}

    def comment_pull(self, number, body):
        st, d = self._req(
            'POST',
            f"/repos/{self.info['full']}/issues/{number}/comments",
            body={'body': body})
        return {'ok': st in (200, 201), 'status': st, 'data': d}

    def pull_state(self, number):
        """PR 状态：open / closed / merged / unknown。"""
        d = self.pull(number)
        if d.get('error'):
            return 'unknown'
        if d.get('merged'):
            return 'merged'
        return str(d.get('state') or 'unknown').lower()

    # ── 合并闸门查询（不执行）──

    def can_merge(self, number):
        """查询 PR 是否可合并（不代表 AI 有权合并）。"""
        d = self.pull(number)
        if d.get('error'):
            return {'mergeable': None, 'error': d}
        return {
            'mergeable': d.get('mergeable'),
            'merged': d.get('merged', False),
            'state': d.get('state'),
            'head': ((d.get('head') or {}).get('ref')),
            'base': ((d.get('base') or {}).get('ref')),
        }


def describe():
    """自检：连接、凭据、仓库、分支。"""
    try:
        g = Gitea()
    except ValueError as e:
        return {'ok': False, 'error': str(e)}

    out = {'ok': True, 'repo': g.info['full'],
           'api': g.api, 'auth': bool(g._auth)}
    v = g.version()
    out['version'] = v.get('version', '?')
    r = g.repo()
    if r.get('error'):
        out['ok'] = False
        out['error'] = f"仓库不可访问: {r}"
        return out
    out['defaultBranch'] = r.get('default_branch')
    out['hasPR'] = r.get('has_pull_requests')
    out['private'] = r.get('private')
    out['branches'] = [b.get('name') for b in g.branches()]
    out['openPulls'] = len(g.pulls('open'))
    return out


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass

    import json as _j
    print(_j.dumps(describe(), ensure_ascii=False, indent=1))
