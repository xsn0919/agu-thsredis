# Redex 开单信号邮件提醒（方案 B）

这是一个给 `THS_trade_helper` 配套的**只读信号监听器**：由外部免费定时平台 cron-job.org 触发 GitHub Actions（也支持本机运行），订阅 Redex 频道的开单信号，收到后在几分钟内发送提醒邮件。

> **重要边界**
> - 本脚本**不连接同花顺客户端、不委托、不撤单、不读取授权文件**，也不依赖 `config.dat` / `SYSTEMID`。
> - 邮件内容只表示“监听频道收到了一条原始开单信号”，**不是成交回报，也不代表实际委托已提交或成交**。
> - 原 `THS_trade_helper.exe` 无法在 GitHub 托管的 Ubuntu Runner 上运行，因此本方案只做信号转发提醒；实际下单仍由你自己决定和执行。

## 它做什么

```
cron-job.org 主触发（北京时间 08:00 / 11:50）
+ GitHub Actions schedule 后备
        │  workflow_dispatch(window=morning|afternoon) 或 schedule
        ▼
GitHub Actions Runner：python notify_listener.py --window morning|afternoon
        │  只读订阅 Redex 频道 REDIS_CHANNEL
        ▼
解析频道原始消息
  ├─ "xintiao"（心跳）/ "exit"（收盘退出）        → 忽略
  ├─ 含 strategy 的 JSON 对象                     → 单只信号邮件
  ├─ JSON 数组，或不含 strategy 的 JSON 对象      → 批量信号邮件（跳过无 code 的条目）
  └─ 其他 JSON / 非 JSON 文本                     → 未识别消息邮件（可关闭）
        │
        ▼
SMTP 发信（465 SSL / 587 STARTTLS / 其他端口自动升级或显式指定）
        │
        ▼
发送失败：立即共尝试 3 次 → 内存待重试队列（30/60/120/300 秒退避）→ 退出前 flush 25 秒
```

其他行为：

- **去重**：相同原始消息在 `DEDUPE_SECONDS`（默认 3 秒）内只提醒一次；只在单次运行内存中生效。
- **重连**：Redis 连接异常按 1、2、4、8、16、30 秒退避重连；连接后 30 秒内又断开也计为连续失败；只有连接稳定运行满 30 秒才清零失败计数。
- **空闲探活**：15 秒无任何帧时发送 `PING`，5 秒内收不到 `PONG` 或任何消息就重连。
- **Redis 异常告警**：连续订阅失败达到 `REDIS_ALERT_AFTER`（默认 5 次）后发告警邮件，30 分钟冷却；恢复只写日志。设为 `0` 可关闭。
- **日志隐私**：正常模式下日志只包含连接状态、邮件编号/类别与计数，**不打印**股票代码、策略、价格、原始消息、频道名、邮箱地址或密码；错误信息中的凭据和邮箱会被替换成 `***`。演练模式（`--dry-run`）例外：它会按设计把完整邮件内容打印到日志。

## 目录

```
.github/workflows/signal-notifier.yml   GitHub Actions 自动监听与手动入口
external-trigger/cron-job-org/           cron-job.org 主触发说明与 setup_jobs.py
notify_listener.py                       主程序（纯 Python + redis）
requirements.txt                         固定 redis==8.2.1
.env.example                             本地配置模板（复制为 .env，不要提交）
.gitignore                               忽略 .env、缓存等
tests/                                   60 项单元测试（无需真实 Redis/SMTP）
README.md
```

## 一、部署到 GitHub Actions

### 1. 创建仓库并推送

建议新建一个**独立仓库**，把本目录（`github-notifier`）里的文件作为仓库根目录提交。**不要**把 `THS_trade_helper.exe`（742MB）、`THS_trade_helper.zip` 或任何 `.env` 提交进去。

```bash
cd github-notifier
git init
git add .
git commit -m "Add Redex signal email notifier"
git branch -M main
git remote add origin https://github.com/<你的账号>/<仓库名>.git
git push -u origin main
```

### 2. 配置 Repository Secrets

在 GitHub 仓库：`Settings → Secrets and variables → Actions → New repository secret`。

**必填（6 个）**

