# 提示词治理全流程

> 依据实际代码梳理：`server/main.py` handle_chat L1177-1420、forward L3784
> 日期：2026-11-18

---

## 一句话

GlassBox 在「客户端 → 模型」之间做一次全量改写：**系统提示词替换、历史压缩成索引表、工具按任务筛掉、只留必要参数**，然后把精简后的请求转给上游。响应回来后再把调用记入本地 RAG，供下轮检索。

---

## 一、请求进入

```
客户端 POST /v1/chat/completions
        │
        ▼
   鉴权（可选 x-api-key）
        │
        ▼
   handle_chat(body)        ← L1177
```

**注意**：`forward()`（L3784）只是最后那一步「发往上游」，治理逻辑全在 `handle_chat` 里。

---

## 二、七个治理阶段（严格按执行顺序）

### 阶段 0：成本基线

```python
cost_sys1 = split_units(messages)[0]      # 治理后的系统提示词体积
task = user_text_of(messages)             # 提取用户任务文本
```

`task` 是后面工具评分的输入。取法：最后一条 user 消息的文本。

---

### 阶段 1：系统提示词治理 `govern_system()` L864

三种模式（`governance.systemMode`）：

| 模式 | 行为 | 适用 |
|---|---|---|
| `replace` | 用 `systemPrompt` 配置的固定文本**整体替换** | 省最多、前缀缓存命中率最高 |
| `extract` | 只保留含 `systemExtractKeep` 关键词的片段，每条截 2000 字 | 折中 |
| `keep`（默认） | 不动 | 客户端提示词已精简 |

**replace 的关键价值**：每轮前缀完全一致 → 上游 provider 的前缀缓存必然命中，首 token 延迟大幅下降。

```python
# replace 实现要点
new_msgs = [m for i, m in enumerate(messages) if i not in set(sys_idx)]
new_msgs = [{'role': 'system', 'content': fixed}] + new_msgs
```

实测效果：系统提示词体积减少 **98.2%**（历史测量）。

---

### 阶段 2：会话标识

```python
sid, sid_src = resolve_session_id(messages, headers, body)
```

三级优先：

1. 客户端显式传的 `X-GlassBox-Session` 头
2. 客户端标识（`X-GlassBox-Client`）
3. 消息内容指纹推断（兜底）

`sid` 是后面所有 RAG 操作的隔离键。

---

### 阶段 3：历史量化 `quantify_history()` L1245

这是治理里最复杂的一步。

**前置动作**（`historyInjectFromStore=true` 时）：从库里补回该会话的历史，让「会话隔离」真正意味着「历史能找回」。

**核心转换**：

```
原始历史（N 条完整消息）
        │
        ▼  切块 + 去重 + 摘要
        │
        ▼
摘要 + hash 索引表（1 条 system 消息 + 若干摘要行）
        │
        ▼
模型需要细节时，凭 hash 调 rag_body 回取原文
```

**为什么这样设计**：原始记录留在本地库，只把「摘要 + hash」提交给上游。事实数据不上云，token 也省下来了。

**降级保护**：量化失败时 `except` 捕获并继续用原 messages，不阻断请求。

---

### 阶段 4：工具治理 —— 核心

```python
raw_tools = body.get('tools') or []
if raw_tools and gov.get('toolsMode') != 'off':
```

#### 4.1 提取与预筛

```python
named = [(name, first_sentence(desc, maxToolDesc))]
```

描述只取**第一句**，上限 180 字符（可配）。

**业务预筛**（`preset != 'all'` 时）：按工具名前缀映射业务域，只留该域的工具。

#### 4.2 是否值得调模型

```python
min_score_count = int(gov.get('minScoreCount', 4))
if len(named) <= min_score_count or not task:
    scores = {}          # 跳过评分，全留
```

**为什么**：1 个工具评分实测耗时 6.4 秒，但结果一定是全留（没有可比较对象）。纯浪费。

#### 4.3 评分 `score_tools()`

三种后端（`scoring.backend`）：

| 后端 | 实现 | 延迟 | 适用 |
|---|---|---|---|
| `openai` | 分片并发，每片 25 个工具，问模型「哪些与任务相关」 | 秒级 | 精度优先 |
| `laya` | 本地 0.6B 决策模型，一次全量三档分类 | 快 | 工具名多是英文标识符，够用 |
| `off` | 不评分 | 0 | 关掉治理 |

**评分缓存**：`key = hash(工具名集合 + 任务关键词)`，避免同一任务重复打分。

