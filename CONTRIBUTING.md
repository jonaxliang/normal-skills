# 贡献指南

感谢你改进 Normal Skills。这个仓库重视可审查的工作流、可复现的脚本行为和清晰的安全边界。

## 开始之前

1. 搜索现有 issue，确认问题尚未被报告或正在处理。
2. 对较大的新技能或行为变更，先创建 issue 说明使用场景、边界和验证方式。
3. 安全漏洞不要公开讨论，请通过 GitHub 的私密漏洞报告入口提交。

## 本地开发

需要 Git 和 Python 3.10+。克隆仓库后运行：

```bash
python3 scripts/validate_repository.py
python3 scripts/run_tests.py
```

仓库没有强制的第三方开发依赖。单个技能若引入可选依赖，必须在对应 `SKILL.md` 和根目录 `README.md` 中说明用途、安装方式和缺失时的退化行为。

## 修改现有技能

- 保持 frontmatter 的 `name` 与技能目录名一致。
- `description` 应准确覆盖触发场景，也要避免把无关请求吸引进来。
- 修改脚本行为时增加或更新单元测试；修改技能决策时同步更新 `evals/evals.json`。
- 保留输入校验、重定向限制、路径安全、大小上限、原子写入和隐私保护等现有安全约束。
- 不要在测试、文档或日志样例中加入真实 Token、Cookie、个人路径或私有内容。

## 添加新技能

新技能至少应包含：

```text
<skill-name>/
├── SKILL.md
├── agents/openai.yaml
└── evals/evals.json
```

有确定性逻辑时，再增加 `scripts/` 与 `tests/`；需要较长领域参考时放到 `references/`。请同时满足以下统一规范（其中大部分由 `scripts/validate_repository.py` 自动校验）：

### 命名与文档规范

1. **目录与名称**：使用小写 kebab-case 动词短语（`<verb>-<object>[-<qualifier>]`，例如 `review-code-html`），并确保目录名、`SKILL.md` 的 `name` 和 `evals.json` 的 `skill_name` 完全一致。
2. **触发描述与语言**：`SKILL.md` 正文使用中文或英文均可，应保持精炼（`< 500` 行），详细规则放入 `references/`；frontmatter 的 `description` 须清晰说明触发场景（包含 `Use when`、`Use whenever` 或 `Use for`）并覆盖中英文触发词。
3. **跨 Agent 元数据**：`agents/openai.yaml` 的 `default_prompt` 显式包含 `$<skill-name>`，方便 Codex 等客户端展示与调用。
4. **链接完整性**：`SKILL.md` 中引用的 `references/*.md` 和 `<skill-dir>/scripts/*.py` 必须真实存在。
5. **根目录登记**：在根目录 `README.md` 的技能列表中补充用途与额外依赖。

### 脚本与测试规范

1. **脚本与测试 1:1 映射**：每个 `scripts/<module>.py`（不含 `_` 开头的私有辅助文件）必须对应一个 `tests/test_<module>.py`，且每个 Skill 的测试保持自包含（不依赖跨 Skill 共享测试模块）。
2. **最低测试基线**：带脚本的技能应覆盖三类单测——核心解析/业务逻辑、安全边界（白名单/脱敏/XSS/原子写入）和 CLI 契约（`--help`、非法或空输入退出码）。
3. **CLI 退出码约定**：`0` 成功、`1` 运行失败或批量部分失败、`2` 参数错误、缺少输入或运行平台不满足。新脚本日志前缀推荐使用 `[OK]`、`[SKIP]`、`[ERROR]`。
4. **评测基线**：`evals/evals.json` 至少包含 3 条评测，每条具备唯一 `id`、`prompt`、`expected_output` 和 `files` 列表，且至少包含 1 条安全/只读边界拒绝场景。
5. **安全与零强依赖**：脚本优先使用 Python 3.10+ 标准库；网络请求必须校验协议、主机、重定向、响应大小和输出路径。

## Pull Request

提交前请确认：

- `python3 scripts/validate_repository.py` 通过；
- `python3 scripts/run_tests.py` 通过；
- `git diff --check` 无输出；
- 改动不包含生成文件、下载内容、凭据或个人信息；
- 用户可见行为、依赖和限制已写入文档；
- 只包含与该 PR 目标相关的改动。

建议在 PR 描述中写明背景、主要改动、验证结果和仍存在的限制。提交贡献即表示你同意将该贡献按仓库的 [MIT License](LICENSE) 授权。