| Secret 名称 | 说明 |
| --- | --- |
| `REDIS_PASSWORD` | Redex 密码（原程序里硬编码的那个；不要写进代码） |
| `REDIS_CHANNEL` | `config.cfg` 中 `[redis] CHANNEL_NAME` 的值；属于订阅凭证，按 Secret 保管 |
| `SMTP_HOST` | 如 `smtp.qq.com`、`smtp.163.com` |
| `SMTP_USER` | SMTP 登录账号（通常是完整邮箱地址） |
| `SMTP_PASS` | 邮箱 **SMTP 授权码**（不是邮箱登录密码） |
| `MAIL_TO` | 收件人邮箱，多个用英文逗号分隔 |

**可选（不填则用默认值；需要改时也建成 Secret，留空即回退默认）**

| Secret 名称 | 默认值 | 说明 |
| --- | --- | --- |
| `REDIS_HOST` | `8.148.243.22` | Redex 地址 |
| `REDIS_PORT` | `6378` | Redex 端口 |
| `SMTP_PORT` | 按安全模式：`auto/ssl → 465`，`starttls → 587`，`none → 25` | 自建 SMTP 才需要改 |
| `SMTP_SECURITY` | `auto` | `auto` / `ssl` / `starttls` / `none` |
| `MAIL_FROM` | 回退为 `SMTP_USER` | 发件人；多数邮箱要求与 `SMTP_USER` 相同 |
| `MAIL_CC` | 空 | 抄送，多个用英文逗号分隔 |
| `MAIL_SUBJECT_PREFIX` | `[开单信号]` | 邮件主题前缀 |
| `NOTIFY_BATCH` | `1` | 批量信号是否发邮件（`1/0`、`true/false`） |
| `NOTIFY_UNKNOWN` | `1` | 未识别消息是否发通用提醒 |
| `NOTIFY_STARTUP` | `0` | 每次启动是否发“监听已启动”邮件 |
| `DEDUPE_SECONDS` | `3` | 相同原文去重窗口（秒），`0` 关闭 |
| `REDIS_ALERT_AFTER` | `5` | 连续订阅失败多少次后发告警，`0` 关闭 |

> `SMTP_SECURITY=auto` 规则：端口 465 用 SSL；端口 587 用 STARTTLS；其他端口在服务器声明支持 STARTTLS 时升级，否则明文（不推荐）。国内邮箱通常用 `SMTP_HOST=smtp.qq.com` / `smtp.163.com`、`SMTP_USER=完整邮箱`、`SMTP_PASS=授权码`、`MAIL_FROM` 留空即可。
>
> 所有配置项都支持环境变量；本地运行时可写在 `.env`（见 `.env.example`），环境变量优先于 `.env`。空值等同未设置。

### 3. 先发一封测试邮件

1. 打开仓库 `Actions` → 左侧选择 `Redex 开单信号提醒` → `Run workflow`。
2. 保持 `window = none`，设置：`test_mail = true`，`dry_run = false`，`minutes` 随便留默认。
3. 运行结束后查看日志和收件箱（含垃圾邮件）。如果失败，日志会显示脱敏后的 SMTP 错误原因。

可选的其他手动测试（`window` 保持默认 `none`）：

| 目的 | `test_mail` | `dry_run` | `minutes` | 说明 |
| --- | --- | --- | --- | --- |
| 只发测试邮件 | `true` | `false` | 忽略 | 需要 SMTP 配置，不需要 Redis 配置 |
| 只看测试邮件长什么样 | `true` | `true` | 忽略 | 不连接任何外部服务，完整邮件内容打印到日志 |
| 演练监听频道 | `false` | `true` | `1`–`180` | 需要 Redis 配置；订阅频道并把收到的邮件内容打印到日志，不真发信 |
| 真实监听一小段 | `false` | `false` | `1`–`180` | 需要全部配置；收到信号会真发邮件 |

`window` 参数供外部自动触发使用，一般**不要手动选择** `morning` / `afternoon`（手动选会按自动窗口运行，并与自动任务同组）：

| `window` | 行为 | 并发组 |
| --- | --- | --- |
| `none`（默认） | 按 `test_mail` / `minutes` 执行手动测试 | `redex-signal-manual`；新手动运行取消旧手动运行 |
| `morning` | `--window morning`，运行到 11:35；已过截止时间直接退出 0 | `redex-signal-scheduled`；不取消进行中的自动监听 |
| `afternoon` | `--window afternoon`，运行到 15:05；已过截止时间直接退出 0 | `redex-signal-scheduled`；不取消进行中的自动监听 |

