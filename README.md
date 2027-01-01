# Redex 开单信号邮件提醒（方案 B）

这是一个给 `THS_trade_helper` 配套的**只读信号监听器**：由外部免费定时平台 cron-job.org 触发 GitHub Actions（也支持本机运行），只读订阅一个或两个 Redex 频道的开单信号，按来源频道分别发送提醒邮件。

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
        │  单条只读 Redis 连接，同时订阅 REDIS_CHANNEL + 可选 REDIS_CHANNEL_2
        ▼
按 message['channel'] 路由到来源频道，解析原始消息
  ├─ "xintiao"（心跳）/ "exit"（收盘退出）        → 忽略
  ├─ 含 strategy 的 JSON 对象                     → 单只信号邮件（带来源频道）
  ├─ JSON 数组，或不含 strategy 的 JSON 对象      → 批量信号邮件（跳过无 code 的条目）
  └─ 其他 JSON / 非 JSON 文本                     → 未识别消息邮件（可关闭）
        │
        ▼
逐频道独立成邮：主题 [开单信号][<频道名>] …，正文与 HTML 显示来源频道
  ├─ 去重键为 (频道, 原文)：同频道重复才合并，两个频道相同原文各发一封
  └─ 不同频道邮件至少错开 CHANNEL_STAGGER_SECONDS（默认 2 秒）
        │
        ▼
SMTP 发信（465 SSL / 587 STARTTLS / 其他端口自动升级或显式指定）
        │
        ▼
发送失败：立即共尝试 3 次 → 内存待重试队列（30/60/120/300 秒退避）→ 退出前 flush 25 秒
```

其他行为：

- **双频道**：`REDIS_CHANNEL` 必填，`REDIS_CHANNEL_2` 可选（不能与前者相同，留空即只监听一个频道）。两个频道共用一条只读 Redis 连接同时订阅，逐个检查 `subscribe` 确认，任一频道未确认即按连接失败重连；未订阅频道的消息直接忽略并计入跳过。只配置一个频道时行为与旧版一致，只是信号邮件同样会带该频道名。
- **独立成邮与去重**：收到的每条消息按来源频道生成独立邮件，主题格式 `[开单信号][<频道名>] ...`，正文和 HTML 都标明来源频道。去重键为 `(频道, 原文)`：同一频道在 `DEDUPE_SECONDS`（默认 3 秒）内重复只提醒一次；两个频道即使原文相同也各发一封，互不影响。去重只在单次运行内存中生效。
- **频道错峰**：不同来源频道的邮件至少间隔 `CHANNEL_STAGGER_SECONDS` 秒发送（默认 `2`，范围 `0–30`，`0` 关闭）。同一频道的连续邮件不额外等待；两个频道同时来信号时后一封顺延发送，不丢邮件。
- **重连**：Redis 连接异常按 1、2、4、8、16、30 秒退避重连；连接后 30 秒内又断开也计为连续失败；只有连接稳定运行满 30 秒才清零失败计数。
- **空闲探活**：15 秒无任何帧时发送 `PING`，5 秒内收不到 `PONG` 或任何消息就重连。
- **Redis 异常告警**：连续订阅失败达到 `REDIS_ALERT_AFTER`（默认 5 次）后发告警邮件，30 分钟冷却，告警邮件列出当前已配置的监听频道；恢复只写日志。设为 `0` 可关闭。
- **日志隐私**：正常模式下日志只包含连接状态、邮件编号/类别与计数，**不打印**股票代码、策略、价格、原始消息、真实频道名、邮箱地址或密码；分频道日志与 60 秒统计只显示“频道1/频道2”。错误信息中的凭据、频道名和邮箱会被替换成 `***`。频道名只出现在发给你自己的邮件（信号、测试、启动通知、Redis 告警）里。演练模式（`--dry-run`）例外：它会按设计把完整邮件内容（含频道名）打印到日志，公开仓库慎用。
- **失败告警（四层）**：cron-job.org 失败/停用通知（需在控制台配置并确认邮箱渠道）→ GitHub Actions 自动运行失败时的 SMTP 失败告警 → GitHub schedule 后备运行前由 `trigger_guard.py` 审计当天主触发记录，缺失或不健康时发 SMTP 告警 → 可选 healthchecks.io 外部心跳（自动窗口首次成功订阅后 ping，未 ping 由 healthchecks.io 发邮件）。运维告警邮件不含真实频道名，也不包含“收到原始开单信号”的话术。详见 [4.5 失败告警与外部心跳](#45-失败告警与外部心跳四层)。
- **外部心跳**：配置 `HEARTBEAT_MORNING_URL` / `HEARTBEAT_AFTERNOON_URL` 后，只在自动窗口首次完整订阅 Redex 成功后 GET ping 一次；URL 含 token，不写入日志。
- **A 股交易日守卫**：自动触发（cron-job.org 的 `window=morning/afternoon` 与 6 条 GitHub schedule）仅在 A 股交易日执行。workflow 在 checkout 后先运行 `trading_calendar.py`：周末、法定节假日（内置 2026–2027 年深交所官方休市日历，其他年份实时查询深交所交易日历接口，失败时用腾讯 `sh000300` 行情日期兜底，全部不可用时按工作日 fail-open）会跳过后续全部步骤（不安装依赖、不连接 Redis、不发信、不上报心跳）；`notify_listener.py --window` 内也有同样的二次守卫。手动 `window=none`（`test_mail` / `dry_run` / `minutes`）不受交易日限制。

## 目录

```
.github/workflows/signal-notifier.yml   GitHub Actions 自动监听、触发审计、失败告警与手动入口
external-trigger/cron-job-org/           cron-job.org 主触发说明与 setup_jobs.py
notify_listener.py                       主程序（纯 Python + redis；运维告警只依赖标准库）
trigger_guard.py                         GitHub schedule 后备运行前的 cron-job.org 触发审计
trading_calendar.py                      A 股交易日判定（仅标准库，供自动任务前置守卫使用）
requirements.txt                         固定 redis==8.2.1
.env.example                             本地配置模板（复制为 .env，不要提交）
.gitignore                               忽略 .env、缓存等
tests/                                   137 项单元测试（无需真实 Redis/SMTP）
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
| `REDIS_CHANNEL_2` | 空 | 可选的第二个监听频道，属于订阅凭证，按 Secret 保管；不能与 `REDIS_CHANNEL` 相同；留空则只监听第一个频道 |
| `CHANNEL_STAGGER_SECONDS` | `2` | 不同频道邮件的最小发送间隔（秒），范围 `0–30`，`0` 关闭 |
| `HEARTBEAT_MORNING_URL` | 空 | 可选：上午自动窗口首次成功订阅 Redex 后 GET ping 的 healthchecks.io Ping URL（含 token，按 Secret 保管）；留空不启用 |
| `HEARTBEAT_AFTERNOON_URL` | 空 | 可选：下午自动窗口的 healthchecks.io Ping URL（含 token，按 Secret 保管）；留空不启用 |
| `SMTP_PORT` | 按安全模式：`auto/ssl → 465`，`starttls → 587`，`none → 25` | 自建 SMTP 才需要改 |
| `SMTP_SECURITY` | `auto` | `auto` / `ssl` / `starttls` / `none` |
| `MAIL_FROM` | 回退为 `SMTP_USER` | 发件人；多数邮箱要求与 `SMTP_USER` 相同 |
| `MAIL_CC` | 空 | 抄送，多个用英文逗号分隔 |
| `MAIL_SUBJECT_PREFIX` | `[开单信号]` | 邮件主题前缀 |
| `NOTIFY_BATCH` | `1` | 批量信号是否发邮件（`1/0`、`true/false`） |
| `NOTIFY_UNKNOWN` | `1` | 未识别消息是否发通用提醒 |
| `NOTIFY_STARTUP` | `0` | 每次启动是否发“监听已启动”邮件 |
| `DEDUPE_SECONDS` | `3` | 同一频道内相同原文去重窗口（秒），`0` 关闭；不同频道独立去重 |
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
| `morning` | `--window morning`，运行到 11:35；已过截止时间直接退出 0 | `redex-signal-scheduled-morning`；不取消进行中的上午监听 |
| `afternoon` | `--window afternoon`，运行到 15:05；已过截止时间直接退出 0 | `redex-signal-scheduled-afternoon`；不取消进行中的下午监听 |

