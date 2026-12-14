# Aliyun Auto Switch

[![执行状态](../../actions/workflows/ecs-auto-switch.yml/badge.svg)](../../actions/workflows/ecs-auto-switch.yml)
[![CI](../../actions/workflows/ci.yml/badge.svg)](../../actions/workflows/ci.yml)

用于在两台阿里云 ECS（**国内站 `CN_*`** 与 **国际站 `INTL_*`**）之间按流量均衡与运行时长自动轮换运行状态，结合 CDT 流量阈值保护与安全组自愈机制，并将执行报告推送到 Telegram 与 GitHub Actions Summary。

---

## 核心策略（v2）

1. **每小时自动巡检**：Actions 每小时（`37 * * * *`）查询双节点实例状态、运行时长及 CDT 已用流量；遇到 `Starting` / `Stopping` 过渡状态会自动等待稳定后再评估。
2. **1~6 小时流量均衡轮换**：单机至少运行 `1` 小时（`MIN_RUN_HOURS=1`）、最多连续运行 `6` 小时（`MAX_RUN_HOURS=6`）；在 `1~6h` 窗口内，如果当前运行节点流量落后或仍处于追平中则继续运行，当运行节点流量追平并领先待机节点达到阈值（默认 `BALANCE_THRESHOLD_GB=0.5` GB）或到达 `6` 小时上限时才切换。（内置 `CRON_JITTER_MINUTES=10` 分钟调度抖动容忍；双机同状态且流量相等或未知时按时间窗口奇偶进行确定性纠偏或冷启动。）
3. **单节点超限保活（修复双停 Bug）**：若一台机器流量达到阈值（默认 `180GB`），仅对该超限节点启用安全组 `DROP ALL` 并关机保护；另一台未超限节点**保持运行（不再被误关机）**，直到其也达到阈值。
4. **双机超限熔断与自动恢复**：当两台都达到阈值时，双双启用安全组保护并关机；下个计费周期 CDT 用量清零后自动冷启动恢复服务（自动恢复安全组放行并开机）。
5. **防误停与高可用**：
   - 目标节点开机失败（如无库存/超时）**或安全组放行未就绪**时，均会自动中止关闭原运行节点并推送告警，避免断服或断网；
   - 单机/双机超限保护具备故障隔离能力（即使保活节点启动失败或另一节点操作异常，超限节点仍会独立完成安全组阻断与关机）；
   - 安全组规则自动自愈（正常节点保持放行，超限节点保持 `DROP ALL` 阻断）；
   - CDT 查询支持 3 次指数退避重试，失败且无回退值时记入告警（即使在 `TG_NOTIFY_MODE=changes_only` 下也会立即推送通知）；
   - 支持 `workflow_dispatch` 手动演练（`dry_run`）和强制切换（`force_switch`）。

### 决策场景速查表

| 当前状态与流量条件 | 决策动作 | 处理结果 |
|---|---|---|
| 正常运行未满 `1h`（扣减 `10m` 抖动后 `< 50m`） | `HOLD` | 保持当前节点运行，避免频繁启停 |
| `1~6h` 窗口内，运行节点流量落后或领先 `< 0.5GB` | `HOLD` | 继续运行以追平待机节点流量（夜间空载不无效轮换） |
| `1~6h` 窗口内，运行节点流量领先 `≥ 0.5GB` 或运行满 `6h`（含抖动容差） | `SWITCH` | 先开机并确认新节点安全组放行就绪，再关闭原节点 |
| 任一节点流量 `≥ 180GB`（另一节点未超限） | `SINGLE_SURVIVOR` | 仅对超限节点 `DROP ALL` + 关机，**保活**未超限节点继续运行 |
| 双节点流量均 `≥ 180GB` | `DUAL_SHUTDOWN` | 双节点各自独立执行 `DROP ALL` + 关机熔断保护 |
| 月初清零后双机均 `Stopped`（流量 `< 180GB`） | `COLD_START` | 自动选择低流量节点冷启动并恢复安全组放行 |
| 异常情况导致双机同时 `Running`（流量 `< 180GB`） | `DUAL_RUNNING_FIX` | 保留低流量节点运行并放行安全组，关闭高流量节点 |

---

## 1. 当前部署方式（GitHub Actions）

本仓库已配置两个工作流：

- **自动轮换工作流**：`.github/workflows/ecs-auto-switch.yml`
- **CI 测试工作流**：`.github/workflows/ci.yml`（在 `push` 到 `main` / `feat/*` 及 `pull_request` 时运行 Python 3.11 / 3.12 矩阵语法检查、离线单元测试及安装依赖后的全量兼容性验证）

