# cron-job.org 外部触发

本仓库 workflow 启用后的首个交易日（2026-12-25），GitHub 自带的 3 条上午 `schedule`（北京时间 08:05 / 08:25 / 08:50）实际延迟约 5.6–6.2 小时，分别到 13:41:12 / 14:33:04 / 15:03:24 才创建运行；其中 13:41 的延迟上午 schedule 在旧版共用并发组下还取消了 12:00 已排队的下午备用 run。因此使用 cron-job.org 作为**主触发**，仓库内 6 条 GitHub schedule 仅保留为后备；自动触发按窗口拆分为 `redex-signal-scheduled-morning`（上午 `window=morning` 与上午 schedule）和 `redex-signal-scheduled-afternoon`（下午 `window=afternoon` 与下午 schedule）两个并发组，同窗口不会出现两个监听进程，延迟的上午事件也不会挤掉下午备用。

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
- 任务开启了失败/恢复/自动停用通知（发送到 cron-job.org 账户通知渠道）。

## 交易时段覆盖核对（北京时间）

| 交易时段 | 信号时间 | 自动监听安排 | 覆盖结论 |
| --- | --- | --- | --- |
| 上午 | 09:15–11:30 | 上午主 08:00 启动（提前 75 分钟），运行到 11:35 截止；上午备 08:15 在主失败时接管 | 覆盖整个上午，含 5 分钟余量 |
| 午间休市 | 11:30–13:01 | 上午 11:35 截止、下午 11:50 启动，中间空档 15 分钟 | 处于午间休市，不构成交易时段空档 |
| 下午 | 13:01–15:00 | 下午主 11:50 启动（提前 71 分钟），运行到 15:05 截止；下午备 12:00 在主失败时接管 | 覆盖整个下午，含 5 分钟余量 |

结论：cron-job.org 4 个任务正常执行时，完整覆盖全部交易时间（09:15–11:30、13:01–15:00）。风险在触发源而非时间表：若 4 个任务全部失败（例如 GitHub PAT 过期，或 GitHub Actions 故障），GitHub schedule 实测可能延迟数小时，不能可靠兜底。建议保持 cron-job.org 失败通知开启，并定期检查 PAT 有效期。

## 创建或更新任务（如轮换 GitHub PAT）

`setup_jobs.py` 只依赖 Python 标准库，按标题幂等创建/更新上述 4 个任务，不打印任何密钥：

```powershell
$env:CJO_API_KEY = '<cron-job.org Settings → API key>'
$env:GH_PAT = '<GitHub fine-grained PAT>'
python setup_jobs.py
```

GitHub PAT 建议使用 **fine-grained PAT**，只授权 `xsn0919/agu-thsredis` 仓库：

- `Actions: Read and write`（查询/触发 workflow 必需）
- 若 dispatch 返回 403，再补 `Contents: Read`（不要给写权限）
- 设置 30–90 天有效期，到期前轮换并重新运行本脚本

## 验证记录（2026-12-25，北京时间）

- 10:43 临时任务（GET workflow 元数据，验证后已删除）：携带自定义 `Authorization` 头访问 GitHub 成功，计划 10:43:00、实际 10:43:08，`status=1`、`HTTP 200`。
- 11:50 下午主触发 `9155995`：计划 11:50:00、实际 11:50:21（`jitter=21789 ms`），`status=1`、`HTTP 204`；GitHub 于 11:50:23 创建 run `51719881504`（`workflow_dispatch`，`head=8b3c27a`，标题 `Redex 信号提醒 [afternoon]`，旧版单频道代码），11:50:52 进入 `Run notifier`，实际监听至 15:05 截止，15:05:04 更新为 `success`，验证下午窗口全程覆盖。
- 12:00 下午备用 `9155996`：计划 12:00:00、实际 12:00:40（`jitter=40497 ms`），`status=1`、`HTTP 204`；GitHub 于 12:00:41 创建 run `51721101821`，状态 `pending`（未分配 Runner / 未启动 job），同一时刻只有 `51719881504` 一个监听进程。
- 延迟的 GitHub 上午 schedule 实测：计划 08:05 / 08:25 / 08:50 的三条 run 实际于 13:41:12 / 14:33:04 / 15:03:24 才创建（延迟约 5.6–6.2 小时）。旧版共用并发组下，13:41 的 `51733670060` 取消了排队的下午备用 `51721101821`；14:33 的 `51740304746` 又被 15:03 的 `51744228205` 取代；最后一条于 15:05:10 才启动 job，`Run notifier` 因上午窗口已过在 15:05:14 以退出码 0 结束。主运行 `51719881504` 未受影响。新版 workflow 已按上午/下午拆分并发组，避免再次挤掉下午备用，但尚未经过真实交易日自动运行验证。
- 12:06 运行 `setup_jobs.py` 幂等更新 4 个任务：4 条 `updated`，任务总数仍为 19（含账户原有 15 个禁用任务），下次执行时间保持 12-28 08:00 / 08:15 / 11:50 / 12:00，任务历史保留。
- 上午 08:00 / 08:15 任务创建时（10:41）已过当天计划时间，首次自动执行是 2026-12-28（周一）；它们与已验证的下午任务使用同一套请求模板与认证头。
- 新版部署后验证（2026-12-25 下午，commit `cea4d67`）：手动 `test_mail` run `51759475019` 成功；非交易时段手动 2 分钟真实监听 run `51759543906` 成功，71 项测试通过，订阅 2 个频道并正常结束，日志只显示“频道1/频道2”，未出现真实频道名。
- **尚未验证**：上午 08:00 / 08:15 的首次真实自动执行；新版双频道订阅与按窗口拆分并发组后的首个交易日自动运行；两个频道同时收到真实信号时的真实 SMTP 错峰发送。

## 检查与排障

- 任务列表/下次执行时间：cron-job.org 控制台，或 `GET https://api.cron-job.org/jobs`（`Authorization: Bearer <CJO_API_KEY>`）。
- 执行历史：控制台任务详情或 `GET https://api.cron-job.org/jobs/<jobId>/history`；应看到计划时间 08:00/08:15/11:50/12:00 附近 `HTTP 204`。
- 若历史为 `401`/`403`：GitHub PAT 失效或无权限，更新 PAT 后运行 `setup_jobs.py`。
- 若 GitHub Actions 没有新运行：先看 cron-job.org 历史是否成功，再看仓库 Actions 页面与 workflow 状态（必须为 `active`，默认分支含 `window` 输入）。
- cron-job.org 的 API key 与任务请求头中的 GitHub PAT 都属于敏感凭据，不要提交到仓库或发到公开渠道；API key 若疑似泄露，在控制台重新生成。