> `window=none` 的手动运行使用独立并发组 `redex-signal-manual`，不会影响自动监听；新手动运行会取消上一个仍在运行的手动运行。交易时段内不要用 `minutes` 手动启动真实监听，否则会与自动监听同时在线并重复发信；`test_mail` 与 `dry_run` 不受影响。
> `dry_run=true` 会把股票代码、策略、原始消息完整打印到 Actions 日志。**公开仓库的 Actions 日志任何人可见**，生产期间不要随意用演练模式。

### 4. 定时运行（自动流程）

原软件（`redistrader.py` / `test31.py`）的信号运行时段为：

- 上午：09:15:00（集合竞价起；09:30 前原程序按信号价处理）至 11:30:00
- 下午：13:01:00 至 15:00:00（午间休市）

GitHub Actions 的 `schedule` 固定按 UTC 解释，而且**不保证准点**：高负载时可能延迟几分钟到几十分钟甚至跳过（整点更容易延迟）。本仓库 workflow 启用后的首个交易日（2026-12-25）上午，GitHub 自带的 3 条 `schedule`（08:05 / 08:25 / 08:50）全部没有产生运行记录。因此采用**外部 cron-job.org 主触发 + GitHub Actions schedule 后备**的双层方案，脚本截止时间保留 5 分钟余量（11:35 / 15:05）。

#### 4.1 主触发：cron-job.org（4 个任务）

cron-job.org 免费账户下建有文件夹 `Redex 开单信号提醒`，4 个任务的时区均为 `Asia/Shanghai`、仅周一至周五执行。每个任务通过 GitHub REST API 调用 `workflow_dispatch` 并传入 `window`：

| 任务标题 | 计划时间（北京） | `window` | 作用 |
| --- | --- | --- | --- |
| Redex 上午主触发 08:00 | 08:00 | `morning` | 提前 75 分钟启动，运行到 11:35 自动退出 |
| Redex 上午备用 08:15 | 08:15 | `morning` | 主触发失败时接管；主触发正常时在并发组排队，11:35 后启动并立即退出 |
| Redex 下午主触发 11:50 | 11:50 | `afternoon` | 提前 71 分钟启动，运行到 15:05 自动退出 |
| Redex 下午备用 12:00 | 12:00 | `afternoon` | 主触发失败时接管；主触发正常时排队后立即退出 |

每个任务的请求：

- `POST https://api.github.com/repos/xsn0919/agu-thsredis/actions/workflows/signal-notifier.yml/dispatches`
- 请求体：`{"ref":"main","inputs":{"window":"morning|afternoon"}}`
- 请求头：`Authorization: Bearer <GitHub PAT>`、`Accept: application/vnd.github+json`、`X-GitHub-Api-Version: 2022-11-28`、`Content-Type: application/json`
- GitHub 返回 `204 No Content` 表示已受理；cron-job.org 执行历史中应看到 `status=1`、`HTTP 204`。
- 任务开启了失败 / 恢复 / 自动停用通知（发送到 cron-job.org 账户通知渠道）。

配置脚本和更详细的说明见 [`external-trigger/cron-job-org/`](external-trigger/cron-job-org/README.md)。轮换 GitHub PAT 后，设置 `CJO_API_KEY` 与 `GH_PAT` 环境变量并运行 `python external-trigger/cron-job-org/setup_jobs.py`，即可按标题幂等更新 4 个任务（脚本只依赖标准库，不打印密钥）。

#### 4.2 后备：GitHub Actions schedule（6 条 cron）

6 条 GitHub `schedule` 保留为 cron-job.org 失效时的后备，分布在非整点分钟，以降低 GitHub 高负载造成延迟的概率：

| 时段 | 后备 | Cron（UTC） | 北京时间 | 说明 |
| --- | --- | --- | --- | --- |
| 上午 | 后备 1 | `5 0 * * 1-5` | 08:05 | 提前 70 分钟；主触发正常时排队，11:35 后立即退出 |
| 上午 | 后备 2 | `25 0 * * 1-5` | 08:25 | 提前 50 分钟 |
| 上午 | 后备 3 | `50 0 * * 1-5` | 08:50 | 提前 25 分钟 |
| 下午 | 后备 1 | `5 4 * * 1-5` | 12:05 | 提前 56 分钟；主触发正常时排队，15:05 后立即退出 |
| 下午 | 后备 2 | `20 4 * * 1-5` | 12:20 | 提前 41 分钟 |
| 下午 | 后备 3 | `45 4 * * 1-5` | 12:45 | 提前 16 分钟 |

