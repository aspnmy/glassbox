#!/usr/bin/env bash
# GlassBox Debian 沙箱配置脚本
#
# 在 VM 内运行（首次系统装好后执行一次）：
#   sudo bash provision.sh
#
# 做什么
# ======
#   1. 换国内镜像源（中科大）
#   2. 装 Docker（官方源）
#   3. 装 Python + JupyterLab
#   4. 装常用工具（git / vim / htop / build-essential）
#   5. 拉起一个 agent-sandbox 示例容器
#   6. 配置 JupyterLab 开机自启（systemd）
#   7. 开放 SSH + Jupyter 端口
#
# 设计原则
# ========
#   · 幂等：重复执行安全
#   · 不锁版本：用发行版源，Debian 13 的包足够新
#   · 失败即停：set -e，出问题立刻暴露而不是继续错

set -euo pipefail

R=('\033[0;31m' '\033[0;32m' '\033[0;33m' '\033[0m')
RED=${R[0]} GRN=${R[1]} YEL=${R[2]} NC=${R[3]}

log()  { echo -e "${GRN}[+]${NC} $*"; }
warn() { echo -e "${YEL}[!]${NC} $*"; }
err()  { echo -e "${RED}[x]${NC} $*" >&2; }

[[ $EUID -eq 0 ]] || { err "请用 sudo 运行"; exit 1; }

# 固定账号（与 vm.py 保持一致）
TARGET_USER="${SUDO_USER:-glassbox}"
JUPYTER_PORT=8888
JUPYTER_PASS="${JUPYTER_PASS:-glassbox}"

# ── 1. 镜像源 ──────────────────────────────────────────
setup_mirror() {
  log "配置中科大镜像源"
  local codename
  codename=$(grep -oP 'VERSION_CODENAME=\K\w+' /etc/os-release || echo trixie)

  cat > /etc/apt/sources.list <<EOF
deb https://mirrors.ustc.edu.cn/debian/ ${codename} main contrib non-free non-free-firmware
deb https://mirrors.ustc.edu.cn/debian/ ${codename}-updates main contrib non-free non-free-firmware
deb https://mirrors.ustc.edu.cn/debian-security ${codename}-security main contrib non-free non-free-firmware
EOF
  # 新版可能用 deb822 格式，清掉旧文件避免冲突
  rm -f /etc/apt/sources.list.d/debian.sources 2>/dev/null || true
  apt-get update -qq
  log "镜像源就绪 ($codename)"
}

# ── 2. 基础工具 ────────────────────────────────────────
install_base() {
  log "安装基础工具"
  DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
    ca-certificates curl gnupg git vim htop unzip \
    build-essential python3 python3-pip python3-venv \
    openssh-server qemu-guest-agent 2>&1 | tail -3
  systemctl enable --now ssh 2>/dev/null || true
  log "基础工具就绪"
}

# ── 3. Docker ──────────────────────────────────────────
install_docker() {
  if command -v docker >/dev/null 2>&1; then
    log "Docker 已装：$(docker --version)"
  else
    log "安装 Docker（官方源）"
    install -m 0755 -d /etc/apt/keyrings
    curl -fsSL https://mirrors.ustc.edu.cn/docker-ce/linux/debian/gpg \
      -o /etc/apt/keyrings/docker.asc
    chmod a+r /etc/apt/keyrings/docker.asc

    local codename
    codename=$(grep -oP 'VERSION_CODENAME=\K\w+' /etc/os-release || echo trixie)
    cat > /etc/apt/sources.list.d/docker.list <<EOF
deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://mirrors.ustc.edu.cn/docker-ce/linux/debian ${codename} stable
EOF
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
      docker-ce docker-ce-cli containerd.io \
      docker-buildx-plugin docker-compose-plugin 2>&1 | tail -3
  fi

  # 国内加速器
  mkdir -p /etc/docker
  cat > /etc/docker/daemon.json <<'EOF'
{
  "registry-mirrors": [
    "https://docker.mirrors.ustc.edu.cn",
    "https://hub-mirror.c.163.com"
  ],
  "log-driver": "json-file",
  "log-opts": {"max-size": "10m", "max-file": "3"}
}
EOF
  systemctl enable --now docker
  usermod -aG docker "$TARGET_USER" 2>/dev/null || true
  log "Docker 就绪：$(docker --version)"
}

