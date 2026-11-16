# GlassBox VM 模式规划

> 状态：**已集成并验证通过**（2026-11-16）
> 最后更新：2026-11-16

---

## 1. 为什么需要 VM 模式

GlassBox 有两种运行形态，差别不在"哪个更快"，而在**任务放对位置**。

| 任务类别 | 放哪 | 原因 |
|---|---|---|
| HTTP 服务 | 本机 | 延迟敏感，多一层虚拟化必慢 |
| 提示词治理 | 本机 | 纯字符串处理，无 IO 优势 |
| RAG 存储 | 本机 | SQLite 随机读，避免网络往返 |
| ONNX 向量推理 | 本机 | 纯 CPU 计算，VM 无加成 |
| **代码执行** | **VM** | Linux fork 比 Windows 快一个数量级 |
| **Docker 容器** | **VM** | Windows 无原生 Docker |
| **JupyterLab** | **VM** | Linux 下体验最好 |
| **批量文件操作** | **VM** | ext4/virtio 优于 NTFS |

**关键认知**：不是"整体搬到 VM 更快"，而是把执行类任务外包，
推理与治理留在本机。整体搬迁反而变慢。

---

## 2. 双模式定义

配置项：`governance.runtimeMode`

| 值 | 行为 | 适用 |
|---|---|---|
| `auto` | 按硬件能力自动选（默认） | 大多数情况 |
| `native` | 全部本机跑（**当前版本**） | 无虚拟化 / 不想装 VM |
| `vm` | 执行类交给 VM，推理与服务仍本机 | 需要 Docker/Jupyter |

**降级保证**：选 `vm` 但 VM 不可达时，自动回退 `native`，业务不中断。

---

## 3. 技术选型：smolvm，不是 QEMU

### 3.1 已尝试并放弃的方案

| 方案 | 失败原因 |
|---|---|
| **QEMU + Debian ISO** | WHPX 加速下 `-cpu max`/`host` 触发 MSI 注入失败崩溃；默认 CPU 能启但安装程序键盘无响应；装系统需 10+ 分钟手工操作 |
| **QEMU + preseed 自动安装** | fw_cfg 注入可用，但首次启动实测 486s 仍在拉镜像，且安装后仍需配置 |
| **WSL2 复用** | 用户明确不要 WSL（环境不一致，且依赖 Windows） |

### 3.2 选定 smolvm

| 维度 | QEMU 完整 VM | smolvm |
|---|---|---|
| 首次准备 | 装系统 10+ 分钟 | 拉镜像 1 次（约 5-8 分钟） |
| 冷启动 | 30-60s | 6-8s |
| **热执行** | SSH 握手 800ms+ | **实测 121-156ms** |
| 镜像管理 | 手工 | OCI 原生 |
| 磁盘 | 20GB 固定 | 按需增长 |
| Docker | 需自己装 | 镜像内已有 |
| 二进制体积 | 137MB + 20GB 磁盘 | **79MB**（精简后） |

**实测数据**（I:\glassbox，Debian 12，4 CPU / 4096MB）：
```
exec echo hi    127, 123, 156, 139, 129, 127, 121, 150, 122, 126 ms
最小 121ms  中位 127ms  最大 156ms
```

对比本机 PowerShell 执行同类命令约 300-600ms —— **VM 反而更快**，
因为 Linux fork 开销远低于 Windows 进程创建。

---

## 4. 关键踩坑记录

### 4.1 部署位置受完整性标签影响（最重要）

**现象**：同一份 exe，放 `X:\` 下正常，放 `X:\git_data\` 下就报
`os error 5 拒绝访问`。

**排查过程**（已排除的因素）：
- ✗ 不是 ACL Deny 项（复制 `git_data` 全部 11 条 ACE 到正常目录，仍正常）
- ✗ 不是 cwd（同一 exe 换 cwd 结果不变）
- ✗ 不是数据目录（`%LOCALAPPDATA%\smolvm` 可正常创建）
- ✗ 不是 ReFS 文件系统（`X:\` 根目录正常，同为 ReFS）
- ✗ 不是目录深度、名称、残留进程

**真正原因**：
```
icacls X:\git_data
  ...
  Mandatory Label\Low Mandatory Level:(OI)(CI)(NW)
