#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""从实际 CSS 解析主题变量，逐项验证 WCAG 对比度。"""
import os as _os
import sys as _sys
_ROOT = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
if _ROOT not in _sys.path:
    _sys.path.insert(0, _ROOT)

import io
import os
import re

CSS = r'X:\git_data\glassbox\admin\admin.css'


def lum(h):
    h = h.lstrip('#')
    if len(h) == 8:
        h = h[:6]
    r, g, b = [int(h[i:i + 2], 16) / 255 for i in (0, 2, 4)]

    def f(c):
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def ratio(fg, bg):
    l1, l2 = lum(fg), lum(bg)
    if l1 < l2:
        l1, l2 = l2, l1
    return (l1 + 0.05) / (l2 + 0.05)


def blend(hexa, base):
    h = hexa.lstrip('#')
    if len(h) != 8:
        return hexa
    a = int(h[6:8], 16) / 255
    fr, fg_, fb = [int(h[i:i + 2], 16) for i in (0, 2, 4)]
    bh = base.lstrip('#')
    br, bg_, bb = [int(bh[i:i + 2], 16) for i in (0, 2, 4)]
    return '#%02x%02x%02x' % (
        round(fr * a + br * (1 - a)),
        round(fg_ * a + bg_ * (1 - a)),
        round(fb * a + bb * (1 - a)))


def parse_theme(css, name):
    """解析 :root{...} 或 [data-theme="light"]{...}"""
    if name == 'dark':
        m = re.search(r':root\s*\{(.*?)\}', css, re.S)
    else:
        m = re.search(r'\[data-theme="light"\]\s*\{(.*?)\}', css, re.S)
    if not m:
        return {}
    out = {}
    for mm in re.finditer(r'(--[a-z0-9-]+)\s*:\s*([^;]+);', m.group(1)):
        out[mm.group(1)] = mm.group(2).strip()
    return out


def main():
    css = io.open(CSS, encoding='utf-8').read()

    total_bad = 0
    for tname in ('dark', 'light'):
        v = parse_theme(css, tname)
        if not v:
            print(f'✗ 未解析到 {tname} 主题')
            continue

        bg = v.get('--bg', '#000')
        panel = v.get('--panel', bg)
        code = v.get('--code-bg', panel)

        print('=' * 60)
        print(f'{tname.upper()} 主题对比度（WCAG AA）')
        print('=' * 60)
        print(f'  bg={bg}  panel={panel}  code={code}')
        print()
        print(f'  {"用途":<18}{"色值":<11}{"最差":<8}判定')
        print('  ' + '-' * 50)

        # (标签, 变量, 需要的最小对比度)
        checks = [
            ('正文', '--fg', 4.5),
            ('次要文字', '--fg-mute', 4.5),
            ('弱化文字', '--fg-dim', 4.5),
            ('最弱文字', '--fg-dark', 3.0),
            ('强调色', '--accent', 4.5),
            ('强调色2', '--accent2', 4.5),
            ('成功', '--ok', 4.5),
            ('错误', '--err', 4.5),
            ('警告', '--warn', 4.5),
            ('警告2', '--warn2', 4.5),
            ('.ok 状态条', '--ok', 4.5),
            ('.err 状态条', '--err', 4.5),
            ('.tag 标签', '--accent', 4.5),
            ('代码块文字', '--accent2', 4.5),
        ]

        bad = []
        for label, key, need in checks:
            c = v.get(key)
            if not c:
                continue
            # 状态条/标签用特殊底
            if label == '.ok 状态条':
                r = ratio(c, v.get('--ok-bar', bg))
            elif label == '.err 状态条':
                r = ratio(c, v.get('--err-bar', bg))
            elif label == '.tag 标签':
                r = ratio(c, blend(v.get('--tag-bg', '#00000000'), panel))
            elif label == '代码块文字':
                r = ratio(c, code)
            else:
                r = min(ratio(c, bg), ratio(c, panel))
            ok = '✓' if r >= need else f'✗ 需≥{need}'
            if r < need:
                bad.append((label, c, round(r, 2), need))
            print(f'  {label:<18}{c:<11}{r:<8.2f}{ok}')

        # 按钮白字
        btn = v.get('--btn-bg', '#000')
        rb = ratio('#ffffff', btn)
        okb = '✓' if rb >= 4.5 else '✗ 需≥4.5'
        if rb < 4.5:
            bad.append(('按钮白字', btn, round(rb, 2), 4.5))
        print(f'  {"按钮白字":<18}{btn:<11}{rb:<8.2f}{okb}')

        print()
        if bad:
            total_bad += len(bad)
            print(f'  ⚠ {len(bad)} 处不足:')
            for lb, c, r, need in bad:
                print(f'     {lb} ({c}) {r} < {need}')
        else:
            print('  ✓ 全部达标')
        print()

    print('=' * 60)
    print(f'合计不达标: {total_bad} 处')
    return 0 if total_bad == 0 else 1


if __name__ == '__main__':
    import sys
    if hasattr(sys.stdout, 'reconfigure'):
        try:
            sys.stdout.reconfigure(encoding='utf-8')
        except Exception:
            pass
    sys.exit(main())