# ── 4. JupyterLab ──────────────────────────────────────
install_jupyter() {
  log "安装 JupyterLab"
  if command -v jupyter-lab >/dev/null 2>&1; then
    log "JupyterLab 已装：$(jupyter-lab --version)"
  else
    pip3 install --break-system-packages -q jupyterlab 2>&1 | tail -2
  fi

  # 配置：监听所有网卡 + 固定 token
  local home
  home=$(getent passwd "$TARGET_USER" | cut -d: -f6)
  mkdir -p "$home/.jupyter"

  cat > "$home/.jupyter/jupyter_lab_config.py" <<EOF
c.ServerApp.ip = '0.0.0.0'
c.ServerApp.port = ${JUPYTER_PORT}
c.ServerApp.open_browser = False
c.ServerApp.allow_root = True
c.ServerApp.token = '${JUPYTER_PASS}'
c.ServerApp.password = ''
c.ServerApp.notebook_dir = '${home}/work'
c.ServerApp.terminals_enabled = True
c.ServerApp.allow_remote_access = True
EOF
  mkdir -p "$home/work"
  chown -R "$TARGET_USER:$TARGET_USER" "$home/.jupyter" "$home/work"

  # systemd 服务
  cat > /etc/systemd/system/jupyterlab.service <<EOF
[Unit]
Description=JupyterLab
After=network.target

[Service]
Type=simple
User=${TARGET_USER}
WorkingDirectory=${home}/work
ExecStart=/usr/local/bin/jupyter-lab --config=${home}/.jupyter/jupyter_lab_config.py
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF
  # 若 jupyter-lab 不在 /usr/local/bin，修正路径
  local jl
  jl=$(command -v jupyter-lab)
  sed -i "s|ExecStart=.*|ExecStart=${jl} --config=${home}/.jupyter/jupyter_lab_config.py|" \
    /etc/systemd/system/jupyterlab.service

  systemctl daemon-reload
  systemctl enable --now jupyterlab
  log "JupyterLab 就绪（端口 ${JUPYTER_PORT}，token=${JUPYTER_PASS}）"
}

# ── 5. agent-sandbox 示例 ──────────────────────────────
setup_sandbox() {
  log "准备 agent-sandbox"

  # 构建一个最小沙箱镜像：Python + 常用库，供 agent 执行代码
  local d=/opt/glassbox/sandbox
  mkdir -p "$d"
  cat > "$d/Dockerfile" <<'EOF'
FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
      curl git jq ripgrep ca-certificates \
    && rm -rf /var/lib/apt/lists/*
RUN pip install --no-cache-dir \
      requests httpx pandas numpy \
      jupyter-client ipykernel
# 非 root 运行
RUN useradd -m -u 1000 sandbox
USER sandbox
WORKDIR /home/sandbox/work
CMD ["sleep", "infinity"]
EOF

  if docker build -t glassbox/sandbox:latest "$d" 2>&1 | tail -3; then
    log "沙箱镜像就绪: glassbox/sandbox:latest"
  else
    warn "沙箱镜像构建失败（可能网络问题），可稍后重试"
    return
  fi

  # 启动常驻沙箱
  docker rm -f sandbox 2>/dev/null || true
  docker run -d --name sandbox \
    --restart unless-stopped \
    --memory 2g --cpus 2 \
    -v /home/${TARGET_USER}/work:/home/sandbox/work \
    glassbox/sandbox:latest >/dev/null 2>&1 \
    && log "沙箱容器已启动（名 sandbox）" \
    || warn "沙箱容器启动失败"
}

# ── 6. 网络与完成 ──────────────────────────────────────
finalize() {
  log "安装 qemu-guest-agent 服务"
  systemctl enable --now qemu-guest-agent 2>/dev/null || true

  local ip
  ip=$(hostname -I | awk '{print $1}')
  echo
  echo -e "${GRN}══════════════════════════════════════════${NC}"
  echo -e "${GRN}  GlassBox 沙箱配置完成${NC}"
  echo -e "${GRN}══════════════════════════════════════════${NC}"
  echo "  VM IP:     ${ip}"
  echo "  用户:      ${TARGET_USER} / glassbox"
  echo "  root:      root / aspnmyglassbox"
  echo "  SSH:       ssh ${TARGET_USER}@${ip}"
  echo "  JupyterLab http://${ip}:${JUPYTER_PORT}/lab?token=${JUPYTER_PASS}"
  echo "  宿主机访问（端口转发后）:"
  echo "             http://127.0.0.1:28888/lab?token=${JUPYTER_PASS}"
  echo
  echo "  Docker:    $(docker --version)"
  echo "  Jupyter:   $(jupyter-lab --version 2>/dev/null || echo '-')"
  echo "  运行中容器: $(docker ps --format '{{.Names}}' | tr '\n' ' ')"
  echo -e "${GRN}══════════════════════════════════════════${NC}"
}

main() {
  log "GlassBox Debian 沙箱配置开始"
  log "目标用户: ${TARGET_USER}"

  setup_mirror
  install_base
  install_docker
  install_jupyter
  setup_sandbox
  finalize
}

main "$@"