### 触发方式（`ECS Auto Switch`）

- `schedule`：`37 * * * *`（每小时第 37 分钟自动巡检一次，避开整点高峰排队）
- `workflow_dispatch`：支持手动触发，并提供两个可选输入参数：
  - `force_switch`（boolean，默认 `false`）：强制切换节点（忽略最小轮换间隔与均衡差值，仍遵守流量阈值保护）
  - `dry_run`（boolean，默认 `false`）：仅演练评估并推送报告，不执行真实开关机或安全组变更

### 并发与超时保护

- `concurrency`: `group: ecs-auto-switch`、`cancel-in-progress: false`，确保同一时间仅有一个巡检任务执行，新触发任务会排队等待而非中断正在进行的开关机操作。
- `timeout-minutes: 15`，防止云端 API 或状态轮询长时间阻塞。

### 执行流程

1. Checkout 代码并配置 Python 3.11（启用 `pip` 缓存）
2. 安装 `requirements.txt` 依赖
3. 校验 10 个必填 Secrets 是否完整
4. 读取 `secrets.*` 与 `vars.*` 配置并运行 `python scripts/ecs_switch.py`
5. 推送 Telegram 报告并写入 GitHub Actions Step Summary

> 当前 job 绑定的 environment 名称是 **`env`**。如果你使用 Environment secrets / variables，必须把对应配置放在这个 environment（或修改 workflow 中的 `environment` 名称）。

---

## 2. 一次性部署步骤（推荐）

### 步骤 1：Fork / 上传仓库代码

把本仓库代码放到你的 GitHub 仓库。

### 步骤 2：配置 GitHub Secrets（与可选 Variables）

路径：`Settings -> Secrets and variables -> Actions`

你可以二选一：

- **方式 A（推荐）**：敏感凭据放到 **Repository secrets**（或 **Environment secrets**），可选策略/通知配置放到 **Variables**（工作流通过 `${{ vars.X || secrets.X }}` 优先读取 Variables，再回退读取 Secrets）
- **方式 B**：全部放到 **Environment secrets**，但要保证 workflow 绑定的 environment 能读到这些配置（默认是 `env`）

### 步骤 3：填写必填 Secrets（10 个）

#### Telegram（2 个）

- `TG_BOT_TOKEN`
- `TG_CHAT_ID`

#### 国内站 ECS（4 个）

- `CN_ACCESS_KEY_ID`
- `CN_ACCESS_KEY_SECRET`
- `CN_INSTANCE_ID`
- `CN_REGION_ID`

#### 国际站 ECS（4 个）

- `INTL_ACCESS_KEY_ID`
- `INTL_ACCESS_KEY_SECRET`
- `INTL_INSTANCE_ID`
- `INTL_REGION_ID`

### 步骤 4：手动演练与验证

1. 打开 `Actions -> ECS Auto Switch -> Run workflow`，建议首次先勾选 **`dry_run = true`** 运行一次，确认：
   - 无 `InvalidCredentials` 等凭据异常
   - Telegram 能收到演练报告，CDT 流量查询正常
   - GitHub Actions Summary 页面的评估决策符合预期
2. 确认无误后，取消勾选 `dry_run` 再正式运行（或等待下个 `37 * * * *` 定时任务自动接管）。

### 步骤 5：观察定时执行

后续将每小时第 37 分钟自动执行一次巡检与智能均衡轮换。

---

## 3. 参数配置说明（完整）

脚本支持两种传参方式：

- 命令行参数（`--xxx`）
- 环境变量（`XXX`；在 GitHub Actions 中支持通过 `vars.*` / `secrets.*` / `workflow_dispatch.inputs` 注入）

优先级：**命令行参数 > 环境变量**。

### 3.1 必填参数（10 个）