> `window=none` 的手动运行使用独立并发组 `redex-signal-manual`，不会影响自动监听；新手动运行会取消上一个仍在运行的手动运行。交易时段内不要用 `minutes` 手动启动真实监听，否则会与自动监听同时在线并重复发信；`test_mail` 与 `dry_run` 不受影响。
> `dry_run=true` 会把股票代码、策略、原始消息完整打印到 Actions 日志。**公开仓库的 Actions 日志任何人可见**，生产期间不要随意用演练模式。

### 4. 定时运行（自动流程）

原软件（`redistrader.py` / `test31.py`）的信号运行时段为：

- 上午：09:15:00（集合竞价起；09:30 前原程序按信号价处理）至 11:30:00
- 下午：13:01:00 至 15:00:00（午间休市）

GitHub Actions 的 `schedule` 固定按 UTC 解释，而且**不保证准点**：高负载时可能延迟几分钟到几小时甚至跳过。本仓库 workflow 启用后的首个交易日（2026-12-25），GitHub 自带的 3 条上午 `schedule`（计划 08:05 / 08:25 / 08:50）实际分别延迟到 13:41:12 / 14:33:04 / 15:03:24 才创建 run（延迟约 5.6–6.2 小时）。因此采用**外部 cron-job.org 主触发 + GitHub Actions schedule 后备**的双层方案，并按上午/下午拆分并发组；脚本截止时间保留 5 分钟余量（11:35 / 15:05）。实测表明 GitHub schedule 不能作为可靠后备：主/备两个 cron-job.org 任务都失败时，仍可能错过整个时段。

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
- 任务级通知设置为 `onFailure=true`、`onFailureCount=1`、`onSuccess=true`（仅在故障后恢复成功时通知）、`onDisable=true`、`mode=1`（所有通知渠道）；cron-job.org 控制台 `Settings → Notification channels` 必须已添加并确认邮箱渠道（或启用账户内置邮箱），否则 cron-job.org 自己不会发出邮件（见 4.5）。

配置脚本和更详细的说明见 [`external-trigger/cron-job-org/`](external-trigger/cron-job-org/README.md)。轮换 GitHub PAT 后，设置 `CJO_API_KEY` 与 `GH_PAT` 环境变量并运行 `python external-trigger/cron-job-org/setup_jobs.py`，即可按标题幂等更新 4 个任务；脚本每次写入后 GET `/jobs/<id>` 回读校验 `enabled`、通知字段、URL、请求方法/超时、时间表、请求体与请求头（含 `Authorization`，只报字段名不输出请求头值）；写入前若 `GET /jobs` 返回 `someFailed=true` 或发现同名重复管理任务会拒绝修改并返回 1，避免误建重复任务。任一校验不符会打印 `verification FAILED` 并返回 1（脚本只依赖标准库，不打印密钥；REST API 不能创建或确认邮箱通知渠道）。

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

实测（2026-12-25）：上述 3 条上午 schedule 全部延迟约 5.6–6.2 小时，分别于 13:41:12 / 14:33:04 / 15:03:24 才创建 run；最后一条 `51744228205` 到 15:05:10 才进入 `Run notifier`，因上午窗口 11:35 已过立即以退出码 0 结束。可见 GitHub schedule 只能作为“万一 cron-job.org 失效、且延迟后仍落在窗口内”的额外机会，不能当作可靠后备。

#### 4.3 并发与接管规则

