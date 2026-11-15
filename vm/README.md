# GlassBox Debian 沙箱安装指引

## 固定账号

| 用途 | 用户 | 密码 |
|---|---|---|
| 日常 / SSH / Jupyter | `glassbox` | `glassbox` |
| root / sudo | `root` | `aspnmyglassbox` |

## 安装步骤

### 1. 部署 QEMU（已完成）

```bash
python vm/qemu_setup.py
```

部署到 `.glassbox/vm/qemu/`，125.6MB，含 WHPX 硬件加速。

### 2. 创建磁盘并启动安装

```bash
python vm/vm.py install
```

会创建 20GB 稀疏磁盘，然后启动 QEMU + DVD ISO。

### 3. VNC 连进去操作安装

用 VNC Viewer 连接 `127.0.0.1:5901`。

Debian 安装程序要点：

| 项目 | 填什么 |
|---|---|
| Language | **English**（避免 TTY 中文乱码） |
| Hostname | `glassbox` |
| Root password | `aspnmyglassbox` |
| 用户名 | `glassbox` |
| 用户密码 | `glassbox` |
| 分区 | Guided - 全部使用整块磁盘 |
| 软件源 | 选 China → mirrors.ustc.edu.cn |
| 软件选择 | **只勾 SSH server + standard system utilities** |
| GRUB | 装到 `/dev/vda` |

### 4. 装完后首次登录

VM 重启后会停在登录界面，用 `glassbox` / `glassbox` 登录。

切到 root：

```bash
su -
# 输入 aspnmyglassbox
```

### 5. 运行配置脚本

把 `vm/provision.sh` 传进 VM（VNC 里可以直接 `curl`，或用 scp）：

宿主机上（VM 起来后）：

```bash
scp -P 2222 vm/provision.sh glassbox@127.0.0.1:/tmp/
```

VM 内：

```bash
sudo bash /tmp/provision.sh
```

脚本会自动装好：镜像源、Docker、JupyterLab、Python 工具链、
agent-sandbox 示例容器、systemd 服务。

### 6. 验证

宿主机访问：

- JupyterLab: `http://127.0.0.1:28888/lab?token=glassbox`
- SSH: `ssh -p 2222 glassbox@127.0.0.1`

## 日常操作

```bash
python vm/vm.py start          # 启动（无图形）
python vm/vm.py start --gui    # 启动（VNC 图形）
python vm/vm.py status         # 查看状态
python vm/vm.py ssh            # SSH 连接
python vm/vm.py stop           # 关机
```

## 为什么用完整 VM 而不是 WSL

| 维度 | WSL2 | QEMU + Debian |
|---|---|---|
| 环境一致性 | 与 Windows 共享内核 | **完全独立** |
| Docker | 需 Docker Desktop | **原生 docker-ce** |
| 可迁移 | 绑 Windows | **目录可复制** |
| 调试干扰 | 受 Windows 影响 | **隔离干净** |
| 磁盘占用 | Docker Desktop 数 GB | VM 20GB 稀疏 |

项目定位是端侧治理网关，需要一个干净可控的 Linux 环境跑
Docker 容器和 JupyterLab 做业务测试 —— VM 更合适。