#### 4.4 阈值筛选

```python
_be = str(_sc.get('backend') or 'openai').lower()
_tbb = _sc.get('thresholdByBackend') or {}
thr = int(_tbb.get(_be, _sc.get('threshold', 80)))
```

**按后端分别设阈值** —— laya 的三档分数分布与 openai 的完全不同，用同一阈值会误杀。

#### 4.5 保留判定

```python
if is_core or s is None or s >= thr:
    保留
```

三条兜底：
- `is_core`：本组件核心工具（`rag_*`、`fs_*`、`exec`、`self_*`）永远保留
- `s is None`：评分缺失也保留，避免误杀
- `s >= thr`：达标保留

#### 4.6 参数压缩

```python
# 保留参数名与类型，丢弃嵌套 desc/schema
# 关键：不能清空 properties，否则模型无法传参
```

**这是最容易被做错的一步**：把 `properties` 清空确实省 token，但模型就不知道传什么参数了，工具调用必然失败。

#### 4.7 剃光兜底

```python
# 评分把所有工具剃光时，至少留分数最高的几个
```

实测出现过 `1 → 0`：模型失去全部能力。所以强制保底。

**实测效果**：工具字节减少 **69.9%**（ChatUI 路径）。

---

### 阶段 5：预检 RAG 工具是否注入 L1353

```python
hist_count = SELECT COUNT(*) FROM records_v2 WHERE session_id=?
rag_available = hist_count >= ragMinRecords     # 默认 3
```

**业务原则**：RAG 是记忆辅助，不是必经关卡。

历史为空时注入检索工具，模型会反复空转（实测连调 6 轮全空，耗尽轮次后返回空回复），反而妨碍它用自身知识作答。

**降级**：预检异常时默认注入（宁可多给也别让用户用不了）。

---

### 阶段 6：合并核心工具 L1375

```python
merge_into(tools, existing_names, return_names=True)
```

把本组件提供的工具（`rag_*`、`fs_*`、`exec`、`self_*`）合进工具列表。

**关键设计**：`return_names=True` 返回「实际注入了哪些名字」。这个集合决定执行权归属：

```
会话起点决定终点，终点决定执行者
```

- 服务端注入的工具 → 服务端执行
- 客户端自带同名工具 → 交回客户端执行
- `X-GlassBox-Client-Exec: 1` → 客户端执行全部

#### 同步工具索引

```python
RS.sync_tool_registry(conn, out_tools, source='client')
RS.save_tool_scores(conn, scores, task)
```

每次治理都把去重后的工具写进库，供面板「工具目录」展示与后续复用。

---

### 阶段 7：转发 `forward()` L3784

```python
forward(cfg, body, session_id=sid, injected=injected_names,
        client_exec=client_exec)
```

按 `injected` 集合路由每个 tool_call 的执行方。

---

## 三、响应回来后

```
上游响应
    │
    ▼
转发给客户端（流式逐块）
    │
    ▼
记录入库（后台）
    ├─ records_v2：切块 + hash + 摘要 + embedding
    └─ 供下轮「历史量化」与「RAG 检索」使用
```

---

## 四、完整数据流图

```
┌─────────────────────────────────────────────────────────────┐
│ 客户端                                                       │
│   messages[] + tools[] + task                               │
└────────────────────────┬────────────────────────────────────┘
                         │
         ┌───────────────▼───────────────┐
         │ ① 系统提示词治理               │  replace/extract/keep
         │    govern_system()            │  最多省 98.2%
         └───────────────┬───────────────┘
                         │
         ┌───────────────▼───────────────┐
         │ ② 会话标识                     │  显式 > 客户端 > 指纹
         │    resolve_session_id()       │
         └───────────────┬───────────────┘
                         │
         ┌───────────────▼───────────────┐
         │ ③ 历史量化                     │  原文留在本地库
         │    quantify_history()         │  只提交「摘要 + hash」
         └───────────────┬───────────────┘
                         │
         ┌───────────────▼───────────────┐
         │ ④ 工具治理                     │
         │    ├ 提取（描述取第一句）       │
         │    ├ 业务预筛                  │
         │    ├ 评分（openai/laya/off）   │
         │    ├ 阈值筛选（按后端）         │
         │    ├ 参数压缩（留名与类型）     │
         │    └ 剃光兜底                  │  最多省 69.9%
         └───────────────┬───────────────┘
                         │
         ┌───────────────▼───────────────┐
         │ ⑤ RAG 预检                     │  历史 ≥3 条才注入
         │    避免模型空转                 │
         └───────────────┬───────────────┘
                         │
         ┌───────────────▼───────────────┐
         │ ⑥ 合并核心工具 + 同步索引       │  决定执行权归属
         │    merge_into(return_names)   │
         └───────────────┬───────────────┘
                         │
         ┌───────────────▼───────────────┐
         │ ⑦ 转发上游                     │
         │    forward(injected=...)      │
         └───────────────┬───────────────┘
                         │
                         ▼
                    上游模型
                         │
         ┌───────────────▼───────────────┐
         │ 记录入库（records_v2）          │
         │ 切块 + hash + 摘要 + embedding │
         └───────────────────────────────┘
```

