# cron-job.org 外部触发

本仓库 workflow 启用后的首个交易日（2026-12-25），GitHub 自带的 3 条上午 `schedule`（北京时间 08:05 / 08:25 / 08:50）实际延迟约 5.6–6.2 小时，分别到 13:41:12 / 14:33:04 / 15:03:24 才创建运行；其中 13:41 的延迟上午 schedule 在旧版共用并发组下还取消了 12:00 已排队的下午备用 run。因此使用 cron-job.org 作为**主触发**，仓库内 6 条 GitHub schedule 仅保留为后备；自动触发按窗口拆分为 `redex-signal-scheduled-morning`（上午 `window=morning` 与上午 schedule）和 `redex-signal-scheduled-afternoon`（下午 `window=afternoon` 与下午 schedule）两个并发组，同窗口不会出现两个监听进程，延迟的上午事件也不会挤掉下午备用。

失败告警采用四层组合：① cron-job.org 任务级失败/恢复/自动停用通知（需在控制台配置并确认邮箱渠道）；② GitHub Actions 自动运行失败时的 SMTP 失败告警；③ GitHub schedule 后备运行前的 `trigger_guard.py` 主触发审计告警；④ 可选 healthchecks.io 外部心跳。②③④ 与整体边界详见主 [README 的 4.5 节](../../README.md#45-失败告警与外部心跳四层)；本文件重点说明 cron-job.org 侧的任务通知配置与校验。

## 任务清单

cron-job.org 账户下文件夹 `Redex 开单信号提醒`，时区 `Asia/Shanghai`、周一至周五：

| 任务标题 | 北京时间 | `window` 输入 | 作用 |
| --- | --- | --- | --- |
| Redex 上午主触发 08:00 | 08:00 | `morning` | 提前 75 分钟启动，11:35 自动截止 |
| Redex 上午备用 08:15 | 08:15 | `morning` | 主触发失败时接管；主触发正常时在并发组排队，窗口过后立即退出 |
| Redex 下午主触发 11:50 | 11:50 | `afternoon` | 提前 71 分钟启动，15:05 自动截止 |
| Redex 下午备用 12:00 | 12:00 | `afternoon` | 主触发失败时接管；主触发正常时排队后立即退出 |

每个任务都是：

- `POST https://api.github.com/repos/xsn0919/agu-thsredis/actions/workflows/signal-notifier.yml/dispatches`
- 请求体：`{"ref":"main","inputs":{"window":"morning|afternoon"}}`
- 请求头：`Authorization: Bearer <GitHub PAT>`、`Accept: application/vnd.github+json`、`X-GitHub-Api-Version: 2022-11-28`、`Content-Type: application/json`
- 成功时 GitHub 返回 `204 No Content`；cron-job.org 历史记录应显示 `HTTP 204`、`status=1`。
- 任务级通知开启 `onFailure`（连续 1 次失败即通知）、`onSuccess`（仅在故障后恢复成功时通知，不是每次成功都发）、`onDisable`（任务被自动停用）和 `mode=1`（发送到所有通知渠道）；`onSslCertExpiry=false`。

## 任务通知与失败告警（cron-job.org 侧）

### 必须手动配置：邮箱通知渠道

cron-job.org REST API 只能设置任务级通知开关（`JobNotificationSettings`），**不能创建、列出或确认通知渠道**。要让 cron-job.org 自己的失败/恢复/停用通知通过邮箱送达，必须手动完成：

1. 登录 [cron-job.org 控制台](https://console.cron-job.org)，进入 `Settings → Notification channels`。
2. 添加邮箱渠道并填写接收邮箱，按 cron-job.org 发送的确认邮件/链接完成验证（或确认账户内置邮箱渠道已启用且能收信；API 中内置账户邮箱 id 为 `0`）。
3. 在控制台发送一封测试通知，确认实际能收到。
4. 用新版 `setup_jobs.py` 更新 4 个任务，确认每个任务回读输出 `verified ... notification mode=1`，脚本以退出码 0 结束。
5. 在控制台或 `GET /jobs/<jobId>` 再次确认 `notification` 字段保持上述设置。即使 API 回读全部通过，若控制台没有已验证/可用的邮箱渠道，或账户邮箱被停用，cron-job.org 也不会发出邮件。

### 四层告警中本平台负责的范围与边界

| 层 | 发送方 | 说明 |
| --- | --- | --- |
| ① cron-job.org 任务通知 | cron-job.org | 任务请求失败/超时（`onFailure`，`onFailureCount=1`）、任务被自动停用（`onDisable`）、故障后恢复（`onSuccess`）时通知所有渠道；邮件主题与模板由 cron-job.org 生成。**注意：**如果 GitHub 已返回 `204 No Content` 但随后的 Actions 运行失败，cron-job.org 仍认为本次请求成功，不会发失败通知。 |
| ② 自动运行失败告警 | `notify_listener.py --failure-alert`（workflow 的 `Send automatic failure alert` 步骤） | `schedule` 或 `window=morning/afternoon` 的自动运行任一步骤失败时，用现有 SMTP 发 `[开单信号] 自动运行失败告警（上午窗口/下午窗口/自动窗口，时段未识别）`；只注入 SMTP/MAIL Secrets；redis 为可选导入，依赖安装失败时仍能发信。手动 `window=none`/`test_mail` 不发。 |
| ③ GitHub schedule 后备前触发审计 | `trigger_guard.py`（workflow 的 `Check cron-job.org trigger health` 步骤） | 仅在 `schedule` 事件运行，使用 `github.token`（workflow `permissions: actions: read`）查询北京时间当天同窗口的 `workflow_dispatch` 运行：没有任何运行 → `[开单信号] cron-job.org 主触发异常（上午窗口/下午窗口）`；只有非成功/排队/进行中的不健康运行 → `[开单信号] cron-job.org 触发的运行异常（…）`。查询/发信失败只写脱敏日志并返回非零，步骤 `continue-on-error: true`，不会阻断备用监听，也不会误触发第 ② 层。边界：只有 GitHub schedule 实际运行才会审计；同窗口最多 3 条 schedule，主触发缺失时可能收到 1–3 封重复告警；若首条 schedule 已接管监听，窗口截止后排队启动的后续 schedule 仍可能因查不到 `workflow_dispatch` 再发一封“截止已过、可能漏信号”的告警（实际已由前一条 schedule 覆盖），需结合首封告警与 Actions 运行记录判断；`204` 后 Actions 失败会在该层被发现（若 schedule 运行）。 |
| ④ healthchecks.io 外部心跳（可选，建议） | healthchecks.io | 自动窗口首次完整订阅 Redex 后 GET ping 对应 `HEARTBEAT_MORNING_URL` / `HEARTBEAT_AFTERNOON_URL`；未在计划时间 + Grace Time 内收到 ping 时由 healthchecks.io 发邮件。可覆盖 cron-job.org 完全未触发、workflow 未启动、Runner 排队超时等 ①③ 覆盖不到的情况。配置步骤见主 README 4.5。 |

②③ 的告警邮件与信号邮件文案严格区分（不声称收到原始开单信号，不含真实频道名）；SMTP 故障时 ②③ 也可能发不出去，此时应查看 GitHub Actions/cron-job.org 控制台，或依赖第 ①④ 层。

## 交易时段覆盖核对（北京时间）

| 交易时段 | 信号时间 | 自动监听安排 | 覆盖结论 |
| --- | --- | --- | --- |
| 上午 | 09:15–11:30 | 上午主 08:00 启动（提前 75 分钟），运行到 11:35 截止；上午备 08:15 在主失败时接管 | 覆盖整个上午，含 5 分钟余量 |
| 午间休市 | 11:30–13:01 | 上午 11:35 截止、下午 11:50 启动，中间空档 15 分钟 | 处于午间休市，不构成交易时段空档 |
| 下午 | 13:01–15:00 | 下午主 11:50 启动（提前 71 分钟），运行到 15:05 截止；下午备 12:00 在主失败时接管 | 覆盖整个下午，含 5 分钟余量 |

结论：cron-job.org 4 个任务正常执行时，完整覆盖全部交易时间（09:15–11:30、13:01–15:00）。风险在触发源而非时间表：若 4 个任务全部失败（例如 GitHub PAT 过期，或 GitHub Actions 故障），GitHub schedule 实测可能延迟数小时，不能可靠兜底。建议保持 cron-job.org 失败通知开启并确认控制台邮箱渠道可用，按主 README 4.5 配好第 ②③④ 层告警，并定期检查 PAT 有效期。告警只能让失败“尽量被邮箱告知”，不能把失败变成成功，也不能完全消除漏信号风险。

## 创建或更新任务（如轮换 GitHub PAT）

`setup_jobs.py` 只依赖 Python 标准库，按标题幂等创建/更新上述 4 个任务，不打印 API key、GitHub PAT 或请求头内容：

```powershell
$env:CJO_API_KEY = '<cron-job.org Settings → API key>'
$env:GH_PAT = '<GitHub fine-grained PAT>'
python setup_jobs.py
```

脚本行为与退出码：

- 缺少 `CJO_API_KEY` 或 `GH_PAT`：打印缺少的环境变量名，退出码 `2`，不调用 API。
- 查找/创建文件夹 `Redex 开单信号提醒`；读取 `GET /jobs` 后若返回 `someFailed=true`（列表可能不完整）或发现 4 个管理标题中有同名重复任务，脚本会拒绝写入并返回 `1`，避免误建/误改重复任务。
- 按标题 PATCH 更新已有任务或 PUT 创建新任务；每次写入后 `GET /jobs/<jobId>` 回读，校验 `enabled=true`、标题、`folderId`、`notification` 全部字段（`onFailure/onFailureCount/onSuccess/onDisable/onSslCertExpiry/mode=1`），以及 `url`、`requestMethod=1`、`requestTimeout=30`、`saveResponses=true`、`redirectSuccess=false`、`auth.enable=false`、`schedule`（时区/小时/分钟/星期/月/日/过期时间）、`extendedData.headers`（按头名大小写不敏感比较，Authorization 不匹配时只报字段名不打印值）和 `extendedData.body`（JSON 语义等于 `ref=main` + 对应 `window`）。
- 任一任务回读不符或回读失败：打印 `verification FAILED jobId=...`，继续处理其余任务，最后汇总并返回 `1`；全部通过打印 4 条 `verified ... notification mode=1 ... request+schedule match` 并返回 `0`。
- 不论是否全部通过，结束前都会打印英文提醒：REST API 无法创建/列出/验证通知渠道，需要到控制台 `Settings → Notification channels` 添加并确认邮箱渠道并发送测试通知。
- 创建请求限速保守按 1.2 秒间隔等待，更新按 0.5 秒间隔等待；脚本不会打印密钥。

GitHub PAT 建议使用 **fine-grained PAT**，只授权 `xsn0919/agu-thsredis` 仓库：

- `Actions: Read and write`（查询/触发 workflow 必需）
- 若 dispatch 返回 403，再补 `Contents: Read`（不要给写权限）
- 设置 30–90 天有效期，到期前轮换并重新运行本脚本

## 验证记录（2026-12-25 实测 + 2026-12-26 本地与远程部署验证）

- 10:43 临时任务（GET workflow 元数据，验证后已删除）：携带自定义 `Authorization` 头访问 GitHub 成功，计划 10:43:00、实际 10:43:08，`status=1`、`HTTP 200`。
- 11:50 下午主触发 `9155995`：计划 11:50:00、实际 11:50:21（`jitter=21789 ms`），`status=1`、`HTTP 204`；GitHub 于 11:50:23 创建 run `51719881504`（`workflow_dispatch`，`head=8b3c27a`，标题 `Redex 信号提醒 [afternoon]`，旧版单频道代码），11:50:52 进入 `Run notifier`，实际监听至 15:05 截止，15:05:04 更新为 `success`，验证下午窗口全程覆盖。
- 12:00 下午备用 `9155996`：计划 12:00:00、实际 12:00:40（`jitter=40497 ms`），`status=1`、`HTTP 204`；GitHub 于 12:00:41 创建 run `51721101821`，状态 `pending`（未分配 Runner / 未启动 job），同一时刻只有 `51719881504` 一个监听进程。
- 延迟的 GitHub 上午 schedule 实测：计划 08:05 / 08:25 / 08:50 的三条 run 实际于 13:41:12 / 14:33:04 / 15:03:24 才创建（延迟约 5.6–6.2 小时）。旧版共用并发组下，13:41 的 `51733670060` 取消了排队的下午备用 `51721101821`；14:33 的 `51740304746` 又被 15:03 的 `51744228205` 取代；最后一条于 15:05:10 才启动 job，`Run notifier` 因上午窗口已过在 15:05:14 以退出码 0 结束。主运行 `51719881504` 未受影响。新版 workflow 已按上午/下午拆分并发组，避免再次挤掉下午备用，但尚未经过真实交易日自动运行验证。
- 12:06 运行 `setup_jobs.py` 幂等更新 4 个任务：4 条 `updated`，任务总数仍为 19（含账户原有 15 个禁用任务），下次执行时间保持 12-28 08:00 / 08:15 / 11:50 / 12:00，任务历史保留。
- 上午 08:00 / 08:15 任务创建时（10:41）已过当天计划时间，首次自动执行是 2026-12-28（周一）；它们与已验证的下午任务使用同一套请求模板与认证头。
- 新版部署后验证（2026-12-25 下午，commit `cea4d67`）：手动 `test_mail` run `51759475019` 成功；非交易时段手动 2 分钟真实监听 run `51759543906` 成功，71 项测试通过，订阅 2 个频道并正常结束，日志只显示“频道1/频道2”，未出现真实频道名。
- 2026-12-26 本地验证（未调用真实 cron-job.org API，未在 GitHub Actions 运行）：124 项单元测试全部通过，其中 `tests/test_cron_setup.py` 用模拟 API 验证了 `setup_jobs.py` 的 `mode=1` 通知负载、4 任务请求体、更新/创建流程、写入后回读校验（含 URL/方法/超时/时间表/请求体/请求头与 Authorization 不泄露 PAT）、`someFailed=true` 与同名重复任务拒绝写入、回读失败汇总返回 1、缺环境变量返回 2、`api()` 错误与输出不含密钥；`trigger_guard.py` 与失败告警相关逻辑也由 `tests/test_trigger_guard.py`、`tests/test_core.py`、`tests/test_listener.py` 覆盖；workflow YAML 解析确认触发审计与失败告警步骤存在且只注入 SMTP/MAIL Secrets。
- 2026-12-26 远程部署（代码 commit `2ff1429` 已推送 `main`）：用新版 `setup_jobs.py` 更新 4 个任务，jobId `9155993` / `9155994` / `9155995` / `9155996` 均输出 `updated` 并通过回读校验（`enabled=true`、`notification mode=1`、`onFailure/onSuccess/onDisable=true`），退出码 0；脚本结束时打印了 REST API 无法验证通知渠道的控制台配置提醒。手动 `test_mail=true` 运行 `51907159249`（`workflow_dispatch`，`window=none`，head `2ff1429`）成功，Actions 中 118 项测试通过且测试邮件发送成功。
- 2026-12-26 最终深入核查：实时 GET 4 个任务详情核实 URL、请求方法、30 秒超时、时区、时间表、`nextExecution`（均为 12-28 计划时间）、Authorization 头、body 与通知字段匹配预期；复查 REST API 文档确认 `onSuccess` 仅故障后恢复时通知、`mode=1` 为全部通知渠道。核查期间 API 返回 429（配额/限流），未能完成对账户其余 28 个任务 URL 的再次列表复核；新版 `setup_jobs.py` 完整字段回读、`someFailed` 与同名重复任务保护已由 124 项单元测试覆盖，但尚未用真实 API 重新执行。
- **尚未验证**：上午 08:00 / 08:15 的首次真实自动执行；新版双频道订阅与按窗口拆分并发组后的首个交易日自动运行；两个频道同时收到真实信号时的真实 SMTP 错峰发送；cron-job.org 控制台邮箱渠道是否已添加并确认、账户邮箱是否可收信；cron-job.org 任务失败/恢复/自动停用通知的真实邮件送达（任务级 `mode=1` 与通知开关已通过 API 回读校验）；GitHub 失败告警步骤与 `trigger_guard.py` 在真实 Actions 失败/schedule 场景中的运行；healthchecks.io 心跳 Check 与 Secrets 尚未配置。以上需在控制台确认邮箱渠道、按需配置心跳后，由下一个交易日或受控失败场景验证。

## 检查与排障

- 任务列表/下次执行时间：cron-job.org 控制台，或 `GET https://api.cron-job.org/jobs`（`Authorization: Bearer <CJO_API_KEY>`）。
- 执行历史：控制台任务详情或 `GET https://api.cron-job.org/jobs/<jobId>/history`；应看到计划时间 08:00/08:15/11:50/12:00 附近 `HTTP 204`。
- 任务通知设置：`GET https://api.cron-job.org/jobs/<jobId>`，检查 `jobDetails.notification` 中 `onFailure=true`、`onFailureCount=1`、`onSuccess=true`、`onDisable=true`、`onSslCertExpiry=false`、`mode=1`；不匹配时运行新版 `setup_jobs.py` 并查看 `verification FAILED` 提示。
- 通知渠道：控制台 `Settings → Notification channels` 中确认邮箱渠道存在、已验证且未停用（内置账户邮箱同样需确认可收信），并发送测试通知；REST API 不提供渠道列表/验证接口。
- 若历史为 `401`/`403`：GitHub PAT 失效或无权限，更新 PAT 后运行 `setup_jobs.py`。
- 若历史成功（`HTTP 204`）但未收到信号/运行失败告警：cron-job.org 不会把后续 Actions 失败当作任务失败；查看仓库 Actions 运行结论，以及是否收到 `自动运行失败告警`（失败步骤）、`cron-job.org 主触发异常`/`触发的运行异常`（schedule 审计）或 healthchecks.io 心跳告警。若 schedule 本身被延迟/跳过，需靠 healthchecks.io。
- 若 GitHub Actions 没有新运行：先看 cron-job.org 历史是否成功，再看仓库 Actions 页面与 workflow 状态（必须为 `active`，默认分支含 `window` 输入）。
- 若 `setup_jobs.py` 无 `verification FAILED` 但实际收不到 cron-job.org 告警邮件：按上文检查控制台邮箱渠道与账户邮箱设置，并检查垃圾邮件目录；脚本无法通过 API 验证渠道。
- cron-job.org 的 API key 与任务请求头中的 GitHub PAT 都属于敏感凭据，不要提交到仓库或发到公开渠道；API key 若疑似泄露，在控制台重新生成；PAT 若疑似泄露，先在 GitHub 吊销再重新生成并运行 `setup_jobs.py`。