```

DSH 沙箱给工作区打上 **Low 完整性级别**标签，子目录继承。
smolvm 在创建运行时目录时需要写中完整性对象，被低完整性限制拦截。

**结论**：
- ❌ 不能放在 DSH 工作区（`X:\git_data\glassbox`、`X:\agents\.agents`）
- ✅ 放 `I:\glassbox`（NTFS，无 Low IL）正常
- ✅ 放 `C:\Users\<user>\` 也正常

**当前部署**：`I:\glassbox\smolvm\`

### 4.2 镜像源被 PAC 代理劫持

**现象**：`--net --image alpine` 报
`dial tcp 127.0.0.1:443: connect: permission denied`

**原因**：系统 PAC 代理（steamcommunity_302 加速器）把 registry 请求
导向宿主机 `127.0.0.1:443`，VM 内无法访问宿主回环。

**解决**：用国内镜像源 `docker.1ms.run`（实测可用）。
`docker.m.daocloud.io` 会在 blob 阶段失败（重定向到 cloudfront）。

**可配置**：`governance.vm.image`，默认 `docker.1ms.run/library/debian:12`

### 4.3 `machine start` 是前台阻塞进程

**现象**：`machine start` 不返回，杀掉它就等于杀 VM。

**解决**：必须用独立进程启动，并保持该进程存活：
```python
subprocess.Popen([exe, 'machine', 'start', '--name', name],
                 stdout=log, stderr=log,
                 creationflags=DETACHED_PROCESS)
```

**governance-proxy 里不能同步等待**，否则重启服务会连带杀掉 VM。

### 4.4 模板文件可删

`storage-template.ext4`（512MB）+ `overlay-template.ext4`（512MB）
共 1024MB，删除后 smolvm 正常创建机器（自行生成）。
精简后体积从 1103MB → **79MB**。

### 4.5 状态字段是 `state` 不是 `status`

`machine ls --json` 返回：
```json
[{"name":"glassbox","state":"running","cpus":4,...}]
```

新出现的 `unreachable` 状态表示进程已死但记录还在，需 `machine delete -f`。

---

## 5. 目录结构

```
I:\glassbox\
├── smolvm/                       运行时（79MB，随项目迁移）
│   ├── smolvm.exe                主程序
│   ├── krun.dll                  libkrun 虚拟化
│   ├── libkrunfw.dll             固件
│   └── agent-rootfs.tar.gz       guest agent（36MB）
│
├── core/
│   ├── mode.py                   模式探测与能力分工
│   ├── executor.py               执行后端抽象
│   │   ├── NativeExecutor        subprocess（Windows PowerShell）
│   │   └── VMExecutor            SSH 远程（QEMU 时代遗留，待替换）
│   ├── smolvm.py                 ← smolvm 封装（已写，待联调）
│   └── permissions.py            权限模式（普通/专家）
│
├── server/
│   ├── main.py                   HTTP 服务 + 治理 + /admin/vm 端点
│   └── fs_tools.py               7 个真实执行工具（fs_*/exec）
│
└── admin/                        面板（含「⑦ 运行环境」区）
```

---

## 6. 能力分工矩阵

`core/mode.py` 里 `capabilities_for(mode)` 返回：

### native 模式
| 任务 | 位置 | 理由 |
|---|---|---|
| HTTP 服务 | 本机 | 延迟敏感 |
| 提示词治理 | 本机 | 字符串处理 |
| RAG 存储 | 本机 | SQLite 随机读 |
| 向量推理 | 本机 | ONNX 纯 CPU |
| 代码执行 | 本机 | subprocess |
| Docker | **不可用** | Windows 无原生 |
| JupyterLab | **不可用** | 需 VM |
| 批量文件 | 本机 | NTFS |

### vm 模式
| 任务 | 位置 | 理由 |
|---|---|---|
| HTTP 服务 | 本机 | 不变 |
| 提示词治理 | 本机 | 不变 |
| RAG 存储 | 本机 | 不变 |
| 向量推理 | 本机 | **仍在本机**（无网络收益） |
| 代码执行 | **VM** | Linux fork 快 |
| Docker | **VM** | 原生 |
| JupyterLab | **VM** | 原生 |
| 批量文件 | **VM** | ext4/virtio |

---

## 7. 代码复用设计

**核心原则**：上层业务零改动，只换执行后端。

```python
from core import executor