#### 4.3 并发与接管规则

- **所有自动触发共用并发组 `redex-signal-scheduled`**，`cancel-in-progress: false`：包括 cron-job.org 传入 `window=morning|afternoon` 的 `workflow_dispatch` 和全部 6 条 `schedule`。同一时刻只会有一个监听进程，不会同时在线重复发信。
- 主触发正常运行时，其后的备用触发 / schedule 先排队等待（同一并发组同时只保留最新一条待运行）；主任务 11:35 / 15:05 结束后排队任务才启动，此时窗口已过，脚本直接以退出码 0 结束（不连接 Redex、不发邮件）。
- 若主触发失败、被跳过或长时间延迟，后续备用触发会接管剩余时段；代价是延迟期间可能漏掉信号（Pub/Sub 不持久化）。
- **普通手动触发**（`window=none`）使用独立组 `redex-signal-manual`，新手动运行取消旧手动运行，不影响自动任务。**交易时段内不要手动启动真实 `minutes` 监听**，否则会与自动监听同时在线并重复发信。
- cron-job.org 实际执行可能比计划晚数秒到数十秒（2026-12-25 实测：验证任务 10:43:00→10:43:08，晚约 8 秒；下午主触发 11:50:00→11:50:21，晚约 22 秒；下午备用 12:00:00→12:00:40，晚约 40 秒），相对 71–75 分钟的提前量可以接受。
- **并发实测（2026-12-25）**：11:50 主触发创建 run `51719881504`（`workflow_dispatch`，`window=afternoon`，head `8b3c27a`），11:50:52 进入 `Run notifier`；12:00 备用触发创建 run `51721101821`，状态为 `pending` 且尚未分配 Runner / 启动 job，同一时刻只有主运行在监听，确认不会并行重复监听。
- 单个 job 上限 6 小时，workflow 设 `timeout-minutes: 300`；最长自动窗口 08:00→11:35 为 215 分钟，加冷启动、单元测试与退出 flush 仍有余量。
- 仅按工作日触发（cron-job.org 与 UTC `1-5` 均对应北京时间周一至周五的同一日期）。中国法定节假日仍会触发，但通常无信号、不产生邮件。
- 公开仓库 60 天无活动后，GitHub 可能停用 `schedule`；届时手动触发一次或提交一次即可重新启用（以 GitHub 当前策略为准）。cron-job.org 的 `workflow_dispatch` 不依赖 `schedule` 是否启用，但若 GitHub Actions 或该 workflow 本身被禁用，仍会失败。

#### 4.4 免费分钟数提醒

- 主窗口约 215 + 195 = 410 分钟/交易日；加上启动、单元测试、退出开销与排队备用任务约 5–10 分钟/日。按每月约 22–23 个交易日估算，含启停开销约 **9100–9700 分钟/月**。
- GitHub 免费账户私有仓库通常只有约 **2000 分钟/月**（以 GitHub 当前计费为准），此流程不适合私有仓库免费额度。
- 本仓库应设为 **Public**：公开仓库的 GitHub 托管标准 Runner 通常不计费；代码本身不含任何密钥，Secrets 不会出现在公开仓库里，正常模式日志也不输出信号详情与邮箱。cron-job.org 免费账户本身不消耗 Actions 分钟数。
- 若改回 Private：需要购买额外 Actions 分钟数，或自行删减提前量 / 备用触发、调整 schedule 与 cron-job.org 任务，或改用其他运行环境。
- 无论公有还是私有，真正的邮件只发给 `MAIL_TO` / `MAIL_CC`；公开的是仓库里的代码、提交和 Actions 日志。

## 二、本地运行

```powershell
cd github-notifier
python -m venv .venv
.\.venv\Scripts\Activate.ps1          # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
Copy-Item .env.example .env            # 填入真实配置；.env 已被 .gitignore 忽略
python -m unittest discover -s tests -v
python notify_listener.py --test-mail --dry-run
python notify_listener.py --minutes 5 --announce
```

Linux/macOS 下 `pip install -r requirements.txt` 与 `python3` 即可；`requirements.txt` 特意保持纯 ASCII，避免 Windows 下 GBK 默认编码读取失败。

### 命令行参数

