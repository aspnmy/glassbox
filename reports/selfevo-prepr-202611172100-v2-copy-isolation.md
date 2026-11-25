# 自我进化流水线 v2：副本隔离 + 版本自证 + 人工审查界面

> 预 PR 文档（协议 G-O3.1 九项）
> 提交日期：2026-11-17
> 候选分支：`自我进化-202611161430-selfevo-pipeline`
> 基线：`glassbox`
> 取代：PR #1（已撤回，因其验证证据造假）

---

## ① 是什么（一句话）

把「AI 改自己代码」从**直接改主工作副本 + 只看进程活着**，升级为
**worktree 副本隔离 + 六项真实验证 + 版本自证 + 人工审查界面**。

---

## ② 为什么（前一个 PR 为什么被撤回）

我上一版 PR 的 T5「自进化应用」是**假通过**。三处判定漏洞：

| 检查项 | 原判定 | 问题 |
|---|---|---|
| 文件落地 | `os.path.exists('I:\glassbox\server\version_info.py')` | 确实落地了 —— **但这正是违规**（L693 禁止审查前部署到主副本） |
| 健康 | `/health` 返回 200 | 新进程起不来时旧进程可能未死透，仍返回 200 |
| 模块导入 | 测试进程自己 `importlib.import_module` | 走文件系统读源码，**不代表服务进程加载了新代码** |

**没有任何一项能证明「服务进程真的跑的是新代码」。**

根因是 `core/selfupdate.py` 的自我重启链路有 4 个致命缺陷：

| # | 缺陷 | 后果 |
|---|---|---|
| 1 | `_proj()` 写死主工作副本 | `apply_staged()` 直接覆盖 `I:\glassbox`，违反 L693 |
| 2 | 等待健康检查的代码在被杀进程里 | 重启脚本 `taskkill` 本进程，之后的 `while` 永不执行 |
| 3 | 只看进程活着，无版本自证 | 违反 L700，无法排除「还是旧代码在响应」 |
| 4 | `restart()` 默认端口 8788 | 副本测试会杀掉主实例 |

---

## ③ 怎么验证（本节是审查重点）

### 3.1 自进化回环 8/8 全绿

```
✓ T1 源码闸门      已拒绝并引导至 self_stage
✓ T2 普通文件读写    写入并读回成功
✓ T3a self_stage   已写入副本 server/version_info.py
✓ T3b self_verify  语法与 import 均通过
✓ T4 坏代码拦截      校验失败且线上零影响
✓ T5 自进化应用      副本落地=True 主副本零污染=True
                   版本自证=True 端口=50969
✓ T6 回滚           副本探针已撤销=True 主副本干净=True
                    （版本 20261117-210132）
✓ T7 端到端对话      工具调用 3 次，报告 326B
```

**T5 的三项硬指标是本 PR 的核心**：

| 指标 | 含义 | 实测 |
|---|---|---|
| 副本落地 | 新代码写进了 worktree | True |
| **主副本零污染** | 主工作副本全程未被改动 | **True** |
| **版本自证** | 副本实例的 `gitShaFull` == 候选 HEAD | **True** |

### 3.2 端口防护实测

```
worktree 不带 --port  → 自动选 57062 ✓
worktree 传 --port 8788 → 「拒绝：这是 worktree 副本，
                          不能用主实例端口 8788」退出码 2 ✓
同端口重复绑定       → 退出码 3，提示「已有实例在运行」✓
```

### 3.3 窗口泄漏实测

```
主实例 8788 + 副本 50969 双跑
python/conhost 有窗口的进程数：0
```

### 3.4 G-O0 门禁实测

未读任何文件时执行 `guard`：

```json
{
  "ok": false,
  "coverage": 0,
  "blockers": [
    "source 未读完：缺 31/31",
    "test 未读完：缺 17/17",
    "build 未读完：缺 3/3",
    "config 未读完：缺 15/15",
    "未记录改动方案",
    "未回答验收问题：影响面",
    "未回答验收问题：更简单做法",
    "未回答验收问题：回退方式"
  ]
}
```

### 3.5 六类测试实测

```
✓ ① 构建/编译     39 个 .py 全部通过
✓ ② 单元测试      脚本式识别，离线自测通过
✓ ③ 集成/E2E      独立端口起服务，5 端点全 200
✓ ④ 回归          4 端点结构无变化
✓ ⑤ 门禁脚本      项目未定义，跳过
✓ ⑥ 启动 dry-run  restart.py 正常
```

---

## ④ 机制（怎么实现的）

### 4.1 worktree 副本隔离

```python
# core/selfupdate.py
def set_root(path):
    """设置当前操作根目录（worktree 路径）。"""
    p = os.path.abspath(path)
    proj = os.path.abspath(GP.PROJECT_DIR)
    if p == proj:
        raise ValueError('拒绝把操作根设在主工作副本上')   # ← 硬拒
    _ROOT = p
```

