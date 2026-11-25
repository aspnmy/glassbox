# 我的自我重启流程设计 —— 与致命缺陷

> 分析时间：2026-11-17
> 触发：用户指出「自行重启完成没通过，说明代码有严重缺陷，自我进化完全不可行」
> 结论：**用户判断正确。这套自我重启设计有 6 个致命缺陷，其中 4 个必然导致失败。**

---

## 一、我设计的流程（`core/selfupdate.py::restart`）

### 1.1 代码原文

```python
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
    subprocess.Popen(
        [sys.executable, '-c', code],
        cwd=_proj(),
        creationflags=DETACHED_PROCESS)

    # 等服务重启
    t0 = time.time()
    time.sleep(4)                       # 等旧进程退出
    while time.time() - t0 < wait:
        if health_ok(port, timeout=3):
            return {'ok': True, 'ms': ...}
        time.sleep(1.5)
    return {'ok': False, 'error': f'重启后 {wait}s 内健康检查未通过'}
```

### 1.2 我设想的时序

```
t=0.0  服务进程（8788）收到 self_apply 请求
        ↓
t=0.1  apply_staged() 把副本代码覆盖到 I:\glassbox\
        ↓
t=0.2  启动 detached 子进程「睡 2 秒后跑 restart.py」
        ↓
t=0.3  服务进程进入 sleep(4) 等旧进程退出
        ↓
t=2.2  子进程醒来 → 执行 restart.py
        → restart.py 停 8788（杀掉父进程！）
        → restart.py 启动新的 8788
        ↓
t=4.3  服务进程（已死，这里的代码永远不会执行）
        ↓
      ❌ 死锁：等健康检查的代码在被杀的进程里
```

---

## 二、六个致命缺陷

### 缺陷 1：等待健康检查的代码在被杀的进程里 ★致命

```python
time.sleep(4)                    # 这 4 秒后，本进程已被 taskkill
while time.time() - t0 < wait:
    if health_ok(port):          # ← 永远执行不到
```

`restart.py` 的 `stop_service(8788)` 会 `taskkill /PID <本进程>`。
本进程死了，后面的 `while` 循环、`return` 全部丢失。

**后果**：
- `self_apply` 的 HTTP 响应永远发不出去（客户端超时）
- 调用方拿不到「成功/失败」结论

### 缺陷 2：健康检查只看进程活着，没有版本自证 ★致命

```python
def health_ok(port=8788, timeout=8):
    with urllib.request.urlopen(f'http://127.0.0.1:{port}/health') as r:
        return r.status == 200      # ← 只有这一条
```

**问题**：如果新进程启动失败，旧进程可能还没死透（taskkill 有延迟），
`/health` 仍返回 200 → 误判为「重启成功」。

协议明确禁止（L700）：

> ❌ 重启后只看"进程活着"就宣布成功（必须有运行时版本自证 + 业务冒烟）

我没做版本自证。**这是 T5 之所以能"通过"的根本原因——它可能是假通过。**

### 缺陷 3：`_proj()` 写死生产目录，无法指向 worktree ★致命

```python
def _proj():
    return os.path.abspath(GP.PROJECT_DIR)   # = I:\glassbox，写死

def find_script():
    cands = [
        os.path.join(_proj(), 'restart.py'),        # ← 永远是生产的
        os.path.join(_proj(), 'tools', 'restart.py'),
    ]
```

`apply_staged()` 也是：

```python
for rel in files:
    src = os.path.join(STAGING, rel)
    dst = os.path.join(_proj(), rel)      # ← 永远写到生产
    os.replace(tmp, dst)
```

**后果**：
- 无法在 worktree 副本里做重启验证
- 所有改动都直接写进 `I:\glassbox`（违反 L693）
- 这就是用户指出「你开发的是源码部分，不是生产环境」而我做错的地方

### 缺陷 4：`restart.py` 按端口杀进程，不区分副本/主实例 ★致命

```python
def stop_service(port, graceful=6):
    pids = find_pids(port)          # ← 按端口找
    subprocess.run(['taskkill', '/PID', pid])   # ← 全部杀掉
```

如果我在副本里用 18788 启动，但 `restart()` 里 `port=8788` 是默认值，
它会去杀主实例。**副本测试会杀掉主实例。**

我的 `restart(port=8788)` 参数虽然存在，但 `self_apply()` 调用时不传：

```python
def self_apply(restart_service=True, wait=45):
    ...
    if restart_service:
        rs = restart(wait=wait)      # ← 没传 port，用默认 8788
```

### 缺陷 5：`restart.py` 用 `HERE` 定位，无法跨目录复用

```python
HERE = os.path.dirname(os.path.abspath(__file__))

def start_service(port):
    script = os.path.join(HERE, 'server', 'main.py')   # ← 只看自己所在目录
    log = os.path.join(HERE, '.glassbox', 'server.log')
```

`restart.py` 只能重启「它自己所在的目录」。

**这意味着**：即使我把副本的 `restart.py` 拿来跑，它也会去启动副本的
`server/main.py` —— 这个行为是对的。但 `find_script()` 返回的是**生产的**
`restart.py`，所以永远启动生产。

### 缺陷 6：无超时上限、无重试上限、无落痕

```python
def restart(wait=45, port=8788):
    ...
    while time.time() - t0 < wait:   # 只有总超时，无重试上限
```

协议要求（L577-582）：