| 参数 | 说明 |
| --- | --- |
| `--window morning` | 运行到北京时间当天 11:35；已过截止时间直接退出 0 |
| `--window afternoon` | 运行到北京时间当天 15:05；已过截止时间直接退出 0 |
| `--minutes N` | 手动运行 N 分钟后退出，`1 ≤ N ≤ 180` |
| `--test-mail` | 只发送测试邮件并退出（不连接 Redex） |
| `--dry-run` | 演练：不真实发信，把完整邮件打印到日志；监听模式下仍会连接 Redex，但不要求 SMTP 配置 |
| `--announce` | 开始监听时额外发一封“监听已启动”邮件（等价于 `NOTIFY_STARTUP=1` 仅本次） |

`--window`、`--minutes`、`--test-mail` 三选一。退出码：`0` 正常/窗口已过，`1` 测试邮件或监听异常，`2` 参数或配置错误，`130` 本地 Ctrl+C。

## 三、信号识别与邮件主题

解析逻辑对齐 `redistrader.py` 的 `process_trade_data` / `write_to_path` 结构：

- **单只信号**：JSON 对象且包含 `strategy` 键。主题示例：
  - `[开单信号] 买入 600777 · 策略 CA1 · 信号价 5.56`
  - `[开单信号] 卖出 000001 · 策略 CA1`
  - `type == 1 → 买入`，`type == -1 → 卖出`，`type == 0 → 未指定(0)`，其他 → `其他(<值>)`，缺失 → `类型缺失`。
  - 注：原程序对带 `strategy` 的对象实际只在 `type == 1` 时走买入分支，其余值都会进入卖出分支；邮件里会对此加说明，方向标签仅供参考。
- **批量信号**：JSON 数组，或不含 `strategy` 的 JSON 对象（按值遍历，值可以是对象或 JSON 字符串）。没有 `code` 的条目跳过。主题示例：
  - `[开单信号] 批量信号 3 只（买入 2 / 卖出 1）`
  - `type == 1 → 买入`，`type == -1 → 卖出`，`type == 0 → 待处理(0)`，其他 → `其他(<值>)`，缺失 → `类型缺失`；有额外类别时主题会自动追加 `待处理/其他/类型缺失` 计数。
- **未识别消息**：非 JSON 文本、JSON 标量、没有有效 `code` 条目的批量结构等，主题 `[开单信号] 未识别消息`，原样附上原文。
- **忽略**：`xintiao`、`exit`。

每封邮件都包含：

- 明确的“仅信号提醒，非成交回报/非委托确认”提示；
- 摘要字段（代码、策略、方向、信号价等）；
- 原始消息（格式化 JSON 若有，以及未经格式化的原文）；
- 北京时间接收时间；单只信号若有微秒时间戳 `time`，会额外换算显示。

主要字段参考：单只买入信号常见 `code, strategy, type, num, ratio, close, money, init_money, price, time`；卖出常见 `code, type=-1, amount, close, price, time`。邮件不解读这些字段的交易语义，全部原样列出。

## 四、安全与隐私

1. **不要把 `.env`、密码、授权码、频道名写进代码或提交到仓库。** 本仓库当前文件不含任何真实凭据；`.env.example` 只有占位符。
2. 原 `THS_trade_helper.exe` 中硬编码的 Redex 密码、HMAC 密钥等应视为**已泄露**：不要复制进本仓库；如 Redex 服务端允许，建议更换密码。
3. QQ/163 等邮箱请使用单独的 **SMTP 授权码**，不要复用邮箱登录密码或主密码；建议使用专门用于通知的邮箱账号。
4. GitHub Secrets 不会写入仓库，GitHub 也会在日志中掩码 Secret 值；本脚本另外主动避免在正常日志中打印信号内容、频道名、邮箱和凭据，错误信息也会脱敏。
5. **外部触发凭据**：cron-job.org 的 API key（仅用于通过 API 管理任务，不放进任务请求）与任务请求头中的 GitHub PAT 都是敏感凭据。GitHub PAT 应使用只授权 `xsn0919/agu-thsredis` 仓库的 fine-grained PAT，权限限定 `Actions: Read and write`（dispatch 若返回 403 再补 `Contents: Read`），有效期 30–90 天并定期轮换；不要发到聊天、日志或提交中。任一凭据疑似泄露，应立即在对应平台吊销 / 重置，并重新运行 `setup_jobs.py` 更新 4 个任务。
6. 公开仓库的隐患主要是 `--dry-run` 日志和 Actions 运行记录本身：演练模式会原样打印邮件，请自行决定是否在公开仓库使用。定时任务日志只有时间段、连接状态、心跳/邮件计数和安全类别。
7. 如果 SMTP 发送失败，错误会经过 `***` 脱敏后才写日志；但请仍检查日志链接是否可公开。
8. 本脚本不替代 `THS_trade_helper` 的授权与交易逻辑；它甚至不需要 `SYSTEMID`。

