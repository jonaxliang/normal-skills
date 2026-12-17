# Normal Skills

[![CI](https://github.com/jonaxliang/normal-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/jonaxliang/normal-skills/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Skills](https://img.shields.io/badge/Skills-7-blue.svg)](#技能目录)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](#环境与依赖)

> Practical, auditable Agent Skills with deterministic scripts, strict safety boundaries, and unit tests — built for **Claude Code**, **Codex**, **Antigravity**, and any Agent Skills-compatible client.

一组日常高频、开箱即用的个人 Agent Skills。与纯 Prompt 集合不同，这里的每个 Skill 都强调**确定性脚本、自动化单测、原子写入与清晰的只读/隐私边界**，拿来就能放心用在真实工作流里。

## 为什么选 Normal Skills

- **脚本兜底，拒绝玄学**：核心采集、解析、校验与 HTML 渲染均由可复现的 Python 3.10+ 脚本完成，绝大多数仅依赖标准库，自带完整单元测试与 CI（Linux + macOS）。
- **克制且明确的安全边界**：性能诊断与 Code Review 默认严格只读；下载类仅处理公开内容，不导出 Cookie、不绕过登录或验证码；文本润色严格保真，不篡改事实与代码锚点。
- **跨 Agent 通用**：遵循标准 `SKILL.md` 结构，同时附带 `agents/openai.yaml` 与 `evals/evals.json`，一套目录兼容主流 AI Coding Agent。

## 效果预览

以 [`review-code-html`](review-code-html/SKILL.md) 生成的单文件离线 HTML 审查报告为例（包含 **Risk Focus 重点关注**、可缩放/点击高亮上下游路径的 **SVG 变更流程图** 与可筛选问题清单）：

![Interactive HTML Code Review Report Preview](review-code-html/assets/preview.png)

---

## 技能目录

### 💻 研发效率与系统诊断

| Skill | 一句话用途 | 亮点 | 环境要求 |
| --- | --- | --- | --- |
| [`review-code-html`](review-code-html/SKILL.md) | 两阶段对抗式只读 Code Review，生成单文件交互式 HTML 报告 | Generator + Critic 去误报；内置可缩放、可点击高亮上下游依赖的 SVG 变更流程图与 Risk Focus 横幅，零外部 CDN 离线打开 | Python 3.10+、Git |
| [`diagnose-macos`](diagnose-macos/SKILL.md) | 只读全面体检 Mac 性能、存储缓存、启动项、电池健康与代理状态，输出 0–100 评分和分级优化计划 | 6 维度透明打分（CPU/内存/磁盘/启动项/电池/网络）+ 证据绑定的 P0/P1/P2 优化计划，支持 `zsh`/`bash`/`fish` 启动对比，默认禁止 `sudo` 与破坏性操作 | 仅 macOS、Python 3.10+ |

### ✍️ 写作与出行规划

| Skill | 一句话用途 | 亮点 | 环境要求 |
| --- | --- | --- | --- |
| [`humanize-writing`](humanize-writing/SKILL.md) | 去除中英文文本的 AI 模板感与机械腔，支持按样文匹配语气 | 内置保真度账本与句子级回滚，严格保留代码/URL/数字/立场，附带中英文高频信号预扫描脚本 | Python 3.10+（无三方依赖） |
| [`plan-trip`](plan-trip/SKILL.md) | 双轨核验规划多日行程/自驾路线与锁盘预算，导出离线出行手册 | 社区避坑 + 官方核验双轨查证；自动审计单日车程疲劳、日期连续性与未核验项；一键导出 Markdown 与带可勾选清单的离线单文件 HTML 手册 | Python 3.10+（无三方依赖） |

### 📦 公开内容下载与个人归档

| Skill | 一句话用途 | 亮点 | 环境要求 |
| --- | --- | --- | --- |
| [`download-xhs-images`](download-xhs-images/SKILL.md) | 批量下载公开小红书图文帖图片并统一转成 JPG | 支持手机 `xhslink.com` 短链与整段中文分享口令、`--stdin`、`__INITIAL_STATE__` 兜底与原子替换 | Python 3.10+、`sips`（macOS 自带）或 Pillow |
| [`download-douyin-video`](download-douyin-video/SKILL.md) | 下载公开可访问的抖音视频并校验 MP4 完整性 | 支持分享口令提取与批量容错、自动识别图文作品、可选保留水印，并用 `ffprobe` 校验媒体流 | Python 3.10+（建议安装 `ffprobe`） |
| [`qzone-post-recovery`](qzone-post-recovery/SKILL.md) | 本人扫码从历史互动痕迹中找回已删 QQ 空间说说 | 区分可恢复删除候选与当前说说，生成私有权限的离线 HTML 时光档案，绝不外泄登录态 | Python 3.10+、`requests`、本人扫码登录 |

---

## 快速安装

### 方式一：使用 `skills` CLI（推荐，一键安装）

```bash
npx skills add jonaxliang/normal-skills
```

### 方式二：克隆仓库并按需软链

```bash
git clone https://github.com/jonaxliang/normal-skills.git
cd normal-skills

# 安装到通用目录（Antigravity / Codex 等）
mkdir -p "$HOME/.agents/skills"
ln -s "$PWD/review-code-html" "$HOME/.agents/skills/review-code-html"

# 或安装到 Claude Code
# mkdir -p "$HOME/.claude/skills"
# ln -s "$PWD/review-code-html" "$HOME/.claude/skills/review-code-html"
```

把 `review-code-html` 替换成任意 Skill 目录名即可；也可以放进具体项目的 `.agents/skills/` 中仅对当前项目生效。

---

## 使用示例

安装后直接用自然语言描述需求即可自动触发，也可以显式点名（例如在 Codex 中使用 `$skill-name`）：

```text
# 1. 生成交互式 HTML 代码审查报告
帮我对当前分支相对 main 的改动做一次深度 Code Review，输出带交互式变更流程图的 HTML 报告。

# 2. 只读排查 Mac 卡顿或终端启动慢
我的 Mac 最近风扇狂转而且很卡，帮我只读采样查一下原因，不要改动系统设置。

# 3. 中英文本去 AI 味（严格保真）
$humanize-writing 把下面这段技术说明改得自然一些，但不要改动里面的数字、代码和结论：……

# 4. 规划省心旅行攻略并导出离线 HTML 手册
帮我规划 5 天 4 晚秋日海滨自驾游，2 人轻松节奏不走回头路，整理预算账本、天气 Plan B 与避坑清单，导出 Markdown 和离线 HTML 手册。

# 5. 批量保存小红书图文（直接贴手机分享口令即可）
帮我把这个小红书帖子的图片全部下成 JPG 保存到 ./exports：http://xhslink.com/a/example
```

每个 Skill 目录内的 `SKILL.md` 都包含完整的参数、边界与校验说明。

---

## 环境与依赖

- 统一使用 **Python 3.10+**。
- 除 `qzone-post-recovery` 需要 `requests`、非 macOS 环境运行 `download-xhs-images` 需要 `Pillow` 外，其余脚本均仅使用 Python 标准库。
- 本地验证全仓规范与单测：

```bash
python3 scripts/validate_repository.py
python3 scripts/run_tests.py
```

欢迎提交 Issue 或 PR 贡献新技能或改进现有技能，详见 [CONTRIBUTING.md](CONTRIBUTING.md)。

---

## 声明与许可证

- 下载类 Skill 仅处理公开可访问内容，不绕过登录、验证码或其他访问控制；`qzone-post-recovery` 仅处理用户本人扫码授权可见的数据。请自行遵守平台规则、版权与隐私要求。平台页面改版后解析脚本偶尔失效属正常现象，欢迎提 Issue 反馈。
- 本仓库与 OpenAI、Anthropic、Google、抖音、小红书、腾讯 QQ 无任何隶属或授权关系。
- 代码采用 [MIT License](LICENSE) 开源；通过工具下载或导出的第三方内容不在本许可证范围内。
