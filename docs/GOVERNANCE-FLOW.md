# 本项目端侧治理的完整链路

> 梳理时间：2026-11-16
> 依据：`server/main.py` 实际代码（handle_chat → forward）

---

## 一、两种客户端，两条路径

本项目要同时服务两类客户，这是整个设计的出发点：

| 客户类型 | 例子 | 特征 | 谁提供工具 | 谁驱动回环 |
|---|---|---|---|---|
| **外部重量客户端** | DSH / Cline / Cursor | 自带完整工具集与执行环境 | 客户端 | 客户端 |
| **内嵌轻量客户端** | 本项目 Chat UI | 只有浏览器，无文件/进程权限 | **前端定义 + 后端执行** | 后端 |

两条路径共用**同一段治理代码**，差别只在「工具从哪来、谁执行」。

---

## 二、外部客户端路径（当前生产用法）

```
DSH（客户端）
  │  POST /v1/chat/completions
  │  {model, messages[含全量历史], tools[305 个]}
  ▼
┌──────────────────────────────────────────────────────┐
│ GlassBox  handle_chat()                              │
│                                                       │
│  ① 系统提示词治理  govern_system()                    │
│     replace / skeleton / keep                         │
│     264,315 单位 → 145 单位（省 99.9%）               │
│                                                       │
│  ② 会话标识  resolve_session_id()                     │
│     三级优先：显式 SID > client+首条 > 指纹            │
│                                                       │
│  ③ 补历史  _load_history_from_store()                 │
│     按 SID 从 rag.db 找回客户端没带的历史              │
│     sha256 去重，客户端带的优先                        │
│                                                       │
│  ④ 历史量化  quantify_history()                       │
│     full / diff（阈值 20000 token 自动切换）           │
│     diff = 保留最近 K 条原文 + 更早的压成索引表        │
│     100 轮 ≈ 47,271 → 2,597 单位（恒定）              │
│                                                       │
│  ⑤ 工具治理                                            │
│     · 业务预筛  PRESET_BIZ                            │
│     · 评分筛选  score_tools()  laya 或 OpenAI         │
│     · 参数瘦身  只留 name+type，丢嵌套描述            │
│     · 兜底      全剃光时至少留 minKeepTools 个         │
│     305 个 888,279 单位 → 精简后（省 95.9% 字节）      │
│                                                       │
│  ⑥ 核心工具合并  CT.merge_into()                       │
│     同名去重（客户端优先），只补客户端没有的           │
│     RAG 预检：历史 < 3 条不注入 rag_*（防空转）         │
│                                                       │
│  ⑦ 工具索引同步  RS.sync_tool_registry()               │
│     每次治理都去重入库，供下次评分复用                 │
│                                                       │
│  ⑧ 替换 model  强制用面板配置的工作模型                │
│     忽略客户端的 model 字段                            │
└──────────────────────────────────────────────────────┘
  │  POST {治理后的 messages + 精简 tools}
  ▼
工作模型（LiteLLM / 任意 OpenAI 兼容端点）
  │  返回 tool_calls
  ▼
┌──────────────────────────────────────────────────────┐
│ forward() 工具回环（最多 6 轮）                        │
│                                                       │
│  tool_calls 分流：                                     │
│    ├─ 核心工具（rag_* / fs_* / exec）                  │
│    │    → 服务端自己执行  CT.execute()                 │
│    │    → 结果以 role:tool 回灌                        │
│    │    → 继续下一轮                                   │
│    │                                                   │
│    └─ 客户端工具（read/write/pwsh…）                   │
│         → 原样转交流式 tool_calls                      │
│         → 客户端执行后带结果再请求                      │
│                                                       │
│  熔断：检索连续 2 轮为空 → 注入提示词让模型用自身知识   │
│  兜底：6 轮耗尽 → 不带工具再请求一次，保证有回答        │
└──────────────────────────────────────────────────────┘
  │  SSE / JSON
  ▼
客户端拿到回答
```

**关键点**：外部客户端把自己的工具（305 个）都发过来，
GlassBox 只做「评分 + 瘦身 + 补充」，执行仍由客户端做。
这就是为什么 `mcp__rea__*` 那 207 个工具能被压掉 87.6% ——
它们只是 schema 占地方，实际执行在客户端。

---

## 三、内嵌 Chat UI 路径（本轮要实现）

### 3.1 与外部客户端的本质差异

Chat UI 跑在浏览器里，**没有文件系统、没有进程权限**。
它不能像 DSH 那样自带执行环境。

所以它的工具必须：

```
前端定义 schema  →  后端执行  →  结果回前端
```

### 3.2 正确设计（用户意图纠偏）

**错误理解**（我之前的想法）：
> 等后端 /v1 注入工具，Chat UI 什么都不管。

**正确理解**：
> Chat UI 是**内嵌客户端**，工具由它自己提供。
> 后端只提供纯执行能力，不做「要不要注入」的决策。

原因：不是所有客户都自建 LLM 网关。Chat UI 要能独立工作 ——
即使换成别人的 OpenAI 端点，它也能正常对话并执行工具。

### 3.3 实际链路

