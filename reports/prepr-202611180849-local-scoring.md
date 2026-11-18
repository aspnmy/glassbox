# 预 PR：本地模型评分 + 提示词治理文档

> 候选分支：`自我进化-202611180849-本地评分与治理文档`
> 基线：`glassbox` @ a9715ece
> 提交：84144a44
> 日期：2026-11-18
> 备份 tag：`selfevo-pre-202611180849` → a9715ece

---

## ① 是什么

三块内容：

1. **本地 ONNX 模型评分**（VM 内运行，零 API 成本）
2. **提示词治理全流程文档**（依据实际代码梳理）
3. **此前累积的 21 个修复**（toolset MCP、模型探测、评分后端分离、自我进化流水线等）

---

## ② 为什么

### 记录评分不能走远端模型

用户明确要求：**不用工作模型评分，成本太高，用本地小模型。**

实测对比（策略文档 `reports/small-model-scoring-eval.md`）：

| 路线 | 结果 |
|---|---|
| embedding + 岭回归 | Spearman ρ = -0.03，**完全无效** |
| 手工特征 + 岭回归 | ρ = 0.54，但标签自身与长度相关 0.507（不可信） |
| laya 0.6B 决策模型 | 完整技术结论与单字「嗯」都判低价值，**无语义区分度** |
| **Qwen3-Reranker-0.6B** | **区分度 8.0 分，可用** |

### 治理文档缺失

代码里有大量「反直觉设计」（工具少时不评分、参数不能清空、历史为空不注入 RAG），但从未成文。新人（或 AI 自己）再造一遍就会踩同样的坑。

---

## ③ 怎么验证（本节是审查重点）

### 3.1 六类测试全部通过

| 项 | 结果 |
|---|---|
| ① 语法检查 | **全部 .py 通过**（含 worktree 内所有文件） |
| ② JS 语法 | `admin.js` 通过 |
| ③ 配置校验 | `validate()` ok=true，0 问题 |
| ④ 启动测试 | **1.3 秒**就绪（独立端口 18899） |
| ⑤ 端点测试 | **20/20 全部 200** |
| ⑥ 业务链路 | 对话正常，`finish=stop` |

**端点清单（实测，全部 200）**

```
/health                                       200
/admin                                        200
/admin/static/admin.css                       200
/admin/static/admin.js                        200
/admin/static/logo.png                        200
/admin/static/favicon.ico                     200
/admin/config                                 200
/admin/version                                200
/admin/paths                                  200
/admin/deps                                   200
/admin/tool/list                              200
/admin/permissions                            200
/admin/runtime                                200
/admin/cost?limit=10                          200
/admin/rag/topics                             200
/admin/rag/records?order=seq&limit=5&offset=0 200
/admin/scoring/local/status                   200
/admin/models/probe?role=working              200
/admin/toolset                                200
/admin/selfevo                                200
```

### 3.2 治理生效实测

同一段长系统提示词（20 次重复），只改 `systemMode`：

```
keep     prompt_tokens = 231
replace  prompt_tokens = 55      ← 节省 76.2%
```

### 3.3 本地模型评分实测

**int4 量化对比 fp32**（同条件，精确主题「挂载超时 性能问题」）：

| | 体积 | 峰值内存 | 延迟 | GAP |
|---|---|---|---|---|
| fp32 | 2383MB | 2914MB | 2400ms | +4.76 |
| **int4** | **859MB** | **1505MB** | **1467ms** | **+6.21** |

体积 -64%、内存 -48%、速度 +39%、**精度反升**。

**端到端（HTTP，15.1s）**：

```
id=1  smolvm 33秒超时  → 75 分  命中「性能优化与超时问题的原因和解决方法」  ✓
id=2  嗯               → 55 分
```

### 3.4 G-O0 全量读取门禁

已按协议读完所有 MUST_FULL 类别（source/test/build/config），记录在 `readall.py` 的 manifest。

---

## ④ 机制（怎么实现的）

### 4.1 本地评分的架构

```
GlassBox ──写 req.json──> VM 内常驻 worker ──写 res.json──> GlassBox
                          （模型只加载一次）
```

**为什么用文件队列而不是 HTTP**：VM 端口转发（28888→8888）是给 Jupyter 的，加新端口要重建机器。文件队列零配置、可调试、不需要额外端口。

### 4.2 关键发现：reranker 的正确用法

Qwen3-Reranker 是**检索相关度**模型，不是**质量评估**模型。同一模型、同一批文档，只换 query：

| query | GAP |
|---|---|
| 具体主题「挂载超时 性能问题」 | **+8.00** ✓ |
| 检索式「technical findings...」 | +0.89 |
| 抽象描述「技术方案的原因分析与解决方案…」 | **-1.05** ✗ |
| 短问句「这条记录有技术价值吗」 | **-3.21** ✗ |