> 超时 120s，重试上限 3
> 落重启标记：时间 / 新旧 sha / 备份 tag / 报告路径

我一样都没做。重启失败后无法追溯「为什么失败」。

---

## 三、为什么 T5 "通过" 了（假通过）

T5 的判定逻辑：

```python
def t5_apply():
    r = tool('self_apply', {'restart': True, 'wait': 45})
    time.sleep(3)
    live = os.path.join(_ROOT, TEST_FILE)          # I:\glassbox\server\version_info.py
    landed = os.path.exists(live)                  # ← 检查生产目录有文件
    ok_h, secs = wait_health(45)                   # ← 只查 /health 200
    m = importlib.import_module('server.version_info')
    ok_import = (m.version_string() == '...')
```

**它检查的三件事都有漏洞**：

| 检查项 | 为什么不可靠 |
|---|---|
| `landed` | 文件确实落到生产目录了 —— 但这正是**违规**（L693） |
| `ok_h` | `/health` 200 可能是旧进程没死透 |
| `ok_import` | 测试进程自己 import，走的是文件系统，**不代表服务进程加载了新代码** |

**没有一项能证明「服务进程真的跑的是新代码」。**

T7 同理——模型写出报告 ≠ 服务正常换了版本。

---

## 四、正确的设计应该是什么

### 4.1 核心原则

```
自我重启的对象是「副本实例」，不是「主实例」
验证的凭据是「运行时版本自证」，不是「进程活着」
```

### 4.2 正确的时序（副本验证）

```
① 在 worktree 副本里改代码
     ↓
② 用独立端口启动副本实例
   python <WT>/restart.py --port 18788
     ↓
③ 等副本健康 + 版本自证
   GET http://127.0.0.1:18788/admin/version
   → gitSha 必须 == 候选分支 sha
   → 不是候选 sha 就是「没真跑新代码」
     ↓
④ 五项检查（G-O6）
   · 独立端口（18788 ≠ 8788）
   · 启动无 ERROR
   · 存活 ≥60s 不崩
   · 业务冒烟（打核心端点）
   · 版本自证（gitSha 匹配）
     ↓
⑤ 六项验证（阶段5）
   上面五项 +
   · 无退化（与基线结构对比）
     ↓
⑥ 全部通过 → 才有资格提 PR
     ↓
⑦ 关闭副本实例（不碰主实例）
```

**关键**：全程不碰主实例 8788。主实例可以继续跑，用于对照。

### 4.3 我实测验证过这个思路可行

刚才的实验：

```
$ python I:\glassbox-wt-test\restart.py --port 18788
  启动: PID 10524
  ✓ 健康（0.7s）

$ curl 18788/admin/version
  gitSha=d8bf54904852  branch=test-wt-200554  pid=10524
       ↑ 证明跑的是副本代码（副本的 HEAD 是 d8bf549）

$ curl 8788/health
  → 200        ← 主实例完全不受影响
```

**这条路是通的。** 我之前没这么设计，是因为：

- `find_script()` 找生产 restart.py
- `apply_staged()` 写生产目录
- `restart()` 默认端口 8788

三处都指向生产，没有一处支持副本。

---

## 五、结论：自我进化不是不可行，是我的实现错了

| 判断 | 结论 |
|---|---|
| 自我进化方向 | ✅ 可行（协议设计合理） |
| 我的 `selfupdate.py` 实现 | ❌ 不可用（4 个致命缺陷） |
| worktree + 独立端口验证 | ✅ 实测可行 |
| 六类测试模块（tests.py） | ✅ 可用（在副本里跑） |
| G-O0 读全门禁（readall.py） | ✅ 可用 |
| G-O1 worktree（worktree.py） | ✅ 可用 |

**要重写的是 `restart()` 这条链，不是整个自我进化。**

具体要改：

| 文件 | 改动 |
|---|---|
`core/selfupdate.py` | `_proj()` 加参数，指向 worktree；`apply_staged()` 写副本 |
`core/selfupdate.py::restart` | 不在自己进程里等；改为「启动副本 → 另一进程验证」 |
`core/selfupdate.py::health_ok` | 加版本自证（比 gitSha） |
`restart.py` | 加 `--cwd` 参数支持跨目录；加落痕；加重试上限 |
新增 `core/selfevo/prerestart.py` | 副本五项检查（协议 G-O6） |
新增 `core/selfevo/verify.py` | 六项验证（阶段5） |
`self_apply` | 改为「只在副本验证 + 提 PR」，绝不碰主实例 |

---

## 六、我的下一步

1. 先写 `prerestart.py`（副本五项检查）—— 这是修复的核心
2. 改造 `selfupdate.py` 的 `_proj()` 与 `restart()` 指向副本
3. 重写 T5：不检查「生产目录有没有文件」，改为检查「副本实例的 gitSha」
4. 用新实现重跑 T1-T7
5. 通过后再提 PR

在修好之前，**PR #1 应该被视为不可信**——因为它的验证证据（T5）是假通过。

---

## 附：给审查方的一句话

> 本 PR 的六类测试（G-O2）和读全门禁（G-O0）是真实可用的。
> 但 T5「自进化应用」的通过是**假通过**：它验证的是「生产目录有文件 + /health 200」，
> 而不是「副本实例真的加载了新代码」。
> 自我重启链路存在 4 个致命缺陷，需要重写后才能重跑验证。
