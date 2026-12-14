## 项目概述

监控 AI 编码工具（Claude Code、OpenAI Codex、OpenClaw、Hermes Agent）的新版本发布，
将更新日志翻译成中文后推送到 Telegram 公开频道。Python >= 3.14，使用 uv 管理依赖。

```
main.py              单进程多线程并行运行 4 个 checker；支持默认单次模式（任一失败非零退出）
                     与常驻守护模式（--daemon / --interval）；连续失败时发私聊告警
core/
  notify/            telegram.py（双语消息、编辑）、telegraph.py（长文发布）
  translate/         llm.py（翻译与摘要）、policy.py（placeholder 保护与校验）、cache.py；
                     translation_flow_prototype.py 为对比翻译流程的原型脚本，会真实调用 LLM，生产代码不导入
  state/             message_state.py（已发送消息 ID、内容 hash、编辑次数）、failure_alert.py（连续失败告警）
  utils/             clean.py（release body 清洗）、content.py（通知内容裁剪）、github.py（条件请求与内存/磁盘缓存）、
                     http.py（共享连接池）、markdown.py（线程局部懒加载 MarkdownIt）
products/<name>/
  checker.py         定时检查最新版本并推送（生产入口）
  pusher.py          手动批量补推历史版本
  fetcher.py         导出全部版本到 output/（codex、openclaw）
  其他               产品专属的数据源与内容筛选（releases.py、source.py、content.py）
scripts/             deploy.sh（部署）及频道历史审计与修复脚本，见下方说明
docs/                调研记录与历次 review
output/              运行时状态与翻译缓存，不入库
```

## 常用命令

```bash
uv sync                                           # 安装依赖
uv run python -m unittest discover -s tests       # 运行全部测试
uv run python main.py                             # 单次检查所有产品
uv run python main.py --daemon --interval 120     # 常驻守护模式（默认每 120 秒轮询）

uv run python products/<name>/checker.py          # 检查单个产品
uv run python products/<name>/checker.py --force  # 强制推送最新版本，不更新记录
uv run python products/<name>/checker.py --force -V <version>  # 强制推送指定版本（hermes 不支持 -V）

uv run python products/<name>/pusher.py           # 补推未推送的历史版本，默认 3 个
uv run python products/<name>/pusher.py --count 5 / --all
uv run python products/hermes/pusher.py --dry-run --all   # 只检查裁剪结果，不翻译不发送
uv run python products/hermes/pusher.py --tag <tag> / --edit-tag <tag> / --edit-all
```

`codex/pusher.py` 读取 `output/codex_releases.txt`，需先运行 `codex/fetcher.py`。

**`--force` 和 pusher 会真实发送到配置的频道。** 本地 `.env` 若配置了生产 bot，
测试时先清空对应的 `*_BOT_TOKEN`，或只调用翻译函数而不走发送路径。

`scripts/` 下的频道历史工具同样作用于公开频道，产物默认写入 `output/channel-review/`：

- 只读：`audit_channel_history.py`（快照频道与 Telegraph 页面）、`prepare_article_repairs.py`
  （生成修复计划）、`validate_article_repairs.py`、`validate_latest_public.py`。
- 只读但**会真实调用 LLM**：`prepare_translation_repairs.py` 为脚本内硬编码的目标重新翻译和生成摘要，
  走生产的质量门槛，不合格的目标标为 failed、不降级为英文；输出 `translation-repairs.json` 及逐条审阅对照。
  `--only <channel>/<id>` 只处理指定目标。
- **会修改线上内容：** `apply_article_repairs.py` 直接按计划编辑已有 Telegraph 页面（无确认开关）；
  `repair_channel_history.py --apply` 原位编辑 Telegram 消息（不带 `--apply` 时只生成计划）；
  `apply_translation_repairs.py --apply` 按翻译修复计划原位编辑页面和消息（不带 `--apply` 时只检查线上内容
  是否在生成计划后被改动，有改动则拒绝执行）。
  这些脚本都不发送新消息、不删除消息，也不读写 `output/` 下的版本记录和消息状态。
  修复已发布内容时只用它们原位编辑；pusher 和 `--force` 会发送新消息，不能用来修复。

轮换服务器密钥用 `scripts/update_server_env.sh [VAR]`（在本机运行，目标读取自 `.deploy.env`，默认 `LLM_API_KEY`）：
从 stdin 读取新值，`LLM_API_KEY` 先经 OpenRouter `/key` 校验，通过后持锁备份 `.env` 为 `.env.bak-<时间戳>`
并只替换该变量；若守护容器正在运行则自动重建容器使其立即生效，无需重新构建镜像。

## 数据流

checker 流程：获取最新稳定版本 → 与 `output/<name>_latest_version.txt` 比对 →
按产品规则筛选内容并裁剪 → 翻译 → 发送 Telegram（超长则发布 Telegraph）→
**发送成功后**才写入版本记录和消息状态。

