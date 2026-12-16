---
name: review-code-html
description: Use whenever a user asks for a deep code review, PR/MR diff audit, branch review, or interactive HTML code review report with an architecture or change flowchart, including Chinese requests such as 做一次深度 Code Review、审查当前分支改动、生成交互式 HTML 审查报告或带流程图的 CR 报告.
---

# Review Code HTML

执行只读、两阶段对抗式 Code Review，并用随技能提供的确定性脚本生成可离线打开的单文件交互式 HTML 报告（包含**重点关注**风险横幅、可点击高亮上下游依赖的**变更流程图**、按主题分组的**改动脉络**与可筛选/勾选的**问题清单**）。

需要 Python 3.10+ 和 Git（无任何第三方依赖或外部 CDN）。默认全程只读，不修改业务代码、不执行远程推送或自动评论。

## 必读参考

- 审查标准、严重级别与反误报核验流程：[Review Rubric](references/review-rubric.md)
- 报告 JSON 结构与流程图建模规范：[Report Schema](references/report-schema.md)

## 工作流

### 1. 划定变更范围（只读）

先收集变更元信息，再阅读具体 diff 及必要的未改动上下文文件：

```bash
# 当前工作区相对于 HEAD 的改动
python3 <skill-dir>/scripts/build_review_report.py collect --repo . --working-tree

# 仅暂存区改动
python3 <skill-dir>/scripts/build_review_report.py collect --repo . --staged

# 分支对比（例如相对 origin/main）
python3 <skill-dir>/scripts/build_review_report.py collect --repo . --base origin/main --head HEAD
```

若用户直接提供 `.diff`/`.patch` 文件或贴出 diff，也可以直接基于该内容审查并在 `limitations` 中注明缺少完整仓库上下文。

### 2. 第一阶段：生成器视角（理解脉络 + 广泛找隐患）

1. 先按**执行路径 / 业务逻辑主题**归类变更（`change_groups`），不要只按文件名字母表逐文件看。
2. 构建端到端调用/数据流图（`flowchart`）：标出入口、未改动上下游、本次修改/新增/删除节点以及高风险热点节点，把改动放进完整链路中理解。
3. 结合调用方、边界条件、并发/状态机、错误处理、安全与兼容性、测试覆盖，提出候选问题清单。

### 3. 第二阶段：对抗评审（Critic 核验与去伪）

按 [Review Rubric](references/review-rubric.md) 对每条候选问题逐一反证：

- 回到实际源码、类型定义、调用链和测试核对假设；
- 无法构造具体失败路径、或被既有校验/调用约定兜底的猜测直接剔除，并把值得交代的“已核验安全项”写入 `verified_safe`；
- 仅保留有代码行号、触发路径和可执行修复方案的真实问题，每条附带 `critic_note` 说明为何不是误报；
- 提炼 1–5 条最高优先级的 `risk_focus`（重点关注），并关联到具体 `finding_id` 与流程图节点 `node_ids`。

### 4. 渲染并校验交互式 HTML 报告

将符合 [Report Schema](references/report-schema.md) 的 JSON 通过标准输入传给脚本（不要把大段 JSON 拼进命令行参数）：

```bash
python3 <skill-dir>/scripts/build_review_report.py render \
  --stdin \
  --output review-reports/code-review-report.html
```

脚本会自动执行结构校验与图谱引用完整性检查（无悬空边、无无效 `finding_id`/`node_id`）、严格做 HTML/SVG/JSON XSS 转义，并以原子替换写入目标 HTML 文件。需要只校验不写入时可加 `--validate-only`。

### 5. 交付结果

向用户返回：

1. 明确的总评结论（`verdict`）与改动规模摘要；
2. 重点关注（`risk_focus`）与 P0/P1/P2/P3 问题计数；
3. 生成的 HTML 报告可点击路径链接；
4. 若存在审查盲区（如未执行运行时测试、超大文件被截断），如实列出 `limitations`。

## 安全与边界

- 默认只读：不修改被审查仓库源码，不运行 `git checkout/reset/commit/push`，不执行仓库内不受信任的构建或钩子脚本。
- 不把真实密钥、Token、Cookie 或敏感配置写入报告的 `code_snippet` 或文本字段；必要时脱敏。
- 没有真实问题时如实给出 `approve` 和空 `findings`，不为了凑数量硬造低价值 nitpick。
