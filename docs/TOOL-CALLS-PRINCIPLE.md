# 原理：tool_calls 的归属与自进化的安全性

> 这是本项目最核心的设计原理。不理解它就无法让 AI 安全地改自己。

---

## 一、OpenAI 协议里 tool_calls 归谁

标准循环：

```
客户端 ──[tools]──> GlassBox ──[tools]──> LLM
                                            │
LLM ──[tool_calls]──> GlassBox ──[tool_calls]──> 客户端
                                                    │
                                         客户端执行工具
                                                    │
客户端 ──[role:tool]──> GlassBox ──> LLM
```

**关键**：`tool_calls` 是模型返回给**发起请求者**的。
谁发起，谁执行。这是协议层的约定，不是实现选择。

所以 GlassBox 作为中间人，**默认不该碰 tool_calls**——
它应该原样转发，让客户端执行。

---

## 二、那 GlassBox 为什么会自己执行 rag_*？

因为那是**增强**，不是代理职责。

| 场景 | 客户端有 RAG 吗 | GlassBox 做什么 |
|---|---|---|
| 外部客户端（DSH） | ✗ 没有 | 注入 rag_*，模型调用时自己执行，结果直接喂回 LLM。客户端完全看不到 RAG 发生过 |
| 外部客户端自带同名工具 | ✓ 有 | **不注入**（去重），tool_calls 转交客户端 |

这就是「增强模式」：GlassBox 短暂地充当了**半个客户端**。

**成立的前提是：这个工具是 GlassBox 自己加的。**
只有当工具是它注入的，它才有资格执行。

---

## 三、当前代码的 Bug

```python
# server/tools.py
def is_core_tool(name):
    return name in ('fs_read', 'fs_write', ...)   # ← 只看名字！
```

```python
# server/main.py forward()
core_calls   = [tc for tc in tool_calls if CT.is_core_tool(name)]
client_calls = [tc for tc in tool_calls if not CT.is_core_tool(name)]
```

**问题**：`is_core_tool` 只看名字，不看来源。

如果 Chat UI 自己传了 `fs_read`：

```
merge_into()  → 发现同名，跳过不注入（对的）
forward()     → is_core_tool('fs_read') 仍返回 True
              → 服务端自己执行了！
              → Chat UI 永远收不到 tool_calls
```

**后果**：
1. Chat UI 无法像正常客户端那样工作
2. 更严重：**AI 改代码时绕过了 Chat UI 的拦截**，
   服务端直接 `fs_write` 写线上源码 → 立刻死亡

---

## 四、正确原则

> **工具的执行权归提供者。**
>
> 客户端提供的工具 → 转交客户端执行
> GlassBox 注入的工具 → GlassBox 自己执行

实现上必须知道「本次注入了哪些」：

```python
# handle_chat
injected = set()                       # 本次真正注入的工具名
if rag_available:
    tools_out, injected = CT.merge_into(tools_out)

# 传给 forward
out['_glassbox_injected'] = injected    # 内部字段，转发前删除
```

```python
# forward
def _is_glassbox_tool(name):
    return name in injected_set        # 只看注入的，不看名字
```

这样：
- 外部客户端不带 fs_* → 服务端注入 → 自己执行
- Chat UI 带 fs_* → 不注入 → 转交 Chat UI 执行

---

## 五、Chat UI 的回环（和外部客户端一模一样）

```
Chat UI 发请求（带 7 个工具）
  │
  ▼
GlassBox 治理 → LLM
  │
  ▼
LLM 返回 tool_calls: [{name:'fs_write', arguments:'{...}'}]
  │
  ▼
GlassBox: 这些工具不是我注入的 → 原样返回给 Chat UI
  │
  ▼
Chat UI 收到 tool_calls
  │  自己决定怎么执行
  ├─ 普通文件读写 → POST /admin/tool/exec
  └─ 改源码      → POST /admin/self/stage  ← 强制走安全通道
  │
  ▼
拿到结果 → 拼成 role:tool → 再发请求
  │
  ▼
最多 6 轮，得到最终回答
```

**业务实现与外部客户端完全一致。**
区别只在「执行时调谁」：DSH 调本地进程，Chat UI 调 HTTP 端点。

---

## 六、自进化的安全闸门

### 6.1 危险在哪