| 作用 | CLI 参数 | 环境变量 | 示例 |
|---|---|---|---|
| Telegram Bot Token | `--tg-bot-token` | `TG_BOT_TOKEN` | `123456:ABC...` |
| Telegram Chat ID | `--tg-chat-id` | `TG_CHAT_ID` | `-100xxxxxxxxxx` |
| 国内站 AK | `--cn-access-key-id` | `CN_ACCESS_KEY_ID` | `LTAI...` |
| 国内站 SK | `--cn-access-key-secret` | `CN_ACCESS_KEY_SECRET` | `xxxx` |
| 国内站实例 ID | `--cn-instance-id` | `CN_INSTANCE_ID` | `i-abc123` |
| 国内站地域 | `--cn-region-id` | `CN_REGION_ID` | `cn-hongkong` |
| 国际站 AK | `--intl-access-key-id` | `INTL_ACCESS_KEY_ID` | `LTAI...` |
| 国际站 SK | `--intl-access-key-secret` | `INTL_ACCESS_KEY_SECRET` | `xxxx` |
| 国际站实例 ID | `--intl-instance-id` | `INTL_INSTANCE_ID` | `i-def456` |
| 国际站地域 | `--intl-region-id` | `INTL_REGION_ID` | `ap-southeast-1` |

> 兼容项：国内站/国际站 AK/SK 也可从 `ALIBABA_CLOUD_ACCESS_KEY_ID`、`ALIBABA_CLOUD_ACCESS_KEY_SECRET` 回退读取，但**不建议**与 `CN_*`、`INTL_*` 混用。

### 3.2 可选策略与通知参数（支持 `vars.*` / `secrets.*` / CLI；`FORCE_SWITCH` 与 `DRY_RUN` 在 Actions 中通过 `workflow_dispatch` 传入）

| 作用 | CLI 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|---|
| 单机流量阈值（GB） | `--traffic-limit-gb` | `TRAFFIC_LIMIT_GB` | `180` | 达到或超过该值触发单机停机 + 安全组 `DROP ALL` 保护 |
| 最短连续运行时长（小时） | `--min-run-hours` | `MIN_RUN_HOURS` | `1` | 小于该时长（扣减抖动容忍后）不主动轮换 |
| 最长连续运行时长（小时） | `--max-run-hours` | `MAX_RUN_HOURS` | `6` | 达到或超过该时长（扣减抖动容忍后）强制触发均衡轮换 |
| 流量领先切换阈值（GB） | `--balance-threshold-gb` | `BALANCE_THRESHOLD_GB` | `0.5` | 在 `1~6h` 窗口内，运行节点需领先待机节点不少于该值才切换 |
| Cron 抖动容忍（分钟） | `--cron-jitter-minutes` | `CRON_JITTER_MINUTES` | `10` | 应对 GitHub Actions 定时触发延迟，避免临界时长误判 |
| 国内站显示名称 | `--cn-node-name` | `CN_NODE_NAME` | `国内站` | 自定义国内站节点在通知和日志中的显示名称 |
| 国际站显示名称 | `--intl-node-name` | `INTL_NODE_NAME` | `国际站` | 自定义国际站节点在通知和日志中的显示名称 |
| Telegram 推送模式 | `--tg-notify-mode` | `TG_NOTIFY_MODE` | `always` | `always`：每次推送；`changes_only`：仅状态变更、告警、演练、强制切换或异常时推送 |
| 保持运行时静音推送 | `--tg-silent-hold` / `--no-tg-silent-hold` | `TG_SILENT_HOLD` | `false` | 为 `true` 时，无变更且无告警的 `HOLD` 消息将静音发送 |
| 强制切换节点 | `--force-switch` / `--no-force-switch` | `FORCE_SWITCH` | `false` | 忽略 `MIN_RUN_HOURS` 与 `BALANCE_THRESHOLD_GB`，仍遵守流量阈值保护；Actions 中对应 `workflow_dispatch` 输入 `force_switch` |
| 演练模式 | `--dry-run` / `--no-dry-run` | `DRY_RUN` | `false` | 仅查询状态、评估策略并推送报告，不执行真实开关机或安全组变更；Actions 中对应 `workflow_dispatch` 输入 `dry_run` |

### 3.3 可选流量文本回退与卡片参数

| 作用 | CLI 参数 | 环境变量 | 默认值 | 说明 |
|---|---|---|---|---|
| 国内站流量回退文本 | `--cn-traffic-usage` | `CN_TRAFFIC_USAGE` | 空 | 仅当 CDT API 查询失败时作为回退值解析（如 `12.3GB / 180GB`） |
| 国际站流量回退文本 | `--intl-traffic-usage` | `INTL_TRAFFIC_USAGE` | 空 | 仅当 CDT API 查询失败时作为回退值解析 |
| CDT 卡片名称 | `--cdt-name` | `ALIYUN_CDT_NAME` | 空 | 兼容保留字段 |
| CDT 进度条 | `--cdt-progress-bar` | `ALIYUN_CDT_PROGRESS_BAR` | 空 | 兼容保留字段 |
| CDT 百分比 | `--cdt-progress-percent` | `ALIYUN_CDT_PROGRESS_PERCENT` | 空 | 兼容保留字段 |
| CDT 用量 | `--cdt-usage` | `ALIYUN_CDT_USAGE` | 空 | 兼容保留字段 |
| CDT 地域名 | `--cdt-region-name` | `ALIYUN_CDT_REGION_NAME` | 空 | 兼容保留字段 |
| CDT 到期时间 | `--cdt-expires-at` | `ALIYUN_CDT_EXPIRES_AT` | 空 | 兼容保留字段 |
| CDT 安全组状态 | `--cdt-security-group-status` | `ALIYUN_CDT_SECURITY_GROUP_STATUS` | 空 | 兼容保留字段 |