- **自动触发按窗口分为两个并发组**，均 `cancel-in-progress: false`：`redex-signal-scheduled-morning`（cron-job.org `window=morning` 与 3 条上午 schedule）和 `redex-signal-scheduled-afternoon`（`window=afternoon` 与 3 条下午 schedule）。同一窗口同一时刻最多一个监听进程；上午截止 11:35、下午最早 11:50 启动，两个窗口本身不重叠，因此跨窗口也不会同时在线。
- **同窗口内排队**：主触发正常运行时，其后的备用触发 / schedule 先排队等待（同组同时只保留最新一条待运行）；主任务 11:35 / 15:05 结束后排队任务才启动，此时窗口已过，脚本直接以退出码 0 结束（不连接 Redex、不发邮件）。
- **为什么拆组（2026-12-25 实测）**：旧版所有自动触发共用一个 `redex-signal-scheduled` 组。12:00 下午备用 run `51721101821` 处于 `pending` 时，13:41 才到的延迟上午 schedule run `51733670060` 进入同一组，取消了这条下午备用；随后 14:33、15:03 的上午 schedule 又依次取代前一条 pending，最终 `51744228205` 在 15:05:10 启动并立即退出 0。拆组后，延迟的上午事件只影响上午组，不会再挤掉下午备用。该修复已通过单元检查与 YAML 解析，但尚未经过下一个交易日的真实自动运行验证。
- 若主触发失败、被跳过或长时间延迟，同窗口后续备用触发会接管剩余时段；代价是延迟期间可能漏掉信号（Pub/Sub 不持久化）。若 cron-job.org 主/备均失败，GitHub schedule 可能延迟数小时，无法保证兜底。
- **普通手动触发**（`window=none`）使用独立组 `redex-signal-manual`，新手动运行取消旧手动运行，不影响自动任务。**交易时段内不要手动启动真实 `minutes` 监听**，否则会与自动监听同时在线并重复发信。
- cron-job.org 实际执行可能比计划晚数秒到数十秒（2026-12-25 实测：验证任务 10:43:00→10:43:08，晚约 8 秒；下午主触发 11:50:00→11:50:21，晚约 22 秒；下午备用 12:00:00→12:00:40，晚约 40 秒），相对 71–75 分钟的提前量可以接受。
- **并发与全程实测（2026-12-25）**：11:50 主触发创建 run `51719881504`（`workflow_dispatch`，`window=afternoon`，head `8b3c27a`），11:50:52 进入 `Run notifier`，实际监听至 15:05 截止，最终 `success`；12:00 备用触发创建 run `51721101821`，状态为 `pending` 且未启动 job，同一时刻只有主运行在监听。随后该备用 run 被旧并发组下延迟的上午 schedule 取消（见上一条），未影响主运行。
- 单个 job 上限 6 小时，workflow 设 `timeout-minutes: 300`；最长自动窗口 08:00→11:35 为 215 分钟，加冷启动、单元测试与退出 flush 仍有余量。
- **A 股交易日守卫**：cron-job.org 与 UTC `1-5` 只能表达周一至周五，因此节假日过滤放在 workflow 与脚本内。自动触发（`window=morning/afternoon` 与 GitHub schedule）在 checkout 后先执行 `trading_calendar.py` 前置检查：非交易日（周末、法定节假日）只运行 checkout 与检查步骤，其余步骤全部跳过，运行以成功结束，不安装依赖、不连接 Redis、不发信、不上报心跳；`notify_listener.py --window` 内另有二次守卫。手动 `window=none` 不受限制。判定优先使用内置 2026–2027 年深交所官方休市日历（已与官方接口逐日核对），其他年份实时查询深交所交易日历接口，接口不可用时用腾讯 `sh000300` 最新行情日期兜底（09:45 后仍无当日行情判为休市；09:45 前无法判定时按工作日放行），全部不可用时 fail-open 按工作日执行。
- 公开仓库 60 天无活动后，GitHub 可能停用 `schedule`；届时手动触发一次或提交一次即可重新启用（以 GitHub 当前策略为准）。cron-job.org 的 `workflow_dispatch` 不依赖 `schedule` 是否启用，但若 GitHub Actions 或该 workflow 本身被禁用，仍会失败。

#### 4.4 交易时段覆盖核对

以北京时间、正常触发为前提，4 个 cron-job.org 任务的覆盖情况：

| 交易时段 | 信号时间 | 自动监听安排 | 覆盖结论 |
| --- | --- | --- | --- |
| 上午 | 09:15–11:30 | 上午主 08:00 启动（提前 75 分钟），运行到 11:35 截止；上午备 08:15 主失败时接管 | 覆盖整个上午，含 5 分钟余量 |
| 午间休市 | 11:30–13:01 | 11:35 上午截止、11:50 下午启动，中间空档 15 分钟 | 处于午间休市，不构成交易时段空档 |
| 下午 | 13:01–15:00 | 下午主 11:50 启动（提前 71 分钟），运行到 15:05 截止；下午备 12:00 主失败时接管 | 覆盖整个下午，含 5 分钟余量 |

结论：**在 cron-job.org 正常触发时，计划任务完整覆盖全部交易时间**（09:15–11:30、13:01–15:00），并把上、下午各多覆盖 5 分钟。需要注意的风险不是时间表缺口，而是触发源故障：若 4 个 cron-job.org 任务都未成功（例如 PAT 过期，或 GitHub Actions 故障），GitHub schedule 可能延迟数小时，无法可靠兜底；除定期检查 PAT 有效期外，请按 4.5 配置失败告警，让触发失败也尽量通过邮箱得知。

#### 4.5 失败告警与外部心跳（四层）

目标：cron-job.org 触发失败、主触发未创建运行或 Actions 自动运行失败时，也尽量通过邮箱收到通知。四层互相补位，但都不是 100% 保证，实际生效前提和边界如下：

| 层 | 触发条件 | 发送方与邮件主题 | 前置条件 / 边界 |
| --- | --- | --- | --- |
| ① cron-job.org 任务通知 | 任务请求失败/超时（`onFailure`，连续 1 次）、任务被自动停用（`onDisable`）、故障后恢复（`onSuccess`） | cron-job.org 平台邮件（主题和模板由平台生成） | 必须在 cron-job.org 控制台 `Settings → Notification channels` 添加并确认邮箱渠道（或启用内置账户邮箱），并确认账户邮箱未被停用；REST API 只能设任务级开关与 `mode`，无法管理渠道。若 GitHub 已返回 204 但随后 Actions 运行失败，cron-job.org 认为请求成功，不会发此通知；`onSuccess` 也只表示“故障后恢复成功”，不是每次成功都通知。 |
| ② GitHub Actions 自动运行失败告警 | `schedule` 或 `window=morning/afternoon` 的自动运行中任一步骤失败（含单元测试、依赖安装、订阅脚本等） | `notify_listener.py --failure-alert` 通过现有 SMTP 发信：`[开单信号] 自动运行失败告警（上午窗口）` / `（下午窗口）` / `（自动窗口，时段未识别）` | 普通手动运行（`window=none`）与 `test_mail` 不发送。失败告警步骤只注入 SMTP/MAIL 配置，不注入 Redis/心跳；`notify_listener.py` 对 redis 采用可选导入，`pip install` 失败时仍可发信。边界：checkout 失败导致脚本不存在、找不到 Python、或 SMTP 自身故障/额度问题时可能收不到；运行被取消或超时不会进入失败步骤。 |
| ③ schedule 后备运行前触发审计 `trigger_guard.py` | GitHub schedule 实际开始运行后，发现北京时间当天同窗口没有任何 `workflow_dispatch` 运行，或只有失败/取消/超时等不健康运行 | `trigger_guard.py` 通过同一 SMTP 发信：`[开单信号] cron-job.org 主触发异常（上午窗口/下午窗口）` 或 `[开单信号] cron-job.org 触发的运行异常（上午窗口/下午窗口）` | 仅在 schedule 事件运行，需要 workflow 的 `permissions: actions: read`（使用自动注入的 `github.token` 查询 Actions API，不新增 Secret）。检查或发信失败只写脱敏日志并返回非零，步骤 `continue-on-error: true`，不阻断备用监听，也不会误触发第 ② 层。边界：只有 GitHub schedule 真的运行才会审计（若 schedule 被延迟/跳过，靠第 ④ 层）；同一窗口当天最多 3 条 schedule，主触发缺失时同窗口后备可能各发一封（1–3 封重复告警）；若第一条 schedule 已接管并监听，窗口截止后排队启动的后续 schedule 仍可能因查不到 `workflow_dispatch` 再发一封“截止已过、可能漏信号”的重复告警（实际已由前一条 schedule 覆盖），需结合首封告警时间与 Actions 运行记录判断；手动选择 `window=morning/afternoon` 的运行也会被算作当天同窗口 dispatch。 |
| ④ healthchecks.io 外部心跳（可选，建议） | 自动窗口在计划时间 + Grace Time 内没有收到“首次成功订阅”ping（例如 cron-job.org 完全未触发、workflow 未启动、Runner 排队超时、订阅一直失败） | healthchecks.io 邮件告警（需在 healthchecks.io 启用 Email 集成） | 需手动创建两个 Check，并把 Ping URL 配到 Repository Secrets `HEARTBEAT_MORNING_URL` / `HEARTBEAT_AFTERNOON_URL`。仅在自动窗口非 `--dry-run` 且首次完整订阅（所有已配置频道均收到 subscribe ACK）后 GET ping 一次；ping 失败只写告警日志，不影响监听。 |

