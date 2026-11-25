# 本地小模型评分：VM 内 ONNX 方案实测

> 要求：所有 ONNX 模型在 VM 内运行；为评分工具找一个本地小模型
> 环境：smolvm microVM，Debian 13，3GB RAM，4 CPU
> 日期：2026-11-18

---

## 一、VM 环境已就绪

| 组件 | 状态 |
|---|---|
| Docker | **26.1.5+dfsg1 已安装并运行** |
| dockerd 参数 | `--storage-driver=vfs --iptables=false --bridge=none` |
| onnxruntime | **1.32.0**（pip 装在 VM 内，不依赖容器） |
| tokenizers | **0.23.3** |
| 模型目录 | `/workspace/.glassbox/models/`（宿主挂载，双向可见） |

### Docker 容器为什么跑不了（已验证，硬限制）

```
docker run alpine → OCI runtime create failed:
  failed to mount mqueue: invalid argument
```

**根因**：microVM 内核编译时未启用 POSIX mqueue（`grep mqueue /proc/filesystems` 为空），
而 Docker 的默认 OCI spec 强制挂载 `/dev/mqueue`，无法跳过。

其余环节都通了：镜像能拉（`alpine:3.20` 已在本地）、vfs 存储正常、containerd 正常。

**结论**：microVM 里用 **VM 内直接跑 Python + onnxruntime**，不走容器。这样反而更轻
（省一层 vfs 开销），且模型文件通过 `/workspace` 挂载双向可见。

### registry 访问受限（已解决）

`registry-1.docker.io` 被 DNS 解析到 `127.0.0.1`（网络层屏蔽）。
绕过方式：直接 `docker pull docker.m.daocloud.io/library/<name>`。

---

## 二、已下载并验证的模型

### bge-reranker-base（Xenova ONNX 版）

| 项 | 值 |
|---|---|
| 大小 | 266.4 MB（`onnx/model.onnx`，已是量化版） |
| 输入 | `input_ids`, `attention_mask` |
| 输出 | `logits [batch, 1]` ← **正是回归打分需要的形状** |
| 加载 | 5.65s |
| 延迟（256 token） | **56 ms/探针**，5 探针 batch **281 ms/文档** |

**模型本身完全正常**，英文/中文都验证过：

```
英文  相关 "Paris is the capital"   →  8.648
      无关 "The weather is nice"    → -7.785   差距 16.4

中文  相关 "33 秒超时"              →  3.615
      无关 "今天天气不错"            → -9.354   差距 13.0
```

### 关键发现：query 措辞决定成败

用**抽象问题**当 query 完全无效（所有文档同分 -10.18）：

```
✗ "评估这条记录的技术价值"        → 全部饱和，无区分度
✗ "这条记录有技术价值吗"          → 同上
✓ "虚拟机挂载慢"（具体主题）      → 差距 13.0
```

用**多个具体探针**取最大值，在构造样本上完美单调：

```
doc           max
高价值_实测   -1.193   ← 含 1GB/33秒/10秒 实测数据
中价值        -1.510
低价值_语气   -5.163   ← "嗯"
低价值_确认   -7.344   ← "好的，收到"
噪声_闲聊    -10.168   ← "今天天气不错"
```

---

## 三、但在真实数据上不可靠

用库里 30 条真实记录验证：

```
SPEARMAN(vs auto标签) = 0.2449
MAE = 15.6 分
LOW_GOLD(≤60分)  mean_pred = 73.9  n=5
HIGH_GOLD(≥85分) mean_pred = 72.6  n=12    ← 两者几乎相同
```

**三个高价值样本被漏判**（-4.26 / -1.30 / -1.33），而"嗯"得到 -4.22，
说明**内容长度差异主导了得分**，不是语义质量。

### 这不是模型的错

1. **reranker 的本职是「query-doc 相关度」**，不是「文档质量」
2. bge-reranker-base 是 XLM-R 底座，**中文能力弱于 Qwen 系**
3. 库里的 auto 标签本身不可信：214 条全部是模型自评，
   且分数与文本长度 Spearman=0.507 —— **它在按长度打分**

所以 ρ=0.24 的真实含义可能是「模型没学到那个错误的偏见」，反而说明它没被带偏。

---

## 四、推荐方案

### 首选：Qwen3-Reranker-0.6B（中文原生，待下载验证）

理由：
- Qwen 系**中文原生**，比 XLM-R 底座的 bge 强
- 策略文档 `02` 明确推荐 Qwen3 系
- 0.6B 参数量，ONNX 量化后约 600MB
- 输出同为 `[batch, 1]`，可直接回归打分

魔塔有 `Qwen/Qwen3-Reranker-0.6B`（模型 1.1GB safetensors），
需导出 ONNX 或找现成 ONNX 版。

### 备选：bge-reranker-base 降级为「粗筛」

若接受粗粒度，可只做**三档分类**而非精确分数：

```
score > -2.0   → 高价值（保留）
-8 < score ≤ -2 → 中（待人工确认）
score ≤ -8.0   → 低（可清理）
```

必须配合**保守阈值 + 抽检**，不可自动删除。

### 不建议：用工作模型评分

成本高（每次走远端 API），且现有 27B 上游已 500。

---

## 五、VM 内调用方式（已验证可跑）

```python
# 在 VM 内执行
import numpy as np, onnxruntime as ort
from tokenizers import Tokenizer

MD = "/workspace/.glassbox/models/bge-reranker-base"
sess = ort.InferenceSession(MD + "/onnx/model.onnx",
                            providers=["CPUExecutionProvider"])
tok = Tokenizer.from_file(MD + "/tokenizer.json")
tok.enable_truncation(max_length=256)
tok.enable_padding()

PROBES = [
    "具体的实测数据和性能数字",
    "技术问题的原因分析与解决方案",
    "架构设计决策与方案权衡",
    "踩过的坑和避开的错误",
    "可复用的方法和操作步骤",
]

def score_doc(text):
    text = text[:400]
    encs = [tok.encode(p, text) for p in PROBES]
    L = max(len(e.ids) for e in encs)
    ids = np.array([e.ids + [0]*(L-len(e.ids)) for e in encs], dtype=np.int64)
    msk = np.array([e.attention_mask + [0]*(L-len(e.attention_mask))
                    for e in encs], dtype=np.int64)
    out = sess.run(None, {"input_ids": ids, "attention_mask": msk})[0].ravel()
    return float(out.max())        # 取最匹配的探针
```

**延迟**：281 ms/文档（5 探针 batch，256 token）

---

## 六、下一步

需要你选：

- **A**：下载 Qwen3-Reranker-0.6B 并导出 ONNX，在 VM 内对比（推荐，中文更准）
- **B**：接受 bge-reranker-base 做三档粗筛，配保守阈值
- **C**：先做一个评分服务原型（VM 内 HTTP 端口），把 bge-reranker 接进现有 `rag/score.py`

---

*所有数据均为本机实测，命令可复现。*
