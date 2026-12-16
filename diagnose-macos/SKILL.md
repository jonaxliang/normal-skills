---
name: diagnose-macos
description: Use when a macOS computer feels slow, laggy, frozen, unusually hot, low on disk space, draining battery fast, or slow to open Terminal/apps, or when the user asks for a macOS health check, performance score, or optimization plan, including Chinese requests such as Mac 全面体检、Mac 性能评分、Mac 卡顿发热排查、清理优化计划、电池掉电、启动项过多或 Terminal/shell 启动慢.
---

# Diagnose macOS

用持续、可归因的数值证据对 Mac 做全面只读体检，输出透明的 **0–100 健康评分（6 维度拆解）** 与**按风险/收益分级的优化计划**。先测量，再基于实测指标提出单一假设或分层优化项；在证据闭环前不给拍脑袋结论，默认不执行任何破坏性修改。

## 快速采样

先告知用户默认流程全程只读，再运行：

```bash
python3 <skill-dir>/scripts/diagnose_macos.py --duration 10
```

常用参数：

- `--format json`：输出稳定结构化字段（含 `score` 与 `optimization_plan`）。
- `--no-storage-scan`：仅做实时资源采样，跳过常见缓存目录体积统计（更轻量）。
- `--include-shell`（可配合 `--shell zsh|bash|fish`）：仅在用户明确提到 Terminal、Ghostty、iTerm 或 shell 启动慢，并**先说明该探针会真实启动 login shell 五次（可能触发启动脚本里的缓存、凭据、网络或后台动作）且取得明确授权后**才运行：

```bash
python3 <skill-dir>/scripts/diagnose_macos.py --duration 10 --include-shell
```

保留所有 `limitations`；不要因部分探针无权限而提权。

## 6 维度体检与评分模型（满分 100）

脚本确定性计算综合得分与等级（`A 90-100 健康` / `B 75-89 良好` / `C 60-74 亚健康` / `D <60 明显瓶颈`）：

1. **CPU & 热控（25 分）**：1 分钟 `load/核`、多样本 CPU `idle`/`system`、温控降频（`pmset -g therm`）。
2. **内存 & 换页（25 分）**：`memory_pressure` 可用百分比、压缩内存占比、实时 `swapout` 速率。
3. **磁盘健康、空间 & I/O（20 分）**：APFS 容器使用率、SMART 状态、实时小块高 I/O、每进程读写速率、常见缓存目录体积与本地 APFS 快照数。
4. **后台负载 & 启动项（15 分）**：进程/线程规模、第三方 `LaunchAgents`/`LaunchDaemons` 数量、可选登录 shell 启动耗时。
5. **电池 & 电源断言（10 分）**：电池最大容量健康度、循环次数、永久故障标志、长时间阻止休眠的用户进程（`pmset -g assertions`）。台式 Mac 或探针不可用时不误扣分。
6. **网络 & 代理卫生（5 分）**：系统代理冲突（PAC 与手动代理同时启用）及虚拟隧道接口（`utun`）数量。

## 调查流程

1. 区分测量事实和历史高水位：load 不等于 CPU；Swap/压缩内存总量不等于当前换页。优先看多样本 CPU、swap 速率、磁盘 TPS/传输块大小和每进程 I/O 速率。
2. 区分容量、健康、缓存和活动：APFS 容量、SMART、常见缓存目录体积、实时 I/O 是四类独立证据；不要因磁盘忙就声称 SSD 损坏，也不要把 `Downloads`/`Trash` 等用户目录直接归为可无脑清空的缓存。
3. 从最强持续异常形成一个假设。若某 PID 高 I/O，先复测速率，再用 `lsof -n -P -p <pid>` 确认文件；用 `sample <pid> 3 5 -file /dev/stdout` 确认调用栈。权限不足时记录局限，不使用 `sudo`。
4. 只有调用栈或打开文件指向应用完整性检查时，才对具体 app 运行：

```bash
codesign --verify --strict --verbose=4 '/path/to/Suspect.app'
```

5. 对 Terminal 症状比较 clean shell 与五次真实 login shell。clean 快、真实慢才进入 rc 排查；只记录文件大小、耗时和初始化器名称，不回显配置内容、参数、Token 或环境变量。
6. 每次补充证据后更新同一个假设。证据否定它时再换下一个，不并行猜多个根因。

## 因果置信度与优化计划原则

- **测量事实**：采样值、进程速率、电池/断言状态、启动项计数、缓存体积、文件描述符、调用栈、签名结果。
- **强支持链**：持续异常 → 对应资源/操作 → 匹配的调用栈或事件 → 独立验证。关键链路缺失时不得写“根因”，只能写“当前最高优先级假设”，并指出缺失证据。
- **推断**：安全进程、Spotlight、WindowServer 与异常同时出现但缺少直接链路。
- **优化计划分级**：
  - **P0 立即止血（低风险）**：基于实测高 I/O、温控降频、严重换页、长时间防休眠断言或 SMART 异常给出的只读定位/安全止血动作。
  - **P1 本周治理（需确认）**：缓存白名单清理（先 `du`/`brew cleanup -n` 预览）、精简多余第三方启动项、优化慢速 shell 初始化、代理规则收敛。
  - **P2 长期维护与硬件评估**：电池老化维保、长期内存不足评估等。
  - 每条优化建议都必须绑定实测证据与低风险前置核验步骤，不凑无证据支撑的万金油清单。

## 安全与隐私门禁

- 默认禁止 `sudo`、`kill/pkill`、重启、`purge`、直接删除缓存/Swap/快照、`defaults write`、修改 `launchctl`、停止索引/备份、停用防病毒或终端安全软件，或改显示器/电源设置。
- 不运行 `env`，不采集浏览器状态，不使用完整 `command`/args（只用 `comm`），不读取 `.plist` 内部密钥或环境变量，不输出代理主机/端口/凭据或电池序列号。展示路径时把 HOME 替换为 `~`。
- `fs_usage`、`powermetrics`、全卷校验等提权或重探针不默认运行。
- 任何会修改系统状态或清理文件的操作都必须先列出精确目标并取得用户明确授权。

## 输出要求

给出：
1. **综合健康评分（0–100 + 等级）与 6 维度得分/扣分明细**；
2. **关键指标摘要**（核数/内存、load、CPU、内存压力/压缩/Swap 速率、磁盘容量/SMART/I/O/缓存热点/本地快照、进程与线程、电池健康与防休眠断言、第三方启动项、网络代理、shell 对比和热状态）；
3. **按证据强度分层的首要问题、次要放大因素、已排除项与局限**（注明采样器本身的轻微开销）；
4. **P0 / P1 / P2 分级优化计划**（每项写明证据、预期收益、风险等级与安全下一步）。
