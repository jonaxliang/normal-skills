---
name: plan-trip
description: Use whenever a user asks to plan a trip, design a multi-day itinerary or roadtrip, compare car rentals/transport/lodging, merge travel tips or comments into an itinerary, or export a clean travel handbook, including Chinese requests such as 规划旅行攻略、做自驾行程、安排几天几晚路线、帮我查租车和避坑、整理旅行计划或导出出行手册.
---

# Plan Trip

将模糊的出行想法沉淀为**唯一可执行主行程 + 预算锁盘账本 + 离线交互式出行手册**。强调“社区避坑 + 官方核验”双轨查证、合理节奏与疲劳护栏、以及增量维护不丢信息。

需要 Python 3.10+（无任何第三方依赖或外部 CDN）。

## 必读参考

- 核验准则、节奏护栏、锁盘账本与增量维护流程：[Planning Playbook](references/planning-playbook.md)
- 行程 JSON 结构与导出字段规范：[Itinerary Schema](references/itinerary-schema.md)

## 工作流

### 1. 一次收齐关键约束（不连环追问）

若用户已提供目的地、日期/天数、人数与偏好，直接进入规划；仅在关键决策条件缺失时，**一次性**用 2–4 个简短问题补齐：

- 出行日期/天数与往返口岸（判断季节天气与闭环路线）；
- 同行人群与节奏（如轻松度假 / 深度自驾 / 带老人或小孩）；
- 交通方式倾向（自驾 / 公共交通 / 包车）与大致预算区间；
- 已有已锁事项（已买机票、已订酒店、必去清单或个人 `preferences.md`）。

### 2. 双轨查证：社区避坑 + 官方核验

按 [Planning Playbook](references/planning-playbook.md) 执行信息核验：

1. **社区真实避坑**：如当前 Agent 具备检索能力，优先参考近期游记/社区反馈，提炼真实踩坑点（旺季排队、停车/路况、租车起赔额、早班机退房、季节穿搭与冲锋衣/装备需求）。
2. **官方实时核验**：营业时间、班次、门票库存、车型与取消政策以官方渠道为准，并在 `sources` 中记录来源编号与采集日期。
3. **诚实标注未核验项**：无法实时查询或存在季节变动的价格/时刻必须标为 `unverified` 并给出核验入口，**绝不编造价格、班次、已歇业景点或虚假库存**。

### 3. 架构唯一主行程与锁盘账本

- 路线优先**不走回头路**（顺时针/逆时针闭环或单向串联），控制单日车程与活动密度，落地首日留提车/倒时差缓冲，关键户外日附带 **Weather / Crowds Plan B**。
- 将机票、住宿、租车、核心玩乐按状态写入 `bookings` 账本：`confirmed`（已锁已付）、`reserved`（已订待扣/可取消）、`planned`（待下单附截止日）、`optional`（备选），自动区分“已锁总计”与“待订预估”。
- 长途复杂行程可先初始化分层工作区（保持 `plan/` 永远只有唯一主线，旧方案归档到 `reference/`）：

```bash
python3 <skill-dir>/scripts/build_trip_plan.py init 2026-10-coastal-loop --base-dir trip-plans
```

### 4. 确定性校验并导出省心交付物

将符合 [Itinerary Schema](references/itinerary-schema.md) 的 JSON 通过标准输入传给脚本，自动校验日期连续性、预算汇总、单日车程疲劳与未核验项提醒，并生成 **Markdown 主行程** 与 **离线单文件交互式 HTML 出行手册**（手机/电脑离线可打开，支持按天切换、清单勾选持久化与 A4 打印）：

```bash
python3 <skill-dir>/scripts/build_trip_plan.py render \
  --stdin \
  --format both \
  --output trip-plans/trip-handbook.html \
  --markdown-output trip-plans/itinerary.md
```

需要仅做护栏审计不落盘时加 `--validate-only`。

### 5. 增量更新与提醒合并

后续用户补充朋友推荐、文档评论、购物清单或临时改动时：

- **绝不覆盖或丢失已锁定的预订与预算记录**；
- 将提醒类建议归并到对应日期的 `notes`/`pitfall`、独立 `shopping_and_gear` 或 `checklists` 中；
- 如用户要求同步更新外部文档，仅操作明确授权的目标文档，并保持本地主行程同步更新 `updated_at`。

## 安全与隐私边界

- 不在示例、共享文档或公开仓库中保留真实护照号、身份证号、银行卡号、订单确认码、登录 Cookie 或私人联系人真实信息；需要记录凭证时仅在用户指定的私有目录保存并脱敏提示。
- 不替用户自动下单、付款或绕过网站登录/验证码。