| 产品 | 数据源 | 稳定版判定 |
|------|--------|-----------|
| Claude Code | GitHub raw `CHANGELOG.md` | CHANGELOG 中最新的 `## x.y.z`（仅严格高于本地版本时推送，拒绝回退重推） |
| Codex | Releases Atom feed，按版本号降序用 Releases API 校验 | 仅 `rust-vX.Y.Z` 且非 draft/prerelease；校验返回 `tag_name` 一致，确认最高稳定版后短路，更高版本出错则 fail-closed；`Last-Modified` 缓存每 30 分钟强制无条件刷新一次 |
| OpenClaw | Releases API；拆分的 `CHANGELOG/<version>.md` | 已发布、非 prerelease；内容标为 unreleased/beta 时拒绝 |
| Hermes | Releases API（Atom 备用） | 稳定 CalVer tag |

`main.py` 在单进程内用线程池并发运行 4 个 checker，通过共享持久化卷上的 `output/.runner.lock`
保证跨进程单实例互斥，共享进程级 HTTP 连接池（`core/utils/http.py`）和内存+磁盘双层条件缓存，
并通过线程锁 + 文件锁（`_TRACKER_RUN_DIR`）串行调用模型。守护模式下对持续失败的产品按产品指数退避
（上限 30 分钟），避免高频轮询放大 LLM 失败消耗；收到 `SIGTERM`/`SIGINT` 后进入 draining 状态，
不再发起新的 LLM 或 Telegram 外部发送，仅等待已发出的请求写完回执后安全退出。
长文摘要与 Telegraph 发布并行，完成后才发 Telegram。
GitHub 响应缓存位于 `output/github_cache/`（守护模式下常驻内存并通过 `stat` 校验外部变更）。
304 只复用对应请求的响应正文，仍须独立校验每个版本及拆分日志，并检查待重试的通知。请求失败不能使用过期响应。
手动单跑 checker 不使用此缓存。发送成功后先写消息回执，再写版本记录；
若版本记录写入失败，下一轮遇到同一版本的有效回执时只恢复版本记录。
已存在的版本状态文件不可读或为空时 fail-closed，拒绝按首次运行覆盖基线。

已发送版本若 release notes 后续变化，checker 会原位编辑已有消息，每个版本最多编辑
`MAX_EDITS_PER_VERSION` 次（`core/state/message_state.py`，当前为 1）。

## 不变量与约定

修改相关代码时必须保持：

- **状态只在成功后推进。** 翻译失败、Telegraph 发布失败或 Telegram 发送失败时，不写版本记录，
  由下一轮 cron 重试。回退或误写状态会导致公开频道重复推送。
- **翻译和发送使用同一份原文。** 先按产品规则筛选，再用 `limit_notification_content` 裁剪到
  8,000 字符以内（Claude Code、Codex、OpenClaw 按 Markdown 块边界裁剪并附原文链接；
  Hermes 使用自己的 Highlights 裁剪）。
- **翻译质量门槛不放松。** 译文需通过 placeholder 校验和中文占比检查；不合格时宁可不发送，
  也不推送英文或残缺译文。
- **LLM 调用次数有上限。** 翻译最多 3 次调用（首次 + 一次完整重试 + 一次定向修复）；
  长通知摘要最多 2 次。openai SDK 的自动重试保持关闭（`max_retries=0`），不要增加重试层。
- **摘要不是发布前提。** 两次都失败时照常发布 Telegraph，发送标明
  "Summary unavailable / 暂无摘要"并附完整日志链接的降级通知。降级通知不会自动补摘要；
  需要补时原位编辑已有消息，不要重新推送。
- **重量级依赖延迟导入。** 不要在模块顶层导入 `openai`、`markdown_it`、`core.translate` 或 `core.notify`；
  无新版本的检查轮次不应加载它们。生产机器较慢，顶层导入会显著拖慢冷启动。
- **`output/` 不入库**，包括版本记录、推送状态和翻译缓存。
- 测试使用 `unittest`，LLM 调用通过 `patch("core.translate.llm.completion")` mock。

## 配置

所有环境变量及示例值见 `.env.example`。首次运行（无版本记录）只写入当前版本，不推送。