②③ 的运维告警邮件使用独立文案：只说明“检测到自动触发或运行异常”，**不包含**“监听频道收到了原始开单信号”的话术，也不含真实频道名。由于 ②③ 与信号邮件共用 SMTP 配置，SMTP 故障时 ②③ 本身也可能发不出去；cron-job.org 完全未触发或 GitHub schedule 被跳过时 ①③ 都无从触发，④ 是独立于 GitHub/cron-job.org 的死手开关。

**cron-job.org 邮箱渠道配置（必须手动完成）**

1. 登录 cron-job.org 控制台，进入 `Settings → Notification channels`。
2. 添加邮箱渠道并填写接收邮箱，按平台发送的确认邮件/链接完成验证（或确认账户内置邮箱已启用且可收信）。
3. 在控制台发送一封测试通知，确认能收到。
4. 使用新的 `CJO_API_KEY` 与 `GH_PAT` 运行 `python external-trigger/cron-job-org/setup_jobs.py`，把 4 个任务的通知开关更新为 `mode=1` 并回读校验；看到 4 条 `verified ... notification mode=1` 且退出码为 0 才算 API 侧完成。
5. 该 API 无法列出或验证通知渠道，脚本只能在控制台输出提醒；即使 API 回读全部通过，若控制台没有已验证的邮箱渠道，cron-job.org 仍不会发邮件。

**healthchecks.io 配置步骤（可选，建议）**

1. 注册/登录 healthchecks.io（免费 Hobbyist 计划足够），验证账户邮箱，并在 `Integrations` 中启用 Email，确保告警能发出。
2. 创建两个 **Cron** 类型的 Check，时区都选 `Asia/Shanghai`、Grace Time 建议 25–30 分钟（最长仍早于 09:15 / 13:01 开盘；上午 08:15 备用接管时实际 ping 约 08:16–08:18，20 分钟偏紧）：
   - 上午：Cron `0 8 * * 1-5`（对应 08:00 主触发，实际 ping 通常约 08:01–08:03；主触发失败由 08:15 备用接管时约 08:16–08:18；Grace 30 分钟到 08:30 截止，早于 09:15）。
   - 下午：Cron `50 11 * * 1-5`（对应 11:50 主触发，实际 ping 通常约 11:51–11:53；12:00 备用约 12:01–12:03；Grace 30 分钟到 12:20 截止，早于 13:01）。
   - healthchecks.io 的 Cron 检查只接受“计划时间或之后”的 ping：早于计划时间的 ping 不计入本次窗口，所以计划时间不能晚于实际订阅时间（例如不要把上午设为 08:15，否则 08:01 的主触发 ping 会被忽略，并在 08:15 + Grace Time 后误报）。
3. 分别复制两个 Check 的 Ping URL（含 token），在仓库 `Settings → Secrets and variables → Actions` 新建 Repository Secrets：`HEARTBEAT_MORNING_URL`、`HEARTBEAT_AFTERNOON_URL`。URL 属于敏感凭据，不要写进仓库、README、日志或聊天。
4. 验证：不要为了测试在交易时段手动运行 `window=morning/afternoon`（会与自动任务同组并真实监听）。可在下一个交易日自动窗口查看日志出现“运行心跳：已配置/已上报”且 healthchecks 收到 Ping；或先创建一个临时 Check 验证整个配置流程。
5. 未配置 Secrets 时日志显示“运行心跳：未配置（不发送外部心跳）”，不产生 ping。

#### 4.6 免费分钟数提醒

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
python notify_listener.py --failure-alert morning --dry-run   # 只看失败告警长什么样，不需要任何外部配置
python notify_listener.py --minutes 5 --announce
```

Linux/macOS 下 `pip install -r requirements.txt` 与 `python3` 即可；`requirements.txt` 特意保持纯 ASCII，避免 Windows 下 GBK 默认编码读取失败。

`trigger_guard.py --window morning|afternoon [--dry-run]` 主要供 workflow 的 schedule 步骤调用，需要在环境变量中提供 `GITHUB_REPOSITORY` 与 `GITHUB_TOKEN`（`GITHUB_API_URL` 默认 `https://api.github.com`）；查询失败/缺少环境变量时返回 1，配置错误返回 2，发现主触发异常需要发信且发送失败返回 1，正常情况下（健康或告警已发送或演练打印）返回 0。

### 命令行参数

| 参数 | 说明 |
| --- | --- |
| `--window morning` | 仅 A 股交易日运行到北京时间当天 11:35；非交易日或已过截止时间直接退出 0 |
| `--window afternoon` | 仅 A 股交易日运行到北京时间当天 15:05；非交易日或已过截止时间直接退出 0 |
| `--minutes N` | 手动运行 N 分钟后退出，`1 ≤ N ≤ 180` |
| `--test-mail` | 只发送测试邮件并退出（不连接 Redex） |
| `--failure-alert {morning,afternoon,unknown}` | 只发送一封“自动运行失败告警”运维邮件并退出（供 workflow 失败步骤调用，不连接 Redex） |
| `--dry-run` | 演练：不真实发信，把完整邮件打印到日志；监听模式下仍会连接 Redex，但不要求 SMTP 配置；`--failure-alert` 演练不需要 Redis/SMTP 配置 |
| `--announce` | 开始监听时额外发一封“监听已启动”邮件（等价于 `NOTIFY_STARTUP=1` 仅本次） |

`--window`、`--minutes`、`--test-mail`、`--failure-alert` 四选一。退出码：`0` 正常/窗口已过/告警已发送或演练完成，`1` 测试邮件、告警或监听异常，`2` 参数或配置错误，`130` 本地 Ctrl+C。

## 三、信号识别与邮件主题

解析逻辑对齐 `redistrader.py` 的 `process_trade_data` / `write_to_path` 结构：