---

## 4. 通知与执行报告

### 4.1 Telegram HTML 通知

v2 采用移动端友好的 **Telegram HTML 卡片排版**（不再使用整块 `<pre>` 等宽表格），主要特性包括：

- **清晰的状态标题**：根据决策结果显示 `🔄 Aliyun ECS 流量均衡切换`、`✅ Aliyun ECS 保持当前节点`、`🚀 Aliyun ECS 节点冷启动`、`🛠️ Aliyun ECS 双开自动纠偏`、`⚠️ Aliyun ECS 单节点超额保活`、`🚨 Aliyun ECS 双机流量超限已关机`、`🧪 演练模式` 或 `❌ Aliyun ECS 轮换异常`。
- **双节点流量与运行时长**：使用 `▓▓▓▓▓░░░░░` 进度条、百分比、剩余/超限额度、`已运行 Xh Ym / 6h` 时长徽标，以及 `⚖️` 流量差值说明。
- **实例与安全组状态卡片**：正常在线时展示 `🖥️ 当前在线节点`（实例 ID、公网 IP、安全组放行状态）；单节点超限保活时额外展示 `🛡️ 超限保护节点`；双机熔断时切换为 `🔒 安全组保护状态` 卡片。
- **可折叠执行明细**：使用 `<blockquote expandable>` 收纳 `📝 决策与执行记录`，日常推送简洁清爽，点击即可展开完整步骤日志。
- **降噪与高可靠投递**：支持 `TG_NOTIFY_MODE=changes_only` 与 `TG_SILENT_HOLD=true`；当遇到网络波动、HTTP 429/5xx 时自动退避重试，若 Telegram 返回 HTML 解析 HTTP 400 会自动降级为纯文本重试。

推送效果示例（正常切换 `SWITCH`）：

> 🔄 **Aliyun ECS 流量均衡切换**  
> 🕒 `2026-12-14 09:37:12 CST` | 阈值 **180 GB** | 轮换 **1~6h**  
>  
> 📊 **节点流量与状态**  
> ⚫ **国内站** `cn-hongkong` · 已关机  
> `▓▓▓▓▓░░░░░` **52.3%** (94.14 / 180 GB · 剩余 85.86 GB)  
> 🟢 **国际站** `ap-southeast-1` · 运行中 · 已运行 <1m / 6h  
> `▓▓▓▓▓░░░░░` **51.6%** (92.88 / 180 GB · 剩余 87.12 GB)  
> ⚖️ CN 领先 INTL 1.26 GB（CN 94.14 / INTL 92.88 GB，切换阈值 0.5 GB），切换至低流量节点 INTL  
>  
> 🖥️ **当前在线节点 · 国际站**  
> • 实例 ID: `i-def456`  
> • 公网 IP: `47.xx.xx.xx`  
> • 安全组: `sg-xxxxxx` · 🟢 放行  
>  
> ▸ 📝 **决策与执行记录**（可点击展开）

单节点超限保活示例（`SINGLE_SURVIVOR`）：

> ⚠️ **Aliyun ECS 单节点超额保活**  
> 🕒 `2026-12-14 09:37:12 CST` | 阈值 **180 GB** | 轮换 **1~6h**  
>  
> 📊 **节点流量与状态**  
> 🔴 **国内站** `cn-hongkong` · 超限停机  
> `▓▓▓▓▓▓▓▓▓▓` **100.7%** (181.20 / 180 GB · 超限 +1.20 GB)  
> 🟢 **国际站** `ap-southeast-1` · 运行中 · 已运行 8h 12m (单节点保活)  
> `▓▓▓░░░░░░░` **35.0%** (63.00 / 180 GB · 剩余 117.00 GB)  
> ⚖️ CN 181.20 GB 已超限，INTL 63.00 GB 单节点保活运行中  
>  
> 🖥️ **当前在线节点 · 国际站**  
> • 实例 ID: `i-def456`  
> • 公网 IP: `47.xx.xx.xx`  
> • 安全组: `sg-intl` · 🟢 放行  
> 🛡️ **超限保护节点 · 国内站**: `i-abc123` · 安全组 `sg-cn` · 🔒 阻断  
>  
> ▸ 📝 **决策与执行记录**（可点击展开）