| 变量 | 用途 | 未配置时 |
|------|------|---------|
| `<PRODUCT>_BOT_TOKEN` / `<PRODUCT>_CHAT_ID` | 各产品的 Telegram bot 与频道（`CLAUDE_CODE`、`CODEX`、`OPENCLAW`、`HERMES`） | Hermes 跳过翻译和通知；其他产品发现新版本时发送失败、不推进状态、checker 非零退出 |
| `LLM_API_KEY` / `LLM_MODEL` | 翻译模型。`LLM_MODEL` 沿用 `openrouter/<vendor>/<model>` 写法，发送时去掉 `openrouter/` 前缀 | 视为翻译失败：不推送英文原文、不推进状态、checker 非零退出 |
| `LLM_BASE_URL` | OpenAI 兼容端点，默认 OpenRouter | — |
| `LLM_PROVIDER_ONLY` | 固定 OpenRouter provider（逗号分隔），降低翻译质量方差 | 不限制路由 |
| `LLM_REASONING_EFFORT` | 默认 `none`；强制思考的模型（如 GLM）需设为 `minimal` | — |
| `LLM_TIMEOUT` | 单次 LLM 请求超时秒数，默认 300 | — |
| `TELEGRAPH_ACCESS_TOKEN` | 超过 Telegram 4,096 字符时发布长文 | 超长消息发送失败 |
| `TELEGRAPH_AUTHOR_NAME` / `TELEGRAPH_AUTHOR_URL` | Telegraph 文章署名 | 使用默认署名 |
| `GH_TOKEN` | GitHub API 认证（Codex、OpenClaw、Hermes），速率上限 60 → 5,000 次/小时 | 匿名访问，易被限流 |
| `ALERT_BOT_TOKEN` / `ALERT_CHAT_ID` | 失败告警的 bot 与**私聊** chat ID，不能填公开频道 | 只记录连续失败次数，不发送 |
| `TRACKER_CHECK_INTERVAL` | 守护模式（`--daemon`）轮询间隔秒数，默认 `120`（最小 `15`） | 默认 120 秒 |

`main.py` 每轮结束后调用 `core/state/failure_alert.py`：同一工具连续失败 `ALERT_THRESHOLD`（3）次
才告警一次，恢复成功后发一条恢复通知；计数保存在 `output/failure_alert_state.json`。
单次失败多为 GitHub 超时，下一轮会自愈，所以不逐次告警。容器根本没能启动的情况不在覆盖范围内。
新增环境变量时要同时加进 `docker-compose.yml` 的 `environment`，否则容器内读不到。

`LLM_PROVIDER_ONLY` 和 reasoning 参数是 OpenRouter 扩展，换用其他端点时需按对方文档调整。
不要使用 `GITHUB_TOKEN` 作为变量名（GitHub Actions 保留变量）。

公开频道：[Claude Code](https://t.me/claude_code_push)、[OpenAI Codex](https://t.me/codex_push)、
[OpenClaw](https://t.me/openclaw_push)；Hermes Agent 暂未配置频道。

## 生产环境与部署

- 生产主机、路径、日志位置等环境细节记录在 `AGENTS.local.md`（不入库）。若该文件存在，
  执行部署或排查生产问题前先阅读它。生产环境细节只写入该文件，不要写进本文件、docs 或提交信息。
- 生产以 Docker 常驻守护容器运行：`docker compose up -d`（`command: python -u main.py --daemon`，
  `restart: unless-stopped`，配合 `output/.heartbeat` 健康检查与 `json-file` 日志轮转）；
  状态通过 `./output:/app/output` 持久化，配置来自服务器上的 `.env`。
  若从旧的宿主机 cron 迁移，启用守护容器后需停用原 cron 任务避免重复执行。
- 部署使用 `scripts/deploy.sh`：运行测试 → rsync 同步代码 → 重建镜像并验证导入 → 重建并启动守护容器 →
  清理旧镜像，构建缓存保留最近使用的 3GB。
- 基础镜像 `python` 与 `uv` 固定到具体版本；升级时修改 `Dockerfile` 并重新部署。
  目标读取自 `.deploy.env`（不入库，参考 `.deploy.env.example`）。可先用 `--dry-run` 核对同步列表，
  `--skip-tests` 跳过测试。宿主机侧 `flock`（`DEPLOY_LOCK`，最多等待 900 秒）串行化部署与密钥轮换；
  守护容器自身通过 `SIGTERM` draining（`stop_grace_period: 60s`）与 `output/.runner.lock` 防止重建期间重复推送。
- `deploy.sh` 同步的是当前工作区，包括未提交的改动。只想部署已提交的代码时，先用 `git archive HEAD`
  导出到临时目录、复制 `.deploy.env` 后在那里运行；不要用 `git worktree`，它的 `.git` 是文件，
  不受 `--exclude=/.git/` 排除，会被同步到服务器。
- 服务器目录不是 git 仓库，不要在服务器上直接修改代码。部署必须保留服务器的 `.env` 和 `output/`。
- 本地修改不等于生产已部署。

## GitHub Actions

`.github/workflows/version-check.yml` 已在 GitHub 上手动停用，生产只依赖服务器 cron。
该 workflow 会把 `output/` 变更提交回仓库，与"`output/` 不入库"冲突；重新启用前需先改造状态持久化方式。
