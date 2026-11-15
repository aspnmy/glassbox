#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""向量模型统一接口 —— 支持本地 ONNX 与外部 OpenAI 兼容 API。

两种后端
========
  local   本机 ONNX 推理（Qwen3-Embedding-0.6B）
          · 离线可用，不消耗 API 额度
          · 首次加载约 3 秒，单条约 250ms
          · 需要 596MB 模型文件

  remote  外部 OpenAI 兼容 API
          · 无需本地模型，适合磁盘紧张或想用更强模型
          · 需要 baseURL + sk + model
          · 走 HTTP，有网络与额度成本

配置示例
========
  # 本地
  {"provider": "local", "modelDir": "", "dim": 1024}

  # 外部 OpenAI
  {"provider": "remote",
   "url": "http://10.168.3.123:31400/v1",
   "sk": "sk-xxx",
   "model": "text-embedding-3-small",
   "dim": 1536}

  # 外部（如 Ollama）
  {"provider": "remote",
   "url": "http://127.0.0.1:11434/v1",
   "sk": "ollama",
   "model": "nomic-embed-text",
   "dim": 768}

自动降级
========
  provider=auto 时：
    ① 尝试本地模型
    ② 本地不可用且有 remote 配置 → 用 remote
    ③ 都不可用 → 返回 None（调用方需处理）
"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import json
import os
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

_LOCAL = None          # 本地 Embedder 缓存
_LOCAL_FAILED = False


def _load_local(model_dir=None):
    """加载本地 ONNX 模型（带缓存）。失败返回 None。"""
    global _LOCAL, _LOCAL_FAILED
    if _LOCAL is not None:
        return _LOCAL
    if _LOCAL_FAILED:
        return None
    try:
        from llm import local_embedder
        _LOCAL = local_embedder.Embedder(model_dir=model_dir or None)
        return _LOCAL
    except Exception:
        _LOCAL_FAILED = True
        return None


def local_available(model_dir=None):
    """本地模型是否可用（不实际推理，只检查文件）。"""
    try:
        from llm import local_embedder
        d = model_dir or local_embedder.MODEL_DIR
        tok = os.path.join(d, 'tokenizer.json')
        if not os.path.exists(tok):
            return False
        onnx_dir = os.path.join(d, 'onnx')
        if not os.path.isdir(onnx_dir):
            return False
        return any(f.endswith('.onnx') for f in os.listdir(onnx_dir))
    except Exception:
        return False


class RemoteEmbedder:
    """外部 OpenAI 兼容 embedding API。"""

    # batch 默认 1：实测部分 embedding 服务（如 10.168.3.165:11888）
    # 批处理会污染向量（同一句在批次内与单条算出的向量 cos 仅 0.30-0.95）。
    # 单条请求确定性且正确，串行虽慢但可靠。
    def __init__(self, url, sk='', model='', dim=0, timeout=60, batch=1):
        u = str(url or '').rstrip('/')
        if not u:
            raise ValueError('remote embedding 需要 url')
        if not u.endswith('/v1'):
            u += '/v1'
        self.url = u + '/embeddings'
        self.sk = str(sk or '')
        self.model = str(model or '')
        self.dim_hint = int(dim or 0)
        self.timeout = timeout
        self.batch = max(1, int(batch))
        self._dim = None

    def _post(self, texts):
        body = {'input': texts}
        if self.model:
            body['model'] = self.model
        headers = {'Content-Type': 'application/json'}
        if self.sk:
            headers['Authorization'] = 'Bearer ' + self.sk
        req = urllib.request.Request(
            self.url,
            data=json.dumps(body, ensure_ascii=False).encode('utf-8'),
            headers=headers, method='POST')
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            d = json.loads(r.read().decode('utf-8', 'replace'))
        items = d.get('data') or []
        if not items:
            raise ValueError('embedding 响应无 data')
        # 按 index 排序，保证与输入同序
        items = sorted(items, key=lambda x: x.get('index', 0))
        return [it.get('embedding') or [] for it in items]

    def embed_documents(self, texts):
        out = []
        texts = list(texts or [])
        for i in range(0, len(texts), self.batch):
            chunk = texts[i:i + self.batch]
            out.extend(self._post(chunk))
        if out and self._dim is None:
            self._dim = len(out[0])
        return out

    def embed_query(self, text):
        r = self._post([text])
        if r and self._dim is None:
            self._dim = len(r[0])
        return r[0]

    def dim(self):
        if self._dim:
            return self._dim
        if self.dim_hint:
            return self.dim_hint
        try:
            return len(self.embed_query('dim probe'))
        except Exception:
            return 0


