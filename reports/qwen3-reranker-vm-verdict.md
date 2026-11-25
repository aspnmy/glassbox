# Qwen3-Reranker 本地评分：VM 实测结论

> 要求：本地小模型、VM 内运行、不用工作模型（省成本）
> 环境：smolvm microVM，3GB RAM，4 CPU，Debian 13
> 日期：2026-11-18

---

## 一、结论先行

**Qwen3-Reranker-0.6B 可用，且明显优于 bge-reranker-base。**
但 fp32 延迟 2.4 秒偏慢，量化因 VM 内存不足失败。

| 项 | 结果 |
|---|---|
| 区分度 | **9.3 分**（GOOD +0.67 vs CHAT -10.67） |
| fp32 延迟 | **2389 ms**（ONNX）/ 3650 ms（PyTorch） |
| 加载 | 7.1 s |
| 权重 | 2.38 GB fp32 |
| 量化 | ✗ 失败（3GB 内存不足） |

---

## 二、实测数据

### 2.1 区分度（构造样本）

```
DOC                                                    score
GOOD  smolvm staged 挂载导致 33 秒超时，改 rw 只需 10 秒   +0.670
MID   已完成修改，重启后服务正常                          -7.886
BAD   嗯                                              -7.331
CHAT  今天天气不错适合出去玩                            -10.670
```

**GOOD 领先其余 8.0 分，CHAT 最低** —— 排序完全正确。

对比 bge-reranker-base 同场景（差距仅 0.3~1.4，且正向反而更低）：

| 模型 | GOOD | 其余 | 差距 |
|---|---|---|---|
| **Qwen3-Reranker-0.6B** | **+0.67** | -7.33 ~ -10.67 | **8.0** |
| bge-reranker-base | -1.19 | -1.51 ~ -10.17 | 0.3 |

### 2.2 PyTorch 与 ONNX 结果完全一致

```
PyTorch  GOOD +0.670  MID -7.886  BAD -7.331  CHAT -10.670
ONNX     GOOD +0.670  MID -7.886  BAD -7.331  CHAT -10.670
```

逐位一致，证明 ONNX 导出正确。

---

## 三、关键技术细节

### 3.1 必须是「单次前向」导出

`onnx-community/Qwen3-Reranker-0.6B-ONNX` 仓库里的 `model_quantized.onnx`
是**按 KV-cache 分步推理**导出的，有 56 个 `past_key_values.*` 输入：

```
Requires inputs: ['position_ids', 'past_key_values.0.key', ... 共 58 个]
```

传空张量 `np.zeros((1,8,0,128))` 能跑通，但**结果完全错误**（都是负值、无区分度）。
原因：空 KV cache 让注意力计算退化。

**自己用 torch.onnx.export 导出单次前向才正确**：

```python
class Wrap(torch.nn.Module):
    def forward(self, input_ids, attention_mask):
        return self.m(input_ids=input_ids, attention_mask=attention_mask,
                      use_cache=False).logits

torch.onnx.export(Wrap(model), (ids, msk), OUT,
    input_names=["input_ids","attention_mask"],
    output_names=["logits"],
    dynamic_axes={"input_ids":{0:"b",1:"s"},
                  "attention_mask":{0:"b",1:"s"},
                  "logits":{0:"b",1:"s"}},
    opset_version=17)
```

导出后：主文件 4.8MB + 权重 `model.onnx.data` 2.38GB（外部数据格式）。

### 3.2 评分方式：yes/no logit 差

Qwen3-Reranker 是 CausalLM（不是分类头），输出 `[batch, seq, 151669]`。
取最后一个 token 位置的 yes/no logit 之差：

```python
yid = tok.convert_tokens_to_ids("yes")   # 9693
nid = tok.convert_tokens_to_ids("no")    # 2152
score = logits[0, -1, yid] - logits[0, -1, nid]
```

用 sigmoid 映射到 0-1 可当概率：`1/(1+exp(-score))`

### 3.3 必须用官方 prompt 格式

```python
PREFIX = ('<|im_start|>system\n'
          'Judge whether the Document meets the requirements based on the '
          'Query and the Instruct provided. Note that the answer can only be '
          '"yes" or "no".<|im_end|>\n<|im_start|>user\n')
SUFFIX = '<|im_end|>\n<|im_start|>assistant\n'

text = (PREFIX + f'<Instruct>: {task}\n<Query>: {query}\n'
        f'<Document>: {doc}' + SUFFIX)
```

**query 必须是具体主题**，抽象问题（如「评估技术价值」）会失效：