- **单只信号**：JSON 对象且包含 `strategy` 键。主题示例（`<频道名>` 为消息实际来源频道）：
  - `[开单信号][<频道名>] 买入 600777 · 策略 CA1 · 信号价 5.56`
  - `[开单信号][<频道名>] 卖出 000001 · 策略 CA1`
  - `type == 1 → 买入`，`type == -1 → 卖出`，`type == 0 → 未指定(0)`，其他 → `其他(<值>)`，缺失 → `类型缺失`。
  - 注：原程序对带 `strategy` 的对象实际只在 `type == 1` 时走买入分支，其余值都会进入卖出分支；邮件里会对此加说明，方向标签仅供参考。
- **批量信号**：JSON 数组，或不含 `strategy` 的 JSON 对象（按值遍历，值可以是对象或 JSON 字符串）。没有 `code` 的条目跳过。主题示例：
  - `[开单信号][<频道名>] 批量信号 3 只（买入 2 / 卖出 1）`
  - `type == 1 → 买入`，`type == -1 → 卖出`，`type == 0 → 待处理(0)`，其他 → `其他(<值>)`，缺失 → `类型缺失`；有额外类别时主题会自动追加 `待处理/其他/类型缺失` 计数。
- **未识别消息**：非 JSON 文本、JSON 标量、没有有效 `code` 条目的批量结构等，主题 `[开单信号][<频道名>] 未识别消息`，原样附上原文。
- **忽略**：`xintiao`、`exit`。另有极少数情况下收到未订阅频道的消息会被忽略并计入跳过。
- **频道名处理**：两个频道各自独立成邮，主题里的频道名会去除 CR/LF（防止主题头注入），纯文本/HTML 正文会标明“来源频道”，HTML 中频道名和所有消息字段都会转义。

每封邮件都包含：

- 明确的“仅信号提醒，非成交回报/非委托确认”提示；
- 来源频道名（主题标签、正文与 HTML）；
- 摘要字段（代码、策略、方向、信号价等）；
- 原始消息（格式化 JSON 若有，以及未经格式化的原文）；
- 北京时间接收时间；单只信号若有微秒时间戳 `time`，会额外换算显示。

主要字段参考：单只买入信号常见 `code, strategy, type, num, ratio, close, money, init_money, price, time`；卖出常见 `code, type=-1, amount, close, price, time`。邮件不解读这些字段的交易语义，全部原样列出。

## 四、安全与隐私

1. **不要把 `.env`、密码、授权码、频道名（`REDIS_CHANNEL` / `REDIS_CHANNEL_2`）写进代码或提交到仓库。** 两个频道名都按 Secret 保管；本仓库当前文件不含任何真实凭据，`.env.example` 只有占位符。频道名只会出现在发给收件人的私人邮件中，正常日志只显示“频道1/频道2”和“已配置监听频道数”。
2. 原 `THS_trade_helper.exe` 中硬编码的 Redex 密码、HMAC 密钥等应视为**已泄露**：不要复制进本仓库；如 Redex 服务端允许，建议更换密码。
3. QQ/163 等邮箱请使用单独的 **SMTP 授权码**，不要复用邮箱登录密码或主密码；建议使用专门用于通知的邮箱账号。
4. GitHub Secrets 不会写入仓库，GitHub 也会在日志中掩码 Secret 值；本脚本另外主动避免在正常日志中打印信号内容、两个频道的名称、邮箱和凭据，错误信息中的两个频道名也会脱敏。启动、测试、Redis 告警邮件会在正文列出已配置频道名，方便你核对 Secret 是否生效，但请勿转发到公开渠道。
5. **外部触发凭据**：cron-job.org 的 API key（仅用于通过 API 管理任务，不放进任务请求）与任务请求头中的 GitHub PAT 都是敏感凭据。GitHub PAT 应使用只授权 `xsn0919/agu-thsredis` 仓库的 fine-grained PAT，权限限定 `Actions: Read and write`（dispatch 若返回 403 再补 `Contents: Read`），有效期 30–90 天并定期轮换；不要发到聊天、日志或提交中。任一凭据疑似泄露，应立即在对应平台吊销 / 重置，并重新运行 `setup_jobs.py` 更新 4 个任务。
6. **心跳 URL 与 Webhook 类凭据**：`HEARTBEAT_MORNING_URL` / `HEARTBEAT_AFTERNOON_URL` 中含 healthchecks.io 的 UUID token，能触发/伪造心跳，按 Secret 保管，只在 GitHub Secrets 或本地 `.env` 中配置；正常日志只写“已配置/未配置/已上报/发送失败”，错误信息里 URL、路径 token 与 query 参数值会被 `***` 脱敏。`trigger_guard.py` 使用的 `github.token` 由 Actions 临时注入，不需要也不应手填 PAT。
7. 公开仓库的隐患主要是 `--dry-run` 日志和 Actions 运行记录本身：演练模式会原样打印邮件（包括频道名和信号详情），请自行决定是否在公开仓库使用。正常定时任务日志只有时间段、连接状态、心跳/邮件计数、频道序号、触发检查结果和安全类别；运维告警邮件不含真实频道名、Redis/SMTP 凭据或心跳 URL。
8. 如果 SMTP 发送失败，错误会经过 `***` 脱敏后才写日志；但请仍检查日志链接是否可公开。
9. 本脚本不替代 `THS_trade_helper` 的授权与交易逻辑；它甚至不需要 `SYSTEMID`。

## 五、可靠性设计与已知限制