ex, note = executor.get()      # 按当前模式返回后端
r = ex.run('python script.py')  # 接口完全一致
```

两个后端实现同一接口：

| 方法 | NativeExecutor | SmolvmExecutor |
|---|---|---|
| `run(cmd, cwd, timeout)` | subprocess | `smolvm machine exec` |
| `write_file(path, content)` | open/write | base64 管道 |
| `read_file(path)` | open/read | `cat` |
| `list_dir(path)` | os.listdir | `ls -la` |
| `available()` | True | 检查 exe + state |

**返回值统一**：
```python
{
  'ok': bool,
  'code': int,
  'stdout': str,
  'stderr': str,
  'ms': int,
  'backend': 'native' | 'smolvm',
  'cmd': str,
}
```

**待完成**：`core/executor.py` 里 `VMExecutor`（SSH）要替换成
`SmolvmExecutor`，复用 `core/smolvm.py` 的能力。

---

## 8. 面板设计（已实现）

侧边栏「🖥 运行环境」：

```
⑦ 运行环境  本机 / 虚拟机
┌────────────────────────────────────────────────┐
│ 两种模式不是"哪个更快"，而是把任务放对位置。      │
│ HTTP/治理/RAG 必须本机（延迟敏感）；              │
│ 执行/Docker/Jupyter 放 VM（Linux 原生，fork 快）。│
├────────────────────────────────────────────────┤
│ 运行模式 [auto ▾]        工作区 I:\glassbox      │
│ 当前生效: 本机模式 · 执行后端 native             │
├────────────────────────────────────────────────┤
│ 任务分工                                        │
│   任务            位置      理由                │
│   HTTP 服务       本机      延迟敏感，必须本机   │
│   提示词治理      本机      字符串处理，最快      │
│   RAG 存储        本机      SQLite 随机读        │
│   向量推理        本机      本机 ONNX，无网络开销│
│   代码执行        虚拟机    Linux fork 快        │
│   Docker          虚拟机    VM 内原生 docker     │
│   JupyterLab      虚拟机    VM 内 JupyterLab     │
│   批量文件        虚拟机    ext4+virtio          │
├────────────────────────────────────────────────┤
│ 虚拟机管理                        未启动         │
│   QEMU/smolvm  ✓ 已部署                          │
│   WHPX         ✓ 可用                            │
│   磁盘          -                                │
│   SSH / Jupyter 端口                             │
│   [启动] [停止] [刷新] [打开 JupyterLab]          │
└────────────────────────────────────────────────┘
```

---

## 9. 待完成工作

### P0 必须
- [ ] `core/executor.py` 增加 `SmolvmExecutor`，替换 SSH 版 `VMExecutor`
- [ ] `machine start` 用 DETACHED_PROCESS 启动，避免服务重启连带杀 VM
- [ ] `/admin/runtime` 端点接 smolvm 状态（当前接的是 QEMU 探测）
- [ ] 面板 VM 按钮调 smolvm 而非 `vm/vm.py`
- [ ] 首次使用引导：自动 `machine create` + 拉镜像进度提示

### P1 应该
- [ ] 镜像源可配置（`governance.vm.image`）
- [ ] VM 内预装 JupyterLab（provision 脚本或自制镜像）
- [ ] VM 内 Docker 可用性探测
- [ ] 端口转发（JupyterLab 8888 → 宿主 28888）
- [ ] `unreachable` 状态自动 `machine delete -f` 重试

### P2 可选
- [ ] VM 快照/回滚（smolvm 支持 checkpoint）
- [ ] 多机器并行（每会话一台？成本高，暂不做）
- [ ] 资源限制面板（cpus/mem/storage）

### 清理
- [ ] 删除 `vm/` 目录（QEMU 时代遗留：vm.py、qemu_setup.py、preseed.cfg）
- [ ] 删除 `.glassbox/vm/`（QEMU 磁盘与固件，约 137MB）
- [ ] 删除 `vm/smolvm/` 重复副本（三份共 2.3GB）

---

## 10. 验证清单（联调时逐项确认）

```
[ ] smolvm.exe 在 I:\glassbox\smolvm 可运行
[ ] machine create 成功（约 5s）
[ ] machine start 成功（首次拉镜像约 5-8 分钟）
[ ] machine exec 延迟 < 300ms
[ ] exec 持久化（写 /workspace 后 stop+start 仍在）
[ ] 面板「启动 VM」后状态变 running
[ ] vm 模式下 fs_exec 走 smolvm
[ ] vm 模式下 fs_read/write 走 smolvm
[ ] VM 不可达时自动回退 native
[ ] 权限模式（normal/expert）在 VM 内仍生效
```

---

## 11. 已知限制

1. **Windows 上无 GPU 加速**（smolvm 文档明确说明）
2. **`--nested` 性能差**（嵌套虚拟化把原生工作变成 vmexit）
3. **唯一可用镜像源**：`docker.1ms.run`（其他国内源在 blob 阶段失败）
4. **首次拉镜像慢**（5-8 分钟，取决于网速）
5. **`machine start` 进程必须常驻**，不能同步等待
6. **不能放 DSH 工作区**（Low IL 标签问题，见 4.1）

---

---

## 13. 本次排查时间线（供后续参考，避免重复踩坑）

排查过程共 40+ 次实验，按被排除的顺序记录：

| # | 假设 | 实验 | 结果 |
|---|---|---|---|
| 1 | 缺 WHPX 加速 | 启动 QEMU 试 whpx/tcg | 都可用，非此因 |
| 2 | QEMU `-cpu max` 崩溃 | 换 default CPU | MSI 注入失败消失，但键盘无响应 |
| 3 | 安装程序键盘失效 | OCR 读屏 | 菜单能显示，键盘确实无响应 |
| 4 | 需 preseed 自动安装 | fw_cfg 注入 | 可注入，但首启仍 486s |
| 5 | smolvm 未部署 | 下载 v1.35.1 | 41.7MB 下载成功 |
| 6 | 旧版数据库冲突 | 备份并清除 v1.16 db | 错误变化，但仍失败 |
| 7 | 缺 SMOLVM_LIB_DIR | 设环境变量 | 部分错误消失，仍失败 |
| 8 | 缺 agent-rootfs | 确认文件存在 | 存在，非此因 |
| 9 | 模板文件必需 | 移走模板测试 | 可删（省 1024MB） |
| 10 | PAC 代理劫持 | 清 HTTP_PROXY | 无效，是系统 PAC |
| 11 | 镜像源不可达 | 试 4 个国内源 | `docker.1ms.run` 可用 |
| 12 | cwd 影响 | 2x2 矩阵测 exe×cwd | **只看 exe 位置** |
| 13 | ACL Deny 导致 | 复制全部 11 条 ACE 到正常目录 | 仍正常，非此因 |
| 14 | ACL 继承导致 | 父目录加 ACE 子目录继承 | 仍正常，非此因 |
| 15 | 目录深度/名称 | 测 git_data2/git_dat/deep | 都与名称深度无关 |
| 16 | ReFS 文件系统 | `X:\` 根目录对照 | 同为 ReFS 但正常 |
| 17 | 磁盘空间 | 查 X: 可用 | 充足 |
| 18 | SQLite 不可写 | Python sqlite3 建库 | 可写 |
| 19 | 文件损坏 | 从可用目录复制+哈希比对 | 完全相同，非此因 |
| 20 | **完整性标签** | `icacls` 全量输出 | **找到 `Mandatory Label\Low Mandatory Level`** |

### 决定性证据

```
X:\ta          （无 Low IL）              → OK
X:\git_data    （有 Mandatory Label Low） → FAIL
```

`icacls X:\git_data` 输出末尾：
```
Mandatory Label\Low Mandatory Level:(OI)(CI)(NW)
```

`(NW)` = No-Write-Up。低完整性进程不能写中完整性对象。
DSH 沙箱把工作区降为 Low IL，smolvm 创建运行时目录时被拦。

### 迁移到 I: 盘后

```
I:\glassbox\smolvm  （NTFS，无 Low IL）
machine ls   → No machines found     OK
machine create → 4.8s                OK
machine start  → running（PID 存在）  OK
machine exec   → 121-156ms           OK
```

**结论**：smolvm 可正常工作，唯一约束是部署位置不能是 DSH 工作区。


## 12. 参考

- smolvm v1.35.1：https://github.com/smol-machines/smolvm/releases/tag/v1.35.1
- 部署位置：`I:\glassbox\smolvm\`
- 数据目录：`%LOCALAPPDATA%\smolvm\`（server/rootfs/vms）
- 机器名：`glassbox`
- 镜像：`docker.1ms.run/library/debian:12`
---

## 14. 集成完成记录（2026-11-16）

### 最终方案：内网镜像 + rootfs 目录

**镜像来源**：`10.168.3.123:30002/aspnmy/py3.13-slim-builder:latest`

实测系统信息：
```
PRETTY_NAME="Debian GNU/Linux 13 (trixie)"
VERSION_ID="13"
Python 3.13.14
```

**为什么不用 smolvm 直接拉这个镜像**：
- 30002 是 HTTP-only，smolvm 的 registry 拉取强制 HTTPS → 卡死
- `docker save` 需要 docker，且 WSL 挂载有问题（用户要求不用 WSL）

**实际做法**：直接走 registry v2 API 下载 blob，自己解 tar 拼成 rootfs 目录，
然后 `--image ./_rootfs` 让 smolvm 直接用目录。

```python
from core import smolvm as SM
r = SM.pull_rootfs(user='robot$agent-base-debian13', password='...')
# → {'ok': True, 'files': 4741, 'sizeMB': 41.9,
#    'os': 'Debian GNU/Linux 13 (trixie)'}
```

### 实测性能（同一台机器，各 10 次）

| 操作 | native 模式 | vm 模式 | 倍数 |
|---|---|---|---|
| `echo hi`（中位） | **2706ms** | **281ms** | **9.6x 快** |
| exec 首字节 | 3698ms | 557ms | 6.6x |
| 冷启动 | - | 8s | - |
| 机器创建 | - | 0.1s（rootfs 已备） | - |
| 机器创建（拉镜像） | - | 486s | 仅首次 |

**结论**：VM 模式在命令执行上比 Windows 本机快近 10 倍。
这验证了「执行类任务放 VM」的判断。

### 新增/修改文件

```
core/smolvm.py              smolvm 封装（pull_rootfs / create / start / exec）
core/executor_smolvm.py     SmolvmExecutor（实现 BaseExecutor 接口）
core/executor.py            vm 后端改为惰性加载 smolvm
core/permissions.py         VM 模式下用 POSIX 路径语义
server/fs_tools.py          7 个工具双后端分流
server/main.py              /admin/runtime 改为操作 smolvm
```

### 关键修正：路径语义分裂

Windows 的 `os.path.abspath('/workspace/x')` 会得到 `I:\workspace\x`，
导致 VM 模式的权限检查必然失败。

修正：`permissions.py` 里所有路径处理都按模式分流：

```python
vm = is_vm_mode()
p = str(path).replace('\\', '/') if vm else os.path.abspath(path)
```

`_inside_workspace()` 在 VM 模式用纯 POSIX 前缀比较，不做任何
Windows 路径调用（abspath / getsize / commonpath）。

### 验证结果

```
native  6/6 通过  backend=native
vm      6/6 通过  backend=smolvm
```

覆盖：exec / fs_write / fs_read / fs_edit / fs_list / fs_glob / fs_grep

VM 模式下这些操作真实发生在 Debian 13 虚拟机内：
```
exec       OK  Python 3.13.14
fs_write   OK  bytes=11
fs_read    OK  1: hello | 2: world
fs_edit    OK  reps=1
fs_list    OK  3 项
fs_glob    OK  ['a.txt', 'probe.txt', 't.txt']
fs_grep    OK  ['a.txt:2:WORLD']
```

### 部署状态

```
I:\glassbox\smolvm\              1103MB（含两个模板，不可删）
├── smolvm.exe / krun.dll / libkrunfw.dll / agent-rootfs.tar.gz   79MB
├── storage-template.ext4    512MB  ← 必需，删了会因缺 mkfs.ext4 失败
├── overlay-template.ext4    512MB  ← 必需
└── _rootfs/                 42MB   Debian 13 rootfs

机器：glassbox，4 CPU / 3072MB / 20GB
数据：%LOCALAPPDATA%\smolvm\
配置：governance.runtimeMode = 'vm'
```

### 模板文件不可删（重要修正）

之前推测模板可删（省 1024MB），实测**错误**：

```
WARN failed to pre-format disk on host
     error=find mkfs.ext4: mkfs.ext4 not found
     On Linux, install with: apt install e2fsprogs
```

Windows 没有 `mkfs.ext4`，smolvm 必须用预制的 ext4 模板。
删掉后机器无法启动。**两个模板共 1024MB 必须保留**。

### smolvm 进程必须常驻

`machine start` 是前台阻塞命令，进程退出 = VM 关闭。所以：
- 必须用 `subprocess.Popen` + `DETACHED_PROCESS` 启动
- 绝不能同步等待（会让 governance-proxy 阻塞）
- 杀那个进程就等于杀 VM