`staging/backup` 目录按 root 的 sha 隔离，不同 worktree 不互相干扰。

### 4.2 版本自证（最关键）

```python
def restart(wait=45, port=None, verify_sha=None):
    """在副本里启动实例并验证。不杀任何现有进程。"""
    # 启动副本实例（独立端口，永久排除 8788）
    # ...
    ver = version_of(p)                 # GET /admin/version
    if verify_sha:
        got = ver.get('sha')            # gitShaFull
        ver_ok = bool(got and got == verify_sha)   # ← 必须全 sha 相等
```

配套：`/admin/version` 新增 `gitShaFull` 字段（之前只有 12 位短 sha，不足以严格比对）。

### 4.3 端口三重防护

```python
# ① 服务端：独占绑定（Windows 必须 SO_EXCLUSIVEADDRUSE）
class _ExclusiveHTTPServer(ThreadingHTTPServer):
    def server_bind(self):
        if os.name == 'nt':
            self.socket.setsockopt(SOL_SOCKET, SO_EXCLUSIVEADDRUSE, 1)

# ② restart.py：按 git 物理事实识别 worktree
def is_worktree():
    gi = os.path.join(HERE, '.git')
    return os.path.isfile(gi)    # 主副本 .git 是目录，worktree 是文件

# ③ 端口选择：永久排除主实例端口
def pick_free_port(exclude=None):
    ex = set(exclude or ()) | {MAIN_PORT}
```

**为什么不靠「调用方记得传 `--port`」**：那是低级错误的温床。

### 4.4 单窗口重启

```python
# ❌ DETACHED_PROCESS 会创建新控制台 → 每启一个弹一个黑窗
# ✓ CREATE_NO_WINDOW 完全不创建窗口
kwargs['creationflags'] = 0x08000000    # CREATE_NO_WINDOW
kwargs['startupinfo'] = si              # wShowWindow = SW_HIDE
```

`restart.py` 重写为单窗口进度管理器：

```
╔══════════════════════════════════════╗
║  GlassBox 重启管理器                  ║
╚══════════════════════════════════════╝
[1/1] 停止 8788
      ✓ 端口未被占用
[1/1] 启动 8788
      ✓ PID 20040
[1/1] 健康检查 8788
      ✓ 200 OK，gitSha=d8bf54904852
全部重启成功  共 1.6s
```

### 4.5 人工审查界面（新增）

协议要求人工审查。但审查员若只能敲 git 命令、读 JSON、
手工 curl 对比两个端口，这套东西没人会用，最终被下线。

所以新增「进化审查」页（侧边栏 🌱），**全部说人话**：

| 技术表述 | 界面表述 |
|---|---|
| `gitSha 校验通过` | 确认跑的是新代码 |
| `prerestart 五项全绿` | 新代码能不能真跑起来 |
| `自我进化-202611161430` | 加健康指标 |
| `blockers` | 为什么还不能审 |

页面内容：

```
┌─────────────────────────────────────────────┐
│ 1 个变更等你审查                              │
│ 主服务始终在运行，可随时对比：打开主服务面板    │
├─────────────────────────────────────────────┤
│ 加健康指标                     ✓ 可以审了     │
│ +520 -18  8 个文件                            │
│                                              │
│ 它改完后自己测了什么                          │
│   ✓ 代码能编译                                │
│   ✓ 单元测试                                  │
│   ✓ 整体能跑通                                │
│   ✓ 旧功能没被改坏                            │
│                                              │
│ 新代码能不能真跑起来                          │
│   ✓ 副本用独立端口（端口 50969，主服务是 8788）│
│   ✓ 副本能正常启动（1200ms 内就绪）            │
│   ✓ 启动日志没有报错                          │
│   ✓ 副本持续运行不崩溃（已运行 60 秒）         │
│   ✓ 主要功能能用（5/5 个主要功能正常）         │
│   ✓ 确认跑的是新代码（运行的代码版本 d8bf549  │
│      与候选一致）                             │
│                                              │
│ 你可以自己上手试一试                          │
│   ● 新版本正在运行：打开新版面板（端口 50969） │
│   ● 旧版本也在，可对比：打开旧版面板（8788）   │
│   [停掉新版本]                                │
│                                              │
│ 看完了，你的结论：                            │
│   [同意合并] [要求修改] [驳回]                │
│ 注：这里只记录你的意见，不会自动合并代码。     │
│     合并需在仓库里手动执行。                   │
└─────────────────────────────────────────────┘
```

**三个决定按钮只记录意见，绝不自动合并**（协议要求合并权在人工）。

新增端点：
```
GET  /admin/selfevo         候选列表与验证证据
POST /admin/selfevo/action  start / stop / approved / rejected / changes
```

---

## ⑤ 影响面（改了什么）