- **Pub/Sub 不持久化**：断开期间发布的信号会丢失。脚本会尽快重连（首次 1 秒，最长 30 秒），并在连续失败达到阈值时发告警邮件；但这不能保证零漏单。
- **定时流程**：主触发由 cron-job.org 提供（上午 08:00、下午 11:50，提前约 71–75 分钟），每个时段另有 1 个 cron-job.org 备用和 3 条 GitHub schedule 后备；自动触发按窗口使用 `redex-signal-scheduled-morning` / `redex-signal-scheduled-afternoon` 两个并发组，同窗口同一时刻最多一个监听进程，上午 11:35 截止与下午 11:50 启动不重叠。正常触发时完整覆盖全部交易时间（核对表见 4.4）。cron-job.org 是独立于 GitHub 的第三方触发源，但 2026-12-25 实测 GitHub schedule 延迟约 5.6–6.2 小时，若 cron-job.org 主/备均失败，仍可能漏信号。
- Redis 空闲探活与参考实现 `redis_link.py` 一致：空闲 15 秒发送 `PING`，若 5 秒内没有收到 `PONG` 或任何订阅消息则主动重连（依赖固定版本 redis-py 8.2.1 的 `PubSub.ping()` 行为）。
- **发信重试**：首次发送最多连续尝试 3 次；仍失败则进入内存队列，按 30/60/120/300 秒（封顶 300 秒）重试。到达截止时间后，在 25 秒预算内对所有待发邮件再做最后一次 flush；超时未发出的会记录数量并放弃（因为运行环境是临时 Runner，随后退出）。
- **告警**：连续订阅失败 ≥ `REDIS_ALERT_AFTER` 次且距上次告警 ≥30 分钟才会再次发；恢复只写日志，不发恢复邮件。自动触发/Actions 运行层面的失败通知见 4.5 的四层方案；运维告警与信号告警、信号邮件文案严格区分。
- **外部心跳**：仅自动窗口（`--window morning/afternoon`）且非 `--dry-run` 时，在首次收到所有已配置频道的 subscribe ACK 后 GET ping 一次；同一运行内不重复 ping，重连后也不重发；ping 超时 10 秒、失败只记告警日志，不影响监听。手动 `--minutes` 与 `--dry-run` 不上报。
- **单封邮件内容**：不做截断；异常超长的消息可能被 SMTP 服务商拒收，日志会显示脱敏后的原因。
- **只支持原始 UTF-8/文本**：Redis 客户端使用 `decode_responses=True`，非 UTF-8 数据会被替换解码。
- **时区**：所有窗口、日志时间、邮件时间统一按北京时间（UTC+8，无夏令时）；与 Runner 本地时区无关；cron-job.org 任务时区也设为 `Asia/Shanghai`。
- **已验证与未验证**：仓库内 137 项单元测试使用假 Redis/SMTP 验证协议与逻辑（含 `trading_calendar.py` 交易日判定与 `--window` 节假日跳过）（双频道配置与脱敏、按频道独立去重、频道邮件渲染与 HTML 转义/主题注入防护、频道切换错峰发信、双频道订阅/路由/分频道统计/部分 ACK 重连；本轮新增失败告警/触发审计文案与渲染、心跳配置/脱敏/回调/上报、可选 redis 导入与 CLI 演练、`trigger_guard.py` 运行筛选与 API/告警/演练、`setup_jobs.py` 通知字段/完整请求与时间表回读校验/`someFailed` 与重复任务保护/API 故障处理），并额外用真实 redis-py 8.2.1 客户端对本地 RESP2 模拟服务验证过订阅/心跳/重连。
  - 2026-12-26 本轮本地验证（临时目录，不读取真实 `.env`，不连接真实 Redis/SMTP，未在 GitHub Actions 运行）：124 项单元测试通过、ruff 无告警、py_compile 通过；workflow 用 YAML `BaseLoader` 解析通过（7 个步骤、6 条 schedule、`permissions: actions: read`，触发审计与失败告警步骤只注入 SMTP/MAIL 相关 Secrets，不注入 Redis/心跳）；用 `python -S`（不加载 site-packages，模拟 `redis` 未安装）运行 `notify_listener.py --failure-alert {morning,afternoon,unknown} --dry-run` 均退出 0，主题与运维边界文案正确、无 Traceback、无信号邮件话术；缺失 redis 时监听模式明确退出 2；模拟 `trigger_guard.py` 缺少 `GITHUB_TOKEN` 退出 1、触发缺失/不健康告警 `--dry-run` 输出正确且无敏感值；所有输出均未泄露测试用频道名、密码、邮箱、PAT 或心跳 URL。
  - 2026-12-26 远程部署验证（代码 commit `2ff1429` 已推送 `main`）：① 用新版 `setup_jobs.py` 更新 4 个 cron-job.org 任务（jobId 9155993–9155996），4 条均回读 `verified ... notification mode=1`、`enabled=true`、`onFailure/onSuccess/onDisable=true`，退出码 0；REST API 无法查询/验证通知渠道，脚本结束时已打印控制台配置提醒。② 手动触发 `test_mail=true` 运行 `51907159249`（`workflow_dispatch`，`window=none`，head `2ff1429`）成功：Actions 中 118 项单元测试通过（`Ran 118 tests` / `OK`），`Run notifier` 发送测试邮件成功；`Check cron-job.org trigger health` 与 `Send automatic failure alert` 按事件条件跳过；日志扫描未出现真实频道名、Redex 密码、SMTP 授权码、心跳 URL 或 GitHub token。
  - 2026-12-26 最终深入核查（本地，未改 workflow 运行逻辑）：GitHub 仓库仍为 Public、默认分支 `main`、workflow 状态 `active`，Secrets 仍为 12 个且未设置 `HEARTBEAT_MORNING_URL` / `HEARTBEAT_AFTERNOON_URL`；实时 GET 4 个 cron-job.org 任务详情确认 URL、方法、30 秒超时、时区、时间表、下次执行时间、Authorization 头、body 与通知字段匹配预期；复查 actions/toolkit #1034 与 RunsOn 文档确认 `continue-on-error: true` 步骤失败后 `failure()` 仍为 false（guard 自身失败不会误触发失败告警步骤）；复核告警邮件渲染与真实 `.env` 敏感值比对无泄露；增强 `setup_jobs.py` 为完整字段回读校验（URL/方法/超时/`saveResponses`/`redirectSuccess`/`auth.enable`/`schedule`/headers/body），新增 `someFailed=true` 与同名重复任务拒绝写入保护、初始 API 失败明确返回 1（不打印 Traceback），并补测试至 124 项（ruff、py_compile、`git diff --check` 通过）。核查期间 cron-job.org API 返回 429（配额/限流），未能再次拉取完整 `/jobs` 列表复核其余任务 URL，新版 `setup_jobs.py` 也尚未用真实 API 重新执行；4 条历史任务详情已人工核对匹配新校验字段。
  - 2026-12-24 GitHub 托管 Runner 实测：① `test_mail=true` 通过 QQ SMTP 成功发信（run `51577010419`）；② `dry_run=true, minutes=2` 成功连接并订阅真实 Redex 频道，2 分钟收到 11 次心跳、0 错误（run `51577113490`，当时为非交易时段）。
  - 2026-12-25 09:44:07–11:39:07 手动真实监听 115 分钟（run `51703853615`，旧 workflow `d960789`，`--minutes 115`）成功：`已连接 Redex 并订阅频道`，收到心跳 688 次，单信号 / 批量 / 未识别邮件均 0 封，处理错误 0 次；监听期间未出现真实开单信号（09:15–09:44 未覆盖）。该次为旧版单频道代码。
  - 2026-12-25 10:43 cron-job.org 临时任务携带自定义 `Authorization` 头访问 GitHub API：计划 10:43:00、实际 10:43:08，`status=1`、`HTTP 200`，验证后已删除该临时任务。
  - 2026-12-25 11:50 / 12:00 cron-job.org 下午主 / 备任务均 `status=1`、`HTTP 204`：主任务创建 run `51719881504`（`Redex 信号提醒 [afternoon]`，head `8b3c27a`，旧版单频道代码），11:50:23 创建 run、11:50:52 进入 `Run notifier`，实际运行到 15:05 截止，15:05:04 更新为 `success`，验证了下午窗口全程覆盖；备任务创建 run `51721101821`，处于 `pending`、未启动 job，当时同一时刻只有主运行在监听。
  - 2026-12-25 GitHub 上午 schedule 延迟实测：计划 08:05 / 08:25 / 08:50 的三条 run 实际于 13:41:12 / 14:33:04 / 15:03:24 才创建（延迟约 5.6–6.2 小时）。旧版共用并发组下，13:41 的 `51733670060` 取消了排队的下午备用 `51721101821`；14:33 的 `51740304746` 又被 15:03 的 `51744228205` 取代；最后一条 15:05:10 才启动 job，`Run notifier` 因上午窗口已过在 15:05:14 以退出码 0 结束。该实测直接促成了按上午/下午拆分并发组。
  - 2026-12-25 12:06 用 `setup_jobs.py` 对 4 个任务执行了一次幂等更新（PATCH）：返回 4 条 `updated`，任务总数不变，`body` / 请求头 / 时间表 / 通知设置校验通过，下次执行时间仍为 12-28 08:00 / 08:15 / 11:50 / 12:00，任务历史保留。
  - 2026-12-25 下午新版部署验证（commit `cea4d67`，已配置 `REDIS_CHANNEL_2` Secret）：① 手动 `test_mail=true` run `51759475019` 成功，71 项测试通过，真实 SMTP 测试邮件发送成功（邮件正文列出已配置的两个频道）；② 非交易时段手动真实监听 2 分钟 run `51759543906` 成功，71 项测试通过，日志显示“已配置监听频道数：2”“已连接 Redex 并订阅频道（…，共 2 个，频道名不写入日志）”以及“频道1/频道2”分频道统计，并正常输出“监听结束”；两次运行的日志中均未出现真实频道名、Redex 密码或 SMTP 授权码。
  - **尚未验证**：① 真实交易时段收到真实开单信号并完成端到端邮件送达（需要实际信号出现）；② 上午 08:00 / 08:15 两个正式任务的首次自动执行（任务创建时已过 2026-12-25 08:00，首次为 12-28 周一，请求模板与下午任务相同）；③ 双频道 + 按窗口拆并发组尚未在真实交易日的自动触发中运行（已推送并完成手动 2 分钟真实订阅验证，需在 12-28 及之后观察自动触发与两个并发组的行为）；④ 两个频道同时收到真实信号时的真实 SMTP 错峰发送（单元测试已覆盖错峰与独立去重）。首次真实信号触发后建议核对邮件主题/来源频道与原始消息。
  - **本轮新增能力尚未真实验证**：① cron-job.org 控制台邮箱通知渠道是否已添加、确认并启用（REST API 无法查询或管理渠道），账户邮箱是否能正常收信；② cron-job.org 任务失败/恢复/自动停用通知的真实邮件送达（任务级 `mode=1` 与通知开关已通过 API 回读校验）；③ GitHub Actions 自动运行失败时“Send automatic failure alert”步骤在真实失败场景下的发信（本地单元测试与 dry-run 已覆盖，但尚未在真实 Actions 失败运行中触发）；④ `trigger_guard.py` 在真实 schedule 运行中调用 GitHub Actions API 并发送“主触发异常/触发的运行异常”告警邮件；⑤ healthchecks.io 两个 Check 尚未创建、Secrets `HEARTBEAT_MORNING_URL` / `HEARTBEAT_AFTERNOON_URL` 尚未设置，真实心跳上报与未 ping 时的 healthchecks.io 邮件告警尚未验证。首次真实信号触发或首次自动窗口后建议核对邮件主题、来源频道、原始消息及上述告警链路。

