# cron-job.org 外部触发

本仓库 workflow 启用后的首个交易日（2026-12-25）上午，GitHub 自带的 3 条 `schedule`（北京时间 08:05 / 08:25 / 08:50）全部没有产生运行记录；GitHub `schedule` 在高负载时也可能延迟或跳过。因此使用 cron-job.org 作为**主触发**，仓库内 6 条 GitHub schedule 保留为后备；所有自动触发（cron-job.org 的 `workflow_dispatch(window=morning|afternoon)` 与 6 条 `schedule`）共用 `redex-signal-scheduled` 并发组，不会出现两个监听进程。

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

## 检查与排障

- 任务列表/下次执行时间：cron-job.org 控制台，或 `GET https://api.cron-job.org/jobs`（`Authorization: Bearer <CJO_API_KEY>`）。
- 执行历史：控制台任务详情或 `GET https://api.cron-job.org/jobs/<jobId>/history`；应看到计划时间 08:00/08:15/11:50/12:00 附近 `HTTP 204`。
- 若历史为 `401`/`403`：GitHub PAT 失效或无权限，更新 PAT 后运行 `setup_jobs.py`。
- 若 GitHub Actions 没有新运行：先看 cron-job.org 历史是否成功，再看仓库 Actions 页面与 workflow 状态（必须为 `active`，默认分支含 `window` 输入）。
- cron-job.org 的 API key 与任务请求头中的 GitHub PAT 都属于敏感凭据，不要提交到仓库或发到公开渠道；API key 若疑似泄露，在控制台重新生成。