| 文件 | 改动 | 风险 |
|---|---|---|
| `core/selfevo/readall.py` | **新增** G-O0 全量读取门禁 | 无（新文件） |
| `core/selfevo/worktree.py` | **新增** G-O1 worktree 副本 | 无（新文件） |
| `core/selfevo/tests.py` | **新增** G-O2 六类测试 | 无（新文件） |
| `core/selfevo/prerestart.py` | **新增** G-O6 副本六项检查 | 无（新文件） |
| `core/selfevo/review.py` | **新增** 人工审查数据层 | 无（新文件） |
| `core/gitea_api.py` | **新增** Gitea API 客户端 | 无（新文件） |
| `core/selfupdate.py` | **重写** 为副本模式 | 中（语义变更，见下） |
| `restart.py` | **重写** 单窗口 + 端口防护 | 中（默认端口行为变更） |
| `server/main.py` | `/admin/version` + `/admin/selfevo` + 端口独占 | 低（新增端点） |
| `server/fs_tools.py` | `run()` 路径回显 | 低（只加字段） |
| `admin/*` | 进化审查页 | 无（新页面） |
| `tests/test_selfevolve.py` | 全部改在 worktree 里跑 | 无（测试） |
| `docs/*.md` | 三份分析文档 | 无 |

**不影响**：治理流程、RAG、权限模式、VM 执行、ChatUI 对话。

### 一处需要审查方注意的行为变更

`restart.py` 的 `--port` 默认值从 `8788` 改为 `None`：

- 主工作副本下：默认 8788（行为不变）
- worktree 下：自动选空闲端口（**新行为**）

这是防错设计，不是功能退化。

---

## ⑥ 回退方式

```bash
# 方式一：切回基线
git checkout glassbox

# 方式二：回备份 tag（协议要求）
git reset --hard selfevo-pre-<时间戳>

# 方式三：删对应 worktree
git worktree remove <path> --force
```

核心改动是**新增文件**，删除即恢复。`selfupdate.py` 和 `restart.py` 是重写，
但两者都只在自我进化流程中使用，不影响正常治理链路。

---

## ⑦ 更简单的做法？（自问自答）

**问：能不能不做 worktree，继续用文件副本？**

答：不行。worktree 的价值是可追溯：
- 文件副本改坏了只能靠自己的 backup 目录，无法 `git diff` 定位
- worktree 有完整 git 历史，可 diff、可 bisect、可打 tag

**问：版本自证能不能简化成比对 12 位短 sha？**

答：不能。实测发现「只改 `gitSha` 不改 `gitShaFull`」能骗过单字段判定。
所以现在的判定是三条独立判据都成立才算过：
① `gitShaFull` == 候选全 sha
② `gitSha` 是 `gitShaFull` 的前缀（内部一致性）
③ `gitSha` 与候选短 sha 相等（交叉校验）

**问：人工审查界面能不能先不做？**

答：不行。这是产品存活问题——审查员看不懂命令行输出，系统就会被下线。

---

## ⑧ 未完成（诚实说明）

协议共 8 个阶段，本 PR 完成 5 个：

| 阶段 | 状态 |
|---|---|
| G-O0 全量读取门禁 | ✅ |
| G-O1 worktree 副本 | ✅ |
| G-O2 六类测试 | ✅ |
| G-O6 预重启六项 | ✅ |
| 阶段5 六项验证 | ✅（含版本自证） |
| **G-O3 备份 tag 自动化** | ⏳ 未做（本 PR 手工打 tag） |
| **G-O3.1 PR 自动提交** | ⏳ 未做（本 PR 手工提，但 `gitea_api.py` 已就绪） |
| **G-O4 回 tag 修补** | ⏳ 未做（现在回 backup 目录，不是 tag） |

这三个应按协议 G-O7「能力正交」各自独立 PR。

---

## ⑨ 审查清单

```
[ ] 8/8 测试是否真的全绿？（自己跑 python tests/test_selfevolve.py）
[ ] T5 的「主副本零污染」是否真的验证了？（看 T5 代码，它在 apply 前后对比主副本文件存在性）
[ ] 版本自证是否真的比对全 sha？（看 prerestart.py::version 检查与 selfupdate.py::restart）
[ ] 端口防护是否真的拦住 worktree 用 8788？（在 worktree 里跑 restart.py --port 8788 试）
[ ] 面板「进化审查」页是否可用？（打开 /admin，点侧边栏 🌱）
[ ] 三个决定按钮是否真的不会自动合并？（看 core/selfevo/review.py::mark_decision，它只写本地 json）
```

---

## 附：审查员操作指引

1. 打开 `http://127.0.0.1:8788/admin`
2. 点侧边栏 **🌱 进化审查**
3. 看卡片：改了什么、自己测了什么、能不能跑起来
4. 点 **启动新版本供我测试** → 等 60 秒
5. 点两个链接对比新旧面板
6. 觉得没问题 → 点 **同意合并**（只记录意见）
7. 真正合并：在 Gitea 网页上点 Merge（AI 无此权限）

---

*本 PR 由 AI 提交，合并权在人工。*

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)