## 六、常见问题排查

| 现象 | 排查 |
| --- | --- |
| 测试邮件失败 `535` / 认证失败 | `SMTP_USER` 是否为完整邮箱；`SMTP_PASS` 是否为**授权码**；邮箱是否已开启 SMTP 服务；`SMTP_HOST` 是否正确 |
| 测试邮件失败 `Connection timed out` | Runner 到 SMTP 服务器的网络/端口不可达；尝试 `SMTP_SECURITY=ssl, SMTP_PORT=465` 或 `starttls/587` |
| 测试邮件成功但收不到信号邮件 | 确认当前是否在窗口内、`RUN` 是否为 `dry_run=true`、`REDIS_CHANNEL`/`REDIS_PASSWORD`（以及可选的 `REDIS_CHANNEL_2`）是否正确、频道是否真有新信号；正常日志会显示“已配置监听频道数：N”和“已连接 Redex 并订阅频道（…，共 N 个）”；先发一封测试邮件，正文会列出已配置频道名（仅你的邮箱可见） |
| 只监听了一个频道 / 日志显示“已配置监听频道数：1” | 确认仓库 Secret 已创建 `REDIS_CHANNEL_2`、该值不是空且与 `REDIS_CHANNEL` 不同，并确认新版 workflow/代码已推送；每次运行启动时会重新读取 Secret，修改后下一次运行生效。真实频道名不会出现在日志里，正常只显示“频道1/频道2” |
| 两个频道收到相同消息，收到两封邮件 | 设计如此：邮件按来源频道分开发送，去重键为 `(频道, 原文)`，两个频道互不影响；主题与正文的“来源频道”可区分。如果两封邮件到达间隔约 2 秒，这是 `CHANNEL_STAGGER_SECONDS` 默认错峰 |
| 两封不同频道的邮件间隔较长 | 默认至少间隔 2 秒以错开 SMTP 发信；可通过 `CHANNEL_STAGGER_SECONDS`（0–30 秒，0 关闭）调整。同一频道内连续邮件不额外等待 |
| 日志反复 `Redex 连接异常` | 看脱敏错误：认证失败多为频道名或密码不对；超时多为网络/服务端问题；脚本会按 1→30 秒自动重连，连续失败会发告警邮件（告警正文列出当前已配置频道名，错误字段仍脱敏） |
| 定时任务没有按点跑或延迟很久 | 先查 cron-job.org 对应任务的历史：`HTTP 204` / `status=1` 表示 GitHub 已受理 dispatch，再看仓库 Actions 是否出现 `workflow_dispatch` 运行；若历史为 `401` / `403` 或没有执行，检查 GitHub PAT 是否过期 / 权限不足，更新后运行 `setup_jobs.py`，同时看 GitHub `schedule` 后备是否接管、是否收到“cron-job.org 主触发异常”/“触发的运行异常”或 healthchecks.io 心跳告警。GitHub `schedule` 实测可能延迟数小时，不能依赖；若 4 个 cron-job.org 任务和 6 条 schedule 都未能在窗口内运行，可在 Actions 页面手动 `Run workflow` 并选择 `window=morning` / `afternoon` |
| cron-job.org 历史 `401` / `403` | 任务请求头里的 GitHub PAT 失效或无权限；新建仅授权本仓库的 fine-grained PAT（`Actions: Read and write`，必要时补 `Contents: Read`），设置 `CJO_API_KEY`、`GH_PAT` 后运行 `external-trigger/cron-job-org/setup_jobs.py` 更新 4 个任务 |
| cron-job.org 历史执行时间比计划晚几秒到几十秒 | 免费平台正常抖动（2026-12-25 实测约 8–41 秒）；相对 71–75 分钟提前量可忽略，不影响覆盖开盘 |
| 收不到 cron-job.org 的失败/停用/恢复通知邮件 | 先登录 cron-job.org 控制台 `Settings → Notification channels`，确认邮箱渠道已添加、完成确认且未停用（或内置账户邮箱已启用并能收信），并在控制台发送测试通知；REST API 无法创建/查看/确认渠道。再用新版 `setup_jobs.py` 更新任务并确认回读输出 4 条 `verified ... notification mode=1`、退出码 0。若 GitHub 已返回 `HTTP 204` 但 Actions 后续失败，cron-job.org 不会发失败通知，应依赖 GitHub 自动运行失败告警/触发审计/心跳 |
| 收到 `[开单信号] cron-job.org 主触发异常` 或 `...触发的运行异常` | 这是 GitHub schedule 后备运行前的审计告警：前者表示北京时间当天同窗口没有查到任何 `workflow_dispatch` 运行（检查 cron-job.org 任务历史与下次执行时间、任务是否启用、GitHub PAT、GitHub 是否受理 dispatch）；后者表示有运行但全部为失败/取消/超时等（打开当天同窗口的 Actions 运行日志排查）。告警正文会说明本次 schedule 能否继续接管剩余时段；同窗口最多 3 条 schedule，可能收到 1–3 封重复告警。若首条 schedule 已接管监听，后续排队 schedule 在窗口截止后仍可能再发“截止已过、可能漏信号”的告警，请结合首封时间与 Actions 运行记录判断是否已由后备覆盖。邮件不含真实频道名与信号内容 |
| 收到 `[开单信号] 自动运行失败告警（…）` | 某个自动运行（schedule 或 `window=morning/afternoon`）有步骤失败；打开邮件中的 Actions 运行链接查看失败步骤。该告警只用 SMTP，若 SMTP 本身故障可能收不到，请同时查看 GitHub Actions 页面与 cron-job.org 历史。普通手动 `window=none`/`test_mail` 失败不会发此告警（设计如此） |
| healthchecks.io 显示 down / 收不到心跳告警 | 确认已创建两个 Cron Check 且时区为 `Asia/Shanghai`、计划为 `0 8 * * 1-5` 与 `50 11 * * 1-5`（早于实际 ping 的 ping 不计入，不要把计划时间设在主触发之后）、Grace Time 25–30 分钟；确认 healthchecks 账户邮箱已验证且 Email 集成启用；确认 GitHub Secrets `HEARTBEAT_MORNING_URL`/`HEARTBEAT_AFTERNOON_URL` 已设置且为对应窗口的完整 Ping URL；日志应出现“运行心跳：已配置”，订阅成功后出现“运行心跳已上报”。若日志显示“未配置”或“发送失败”，按日志脱敏原因排查；`--dry-run` 与手动 `--minutes` 不上报 |
| `setup_jobs.py` 返回 `verification FAILED` 或退出码 1 | 写入后 GET `/jobs/<id>` 回读的字段与预期不符（`enabled`、`title`、`folderId`、`notification.*`、`url`、`requestMethod`、`requestTimeout`、`saveResponses`、`redirectSuccess`、`auth.enable`、`schedule.*`、`extendedData.headers.*`、`extendedData.body`）；检查 cron-job.org 控制台该任务的设置是否被账户策略覆盖、请求头是否被截断或 URL/时间表被改动。脚本不会因单个任务回读失败中止，其余任务仍会处理，最后汇总失败任务并返回 1。若退出信息含 `someFailed=true` 或 `duplicate managed jobs`，表示任务列表不完整或存在同名重复任务，脚本会拒绝写入，需在控制台稍后重试或先删除重复任务。注意 API 回读成功不代表控制台邮箱渠道已就绪 |
| 私有仓库跑了几天后不再运行 | 多半是免费 Actions 分钟数用尽；查看 Billing，或改为 Public 仓库/购买分钟数/调整 cron |
| 收到重复旧消息 | Pub/Sub 重连不会重放，但服务端若重复发布同一原文，只在同一频道内的 `DEDUPE_SECONDS` 窗口合并；不同频道独立去重；超过窗口会再次提醒 |
| 方向显示“未指定(0)”/“其他(x)”/“类型缺失” | 这是按原始 `type` 字段的如实标注，请直接查看邮件里的原始 JSON；原程序对非 1 值的分支处理可能与你的预期不同 |