class Embedder:
    """统一入口：根据配置选择后端。

    用法：
        emb = Embedder(cfg['embedding'])
        vecs = emb.embed_documents(texts)
        vec  = emb.embed_query(text)
        emb.dim()
    """

    def __init__(self, cfg=None, force_local=False):
        cfg = cfg or {}
        provider = str(cfg.get('provider') or 'auto').lower()

        if force_local:
            provider = 'local'

        self.backend = None
        self.kind = 'none'
        self.error = ''

        # ① 显式 remote
        if provider == 'remote':
            try:
                self.backend = RemoteEmbedder(
                    cfg.get('url'), cfg.get('sk'), cfg.get('model'),
                    cfg.get('dim'), int(cfg.get('timeoutSec') or 60),
                    int(cfg.get('batch') or 1))
                self.kind = 'remote'
                return
            except Exception as e:
                self.error = f'remote 初始化失败: {e}'
                # 继续尝试本地（如果有）
                if provider != 'auto' and not cfg.get('fallbackLocal', True):
                    return

        # ② 显式 local 或 auto
        if provider in ('local', 'auto'):
            if local_available(cfg.get('modelDir')):
                emb = _load_local(cfg.get('modelDir'))
                if emb is not None:
                    self.backend = emb
                    self.kind = 'local'
                    return
                self.error = self.error or '本地模型加载失败'
            else:
                self.error = self.error or '本地模型文件缺失'

        # ③ auto 模式下回退 remote
        if provider == 'auto' and cfg.get('url'):
            try:
                self.backend = RemoteEmbedder(
                    cfg.get('url'), cfg.get('sk'), cfg.get('model'),
                    cfg.get('dim'), int(cfg.get('timeoutSec') or 60),
                    int(cfg.get('batch') or 1))
                self.kind = 'remote'
                self.error = ''
                return
            except Exception as e:
                self.error = f'remote 回退失败: {e}'

    # ── 代理到后端 ──
    def available(self):
        return self.backend is not None

    def embed_documents(self, texts):
        if not self.backend:
            raise RuntimeError(f'无可用向量后端: {self.error}')
        return self.backend.embed_documents(texts)

    def embed_query(self, text):
        if not self.backend:
            raise RuntimeError(f'无可用向量后端: {self.error}')
        return self.backend.embed_query(text)

    def dim(self):
        if not self.backend:
            return 0
        return self.backend.dim()


def probe(cfg=None):
    """探测向量后端状态，供面板显示。"""
    cfg = cfg or {}
    provider = str(cfg.get('provider') or 'auto').lower()

    local_ok = local_available(cfg.get('modelDir'))
    remote_ok = False
    remote_err = ''
    remote_dim = 0

    if cfg.get('url'):
        try:
            e = RemoteEmbedder(
                cfg.get('url'), cfg.get('sk'), cfg.get('model'),
                cfg.get('dim'), int(cfg.get('timeoutSec') or 20),
                int(cfg.get('batch') or 1))
            v = e.embed_query('probe')
            remote_dim = len(v)
            remote_ok = remote_dim > 0
        except Exception as ex:
            remote_err = f'{type(ex).__name__}: {str(ex)[:120]}'

    # 实际生效的后端（考虑可用性）
    emb = Embedder(cfg)
    effective = emb.kind
    err = emb.error

    # remote 初始化成功不代表可用：探测失败时降级
    if effective == 'remote' and not remote_ok:
        if local_ok:
            effective = 'local'
            err = f'remote 不可用已降级本地（{remote_err[:80]}）'
        else:
            effective = 'none'
            err = f'remote 不可用且本地缺失（{remote_err[:80]}）'

    return {
        'provider': provider,
        'local': {'available': local_ok,
                  'modelDir': cfg.get('modelDir') or '(自动检测)'},
        'remote': {'configured': bool(cfg.get('url')),
                   'available': remote_ok,
                   'url': cfg.get('url') or '',
                   'model': cfg.get('model') or '',
                   'dim': remote_dim,
                   'error': remote_err},
        'effective': effective,
        'ready': effective != 'none',
        'error': err,
    }


if __name__ == '__main__':
    import argparse
    ap = argparse.ArgumentParser(description='向量后端探测')
    ap.add_argument('--url', default=None)
    ap.add_argument('--sk', default=None)
    ap.add_argument('--model', default=None)
    ap.add_argument('--provider', default=None)
    a = ap.parse_args()

    from core import config as CFG
    cfg = dict(CFG.load().get('embedding') or {})
    if a.url is not None:
        cfg['url'] = a.url
    if a.sk is not None:
        cfg['sk'] = a.sk
    if a.model is not None:
        cfg['model'] = a.model
    if a.provider is not None:
        cfg['provider'] = a.provider

    r = probe(cfg)
    print(json.dumps(r, ensure_ascii=False, indent=1))
