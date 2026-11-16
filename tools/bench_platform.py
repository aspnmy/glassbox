#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨平台性能测量 —— 决定哪些组件值得放虚拟机。

为什么先测再定
==============
  直觉会说"Linux 都比 Windows 快"，但这是错的。
  不同任务类别差异巨大：

    · 进程创建  → Linux fork 快 10~50 倍，差距巨大
    · 小文件 IO → ext4 明显快于 NTFS
    · 纯 CPU 计算 → 完全一样（物理定律，虚拟化没加成）
    · 内存随机访问 → 一样
    · 网络往返  → 多一层反而更慢

  所以不能用"整体迁移"这种粗暴做法。必须按任务类别测量。

测量方法
========
  同一份脚本在 Windows 和 Linux 各跑一遍，输出 JSON。
  Linux 侧用 WSL Debian 当代理（QEMU VM 会略慢于 WSL，
  但性能特征一致，足以判断"值不值得迁"）。

指标
====
  spawn      进程启动 × 20
  pyStart    Python 解释器启动 × 5
  smallIO    100 个小文件写+读
  bigIO      1 个 10MB 文件写+读
  sqlite     1000 次插入 + 1000 次查询
  scandir    遍历 2000 个文件
  cpu        纯计算（浮点循环）
"""
import json
import os
import subprocess
import sys
import tempfile
import time


def now():
    return time.perf_counter()


def bench(name, fn, repeat=1):
    """跑一次或多次取平均。"""
    times = []
    for _ in range(repeat):
        t0 = now()
        fn()
        times.append((now() - t0) * 1000)
    return {'name': name, 'ms': round(sum(times) / len(times), 2),
            'min': round(min(times), 2), 'n': repeat}


def b_spawn():
    """进程启动开销。"""
    def once():
        subprocess.run(['echo', 'x'], capture_output=True,
                       shell=(os.name == 'nt'))
    return bench('spawn_echo', once, repeat=20)


def b_pystart():
    """Python 解释器启动。"""
    py = sys.executable

    def once():
        subprocess.run([py, '-c', 'pass'], capture_output=True)
    return bench('python_start', once, repeat=5)


def b_small_io():
    """小文件写读。"""
    d = tempfile.mkdtemp(prefix='gb_io_')

    def once():
        for i in range(100):
            p = os.path.join(d, f'f{i}.txt')
            with open(p, 'w') as f:
                f.write('x' * 200)
        for i in range(100):
            p = os.path.join(d, f'f{i}.txt')
            with open(p) as f:
                f.read()
        for i in range(100):
            try:
                os.remove(os.path.join(d, f'f{i}.txt'))
            except OSError:
                pass
    r = bench('small_io_100', once)
    try:
        os.rmdir(d)
    except OSError:
        pass
    return r


def b_big_io():
    """大文件写读（10MB）。"""
    d = tempfile.mkdtemp(prefix='gb_big_')
    p = os.path.join(d, 'big.bin')
    data = b'x' * (10 * 1024 * 1024)

    def once():
        with open(p, 'wb') as f:
            f.write(data)
        with open(p, 'rb') as f:
            f.read()
    r = bench('big_io_10mb', once, repeat=3)
    try:
        os.remove(p)
        os.rmdir(d)
    except OSError:
        pass
    return r


def b_sqlite():
    """SQLite 插入+查询。"""
    import sqlite3
    d = tempfile.mkdtemp(prefix='gb_sq_')
    p = os.path.join(d, 't.db')

    def once():
        c = sqlite3.connect(p)
        c.execute('CREATE TABLE IF NOT EXISTS t('
                  'a INTEGER, b TEXT, c TEXT)')
        c.execute('DELETE FROM t')
        for i in range(1000):
            c.execute('INSERT INTO t VALUES(?,?,?)',
                      (i, f'row{i}', 'x' * 100))
        c.commit()
        for i in range(1000):
            c.execute('SELECT * FROM t WHERE a=?', (i,)).fetchone()
        c.close()
    r = bench('sqlite_1k', once)
    try:
        os.remove(p)
        os.rmdir(d)
    except OSError:
        pass
    return r


def b_scandir():
    """目录遍历。"""
    d = tempfile.mkdtemp(prefix='gb_scan_')
    for i in range(20):
        sub = os.path.join(d, f'd{i}')
        os.makedirs(sub, exist_ok=True)
        for j in range(100):
            with open(os.path.join(sub, f'f{j}.txt'), 'w') as f:
                f.write('x')

    def once():
        n = 0
        for root, _dirs, files in os.walk(d):
            n += len(files)
        return n
    r = bench('scandir_2000', once)
    for root, dirs, files in os.walk(d, topdown=False):
        for f in files:
            try:
                os.remove(os.path.join(root, f))
            except OSError:
                pass
        for sub in dirs:
            try:
                os.rmdir(os.path.join(root, sub))
            except OSError:
                pass
    try:
        os.rmdir(d)
    except OSError:
        pass
    return r


def b_cpu():
    """纯 CPU 计算（浮点循环）。"""
    def once():
        s = 0.0
        for i in range(2_000_000):
            s += (i % 7) * 0.5
        return s
    return bench('cpu_float_2m', once, repeat=3)


def b_onnx():
    """ONNX 推理（若可用）。"""
    try:
        sys.path.insert(0, os.path.dirname(
            os.path.dirname(os.path.abspath(__file__))))
        from core import paths as GP
        import onnxruntime as ort
        md = GP.model_dir()
        cand = [os.path.join(md, 'model.onnx'),
                os.path.join(md, 'onnx', 'model.onnx')]
        mp = next((c for c in cand if os.path.exists(c)), None)
        if not mp:
            return {'name': 'onnx_infer', 'skipped': 'model not found'}
        # 只测 session 创建成本
        def once():
            ort.InferenceSession(mp, providers=['CPUExecutionProvider'])
        return bench('onnx_session', once, repeat=3)
    except Exception as e:
        return {'name': 'onnx_infer', 'skipped': f'{type(e).__name__}: {e}'}


def main():
    results = {
        'platform': sys.platform,
        'machine': os.uname().machine if hasattr(os, 'uname') else 'win',
        'python': sys.version.split()[0],
        'bench': [],
    }

    tests = [b_spawn, b_pystart, b_small_io, b_big_io,
             b_sqlite, b_scandir, b_cpu, b_onnx]
    for fn in tests:
        try:
            r = fn()
            results['bench'].append(r)
            tag = 'skip' if r.get('skipped') else f'{r.get("ms")}ms'
            print(f'  {r["name"]:<18} {tag}', flush=True)
        except Exception as e:
            results['bench'].append({
                'name': fn.__name__, 'error': f'{type(e).__name__}: {e}'})
            print(f'  {fn.__name__:<18} ERROR {e}', flush=True)

    print()
    print('JSON:')
    print(json.dumps(results, ensure_ascii=False))


if __name__ == '__main__':
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    main()
