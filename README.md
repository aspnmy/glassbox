# GlassBox · 提示词透明盒

**端侧治理微型网关** —— 在客户端与中转网关之间加一层本地治理，把臃肿请求压缩成精炼 token。

> 独立项目，不依赖 DSH 插件机制。任何 OpenAI 兼容客户端都能用。
>
> **前身**：本项目的 DSH 插件版已归档（见 [ARCHIVE.md](ARCHIVE.md)），
> tag 为 `dsh-插件-v20261114`，分支 `archive/dsh-plugin`。

---

## 为什么存在

客户端（DSH / Cline / Cursor / 自研）每次请求都会注入大量与任务无关的内容：

| 组成 | 实测体量 | 问题 |
|---|---|---|
| 系统提示词 | **134,555 单位**（≈3.8 万 token） | 品牌自述、运行时噪音 |
| 工具定义（305 个） | **949,403 单位**（≈25 万 token） | 嵌套 schema 占 99% |
| 历史消息（424 条） | 随轮次线性增长 | 早期内容重复发送 |

GlassBox 在请求发出前完成一轮端侧治理，显著降低 token 成本，同时保持回答质量。

---

## 核心能力

| 能力 | 效果 | 实测数据 |
|---|---|---|
| **系统提示词治理** | 替换为固定提示词 | 省 **99.6%**，且前缀缓存永久命中 |
| **工具 schema 压缩** | 嵌套 schema → 字段名 | 省 **60.6%**，准确率零影响 |
| **历史 diff/full 切换** | 按 token 阈值自动选 | 长会话省 **90%+** |
| **核心工具自执行** | 代理自己跑 rag_* 工具 | 客户端无感知 |
| **会话隔离** | (session_id, hash) 复合主键 | 多会话数据不混淆 |
| **TTL 双限** | 空闲窗口 + 绝对寿命 | 惰性清理，无后台线程 |
| **接入鉴权** | 单一 SK，支持局域网 | 常量时间比较 |

---

## 架构

```
客户端（任意 OpenAI 兼容）
      │  baseURL = http://127.0.0.1:8788/v1
      │  model   = aspnmy/glassbox-20261114
      ▼
┌─────────────────────────────────────────┐
│  GlassBox 端侧微型网关                   │
│                                          │
│  ① 系统提示词治理  replace / extract     │
│  ② 工具缩水         评分 + schema 压缩   │
│  ③ 历史量化          diff / full 自动    │
│  ④ 核心工具注入      5 个 rag_* 工具     │
│  ⑤ 会话隔离 + TTL                        │
│  ⑥ 档案记录          JSONL               │
└─────────────────────────────────────────┘
      │  治理后的精炼请求
      ▼
中转网关 → 审计模型 → 工作模型
```

**分工**：GlassBox 做「减法」（去冗余），中转网关做「管控」（审计/路由）。

---

## 快速开始

```bash
# 1. 启动
python governance-proxy.py

# 2. 打开配置面板
#    http://127.0.0.1:8788/admin

# 3. 客户端配置
#    baseURL : http://127.0.0.1:8788/v1
#    apiKey  : （面板设置，或留空本机免校验）
#    model   : aspnmy/glassbox-20261114
```

---

## 运行模式：本机 / 虚拟机

两种模式不是"哪个更快"，而是**把任务放对位置**。

| 任务 | 放哪 | 原因 |
|---|---|---|
| HTTP 服务 | 本机 | 延迟敏感 |
| 提示词治理 | 本机 | 字符串处理，无网络开销 |
| RAG 存储 | 本机 | SQLite 随机读 |
| 向量推理 | 本机 / VM | VM 模式下调 VM 内的 embedding 服务 |
| **代码执行** | **VM** | Linux fork 快、工具链全 |
| **Docker** | **VM** | Windows 无原生 Docker |
| **JupyterLab** | **VM** | Linux 下体验最好 |

### 三种 mode

| 值 | 行为 | 适用 |
|---|---|---|
| `auto` | 按硬件能力自动选（默认） | 大多数情况 |
| `native` | 全部本机跑 | VT-x 未开 / 不想装 VM |
| `vm` | 执行类交给 VM，推理与服务仍本机 | 需要 Docker / Jupyter / Linux 工具链 |

**降级保证**：选 `vm` 但 VM 不可达时，自动回退 `native`，业务不中断。

### 端口规划

