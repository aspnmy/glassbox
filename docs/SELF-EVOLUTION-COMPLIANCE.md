# 自我进化协议 v2 —— 权威版差距分析

> 依据：`X:\git_data\kv-agent-cornerstone\agent_use_tools\rules\self-evolution-protocol.md`
> 版本：2026-11-16 13:45（763 行，G-O0~O8）
> 前一版：321 行（G-O0~O5），已废弃
> 优先级：P0

---

## 一、v1 → v2 的重大变化

我上一轮学的是 321 行的 v1，现在是 763 行的 v2。**新增了三个阶段，改了一条核心语义**：

| 变化 | v1 | v2（现在） | 影响 |
|---|---|---|---|
| **候选分支送审** | 打 tag 覆盖 `selfevo-live` | **推「自我进化-<时间>-<摘要>」候选分支，主程序版本全程不动** | 我原来「改完就算上线」的思路**根本性错误** |
| **合并权** | AI 可自行覆盖 live tag | **AI 绝对禁止合并**，合并权在人工/PR 审查智能体 | AI 权限边界大幅收紧 |
| **预 PR（G-O3.1）** | 无 | **必须真实提交 PR**（不是只写报告），绝不合并 | 新增整整一个阶段 |
| **预重启（G-O6）** | 无 | A 类补丁（需重启生效）**必须在副本真实启动五项全绿** | 我原来只做静态检查 |
| **未合并 PR 是资产（G-O7）** | 无 | 预 PR = 热补丁，多 PR 可组合成不同版本 | 认知层面变化 |
| **合并前备份（G-O8）** | 无 | 先备份成「新功能补丁-*」分支 + 功能文档 + tree 等价验证，**才能合并** | 新增 |
| **G-O0 全量读取** | 有 | 有（未变） | — |
| **worktree** | 有 | 有（未变） | — |

### 我原来最严重的错误

v1 里 `selfevo-live` 是「滚动 tag，AI 覆盖」。
v2 里：

> `selfevo-live` **不再是自动覆盖项**，仅在人工审查合并后，由人工或流水线更新。**AI 不得自行移动**。

**也就是说：AI 从头到尾都不该让新代码成为生产版本。** 我只能：
- 在 worktree 副本里改
- 在副本里测
- 推候选分支
- 写 PR
- **然后等**

「自己重启自己让新版本生效」这件事，在 v2 里只允许发生在 **worktree 副本 + 独立端口**，不能碰生产。

---

## 二、逐阶段差距（对照 763 行完整协议）