## 五、可靠性设计与已知限制

- **Pub/Sub 不持久化**：断开期间发布的信号会丢失。脚本会尽快重连（首次 1 秒，最长 30 秒），并在连续失败达到阈值时发告警邮件；但这不能保证零漏单。
- **定时流程**：主触发由 cron-job.org 提供（上午 08:00、下午 11:50，提前约 71–75 分钟），每个时段另有 1 个 cron-job.org 备用和 3 条 GitHub schedule 后备；所有自动触发共用 `redex-signal-scheduled` 并发组，同一时刻最多一个监听进程。cron-job.org 是独立于 GitHub 的第三方触发源，不依赖 GitHub schedule 必达；但若 cron-job.org 主/备均失败且 GitHub schedule 也全部漏跑，或触发延迟超过提前量，仍可能漏信号。
- Redis 空闲探活与参考实现 `redis_link.py` 一致：空闲 15 秒发送 `PING`，若 5 秒内没有收到 `PONG` 或任何订阅消息则主动重连（依赖固定版本 redis-py 8.2.1 的 `PubSub.ping()` 行为）。
- **发信重试**：首次发送最多连续尝试 3 次；仍失败则进入内存队列，按 30/60/120/300 秒（封顶 300 秒）重试。到达截止时间后，在 25 秒预算内对所有待发邮件再做最后一次 flush；超时未发出的会记录数量并放弃（因为运行环境是临时 Runner，随后退出）。
- **告警**：连续订阅失败 ≥ `REDIS_ALERT_AFTER` 次且距上次告警 ≥30 分钟才会再次发；恢复只写日志，不发恢复邮件。
- **单封邮件内容**：不做截断；异常超长的消息可能被 SMTP 服务商拒收，日志会显示脱敏后的原因。
- **只支持原始 UTF-8/文本**：Redis 客户端使用 `decode_responses=True`，非 UTF-8 数据会被替换解码。
- **时区**：所有窗口、日志时间、邮件时间统一按北京时间（UTC+8，无夏令时）；与 Runner 本地时区无关；cron-job.org 任务时区也设为 `Asia/Shanghai`。
- **已验证与未验证**：仓库内 60 项单元测试使用假 Redis/SMTP 验证协议与逻辑，并额外用真实 redis-py 8.2.1 客户端对本地 RESP2 模拟服务验证过订阅/心跳/重连。
  - 2026-12-24 GitHub 托管 Runner 实测：① `test_mail=true` 通过 QQ SMTP 成功发信（run `51577010419`）；② `dry_run=true, minutes=2` 成功连接并订阅真实 Redex 频道，2 分钟收到 11 次心跳、0 错误（run `51577113490`，当时为非交易时段）。
  - 2026-12-25 09:44:07–11:39:07 手动真实监听 115 分钟（run `51703853615`，旧 workflow `d960789`，`--minutes 115`）成功：`已连接 Redex 并订阅频道`，收到心跳 688 次，单信号 / 批量 / 未识别邮件均 0 封，处理错误 0 次；监听期间未出现真实开单信号（09:15–09:44 未覆盖）。
  - 2026-12-25 10:43 cron-job.org 临时任务携带自定义 `Authorization` 头访问 GitHub API：计划 10:43:00、实际 10:43:08，`status=1`、`HTTP 200`，验证后已删除该临时任务。
  - 2026-12-25 11:50 / 12:00 cron-job.org 下午主 / 备任务均 `status=1`、`HTTP 204`：主任务创建 run `51719881504`（`Redex 信号提醒 [afternoon]`，head `8b3c27a`），11:50:52 进入 `Run notifier`；备任务创建 run `51721101821`，处于 `pending`、未启动 job，确认并发组只允许一个监听进程。
  - 2026-12-25 12:06 用 `setup_jobs.py` 对 4 个任务执行了一次幂等更新（PATCH）：返回 4 条 `updated`，任务总数不变，`body` / 请求头 / 时间表 / 通知设置校验通过，下次执行时间仍为 12-28 08:00 / 08:15 / 11:50 / 12:00，任务历史保留。
  - **尚未验证**：① 真实交易时段收到真实开单信号并完成端到端邮件送达（需要实际信号出现）；② 上午 08:00 / 08:15 两个正式任务的首次自动执行（任务创建时已过 2026-12-25 08:00，首次为 12-28 周一，请求模板与下午任务相同）；③ 主运行 15:05 正常结束后，排队备用 run 启动并因窗口已过而退出的完整自动流程（单元测试已覆盖窗口截止逻辑）。首次真实信号触发后建议核对邮件内容与原始消息。