| 服务 | 宿主机端口 | VM 内端口 |
|---|---|---|
| SSH | 2222 | 22 |
| JupyterLab | 28888 | 8888 |
| Embedding（可选） | 28899 | 8000 |

### 代码复用

两种模式共享同一套业务代码，差异只在执行后端：

```
core/mode.py       模式探测与能力分工
core/executor.py   执行后端抽象
                   ├─ NativeExecutor  subprocess（Windows）
                   └─ VMExecutor      SSH 远程执行
```

上层只调 `executor.get().run(cmd)`，不关心在哪跑。
换模式只换后端实现，治理流程零改动。

## 安装与迁移

所有依赖都在项目主目录的 `.glassbox/` 下，**复制整个目录即可迁移**，
无需在目标机器重新安装。

```
glassbox/
├── governance-proxy.py          代理主程序
├── glassbox_paths.py            路径解析（统一入口）
├── glassbox_deps.py             依赖自检与安装
├── setup.py                     一键安装
└── .glassbox/                   全部运行时依赖（git 忽略）
    ├── pkgs/                    Python 依赖  141 MB
    ├── models/                  向量模型     596 MB
    ├── rag.db                   RAG 数据库
    ├── proxy-config.json        面板配置
    └── proxy-events.jsonl       审计日志
```

### 首次安装

```bash
python setup.py            # 检查并安装缺少的部分
python setup.py --check    # 只检查不安装
```

### 迁移到另一台机器

```bash
# 直接复制整个目录
scp -r glassbox/ other-host:/path/

# 目标机验证
cd /path/glassbox
python setup.py --check
python governance-proxy.py --port 8788
```

**唯一要求**：目标机 Python 主次版本相同（如 3.13），
因为 `onnxruntime` 含原生扩展。

### 依赖优先级

1. 环境变量 `GLASSBOX_HOME` / `GLASSBOX_MODEL_DIR`（显式指定）
2. 项目内 `.glassbox/`（默认，推荐）
3. `~/.glassbox/`（旧位置，仅作兼容回退）

面板顶部「运行数据位置」会显示当前实际路径，
「安装依赖到项目」按钮可把系统 Python 里的依赖收进项目。

## 目录结构

```
glassbox/
├── app.py                   桌面窗口（WebView2 / Edge app）
├── setup.py                 一键安装与迁移检查
├── reorg.py                 目录重构脚本（一次性，可删）
├── ver / README.md / .gitignore
│
├── core/                    基础层
│   ├── paths.py             路径解析（数据/模型统一入口）
│   ├── mode.py              运行模式探测（native/vm/auto）
│   ├── executor.py          执行后端抽象（本机/SSH）
│   ├── deps.py              依赖管理（装到 .glassbox/pkgs）
│   ├── config.py            配置读写与默认值
│   └── install.py           模型下载与依赖安装
│
├── llm/                     模型后端
│   ├── embedder.py          向量后端统一封装（本地 ONNX / 外部 API）
│   ├── local_embedder.py    本地 ONNX 推理
│   ├── laya_client.py       laya 决策模型客户端
│   └── score_laya.py        laya 打分适配（工具筛选用）
│
├── rag/                     RAG 子系统
│   ├── store.py             SQLite 存储（记录/向量/会话/缓存）
│   ├── search.py            混合检索（BM25 + 向量 + RRF）
│   ├── consolidate.py       三层整理（L0 记录 → L1 组 → L2 主题）
│   ├── score.py             记录方法论价值评分
│   ├── clean.py             数据清理（噪音/日志/测试残留）
│   └── compress.py          DSH 会话日志压缩
│
├── server/                  服务层
│   ├── main.py              HTTP 服务与治理流程
│   └── tools.py             核心工具（rag_*）
│
├── admin/                   前端（纯静态，改 UI 不动 Python）
│   ├── index.html
│   ├── admin.css            主题变量 + 明暗双套
│   ├── admin.js             全部前端逻辑
│   └── static/              logo / favicon / 图标
│
├── tools/                   独立工具
│   └── check_contrast.py    配色对比度检查
│
├── tests/                   测试脚本
│   ├── test_correctness.py  30 主题正确性
│   ├── test_modes.py        模式对比
│   ├── test_quadrant.py     四象限测试
│   ├── test_laya_*.py       laya 相关（6 个）
│   └── test_int8.py         模型对比
│
├── vm/                      虚拟机
│   ├── vm.py                VM 管理（安装/启停/SSH）
│   ├── qemu_setup.py        QEMU 部署到项目内
│   ├── provision.sh         VM 内自动配置 Docker+Jupyter
│   └── README.md            安装指引
│
├── docs/                    文档
│   └── ARCHIVE.md           归档分支说明
│
└── .glassbox/               运行时数据（git 忽略）
    ├── pkgs/                Python 依赖 141 MB
    ├── models/              向量模型   596 MB
    ├── rag.db               RAG 数据库
    └── proxy-config.json    面板配置
```

