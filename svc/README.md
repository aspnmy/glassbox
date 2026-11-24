# 本机向量库（SQLite + ONNX）— 网关 vector-stores 对接

> 2026-11-25 夜间交付。先本机 docker 验证通过（18/18），再网关对接验证通过（24/24），
> 最后按权威库规范提交夜间分支 + 预 PR（不合并）。

## 从哪来

从两个既有资产里提取 **SQLite-RAG 存储层** 与 **量化 ONNX 向量模型工具链**：

| 来源 | 提取内容 | 位置 |
|:-----|:---------|:-----|
| `aspnmy/agent-memory-governance` | SQLite 存储 schema / WAL + busy_timeout / 惰性清理思路 | 原 `rag/store.py` |
| `aspnmy/agent-memory-governance` | ONNX 本地推理封装（decoder-only 池化 + KV 空张量） | 原 `llm/local_embedder.py` |
| `agent_use_tools/dockerfiles/memmachine-123` | provider/维度/前缀三类踩坑经验（作为反面校准） | `README.md` |
| 本机 `10.168.3.165:5000/aspnmy/onnx-embedding:qwen3-0.6b` | 已验证可用的 ONNX 运行时依赖组合 | 镜像内 site-packages |

**不是复制**：原 `store.py` 是会话隔离的记忆库（`records_v2`/`vectors_v2`/TTL），
本服务是**网关可对接的向量库**（`vs_store`/`vs_file`/`vs_chunk`/`vs_vector`），
 schema、语义、端点全部重写；嵌入引擎保留了 decoder-only 的关键推理技巧。

## 架构

```
客户端 / UI / playground
      │  /v1/vector_stores/{id}/search
      ▼
litellm 网关 (10.168.3.123:31400)
      │  provider=pg_vector  或  provider=openai
      ▼
本机向量库服务 (10.168.3.123:18088)
      │  FastAPI
      ├── ONNX 推理   Qwen3-Embedding-0.6B (CPU, 1024 维)
      └── SQLite WAL  /data/vs.db
```

## 目录

| 文件 | 用途 |
|:-----|:-----|
| `embedder_onnx.py` | ONNX 嵌入引擎（decoder-only 池化 + 空 KV cache + L2 归一化），可单独 `--selftest` |
| `store.py` | SQLite 存储层（store / file / chunk / vector / blob 五表，WAL），可单独跑统计 |
| `server.py` | FastAPI 服务，OpenAI `vector_stores` 契约 + 两段式 files |
| `Dockerfile` | 多阶段无（纯运行时），模型不入镜像改为挂载 |
| `requirements.txt` | 依赖静态锁定（禁浮动/latest） |
| `test_acceptance.py` | 本机端到端验收（18 项） |
| `test_gateway_v2.py` | 网关双通道对接验收（24 项） |
| `docker-compose.yml` | 单容器部署样例 |

## 部署

```bash
D=/media/aspnmy/agents/docker/pod_path/vs-onnx-123
mkdir -p $D/data

docker build -t local/vs-onnx:dev .   # 或推 registry 后 pull

docker run -d --name vs-onnx-123 -p 18088:8000 \
  -v /git-data/m3/models/qwen3-embedding-0.6b-onnx/master:/models:ro \
  -v $D/data:/data \
  -e VS_API_KEY=<接入密钥> \
  -e MODEL_TAG=qwen3-embedding-0.6b \
  -e CONFIG_SELF_URL=http://10.168.3.123:18088 \
  local/vs-onnx:dev
```

模型目录只需三个文件：`config.json` / `tokenizer.json` / `onnx/model_quantized.onnx`（约 613MB）。

## 环境变量

| 变量 | 默认 | 说明 |
|:-----|:-----|:-----|
| `MODEL_DIR` | `/models` | ONNX 模型目录（挂载） |
| `VS_DB` | `/data/vs.db` | SQLite 库路径 |
| `VS_API_KEY` | 空 | 非空则校验 `Authorization: Bearer`；空则本机免校验 |
| `MODEL_TAG` | `qwen3-embedding-0.6b` | 对外模型名 |
| `CONFIG_SELF_URL` | `http://127.0.0.1:8000` | `/config` 端点回报的自地址 |
| `CHUNK_SIZE` | `800` | 分块长度（字符） |
| `CHUNK_OVERLAP` | `120` | 超长段落滑窗重叠 |
| `MIN_CHUNK_CHARS` | `40` | 小于此长度的块与相邻块合并 |
| `MAX_NUM_RESULTS` | `50` | 单次检索上限 |