```
AI 想优化自己的代码
  → 调 fs_write 写 server/main.py
  → 语法错 / 逻辑 bug
  → 当前进程还跑旧代码，看起来正常
  → 重启 → 服务起不来 → 面板打不开
  → 只能人工上机救 = 立刻死亡
```

### 6.2 闸门设计：物理阻断，不靠自觉

**在 fs_write / fs_edit 里加检查**：

```python
# server/fs_tools.py
SOURCE_EXT = ('.py', '.js', '.css', '.html')
SOURCE_DIR = ('core/', 'llm/', 'rag/', 'server/', 'admin/')

def _is_source(path):
    p = str(path).replace('\\','/')
    return (p.endswith(SOURCE_EXT) and
            any(d in p for d in SOURCE_DIR))

def t_fs_write(args):
    if _is_source(path):
        return _err(
            '禁止直接修改项目源码。请用 self_stage 写入副本，'
            '校验通过后 self_apply 原子替换并重启。'
            '直接改会导致服务无法启动。')
    ...  # 普通文件正常写
```

这样即使 AI 想"抄近路"，也会被挡住——不是靠提示词约束，是代码层拦截。

### 6.3 self_* 工具（AI 改代码的唯一通道）

| 工具 | 作用 |
|---|---|
| `self_stage` | 写副本到 `.glassbox/staging/`，线上不动 |
| `self_verify` | 语法 + import 校验副本 |
| `self_apply` | 备份 → 原子替换 → 重启 → 健康检查 → 失败自动回滚 |
| `self_rollback` | 回滚到指定备份 |
| `self_status` | 查看进行中的改动与历史备份 |

完整闭环：

```
AI: self_stage('server/main.py', 新代码)
AI: self_verify()          → 语法 OK、import OK
AI: self_apply()           → 备份 → 替换 → 重启 → /health 200
    ↓ 若健康检查失败
    自动 rollback → 重启 → 恢复原状
```

**只有全部通过才生效。任一环节失败，线上代码保持原样。**

---

## 七、双轨能力（为什么本地+远程都要）

| 能力 | 本地 | 远程 | 何时用哪个 |
|---|---|---|---|
| 向量模型 | ONNX 内置 | OpenAI 兼容 API | 有 GPU 用远程，没有用本地 |
| 评分模型 | laya（CPU） | 27B（GPU） | 同上 |
| 工作模型 | — | 必须远程 | LLM 无法本地跑 |
| 代码执行 | 本机 subprocess | VM 内 smolvm | 硬件支持虚拟化用 VM（快 10 倍） |

**这是给两类客户用的**：
- 有内网 GPU 的：向量+评分走本地大模型
- 只有 CPU 的：向量走 ONNX、评分走 laya
- 完全离线：前两个本地，工作模型不可用（治理与 RAG 仍工作）

---

## 八、一张图看清全貌

```
                    ┌─────────────────────────────────┐
                    │  客户端（三类，职责相同）         │
                    │  · DSH / Cline / Cursor  外部   │
                    │  · 本项目 Chat UI        内嵌   │
                    │  · 任意 OpenAI 兼容客户端       │
                    │                                 │
                    │  自己定义 tools                  │
                    │  自己执行 tool_calls             │
                    │  自己驱动多轮回环                 │
                    └───────────────┬─────────────────┘
                                    │ POST /v1/chat/completions
                                    ▼
                    ┌─────────────────────────────────┐
                    │  GlassBox（代理 + 增强）         │
                    │                                 │
                    │  ① 系统提示词治理  省 99.9%      │
                    │  ② 会话标识       三级优先      │
                    │  ③ 补历史         按 SID 找回   │
                    │  ④ 历史量化       diff 恒定     │
                    │  ⑤ 工具评分瘦身   省 95.9%      │
                    │  ⑥ 注入自有工具   仅当客户端缺   │
                    │  ⑦ 工具索引同步   去重入库      │
                    │                                 │
                    │  转交规则：                      │
                    │    客户端工具 → 原样返回         │
                    │    自己注入的 → 自己执行         │
                    └───────────────┬─────────────────┘
                                    │
                                    ▼
                    ┌─────────────────────────────────┐
                    │  工作模型（任意 OpenAI 兼容）     │
                    └─────────────────────────────────┘
```

**没有"内部/外部"的代码分叉，只有"工具来源"的判断。**
这是能用同一套逻辑服务所有客户端的原因。