## 快速开始

```bash
# 首次安装
python setup.py

# 启动服务
python server/main.py --port 8788

# 或带桌面窗口
python app.py
```

所有模块都自带 `sys.path` 引导，可从任意目录直接运行：

```bash
python rag/clean.py --stats
python rag/consolidate.py --session xxx
python tools/check_contrast.py
```


## 配置项

全部通过 `http://127.0.0.1:8788/admin` 面板调整，中文说明齐全。

### ⓪ 代理节点

| 参数 | 说明 |
|---|---|
| `host` | `127.0.0.1` 仅本机；`0.0.0.0` 局域网（**强制要求 SK**） |
| `port` | 监听端口，默认 8788 |
| `sk` | 客户端接入密钥 |
| `requireSk` | 是否强制校验 |

### ① 评分模型

| 参数 | 说明 |
|---|---|
| `url` | 评分模型端点 |
| `model` | 建议本地小模型（零成本） |
| `maxPerChunk` | 单次打分的工具数，默认 25 |
| `concurrency` | 并行分片数，默认 6 |
| `threshold` | 保留分数阈值，默认 80 |

### ② 工作模型

| 参数 | 说明 |
|---|---|
| `url` / `sk` / `model` | 实际执行任务的模型 |

**客户端的 `model` 字段会被忽略，一律用这里配置的模型。**

### ③ 向量模型

历史检索的语义路需要向量模型。支持本地 ONNX 与外部 API 两种后端。

| 参数 | 说明 |
|---|---|
| `provider` | `local` 本机 ONNX / `remote` 外部 API / `auto` 优先本地失败回退 |
| `modelDir` | 本地模型目录，留空自动检测 `<GLASSBOX_HOME>/models/...` |
| `dim` | 向量维度。local 固定 1024；remote 填 0 自动探测 |
| `url` | 外部接口地址，如 `http://host:31400/v1`（须含 `/v1`） |
| `sk` | 外部服务 API Key |
| `model` | 外部模型名，如 `text-embedding-3-small` |

**local**：完全离线，首次加载约 3 秒，单条约 250ms，需 596MB 模型文件。

**remote**：无需本地模型，走 HTTP。适合磁盘紧张或想用更强模型。
OpenAI 兼容即可，Ollama 可用 `nomic-embed-text`。

**auto**：优先本地，本地不可用且有 remote 配置时自动回退，
面板「探测向量后端」可看实际生效的是哪个。

```json
// 本地
{"provider": "local", "dim": 1024}

// 外部 OpenAI
{"provider": "remote", "url": "http://host/v1", "sk": "sk-xxx",
 "model": "text-embedding-3-small", "dim": 1536}

// 自动降级
{"provider": "auto", "url": "http://host/v1", "model": "bge-m3"}
```

### ③-b laya 决策模型

laya 是**类型化决策模型**，不是文本生成。协议与 OpenAI 不同，走 `POST /v1/systemone`。

**三种 question 类型**

| 类型 | 用途 | 输入 | 输出 |
|---|---|---|---|
| `noul` | 二分类 | `instructions` | `noul` 概率（>0.5 为 yes）|
| `choice` | 多选分类 | `instructions` + `criteria` | `choice` 标签 |
| `score` | 等级打分 | `instructions` + `criteria` 列表 | `score` 索引 |

**自托管部署（Docker）**

```bash
git clone https://github.com/aspnmy/laya-cpu-docker.git
cd laya-cpu-docker
docker compose up -d
```

- 镜像 `ghcr.io/aspnmy/laya-cpu:0.4.31-165`（权重已烘焙，约 2.3GB）
- 端口 8000，内存峰值 4-5GB，启动约 240 秒
- 验证：`curl http://127.0.0.1:8000/health`

**配置项**

| 参数 | 说明 |
|---|---|
| `url` | 主节点地址，如 `http://10.168.3.123:58181` |
| `fallbackUrl` | 备用节点，主节点失败时自动切换 |
| `sk` | Bearer 密钥，自托管通常不校验 |
| `timeoutSec` | 超时秒数，实测单次 138-721ms |