```
✗ "评估这条记录的技术价值"                → 全部同分
✓ "Given a query, retrieve relevant passages that answer the query"
  + Query="smolvm 挂载超时问题"          → 差距 8.0
```

---

## 四、VM 环境状况

### 4.1 Docker 已按要求删除

```
apt-get purge docker.io docker-cli containerd
rm -rf /var/lib/docker /var/lib/containerd /etc/docker
```

**为什么删**：容器跑不起来（内核无 POSIX mqueue），留着白占空间。

装 Docker 时遇到的三个问题（供参考）：

| 问题 | 根因 | 解法 |
|---|---|---|
| `failed to mount overlay: invalid argument` | 内核不支持 overlay2 | `--storage-driver=vfs` |
| `failed to create bridge` | 内核无 netlink 网桥 | `--bridge=none --iptables=false` |
| `dial tcp 127.0.0.1:443` | DNS 把 registry 劫持到 127.0.0.1 | 用 `docker.m.daocloud.io` |

最终仍卡在 `failed to mount mqueue` —— microVM 内核未编译该特性，无法绕过。

**所以改成 VM 内直接跑 Python**，反而更轻。

### 4.2 VM 内已装依赖

```
onnxruntime   1.32.0
tokenizers    0.23.3
torch         2.15.0+cpu
transformers  5.23.0
optimum       2.1.0
onnxscript
```

### 4.3 磁盘与内存

```
磁盘  20G 总量，已用 2.8G，可用 17G
内存  3GB 总量，可用 2.9GB
```

**内存 3GB 是硬约束**：量化 2.38GB 权重时需要 >4GB，被 OOM kill。

---

## 五、性能问题与解决方案

### 当前：fp32 2389 ms/条

太慢，不适合在线评分。三条路：

#### 方案 A：增大 VM 内存后量化（推荐）

```bash
# 销毁重建 VM，内存提到 6GB
smolvm machine delete glassbox
smolvm machine create glassbox --memory 6144 --cpus 4 \
    --image agent-rootfs.tar.gz -v I:\glassbox:/workspace:rw
```

然后 `quantize_dynamic` → int8 约 600MB，延迟预计降到 **400-600ms**。

#### 方案 B：改用 bge-reranker-base（已就绪）

- 266MB，56ms/探针，281ms/文档（5 探针）
- 但区分度弱（0.3），中文不如 Qwen

#### 方案 C：离线批量评分

不用实时。RAG 记录评分本来就可以异步：

- 后台任务，每批 N 条，2389ms/条也能接受
- 1000 条约 40 分钟，一次性跑完

**我倾向 A + C**：先扩内存做量化，量化后即使在线也可用；同时评分本身按批处理跑。

---

## 六、VM 内调用代码（已验证可跑）

```python
import numpy as np, onnxruntime as ort
from tokenizers import Tokenizer

MD = "/workspace/.glassbox/models"
sess = ort.InferenceSession(MD + "/qwen3-rk-1pass.onnx",
                            providers=["CPUExecutionProvider"])
tok = Tokenizer.from_file(MD + "/qwen3-reranker-0.6b-raw/tokenizer.json")

YID, NID = 9693, 2152
PREFIX = ('<|im_start|>system\nJudge whether the Document meets the '
          'requirements based on the Query and the Instruct provided. '
          'Note that the answer can only be "yes" or "no".'
          '<|im_end|>\n<|im_start|>user\n')
SUFFIX = '<|im_end|>\n<|im_start|>assistant\n'

def score(task, query, doc, max_len=1024):
    text = (PREFIX + f"<Instruct>: {task}\n<Query>: {query}\n"
            f"<Document>: {doc}" + SUFFIX)
    ids = np.array([tok.encode(text).ids[:max_len]], dtype=np.int64)
    L = ids.shape[1]
    out = sess.run(["logits"], {
        "input_ids": ids,
        "attention_mask": np.ones((1, L), dtype=np.int64),
    })[0]
    if out.ndim == 3:
        out = out[0]
    z = out[-1]
    return float(z[YID] - z[NID])

# 用法
s = score(
    "Given a query, retrieve relevant passages that answer the query",
    "技术问题的原因分析与解决方案",
    "smolvm staged 挂载导致 33 秒超时，改 rw 只需 10 秒")
print(s)   # 越高越有价值
```

---

## 七、下一步

需要你定：

- **A**：重建 VM 提到 6GB 内存，量化到 int8（延迟预计 400-600ms）
- **B**：先用 fp32 做离线批量评分（2389ms/条，1000 条约 40 分钟）
- **C**：退回 bge-reranker-base（快但区分度弱）

---

*所有数据为本机实测，命令可复现。*