## 端点

本机直连（`VS_API_KEY` 鉴权）：

```
GET    /health
GET    /config                              url|sk|model（内部配置源格式）
GET    /v1/models
POST   /v1/embeddings                       OpenAI 兼容
POST   /v1/files                            两段式① 上传原始文件取 id
POST   /v1/vector_stores
GET    /v1/vector_stores
GET    /v1/vector_stores/{sid}
DELETE /v1/vector_stores/{sid}
POST   /v1/vector_stores/{sid}/files         两段式② attach（可带 content 一步到位）
GET    /v1/vector_stores/{sid}/files
GET    /v1/vector_stores/{sid}/files/{fid}
GET    /v1/vector_stores/{sid}/files/{fid}/content
DELETE /v1/vector_stores/{sid}/files/{fid}
POST   /v1/vector_stores/{sid}/search
GET    /v1/stats
```

## 网关对接（两种 provider，能力不同）

网关 `vector_store/new` 注册，`litellm_params` 带 `api_base` + `api_key`。

### 通道 A · `pg_vector`（推荐做检索）

```json
{
  "vector_store_id": "my-store",
  "custom_llm_provider": "pg_vector",
  "litellm_params": {
    "api_base": "http://10.168.3.123:18088",
    "api_key": "<VS_API_KEY>"
  }
}
```

网关请求 `{api_base}/v1/vector_stores/{id}/search` —— **与本次实现完全一致**。
**限制（上游 litellm 硬约束）**：文件上传/列表/回取一律 500
`Vector store file create is not supported for pg_vector`。
文件请走通道 B 或直传本机。

### 通道 B · `openai`（检索 + 文件全功能）

```json
{
  "vector_store_id": "my-store",
  "custom_llm_provider": "openai",
  "litellm_params": {
    "api_base": "http://10.168.3.123:18088/v1",
    "api_key": "<VS_API_KEY>"
  }
}
```

注意 `api_base` **必须带 `/v1`**（网关自己拼 `/vector_stores/...`）。

文件两段式：

```bash
# ① 直传本机取 file_id（网关自身 /v1/files 需要 config.yaml 的 files_settings，
#    当前生产未配置，故这一步走本机）
FID=$(curl -s -X POST http://10.168.3.123:18088/v1/files \
  -H "Authorization: Bearer $VS_API_KEY" -H 'Content-Type: application/json' \
  -d '{"filename":"a.txt","content":"正文..."}' | jq -r .id)

# ② 经网关 attach（网关会落向量并返回 chunk_count）
curl -s -X POST http://10.168.3.123:31400/v1/vector_stores/my-store/files \
  -H "Authorization: Bearer $MASTER_KEY" -H 'Content-Type: application/json' \
  -d "{\"file_id\":\"$FID\"}"
```

`api_base` 也可以用内网地址 `http://10.168.3.123:18088/v1`，与 `pg_vector` 通道并存无冲突。

## 验收

```bash
# 本机 18 项
python3 test_acceptance.py http://127.0.0.1:18088 <VS_API_KEY>

# 网关双通道 24 项
python3 test_gateway_v2.py http://10.168.3.123:31400 <MASTER_KEY> \
  http://10.168.3.123:18088 <VS_API_KEY>
```

四类语义召回是所有验收的核心判据（每类查询必须命中对应段落的关键值）：

| 查询 | 期望命中关键值 |
|:-----|:---------------|
| 镜像推送到哪个仓库 | `10.168.3.123:30002` |
| 并发数怎么影响上下文长度 | `n_seq_max` |
| guardrail 名称能用中文吗 | `x-litellm-applied-guardrails` |
| 冷备盘每天几点同步 | `/mnt/cold-backup-01` |

## 踩坑清单（全部实测）

