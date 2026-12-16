# Normal Skills

[![CI](https://github.com/jonaxliang/normal-skills/actions/workflows/ci.yml/badge.svg)](https://github.com/jonaxliang/normal-skills/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

一组开箱即用的个人 Agent Skills（支持 Codex、Claude Code、Antigravity 等兼容 Agent Skills 规范的客户端），强调确定性脚本、可审查工作流与清晰的安全边界。

## 有什么

| Skill | 用途 | 额外依赖 |
| --- | --- | --- |
| [`diagnose-macos-performance`](diagnose-macos-performance/SKILL.md) | 只读诊断 Mac 卡顿、发热和 Terminal/Shell 启动慢 | 仅 macOS |
| [`humanize-writing`](humanize-writing/SKILL.md) | 调整中英文文本的模板感和机械感，同时保留原意与锚点 | 无（自带可选预扫描脚本） |
| [`download-xhs-images`](download-xhs-images/SKILL.md) | 批量下载公开小红书图文帖图片（支持 `xhslink.com` 短链与分享口令）并转成 JPG | `sips`（macOS 自带）或 Pillow |
| [`download-douyin-video`](download-douyin-video/SKILL.md) | 下载公开可访问的抖音视频并校验 MP4 | 建议安装 `ffprobe`（FFmpeg） |
| [`qzone-post-recovery`](qzone-post-recovery/SKILL.md) | 扫码从历史痕迹中找回本人删掉的 QQ 空间说说，并生成私有离线档案 | `requests`、本人扫码登录 |
| [`review-code-html`](review-code-html/SKILL.md) | 两阶段对抗式只读 Code Review，生成带交互式变更流程图的单文件 HTML 报告 | Git（零外部 CDN 依赖） |

## 安装

### 方式一：使用 `skills` CLI（推荐）

```bash
npx skills add jonaxliang/normal-skills
```

### 方式二：克隆仓库并软链单个或全部 Skill

```bash
git clone https://github.com/jonaxliang/normal-skills.git
cd normal-skills

# 安装到通用目录（Antigravity / Codex 等）
mkdir -p "$HOME/.agents/skills"
ln -s "$PWD/humanize-writing" "$HOME/.agents/skills/humanize-writing"

# 或安装到 Claude Code
# mkdir -p "$HOME/.claude/skills"
# ln -s "$PWD/humanize-writing" "$HOME/.claude/skills/humanize-writing"
```

把 `humanize-writing` 换成想装的 Skill 即可；也可以直接放进项目根目录的 `.agents/skills/` 中仅对当前项目生效。

## 使用

安装后既可以按场景自然语言自动触发，也可以显式点名 Skill：

```text
# 自然语言触发（适用于大多数 Agent）
帮我把下面这段话去一下 AI 味，但不要改变原意：……

# 显式点名（例如在 Codex 中）
$humanize-writing 把下面这段话改得自然一点，但不要改变原意：……
```

每个目录的 `SKILL.md` 里有更具体的参数、边界和示例。

## 环境

统一建议使用 Python 3.10+，绝大多数脚本均基于 Python 标准库编写，无强制第三方依赖。各 Skill 的平台与可选依赖见上方表格。

## 说明

下载类 Skill 只处理公开内容，不绕过登录、验证码或其他访问限制；QQ 空间历史归档仅处理用户本人扫码授权可见的数据。请自行遵守平台规则、版权和隐私要求。平台页面改版后脚本偶尔失效也很正常。

这个仓库和 OpenAI、Anthropic、Google、抖音、小红书、腾讯 QQ 没有隶属或授权关系。

## License

[MIT](LICENSE)。下载到的第三方内容不在本许可证范围内。