### 4.2 GitHub Actions Step Summary

在 GitHub Actions 中运行时，脚本会自动将结构化 Markdown 报告写入 `GITHUB_STEP_SUMMARY`。你可以在每次 Workflow Run 的 **Summary** 页面直接查看：

- 本次决策类型、策略参数、演练/强制标记及最终结果
- 双节点实例状态、已运行时长、CDT 流量进度与安全组模式对比表
- 决策原因说明与逐条执行日志

---

## 5. GitHub Actions 自定义环境示例

工作流已内置默认配置，通常只需要配置 Secrets（以及按需配置 Variables）即可运行。

如果你想把 `environment` 名称从 `env` 改为 `prod`：

1. 修改 `.github/workflows/ecs-auto-switch.yml` 中：

```yaml
jobs:
  switch:
    environment: prod
```

2. 在 GitHub 中创建 `prod` environment，并把同一套 Secrets / Variables 配进去。

---

## 6. 本地部署 / 本地调试与测试

### 6.1 安装依赖

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 6.2 运行离线单元测试与语法检查

全部 `scripts/*.py` 与 4 个测试文件（共 49 个单元测试）支持在无三方依赖的离线环境中直接运行（`aliyun_client.py` 与 `notifier.py` 均内置优雅依赖降级，且离线兜底 `ClientException` 与真实 SDK 关键字参数签名对齐），也可在安装 `requirements.txt` 后运行完整 SDK 兼容验证（与 `.github/workflows/ci.yml` 的两阶段检查一致）：

```bash
python -m py_compile scripts/__init__.py scripts/models.py scripts/strategy.py scripts/aliyun_client.py scripts/notifier.py scripts/ecs_switch.py
python -m unittest discover -s tests -v
```

### 6.3 用环境变量运行（建议先加 `DRY_RUN=true` 演练）

```bash
export TG_BOT_TOKEN="xxx"
export TG_CHAT_ID="xxx"

export CN_ACCESS_KEY_ID="xxx"
export CN_ACCESS_KEY_SECRET="xxx"
export CN_INSTANCE_ID="i-xxxx"
export CN_REGION_ID="cn-hongkong"

export INTL_ACCESS_KEY_ID="xxx"
export INTL_ACCESS_KEY_SECRET="xxx"
export INTL_INSTANCE_ID="i-xxxx"
export INTL_REGION_ID="ap-southeast-1"

# 可选策略与演练参数
export TRAFFIC_LIMIT_GB="180"
export MIN_RUN_HOURS="1"
export MAX_RUN_HOURS="6"
export BALANCE_THRESHOLD_GB="0.5"
export CRON_JITTER_MINUTES="10"
export TG_NOTIFY_MODE="always"
export TG_SILENT_HOLD="false"
export DRY_RUN="true"

python scripts/ecs_switch.py
```

### 6.4 用命令行参数运行

```bash
python scripts/ecs_switch.py \
  --tg-bot-token "xxx" \
  --tg-chat-id "xxx" \
  --cn-access-key-id "xxx" \
  --cn-access-key-secret "xxx" \
  --cn-instance-id "i-xxxx" \
  --cn-region-id "cn-hongkong" \
  --intl-access-key-id "xxx" \
  --intl-access-key-secret "xxx" \
  --intl-instance-id "i-xxxx" \
  --intl-region-id "ap-southeast-1" \
  --traffic-limit-gb "180" \
  --min-run-hours "1" \
  --max-run-hours "6" \
  --balance-threshold-gb "0.5" \
  --dry-run
```

---

## 7. 常见问题排查

### 7.1 `InvalidCredentials`

通常是以下问题：

1. Secret 没填或填错（空值、拷贝时有空格/换行）
2. Environment 不匹配（workflow 用 `env`，但你把 secrets 放在别的 environment）
3. AccessKey 没有 ECS / CDT 权限
4. 把 AccessKeyId / AccessKeySecret 填反

### 7.2 工作流里 Secret 读取为空