## 七、开发与验证

```bash
# 运行全部单元测试（不需要 Redis/SMTP，本地约 1–2 秒）
python -m unittest discover -s tests -v

# 演练一封测试邮件（不需要任何配置）
python notify_listener.py --test-mail --dry-run

# 演练一封自动运行失败告警（不需要任何配置）
python notify_listener.py --failure-alert morning --dry-run

# 演练监听（需要 REDIS_PASSWORD / REDIS_CHANNEL，可选 REDIS_CHANNEL_2；或使用 .env）
python notify_listener.py --minutes 1 --dry-run --announce

# 真实发测试邮件（需要 SMTP 配置）
python notify_listener.py --test-mail

# 本地演练 cron-job.org 触发审计（需要环境变量 GITHUB_REPOSITORY 与 GITHUB_TOKEN；真实发送还需 SMTP 配置）
python trigger_guard.py --window morning --dry-run
```

测试覆盖（124 项）：配置加载/`.env`/双频道校验与脱敏、心跳 URL 校验与脱敏、单只/批量/未识别解析、主题与 HTML 转义/主题注入防护、频道名渲染、按频道独立去重、频道切换错峰、Redis 告警节流、SMTP SSL/STARTTLS/自动升级、后台重试与退出 flush、信号处理器、Redis 双频道订阅/路由/分频道统计/心跳 PING-PONG/超时重连/坏 ACK/部分 ACK/退订重连、`on_subscribed` 回调与心跳上报、失败告警与触发审计文案（运维边界、HTML 转义、URL 校验、无频道名）、`--failure-alert` 参数与子进程演练（含模拟缺 redis）、`trigger_guard.py` 运行筛选/API/脱敏/演练/失败分支、`setup_jobs.py` 通知字段/完整请求与时间表回读校验/`someFailed` 与重复任务保护/API 错误/缺环境变量、窗口截止与 CLI 参数。