---

## 五、治理与执行权的正交性

**这是本项目最容易被误解的一点。**

治理（省 token）与执行（谁跑工具）是**两个独立维度**：

| | 服务端执行 | 客户端执行 |
|---|---|---|
| **治理开** | 工具被筛过，服务端跑 | 工具被筛过，客户端跑 |
| **治理关** | 全量工具，服务端跑 | 全量工具，客户端跑 |

客户端自执行（`X-GlassBox-Client-Exec: 1`）时，服务端**只做治理不做执行**，但治理照常进行。所以 ChatUI 路径同样享受 98.2% / 69.9% 的缩减。

---

## 六、配置项全表

| 配置 | 默认 | 作用 |
|---|---|---|
| `systemMode` | `keep` | `replace`/`extract`/`keep` |
| `systemPrompt` | — | replace 模式用的固定提示词 |
| `systemExtractKeep` | — | extract 模式保留的关键词 |
| `historyEnabled` | `true` | 是否量化历史 |
| `historyInjectFromStore` | — | 是否从库补历史 |
| `toolsMode` | — | `off` 时跳过工具治理 |
| `maxToolDesc` | 180 | 工具描述截断长度 |
| `minScoreCount` | 4 | 少于等于此数不评分 |
| `preset` | `all` | 业务预筛域 |
| `threshold` | 80 | 通用阈值 |
| `thresholdByBackend` | — | 按后端分别设阈值 |
| `coreToolsEnabled` | `true` | 是否注入核心工具 |
| `ragMinRecords` | 3 | 历史多少条才注入 rag_* |
| `scoring.backend` | `openai` | 工具评分后端 |
| `scoring.recordsBackend` | `''` | 记录评分后端（`local`/`openai`/`laya`） |
| `scoring.local.model` | `qwen3-rk-int4.onnx` | 本地模型文件 |
| `scoring.local.topics` | 3 个主题 | 本地评分主题 |

---

## 七、关键实测数字

| 指标 | 数值 | 场景 |
|---|---|---|
| 系统提示词缩减 | **98.2%** | replace 模式 |
| 工具字节缩减 | **69.9%** | ChatUI 路径 |
| 工具评分延迟（laya） | 快 | 本地 0.6B |
| 工具评分延迟（openai） | 秒级 | 分片并发 |
| 单工具评分 | 6.4s | 所以 ≤4 个工具跳过 |
| 本地记录评分 | 1467ms/次 | int4，3 主题 |

---

## 八、三个反直觉的设计（都是踩坑换来的）

### ① 工具少时不评分

1 个工具评分 6.4 秒，结果一定全留。**没有可比较对象时，评分纯浪费**。

### ② 参数 properties 不能清空

清空确实省 token，但模型不知道传什么参数，调用必失败。**只能压描述，不能删结构**。

### ③ 历史为空不注入 RAG 工具

注入后模型会反复空转检索，连调 6 轮全空，耗尽轮次后给用户返回空回复。**反而比不注入更差**。

---

## 九、常见误解澄清

| 误解 | 实际 |
|---|---|
| 「治理后会降低模型能力」 | 只删与当前任务无关的工具；核心工具、评分缺失、剃光兜底三重保护 |
| 「客户端自执行就不治理了」 | 治理照做，只是执行权交回客户端 |
| 「记录评分能用 laya」 | 不能。laya 对中文无语义区分度（实测完整技术结论与单字「嗯」都判低价值） |
| 「本地 reranker 能给质量打分」 | 不能。它是检索相关度模型，必须按主题筛选 |
| 「历史量化会丢信息」 | 原文留在本地库，凭 hash 可回取，只是不提交给上游 |

---

*本文档依据 `server/main.py` 实际代码梳理，行号可核对。*
