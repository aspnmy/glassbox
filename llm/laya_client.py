#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""laya 决策模型客户端 —— 自托管 CPU 版。

laya 与 OpenAI 协议不同
=======================
  OpenAI:  POST /v1/chat/completions  → 生成文本
  laya:    POST /v1/systemone         → 类型化决策

laya 的三种 question 类型
=========================
  noul    二分类概率（0-1）。noul 越高表示"越倾向 yes"
          {"type":"noul","instructions":"判断文本"}
          响应 {"noul":0.79,"confidence":0.21}

  choice  多选分类
          {"type":"choice","instructions":"...","criteria":{"a":"描述","b":"描述"}}
          或 criteria 为字符串列表
          响应 {"choice":"a"}

  score   等级打分
          {"type":"score","instructions":"...","criteria":["低","中","高"]}
          响应 {"score":1}

部署（自托管 CPU）
==================
  git clone https://github.com/aspnmy/laya-cpu-docker.git
  cd laya-cpu-docker
  docker compose up -d

  镜像 ghcr.io/aspnmy/laya-cpu:0.4.31-165（权重已烘焙，2.3GB）
  端口 8000，内存峰值 4-5GB
  健康检查 GET /health

实测延迟（本机网段）
====================
  10.168.3.123:58181  138ms（快）
  10.168.3.165:58181  721ms（慢 5.2x）
  两节点结果 100% 一致（确定性推理）

用法（CLI）
===========
  python laya_client.py --health
  python laya_client.py --noul "帮我改一下 py 项目"
  python laya_client.py --choice "这段文本属于哪类" --labels "编程,文档,运维"
  python laya_client.py --score "复杂度评估" --levels "简单,中等,复杂"

用法（模块）
============
  from llm.laya_client import LayaClient
  c = LayaClient('http://10.168.3.123:58181')
  r = c.noul('帮我改一下 py 项目')
  print(r['noul'], r['confidence'])
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import argparse
import json
import sys
import time
import urllib.error
import urllib.request

DEFAULT_URL = 'http://127.0.0.1:8000'
DEFAULT_SK = 'sk-laya'


class LayaError(Exception):
    pass


class LayaClient:
    """laya-serve 客户端。

    支持多节点故障转移：构造时给列表，请求失败自动切下一个。
    """

    def __init__(self, url=None, sk=None, timeout=30, fallbacks=None):
        """url 可以是单个地址或地址列表。"""
        urls = []
        if isinstance(url, (list, tuple)):
            urls = [str(u).rstrip('/') for u in url if u]
        elif url:
            urls = [str(url).rstrip('/')]
        else:
            urls = [DEFAULT_URL]

        # 追加备选节点
        for f in (fallbacks or []):
            f = str(f).rstrip('/')
            if f and f not in urls:
                urls.append(f)

        self.urls = urls
        self.sk = str(sk if sk is not None else DEFAULT_SK)
        self.timeout = timeout
        self.last_error = ''

    # ── 底层请求（含故障转移）──
    def _post(self, payload, timeout=None):
        to = timeout or self.timeout
        errors = []

        for base in self.urls:
            url = base + '/v1/systemone'
            headers = {'Content-Type': 'application/json'}
            if self.sk:
                headers['Authorization'] = 'Bearer ' + self.sk
            req = urllib.request.Request(
                url,
                data=json.dumps(payload, ensure_ascii=False).encode('utf-8'),
                headers=headers, method='POST')
            t0 = time.time()
            try:
                with urllib.request.urlopen(req, timeout=to) as r:
                    d = json.loads(r.read().decode('utf-8', 'replace'))
                d['_elapsedMs'] = int((time.time() - t0) * 1000)
                d['_node'] = base
                self.last_error = ''
                return d
            except urllib.error.HTTPError as e:
                body = ''
                try:
                    body = e.read().decode('utf-8', 'replace')[:200]
                except Exception:
                    pass
                errors.append(f'{base} HTTP {e.code} {body}')
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                errors.append(f'{base} {type(e).__name__}: {str(e)[:80]}')
            except json.JSONDecodeError as e:
                errors.append(f'{base} JSON 解析失败: {e}')

        self.last_error = ' | '.join(errors)
        raise LayaError(f'全部节点失败: {self.last_error}')

    # ── 健康检查 ──
    def health(self, timeout=10):
        """检查每个节点健康状态。返回 [{url, ok, ms, info}]。"""
        out = []
        for base in self.urls:
            t0 = time.time()
            try:
                with urllib.request.urlopen(base + '/health',
                                            timeout=timeout) as r:
                    d = json.loads(r.read().decode('utf-8', 'replace'))
                out.append({
                    'url': base, 'ok': True,
                    'ms': int((time.time() - t0) * 1000),
                    'info': d if isinstance(d, dict) else {},
                })
            except Exception as e:
                out.append({
                    'url': base, 'ok': False,
                    'ms': int((time.time() - t0) * 1000),
                    'error': f'{type(e).__name__}: {str(e)[:80]}',
                })
        return out

    # ── 三种 question ──
    def noul(self, text, qid='q1', state='default', timeout=None):
        """二分类决策。

        返回 {'noul': 0.79, 'confidence': 0.21, 'yes': True}
        noul 值越高越倾向 yes；yes 判定阈值为 0.5。
        """
        d = self._post({
            'state': state,
            'questions': {qid: {'type': 'noul', 'instructions': text}},
        }, timeout)
        ans = (d.get('answers') or {}).get(qid) or {}
        v = float(ans.get('noul') or 0.0)
        return {
            'noul': v,
            'confidence': float(ans.get('confidence') or 0.0),
            'yes': v > 0.5,
            'node': d.get('_node'),
            'ms': d.get('_elapsedMs'),
            'usage': d.get('usage') or {},
            'routing': d.get('routing') or {},
            'raw': d,
        }

    def choice(self, text, labels, qid='q1', state='default',
               timeout=None, descriptions=None):
        """多选分类。

        labels: 标签列表，如 ['编程','文档','运维']
        descriptions: 可选，{label: 描述}
        返回 {'choice': '编程', 'index': 0, ...}
        """
        labels = list(labels or [])
        if not labels:
            raise ValueError('choice 需要至少一个标签')

        if descriptions and isinstance(descriptions, dict):
            criteria = {k: str(descriptions.get(k, k)) for k in labels}
        else:
            criteria = labels

        d = self._post({
            'state': state,
            'questions': {qid: {
                'type': 'choice',
                'instructions': text,
                'criteria': criteria,
            }},
        }, timeout)
        ans = (d.get('answers') or {}).get(qid) or {}
        ch = ans.get('choice')
        idx = labels.index(ch) if ch in labels else -1
        return {
            'choice': ch, 'index': idx, 'labels': labels,
            'node': d.get('_node'), 'ms': d.get('_elapsedMs'),
            'usage': d.get('usage') or {}, 'raw': d,
        }

    def score(self, text, levels, qid='q1', state='default', timeout=None):
        """等级打分。

        levels: 等级描述列表，index 0 为最低
        返回 {'score': 1, 'level': '中等', ...}
        """
        levels = list(levels or [])
        if not levels:
            raise ValueError('score 需要至少一个等级')

        d = self._post({
            'state': state,
            'questions': {qid: {
                'type': 'score',
                'instructions': text,
                'criteria': levels,
            }},
        }, timeout)
        ans = (d.get('answers') or {}).get(qid) or {}
        sc = ans.get('score')
        idx = int(sc) if isinstance(sc, (int, float)) else -1
        lv = levels[idx] if 0 <= idx < len(levels) else None
        return {
            'score': idx, 'level': lv, 'levels': levels,
            'node': d.get('_node'), 'ms': d.get('_elapsedMs'),
            'usage': d.get('usage') or {}, 'raw': d,
        }