**CLI 测试**

```bash
python laya_client.py --url http://127.0.0.1:8000 --health
python laya_client.py --noul "帮我改一下 py 项目"
python laya_client.py --choice "查数据库表结构" --labels "编程,数据库,文档"
python laya_client.py --score "逆向 APK" --levels "简单,中等,复杂"
```

**实测延迟**

| 节点 | 中位延迟 | 并发 3 请求 |
|---|---|---|
| 10.168.3.123:58181 | **138ms** | 206ms |
| 10.168.3.165:58181 | 721ms | 3202ms |

两节点结果 100% 一致（确定性推理）。**建议主用快节点，慢节点作故障转移**，
不做矩阵并行（并行只会等慢节点，反而更慢）。

### ④ 系统提示词治理

| 参数 | 说明 |
|---|---|
| `systemMode` | `replace` / `extract` / `keep` |
| `systemPrompt` | replace 模式使用的固定文本 |

### ⑤ 历史治理模式

| 参数 | 说明 |
|---|---|
| `historyMode` | `diff` / `full` |
| `historyAutoSwitch` | 是否按 token 阈值自动切换 |
| `historyTokenThreshold` | 切换阈值，默认 20000 |
| `recentKeep` | 保留最近 N 条原文 |
| `historyModeByBiz` | 按业务主题覆盖，`{"编译":"full"}` |

---

## 核心工具

代理向工作模型注入 5 个工具，**由代理自己执行**，客户端无感知：

| 工具 | 作用 |
|---|---|
| `rag_search` | 混合检索历史（BM25 + 向量 + RRF） |
| `rag_ask` | RAG 问答，返回 evidence 集合 |
| `rag_get` | 凭 hash 回取原文 |
| `rag_store` | 存入当前会话（hash 去重） |
| `rag_stats` | 查看会话库统计 |

### 执行流程

```
工作模型返回 tool_calls
      ↓
代理识别是 rag_* → 自己执行 → 结果回灌
      ↓
模型基于结果继续作答
```

---

## HTTP 端点

| 端点 | 说明 |
|---|---|
| `POST /v1/chat/completions` | OpenAI 兼容对话（主入口） |
| `GET /v1/models` | 模型列表（含别名） |
| `GET /v1/rag/search` | 混合检索（对应 kb_search） |
| `GET /v1/rag/ask` | RAG 问答（对应 kb_rag） |
| `GET /health` | 健康检查（免鉴权） |
| `GET /admin` | 配置面板（免鉴权） |
| `GET /v1/stats` | 治理统计 |

---

## 实测数据

### 系统提示词治理

```
客户端原始 : 35,536 单位
replace 后 :    145 单位
节省       : 99.6%
```

### 工具 schema 压缩

```
305 个工具 : 949,403 → 48,783 单位（省 94.9%）
准确率     : 30 主题测试，与 full 完全持平
```

### 历史模式对比（30 主题 × 40 工具）

| 组合 | 准确率 | token 节省 |
|---|---|---|
| 历史 full / 工具 full | 96.7% | 基准 |
| **历史 full / 工具 diff** | **96.7%** | **60.6%** |
| 历史 diff / 工具 full | 100% | 6.4% |
| 历史 diff / 工具 diff | 96.7% | 67.0% |

**结论**：工具压缩零风险，历史压缩需谨慎（关键数字可能被摘要吃掉）。

---

## 测试

```bash
python test-modes.py          # diff vs full 模式对比
python test-correctness.py    # 30 主题正确性
python test-diff-variants.py  # 三种 diff 策略对比
python test-quadrant.py       # 四象限组合测试
python test-rag-search.py     # 检索层与 HTTP 端点
```

---

## 设计原则

1. **零侵入** —— 不改客户端代码，只换 baseURL
2. **组件自洽** —— 不依赖 DSH 特定 API，纯 HTTP
3. **只压形式不压事实** —— 工具 schema 可压，历史关键值必须保留
4. **fail-open** —— 治理失败放行，不阻断业务
5. **端侧做减法** —— 去冗余交给 GlassBox，审计路由留给网关

---

## 数据存储

```
<DSH_HOME>/governance/
├── proxy-config.json       配置
├── proxy-events.jsonl      档案（可读、可 diff）
└── rag.db                  SQLite（会话 + 向量 + 工具索引）
```

**选 JSONL 存档案的理由**：需要 `tail`/`grep` 现场排查、git 可 diff、纯追加事件流。

---

## 许可

MIT