所以实现为**按主题筛选**而不是按质量打分。

### 4.3 内存踩坑（必须记录）

VM 3GB 跑 2.38GB 模型必然 OOM，两个必须的设置：

```python
so.enable_cpu_mem_arena = False
so.enable_mem_pattern = False
```

默认配置加载时会额外分配 arena + mem pattern，峰值超 3GB 被内核 kill——**现象是日志停在 loading 后进程消失，无任何报错**，极难排查。

改后峰值 RSS 2914MB / 总量 2964MB，勉强够。最终把 VM 内存提到 6GB 才稳定。

---

## ⑤ 影响面

| 文件 | 改动 | 风险 |
|---|---|---|
| `rag/score_local.py` | **新增** VM 评分模块 | 无（新文件） |
| `rag/score.py` | 加 `local` 后端分支 | 低 |
| `core/config.py` | 加 `scoring.local` 子配置 | 低 |
| `server/main.py` | 加 `/admin/scoring/local/*` 端点 | 低（新增） |
| `admin/index.html` | 加「本地模型」配置区 | 无 |
| `admin/admin.js` | 加 `localModelProbe`/`localModelStart` | 无 |
| `docs/GOVERNANCE-FLOW.md` | **新增**治理全流程文档 | 无（文档） |
| 其余 21 个提交 | 见 `git log` | 见各提交说明 |

**不影响**：治理主链路、RAG 检索、权限模式、VM 执行、ChatUI 对话。

---

## ⑥ 回退方式

```bash
# 方式一：切回基线
git checkout glassbox

# 方式二：回备份 tag
git reset --hard selfevo-pre-202611180849

# 方式三：只回退本地评分（保留其他修复）
git revert db331b1 f778cbf
```

本地评分是**纯新增**（新文件 + 新端点 + 新配置），删掉即恢复。默认 `recordsBackend=''` 跟随工具评分后端，不影响现有行为。

---

## ⑦ 更简单的做法？（自问自答）

**问：能不能直接用 laya 做记录评分？现成的，零成本。**

答：不能。实测完整技术结论与单字「嗯」都判低价值，`detection.script=latin` 说明它把中文当英文处理。错分比不评更糟——会把有价值的记录标低，后续清理时误删。

**问：能不能用远程大模型？**

答：用户明确否掉（成本高）。且实测 27B 上游返回 500。

**问：能不能不做 int4，就用 fp32？**

答：不行。3GB VM 下 fp32 峰值 2914MB / 总量 2964MB，只剩 50MB 余量，任何波动都 OOM。int4 峰值 1505MB，留足余量。

**问：治理文档能不能不写？**

答：不能。代码里三个反直觉设计（工具少时不评分、参数不能清空、历史为空不注入 RAG）都是踩坑换来的，不写下来必然重新踩。

---

## ⑧ 未完成（诚实说明）

| 项 | 状态 |
|---|---|
| int8 量化 | ✗ 6GB 下仍 OOM（峰值超 6GB） |
| 主题自动调优 | ⏳ 需业务侧按实际数据调 |
| 真正的「价值评分」 | ✗ reranker 做不到，需微调回归模型 |
| 主题管理界面 | ⏳ 当前只能改配置文本 |
| G-O3 备份 tag 自动化 | ⏳ 本 PR 手工打 |
| G-O4 回 tag 修补 | ⏳ 未做 |

---

## ⑨ 审查清单

```
[ ] 20 个端点是否真的全 200？（自己跑服务，逐个 curl）
[ ] 治理节省 76.2% 是否可复现？（改 systemMode 对比 prompt_tokens）
[ ] int4 精度是否真的反升？（同条件对比 fp32 与 int4，注意必须用同一主题）
[ ] 本地评分是否真的零 API 成本？（看 rag/score_local.py，只调 VM 内 onnxruntime）
[ ] 治理文档是否与代码一致？（对照 server/main.py 的 handle_chat 行号）
```

---

## 附：审查操作指引

1. 打开 `http://127.0.0.1:8788/admin`
2. 设置页 → **① 评分模型**
3. 「记录评分后端」选 **本地模型（VM 内 ONNX，零 API 成本）**
4. 展开后点 **检测模型** → 应显示「就绪（PID xxx）」
5. 看「评分主题」文本域，可改（每行一个，建议 3 个以内）
6. 点 **启动评分服务** → 约 40 秒加载
7. 侧边栏 **🌱 进化审查** → 看 PR 状态

---

*本 PR 由 AI 提交，合并权在人工。*

[![](https://img.shields.io/badge/powered_by-dsh-4D6BFE?style=flat-square&logo=deepseek&logoColor=white)](https://github.com/deepseek-ai/deepseek-harness)