```
Chat UI（浏览器）
  │  前端写死工具定义（不依赖 /admin/tool/list）
  │  {model, messages, tools:[fs_read, fs_write, exec…]}
  │
  │  POST /v1/chat/completions   ← 仍走治理，享受全部优化
  ▼
GlassBox handle_chat()
  │  ① 系统提示词治理
  │  ② 会话标识（X-GlassBox-Session 头）
  │  ③ 补历史
  │  ④ 历史量化
  │  ⑤ 工具治理（对话场景工具少，走 minScoreCount 跳过评分）
  │  ⑥ 核心工具合并（fs_* 已在 tools 里，同名去重不重复）
  ▼
工作模型 → tool_calls: [{name:'fs_write', arguments:{...}}]
  │
  ▼
forward() 判定：fs_write 是核心工具
  │  → 服务端调 CT.execute('fs_write', args)
  │  → fs_tools 内部经 core.permissions 检查
  │      · normal 模式：只能写 /workspace
  │      · expert 模式：可写系统任意路径（关键路径仍拦）
  │  → 若运维模式=runtimeMode=vm，则实际写进 smolvm 里的 Debian
  │  → 结果回灌
  ▼
继续下一轮 → 模型看到执行结果 → 继续或收尾
  ▼
Chat UI 拿到最终回答
```

**结论**：Chat UI 只需要「传 tools」这一件事，
后端现有的 forward 回环就会接管执行。改动量极小。

### 3.4 为什么工具要前端定义而不是后端下发

| 方案 | 问题 |
|---|---|
| 后端 `/admin/tool/list` 下发 | Chat UI 依赖本项目后端实现，换个网关就废了 |
| **前端写死**（选定） | 前端自己知道能执行什么，与后端解耦 |

工具定义就 7 个（fs_read/fs_write/fs_edit/fs_glob/fs_grep/fs_list/exec），
写在前端约 60 行，完全可控。

### 3.5 后端仍保留的端点

虽然工具定义在前端，但后端保留两个端点作为**可选辅助**：

```
GET  /admin/tool/list   返回服务端权威版 schema（供调试/对齐）
POST /admin/tool/exec   {name, args} → 结果
```

第二个端点的用途：**纯前端回环模式**。
如果 Chat UI 想完全自己驱动回环（不依赖后端 forward），
就调这个。这样即使在非治理场景下 Chat UI 也能干活。

---

## 四、AI 改自己代码的安全通道

### 4.1 为什么不能直接改

```
AI 调 fs_write 改 server/main.py
  ↓
① 语法错 → 当前进程仍在跑旧代码，看起来正常
  ↓
② 一旦重启 → 服务起不来 → 面板打不开 → 只能人工上机救
  ↓
   等于「立刻死亡」
```

### 4.2 正确流程（core/selfupdate.py）

```
① stage    写副本到 .glassbox/staging/<子路径>，线上不动
              ↓
② verify   逐项校验：
              · py_compile 语法
              · 子进程里 import（不污染当前进程）
              ↓ 不通过 → 停止，线上零影响
③ backup   复制线上文件到 .glassbox/backup/<时间戳>/
              ↓
④ apply    同盘原子替换（copy 到 .tmp 再 os.replace）
              ↓
⑤ restart  让独立进程延迟 2 秒后执行重启，自己先发完响应
              ↓
⑥ 健康检查  45 秒内 /health 不通 → 自动回滚 → 再重启
              ↓
⑦ rollback 从 backup 恢复 → 重启 → 回到可用状态
```

### 4.3 白名单

只允许改这些（防误改系统文件）：

```
core/  llm/  rag/  server/  admin/  tools/  tests/  docs/
app.py  setup.py  reorg.py  README.md  .gitignore  ver
```

### 4.4 备份保留

最近 10 份，可 `python core/selfupdate.py rollback` 回退到任一版本。

---

## 五、双轨能力清单（本地 + 远程并存）

这是本项目的核心设计原则：**两类客户都能用**。

| 能力 | 本地 | 远程 | 配置项 |
|---|---|---|---|
| 向量模型 | ONNX 内置（Qwen3-Emb-0.6B） | OpenAI 兼容 API | `embedding.provider` |
| 评分模型 | laya（CPU 决策模型） | OpenAI 兼容（27B） | `scoring.backend` |
| 工作模型 | — | 必须远程（LLM） | `working.url` |
| 代码执行 | 本机 subprocess | VM 内 smolvm | `governance.runtimeMode` |
| 权限范围 | 工作区 | 全系统 | `governance.permissionMode` |

**为什么这样设计**：

- 有内网 GPU 的用户：向量走本地、评分走 27B、工作模型走内网 LLM
- 只有 CPU 的用户：向量走本地 ONNX、评分走 laya、工作模型走公网 API
- 完全离线：向量本地、评分 laya、工作模型不可用（但治理与 RAG 仍工作）

---

## 六、当前实现状态

| 环节 | 状态 |
|---|---|
| 系统提示词治理 | ✅ 省 99.9% |
| 会话标识三级优先 | ✅ 显式 SID 生效 |
| 服务端补历史 | ✅ 隔离且能找回 |
| 历史量化 full/diff | ✅ 阈值 20000 自动切 |
| 工具评分 + 瘦身 | ✅ 省 95.9% |
| 核心工具合并去重 | ✅ 12 个，5.9KB |
| 工具索引同步 | ✅ 每次治理入库 |
| forward 工具回环 | ✅ 6 轮 + 熔断 + 兜底 |
| **Chat UI 传 tools** | ⏳ 本轮要做 |
| **自更新安全通道** | ✅ core/selfupdate.py 已写 |
| 后端工具执行端点 | ✅ /admin/tool/exec |
| VM 内执行 | ✅ smolvm Debian 13 |

---

## 七、本轮待做

1. Chat UI 前端定义 7 个工具并传给 `/v1/chat/completions`
2. Chat UI 显示工具执行过程（从流式响应解析）
3. 把 `core/selfupdate.py` 暴露成工具（`self_stage` / `self_apply` / `self_rollback`）
4. 验证 AI 能改自己的代码并通过安全通道生效
5. VM 内装 Docker 等常用工具
6. 清理垃圾 + 平铺优化 + 推仓库