| 阶段 | 协议要求（v2） | 我的实现 | 差距 |
|---|---|---|---|
| **Ⅱ 阶段0** G-O0 | git ls-files 全量清单 → 逐文件读完 → 画调用关系 → 列影响面 → 定方案；三条验收问题答全 | 无 | **全缺** |
| **Ⅲ 阶段1** G-O1 | `git worktree add -b <EVO> <WT> origin/<基线>`，只在 WT 里改 | 复制文件到 `.glassbox/staging/` | **不是 worktree** |
| **Ⅳ 阶段2** G-O2 | 6 类测试全绿 + 留证据 → `reports/selfevo-<业务>-<日期>.md` | syntax + import（2 类） | **缺 4 类，无报告** |
| **Ⅴ 阶段3** G-O3 | ① 干净确认 ② 原子提交（禁 `git add -A`）③ **先**打 `selfevo-pre-*` 永久 tag 推远程 ④ 回读验证 ⑤ 推**候选分支**（绝不可推 BASE）⑥ 可选候选 tag ⑦ **三重回读** | 复制到 `.glassbox/backup/` | **全缺，且语义反了** |
| **Ⅴ-b 阶段3.5** G-O6 | A/B 类分流；A 类必须副本真实启动五项全绿（独立端口/启动成功/存活≥60s/业务冒烟/**版本自证**） | 无 | **全缺** |
| **Ⅴ-c 阶段3.6** G-O3.1 | 写 PR 文档（九项）+ **真实提交 PR** + 绝不合并 | 无 | **全缺** |
| **Ⅵ 阶段4** G-O3 | 用自启动脚本，在**候选分支 worktree** 独立端口自测重启；脱离父进程 + 落痕 + 超时/重试上限 | `restart.py` 重启生产 | **重启对象错了** |
| **Ⅶ 阶段5** G-O3 | 6 项验证（含**运行时版本自证**） | 只查 `/health` | **缺 5 项** |
| **Ⅷ 阶段6** G-O4 | 回 `selfevo-pre-*` tag → 恢复服务 → diff 定位 → 在上一个 tag 修补 | 回 backup 目录 | **基线不是 tag** |

### 三个致命缺口（v2 语境下）

**① 没有候选分支概念**
我原来直奔「让新版本生效」。v2 的核心是「**备好选项，等审查**」。
这是对「AI 改自己代码」这件事的根本性重新定位——**AI 不是最终决策者**。

**② 没有 PR 这个强制审查载体**
协议说得很直白：

> 只写本地报告文件，审查就是一次口头约定——没有平台留痕、没有审批记录、没有分支保护拦得住误合并。
> **PR 是唯一带强制审查门禁的载体。**

**③ 没有预重启的「真实启动」**
我原来做 static 检查就以为能起来。v2 明确禁止：

> ❌ 副本启动只在 static 检查/dry-run 层面通过就当作"能起来"

必须是：独立端口真实启动 → 存活 60s → 业务冒烟 → 版本自证。

---

## 三、v2 完整流程（我要实现的）

```
[0] G-O0 全量读取
     git ls-files 全量清单（按类归组：源码/测试/构建/启动/配置/规则）
     逐文件读完 → 一句话职责
     画调用关系树（入口→分支→依赖→外部）
     列影响面（含被动受影响）
     出方案（改什么/为什么/怎么验证/怎么回退）
     三条验收问题答全 → 否则禁止动手
      ↓
[1] G-O1 worktree 副本
     git fetch --all --prune
     git worktree add -b "<EVO>" "<WT>" origin/<BASE>
     只在 WT 里改
      ↓
[2] G-O2 六类测试全绿
     ① 构建/编译  ② 单元  ③ 集成/E2E  ④ 回归  ⑤ 门禁  ⑥ 启动 dry-run
     留证据 → reports/selfevo-<业务>-<日期>.md
     未通过 → 回 [1] 修；修不好 → 删 WT，原版零改动
      ↓
[3] G-O3 备份 tag + 候选分支（严格按序）
     ① cd WT && git status --porcelain 必空
     ② git add <精确路径>（禁 -A）→ 原子提交
     ③ PRE="selfevo-pre-$(date +%Y%m%d-%H%M%S)"
        BASE_SHA_BEFORE=$(git rev-parse origin/$BASE)
        git tag -a "$PRE" -m "..." "$BASE_SHA_BEFORE"
        git push origin "$PRE"            ← 先备份，推远程
     ④ 回读：rev-parse "$PRE^{commit}" == BASE_SHA_BEFORE
     ⑤ CANDBR="自我进化-${TS}-<摘要>"
        git fetch origin "$BASE" && git rebase "origin/$BASE"
        git push origin "HEAD:refs/heads/$CANDBR"   ← 绝不可推 BASE
     ⑥ 可选 selfevo-cand-$TS
     ⑦ 三重回读：候选=新版本 / 备份tag=原版本 / 基线sha未变
      ↓
[3.5] G-O6 预重启（A/B 类分流）
     A 类（需重启生效）→ 副本独立端口真实启动，五项全绿：
        ① 独立端口 ② 启动成功无 ERROR
        ③ 存活 ≥60s 不崩 ④ 业务冒烟跑通
        ⑤ 版本自证 sha == 候选分支 sha
     B 类 → 尽量验收，或写明为何无法复现 + 替代验证
     不通过 → 回 [1]，禁止提 PR
      ↓
[4] 自我重启测试（阶段4）
     候选分支 worktree + 独立端口/实例
     脱离父进程 + 落重启标记（时间/新旧sha/备份tag/报告路径）
     + 超时 120s + 重试上限 3
      ↓
[5] 六项验证
     ① 进程存活 ≥60s ② 日志无 ERROR
     ③ 健康检查 ④ 业务冒烟
     ⑤ 运行时版本自证（关键）⑥ 无退化
      ↓
[6] 预 PR（G-O3.1）
     写 PR 文档九项 → reports/selfevo-prepr-<TS>-<摘要>.md
     gh pr create --base "$BASE" --head "$CANDBR" --body-file ...
     ★ 绝不合并
      ↓
     等审查（人工 / git PR 审查智能体）
      ├ Approved → 【G-O8】先备份「新功能补丁-<TS>-<摘要>」+ 功能文档
      │            + tree 等价验证 → 才允许合并（由审查方/人工）
      │            → 合并后删预 PR 分支
      ├ Changes requested → 同分支追加 → 重测 → 更新 PR → 再审
      └ Rejected → 分支留档 + 回滚 selfevo-pre-*

[失败路径]
[3.5] 或 [5] 未通过
     ↓
[7] 回 selfevo-pre-* 恢复服务 → diff 定位根因
    → 在上一个 tag 上修补 → 回 [2]（新时间戳分支，旧分支留档不删）
    连续两次失败 → 停止自我进化，转人工
```

---

## 四、改造清单

### 4.1 必须新建

| 文件 | 作用 |
|---|---|
`core/selfevo/readall.py` | G-O0 全量读取：清单/记录/覆盖度/硬门禁 |
`core/selfevo/worktree.py` | G-O1 worktree 创建/清理/状态 |
`core/selfevo/tests.py` | G-O2 六类测试执行与证据收集 |
`core/selfevo/tagging.py` | G-O3 备份 tag + 候选分支 + 三重回读 |
`core/selfevo/prerestart.py` | G-O6 预重启五项检查（独立端口） |
`core/selfevo/verify.py` | 阶段5 六项验证（含版本自证） |
`core/selfevo/prepr.py` | G-O3.1 PR 文档九项 + gh pr create |
`core/selfevo/rollback.py` | G-O4 回 tag + diff 定位 |
`core/selfevo/pipeline.py` | 状态机总调度 |
`/admin/version` 端点 | 运行时版本自证基础设施 |

### 4.2 必须废弃

| 现状 | 原因 |
`.glassbox/staging/` | 改用 worktree |
`.glassbox/backup/` | 改用 git tag |
`self_apply` 直接重启生产 | v2 禁止 AI 让新版本上生产 |

### 4.3 必须保留（与协议同向）

| 现状 | 理由 |
| 源码物理闸门（`fs_write` 拒改 `.py`） | 与 L2「先副本后覆盖」同向 |
| `restart.py` 脱离父进程 | 协议要求「脱离当前进程重启」 |
| `self_*` 工具名 | ChatUI 已实现，语义改为协议步骤 |

### 4.4 工具语义重定义

| 工具 | v1 语义 | v2 语义 |
|---|---|---|
`self_stage` | 写 staging 副本 | **写 worktree 副本** |
`self_verify` | syntax + import | **六类测试全绿 + 出报告** |
`self_apply` | 备份→替换→重启生产 | **推候选分支 → 预重启 → 自测重启 → 提 PR**（不合并！） |
`self_rollback` | 回 backup 目录 | **回 `selfevo-pre-*` tag** |
新增 `self_readall` | — | G-O0 全量读取与门禁 |
新增 `self_report` | — | 查看当前进化状态与证据 |

---

## 五、两条新基础规则（也需遵守）

### G-P0 原型语言政策

> 坚持只用 Python 写原型；稳定 >7 天且完成度 >80% 才可提醒 Rust 重构，并提交收益报告。

对 GlassBox 意味着：**不因为性能问题乱上 Rust**。当前 Python 够用。

### G-Q0 依赖管理政策

四条铁律：
- Q1 静态依赖（禁动态取最新）
- Q2 项目必须有依赖声明
- Q3 改动解耦 + 操作类型文档
- Q4 部署时依赖状态一致（回读校验）

对 GlassBox 意味着：`.glassbox/pkgs` 里的版本要锁定，`requirements` 要明确。

---

## 六、一个必须诚实说明的点

**我上一轮跑通的 T1-T6 测试，在新协议下只能算「阶段 2 的一小部分」。**

- T1 源码闸门 ✓ 保留（与 L2 同向）
- T2 普通文件 ✓ 保留
- T3 stage+verify → 对应 G-O2 的 1/6（只有 syntax+import）
- T4 坏代码拦截 ✓ 保留（有价值）
- T5 「改完就重启生效」→ **⚠ 重启动作正确，但重启对象错了**：重启的是生产服务（8788），
  违反 L693「人工审查合并前把候选分支代码部署到生产主程序目录」。
  **注意**：自行重启本身是协议**要求**的（L708「自我重启测试未做/未通过就提 PR」），
  不是禁止项。禁止的是「覆盖生产目录」。详见 `SELF-EVOLUTION-RESTART-VS-MERGE.md`。
- T6 回滚 ✓ 保留，但基线要改成 tag

T5 那个「成功」在新协议下其实是违规操作——即使结果对，也算违规（协议原话：成功是运气，不是合规）。

---

## 七、下一步

1. 先做 `/admin/version`（版本自证是所有验证的基础）
2. 做 G-O0 全量读取（这是第一步闸门，没它后面都没意义）
3. 做 worktree（替换 staging）
4. 做六类测试
5. 做 tag + 候选分支
6. 做预重启
7. 做 PR 提交
8. 用新流程重跑测试

工作量不小，按顺序来。