### 1. file content 端点必须返回 JSON，不能返回纯文本

按 OpenAI 语义返回 JSON：

```json
{"file_id":"...","object":"vector_store.file_content.page",
 "data":[{"type":"text","text":"..."}],"has_more":false}
```

返回 `text/plain` 时，网关按 JSON 解析报
`APIError: OpenAIException - Expecting value: line 1 column 1 (char 0)`（500）。

### 2. `pg_vector` 通道的文件接口在网关侧不可用

上游 `litellm/vector_store_files/main.py` 的 provider 白名单**只含 OPENAI**，
`pg_vector` 直接抛 `not supported`。这是网关能力边界，不是本服务缺陷 ——
本服务的文件接口直连可用（本机 18 项验收覆盖）。

### 3. 网关自身 `/v1/files` 需要 `files_settings`

未在 `config.yaml` 配置时报 `files_settings is not set`。
所以两段式的第①步走本机直传（`/v1/files`），只把第②步 attach 交给网关。

### 4. `openai` 通道的 `api_base` 必须带 `/v1`

`PGVectorStoreConfig.get_complete_url` 自己拼 `/v1/vector_stores`，
`OpenAIVectorStoreConfig.get_complete_url` 拼 `{api_base}/vector_stores`。
两者差一个 `/v1`，少写会 404。

### 5. decoder-only ONNX 的 KV cache 必须喂 0 长度张量

Qwen3-Embedding 导出后把 `past_key_values.{L}.{key,value}` 声明为必需输入
（本模型 56 个，即 28 层 ×2）。不喂会 `Invalid input`；
喂 `[B, kv_heads, 0, head_dim]` 即等价于"无历史"。

### 6. 池化必须按 attention_mask 取最后一个有效 token

padding 在右侧时，序列尾部是 pad。按 `mask.sum(axis=1)-1` 定位，
直接取 `h[:, -1]` 会把 pad 的隐状态当句向量，语义排序会全面失真。

### 7. embedding 维度必须与本地模型实际输出一致（1024）

memmachine-123 的血泪：配置写 1536 而网关实际返回 1024，
首次写入向量即失败。本服务直接读 ONNX 输出形状，且入库前记录 `dim`，
载入时维度不一致的行跳过而非崩溃。

### 8. `sqlite3` 建表必须在每库每进程只执行一次

原 `agent-memory-governance/rag/store.py` 的教训：每次连接都 `executescript`
会持续抢占写锁，面板连点几次就 `database is locked`。
本实现在 `_INITED` 集合里记住已初始化路径。

## 待澄清（夜间不自行拍板）

1. **是否把它作为生产 k3s 业务**：本次是 docker 快速测试栈（符合"docker 测试 / k3s 生产"规范）。
   k3s 化需要 Deployment + PVC + Service 另定，且要确认是否与现有 `kv_rag`（165:9800）职责重叠。
2. **是否替换 `kv_rag` 通道**：现有唯一在用库是 `kv_rag`（165:18787，`system-agents`）。
   本服务是**自建轻量替代**，还是**并列的独立能力**？两者语义缓存能力不同（kv_rag 有密文与 salt）。
3. **是否给网关补 `files_settings`**：补了之后两段式第①步也能走网关，端到端更统一。
   这是网关基础设施改动，按门禁留给人工决策。
4. **镜像是否推 registry**：当前只 `docker build` 到本机 `local/vs-onnx:dev`。
   推 `123:30002` 或 `165:5000` 待确认。

## 与 memmachine-123 的关系

`memmachine-123` 是**记忆服务**（event/episodic/semantic 三层 + qdrant + pgvector），
本服务是**向量库后端**（单一 store→file→chunk→vector）。

重叠点仅在"向量化 + 存储 + 检索"这三步：
- memmachine 的 qdrant 版镜像与配置校验坑（provider 白名单、维度 1024、`aspnmy/` 前缀）本次用作校准
- 本服务不需要 postgres/qdrant，单容器 + 单 SQLite 文件，部署面小一个数量级

两者不互相替代：需要**会话记忆衰减/TTL/三层整理** 用 memmachine；
只需要**网关 vector-stores 后端** 用本服务。