# ── 便捷函数 ─────────────────────────────────────────────
def from_config(cfg=None):
    """按 GlassBox 配置构造客户端（读 governance.laya 段）。"""
    if cfg is None:
        try:
            from core import config as CFG
            cfg = CFG.load()
        except Exception:
            cfg = {}
    lay = (cfg.get('governance') or {}).get('laya') or {}
    url = lay.get('url') or DEFAULT_URL
    fallback = lay.get('fallbackUrl') or None
    return LayaClient(
        url, lay.get('sk') or DEFAULT_SK,
        timeout=int(lay.get('timeoutSec') or 30),
        fallbacks=[fallback] if fallback else None)


def main():
    ap = argparse.ArgumentParser(description='laya 决策模型客户端')
    ap.add_argument('--url', default=DEFAULT_URL)
    ap.add_argument('--sk', default=DEFAULT_SK)
    ap.add_argument('--fallback', default=None, help='备用节点地址')
    ap.add_argument('--timeout', type=int, default=30)

    ap.add_argument('--health', action='store_true', help='健康检查')
    ap.add_argument('--noul', default=None, help='二分类判断')
    ap.add_argument('--choice', default=None, help='多选分类的判断文本')
    ap.add_argument('--labels', default='', help='choice 的标签，逗号分隔')
    ap.add_argument('--score', default=None, help='等级打分的判断文本')
    ap.add_argument('--levels', default='', help='score 的等级，逗号分隔')
    a = ap.parse_args()

    c = LayaClient(a.url, a.sk, timeout=a.timeout,
                   fallbacks=[a.fallback] if a.fallback else None)

    if a.health:
        for h in c.health():
            if h['ok']:
                print(f"  ✓ {h['url']}  {h['ms']}ms  {h.get('info')}")
            else:
                print(f"  ✗ {h['url']}  {h.get('error')}")
        return 0

    if a.noul:
        r = c.noul(a.noul)
        print(f"noul={r['noul']:.4f}  confidence={r['confidence']:.4f}  "
              f"yes={r['yes']}")
        print(f"节点={r['node']}  耗时={r['ms']}ms  "
              f"tokens={(r['usage'] or {}).get('input_tokens')}")
        return 0

    if a.choice:
        labels = [x.strip() for x in a.labels.split(',') if x.strip()]
        if not labels:
            print('需要 --labels')
            return 1
        r = c.choice(a.choice, labels)
        print(f"choice={r['choice']}  index={r['index']}")
        print(f"节点={r['node']}  耗时={r['ms']}ms")
        return 0

    if a.score:
        levels = [x.strip() for x in a.levels.split(',') if x.strip()]
        if not levels:
            print('需要 --levels')
            return 1
        r = c.score(a.score, levels)
        print(f"score={r['score']}  level={r['level']}")
        print(f"节点={r['node']}  耗时={r['ms']}ms")
        return 0

    ap.print_help()
    return 0


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