优先检查：

- `jobs.switch.environment` 与实际 environment 名称是否一致
- 该 environment 是否允许当前分支触发
- 是否是 fork / 外部 PR 触发导致 secrets 不可用

### 7.3 流量保护触发后节点为何停机或只剩单机在线？

- **单节点超限（`SINGLE_SURVIVOR`）**：当一台节点月流量 `>= TRAFFIC_LIMIT_GB` 时，脚本仅对该超限节点启用安全组 `DROP ALL` 并执行关机保护；另一台未超限节点会**继续保持运行**，直到其也达到阈值。
- **双节点超限（`DUAL_SHUTDOWN`）**：当两台节点流量均 `>= TRAFFIC_LIMIT_GB` 时，两台均启用安全组保护并关机；等待下个计费周期 CDT 用量回落至阈值以下后，脚本会自动冷启动恢复服务（自动恢复安全组放行并开机）。
- 如需临时放宽上限，可调整 `TRAFFIC_LIMIT_GB` 变量或 Secret。

### 7.4 为什么到了切换条件却保留了原运行节点？

当目标待机节点开机失败（例如售罄/库存不足、启动超时或云端异常）**或其安全组放行（`OPEN`）未就绪**时，脚本会**自动中止关闭原运行节点**并推送告警，避免出现双机同时不可用或新节点无法访问的情况。你也可以通过 `workflow_dispatch` 开启 `dry_run` 排查评估状态，或确认可用后用 `force_switch` 手动切换。

### 7.5 CDT 流量查询失败会怎样？

- 脚本在查询 `ListCdtInternetTraffic` 时会自动进行 **3 次指数退避重试**；
- 若重试后仍失败，会尝试读取可选环境变量 `CN_TRAFFIC_USAGE` / `INTL_TRAFFIC_USAGE` 作为回退值，并在执行记录中输出精确错误；
- 若既查询失败又未配置回退值，该节点流量记为未知，策略会保持当前节点运行并等待 `MAX_RUN_HOURS`（若连运行时长也未知则回退时间窗口奇偶策略），同时**显式记入告警并推送 Telegram**（即使开启 `TG_NOTIFY_MODE=changes_only` 也不会静默忽略）；
- 若长期出现 `Forbidden` 类错误，请确认 AccessKey 已授予 `cdt:ListCdtInternetTraffic` 权限。

---

## 8. 安全建议

- 给 AK/SK 配置最小化 RAM 权限，建议仅开放以下必要操作：
  - ECS 查询与启停：`ecs:DescribeInstances`、`ecs:DescribeInstanceStatus`、`ecs:StartInstance`、`ecs:StopInstance`
  - 安全组查询与放行/阻断：`ecs:DescribeSecurityGroupAttribute`、`ecs:AuthorizeSecurityGroup`、`ecs:RevokeSecurityGroup`
  - CDT 流量读取：`cdt:ListCdtInternetTraffic`
- 不要把 AK/SK 写入仓库文件
- 仅通过 GitHub Secrets 管理敏感凭据（策略类非敏感参数可放到 Variables）
- 定期轮换 AccessKey

---

## 9. 目录结构

```text
.
├── .github/
│   └── workflows/
│       ├── ci.yml                  # CI 工作流（Python 3.11 / 3.12 离线测试与 SDK 验证）
│       └── ecs-auto-switch.yml     # 每小时定时巡检与手动演练/强制切换工作流
├── scripts/
│   ├── __init__.py
│   ├── models.py                   # 配置、状态、决策与执行报告数据模型及参数解析
│   ├── strategy.py                 # 1~6h 流量均衡轮换、单机保活与双机熔断策略引擎
│   ├── aliyun_client.py            # 阿里云 ECS / 安全组 / CDT 流量查询与重试封装
│   ├── notifier.py                 # Telegram HTML 通知、降噪控制与 GitHub Step Summary
│   └── ecs_switch.py               # 主流程编排、防误停切换执行与 CLI 入口
├── tests/
│   ├── __init__.py
│   ├── test_strategy.py            # 1~6h 流量均衡、单机保活、双机熔断与解析校验测试
│   ├── test_aliyun_client.py       # 阿里云客户端、幂等启停、安全组与 CDT 重试测试
│   ├── test_notifier.py            # Telegram HTML 排版、4096 限制、降级重试与推送策略测试
│   └── test_ecs_switch.py          # 主流程编排、防断服保护、演练模式与入口异常测试
├── requirements.txt
└── README.md
```