## 六、常见问题排查

| 现象 | 排查 |
| --- | --- |
| 测试邮件失败 `535` / 认证失败 | `SMTP_USER` 是否为完整邮箱；`SMTP_PASS` 是否为**授权码**；邮箱是否已开启 SMTP 服务；`SMTP_HOST` 是否正确 |
| 测试邮件失败 `Connection timed out` | Runner 到 SMTP 服务器的网络/端口不可达；尝试 `SMTP_SECURITY=ssl, SMTP_PORT=465` 或 `starttls/587` |
| 测试邮件成功但收不到信号邮件 | 确认当前是否在窗口内、`RUN` 是否为 `dry_run=true`、`REDIS_CHANNEL`/`REDIS_PASSWORD` 是否正确、频道是否真有新信号；先用 `dry_run=true, minutes=2` 观察是否收到心跳/消息计数 |
| 日志反复 `Redex 连接异常` | 看脱敏错误：认证失败多为频道名或密码不对；超时多为网络/服务端问题；脚本会按 1→30 秒自动重连，连续失败会发告警邮件 |
| 定时任务没有按点跑或延迟很久 | 先查 cron-job.org 对应任务的历史：`HTTP 204` / `status=1` 表示 GitHub 已受理 dispatch，再看仓库 Actions 是否出现 `workflow_dispatch` 运行；若历史为 `401` / `403` 或没有执行，检查 GitHub PAT 是否过期 / 权限不足，更新后运行 `setup_jobs.py`，同时看 GitHub `schedule` 后备是否接管。GitHub `schedule` 本身不保证准点。若 4 个 cron-job.org 任务和 6 条 schedule 全部失败，可在 Actions 页面手动 `Run workflow` 并选择 `window=morning` / `afternoon` |
| cron-job.org 历史 `401` / `403` | 任务请求头里的 GitHub PAT 失效或无权限；新建仅授权本仓库的 fine-grained PAT（`Actions: Read and write`，必要时补 `Contents: Read`），设置 `CJO_API_KEY`、`GH_PAT` 后运行 `external-trigger/cron-job-org/setup_jobs.py` 更新 4 个任务 |
| cron-job.org 历史执行时间比计划晚几秒到几十秒 | 免费平台正常抖动（2026-12-25 实测约 8–41 秒）；相对 71–75 分钟提前量可忽略，不影响覆盖开盘 |
| 私有仓库跑了几天后不再运行 | 多半是免费 Actions 分钟数用尽；查看 Billing，或改为 Public 仓库/购买分钟数/调整 cron |
| 收到重复旧消息 | Pub/Sub 重连不会重放，但服务端若重复发布同一原文，只在 `DEDUPE_SECONDS` 内合并；超过窗口会再次提醒 |
| 方向显示“未指定(0)”/“其他(x)”/“类型缺失” | 这是按原始 `type` 字段的如实标注，请直接查看邮件里的原始 JSON；原程序对非 1 值的分支处理可能与你的预期不同 |

## 七、开发与验证

```bash
# 运行全部单元测试（不需要 Redis/SMTP，本地约 1–2 秒）
python -m unittest discover -s tests -v

# 演练一封测试邮件（不需要任何配置）
python notify_listener.py --test-mail --dry-run

# 演练监听（需要 REDIS_PASSWORD / REDIS_CHANNEL 或 .env）
python notify_listener.py --minutes 1 --dry-run --announce

# 真实发测试邮件（需要 SMTP 配置）
python notify_listener.py --test-mail
```

测试覆盖：配置加载/`.env`/脱敏、单只/批量/未识别解析、主题与 HTML 转义、去重、Redis 告警节流、SMTP SSL/STARTTLS/自动升级、后台重试与退出 flush、信号处理器、Redis 订阅/心跳 PING-PONG/超时重连/坏 ACK/退订重连、窗口截止与 CLI 参数。
