# Agent OS

[需求文档](docs/Agent-OS-PRD.md) 中的 M3 自适应调研开发版。FastAPI 提供控制台和 API，独立 Worker 执行合成样本与公开调研两种流程。公开调研默认使用本地匹配和摘录。可保存草稿或经审批写入本地模拟收件箱。工作台支持离线回放和按需启用在线推理。默认是仅本机可用的单用户模式（AUTH_REQUIRED=0）；启用 AUTH_REQUIRED=1 后使用账号登录、角色权限与工作区隔离。无论哪种模式，都请勿在未配置 TLS 与访问控制的情况下通过反向代理公开服务。

## Docker 快速启动

在本目录执行。首次创建的 .env 存放随机数据库口令，已有环境不要覆盖。PostgreSQL 持久化到 Compose 数据卷。需要 Docker Compose v2，首次构建需要访问 Python 包索引。

```sh
test -f .env || (umask 077 && python3 -c 'import secrets;print("POSTGRES_PASSWORD="+secrets.token_hex(24)); print("REVIEW_TOKEN="+secrets.token_hex(24)); print("CREDENTIAL_KEY="+secrets.token_hex(24)); print("MONITOR_TOKEN="+secrets.token_hex(24))' > .env)
docker compose up -d --build --wait
docker compose ps
```

打开 [工作台](http://127.0.0.1:8787/) 或 [交互 API 文档](http://127.0.0.1:8787/docs)。数据库默认绑定本机 55483，端口可在 .env 中用 PORT、DB_PORT 调整。启动时自动迁移，第一次会创建三个样例 Agent 并各执行一次初始任务。切勿将 .env 提交到仓库。

1. 从“我的 Agent”新建配置，选择资料库，设置条数上限，试跑并发布。发布后的版本不可修改，可载入历史配置重新发布。
2. 在“运行概览”选择 Agent 运行。试选“一个来源缺失”和“两个来源缺失”，分别验证带缺失说明的草稿与禁止交付。
3. 从“任务记录”按任务编号查找，查看四个步骤、来源和草稿。下载 Markdown，或重新运行生成一份新草稿。模拟步骤很快，暂停或取消仅在未完成时有效。

```sh
docker compose logs --tail 60 api worker
docker compose stop
docker compose start
```

容器采用 unless-stopped 策略。宿主机休眠或 Docker 停止期间无法执行任务。重启需保留原数据卷及 .env。不要用带 -v 的 down 命令，除非明确要丢弃数据库。

## 测试与恢复验证

两次请求使用同一业务键，重启前后应输出相同的运行编号和 SHA-256。换键会创建新草稿。脚本只依赖 Python 标准库。自定义端口时请在运行脚本前导出 PORT。

```sh
python3 scripts/smoke.py check-001
docker compose restart
python3 scripts/smoke.py check-001
```

轻量开发方式使用 Python 3.11、SQLite 和同进程 Worker，数据在 data/agent.db，与 Docker 数据分开。以下命令使用 8788 避免与容器冲突。

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8788
```

## 代码与约束

- app/db.py 管理迁移、配置和入队。migrations/versions 下的 SQL 按文件名顺序执行并校验摘要。以新文件做变更，现有迁移不回写。当前迁移按分号分隔，仅支持简单语句。
- app/main.py 实现 API。写操作携带 Idempotency-Key，重复请求返回原结果，不同内容复用键返回 409。命令的 If-Match 取运行 revision，发布取 current_version，新建使用路径 /v1/agents/new/versions 和版本 0。
- app/worker.py 使用数据库队列。PostgreSQL 通过行锁跳过已领取任务。每一步在单事务内保存检查点和运行状态，最后一步同时写入草稿与摘要。90 秒租约逐步续期，失效后在下次轮询接管，旧代次不可提交。模型请求另用 model_calls 记录预留和结果。
- app/pipeline.py 提供三个主题的固定样本，从提交时刻向前取 24 小时，筛选后校验证据再写入草稿。样本来源编号仅对应运行详情内的资料，没有真实新闻链接。
- app/static 存放控制台，无前端构建依赖。tests/test_m1.py 在临时 SQLite 库验证并发去重、版本冲突、异常场景、步骤中断、租约接管、重启读回和时间窗。

## M2 运行说明

Compose 项目名称保留 agent-os-m1，以复用原有 PostgreSQL 卷。Temporal 开发服务器使用独立的 SQLite 数据卷，仅在容器网络中提供服务。init-temporal 只为新卷设置目录归属，成功后正常退出。worker 容器执行 app.orchestrator。请勿对同一数据库同时启动本地轮询 Worker 和 Temporal Worker。

- 控制台的“定时计划”支持五段 Cron、IANA 时区、五次预览、启用与停用。默认北京时间每日 08:00。版本固定，重新启用从未来时刻开始。计划到期和受理记录在同一事务写入。中断后仅补最近 24 小时内的最后时段。已有运行未结束时保留最新待执行时段。停用不取消已经受理的运行。
- 调度器每秒扫描数据库。每次运行以任务编号和派发代次组成 Temporal 工作流编号。工作流负责活动重试和退避计时，步骤状态保存在业务库。暂停或审批结束后以新代次继续。控制台的“暂停派发”阻止新增派发和模拟发送，仍可提交入队，不撤销已执行的步骤。
- 在“新建任务”选择首次超时场景可验证自动恢复。模拟调用按每次生成 2 美分记账，DAILY_CENTS 和 RUN_CENTS 控制预算。此为本地模拟账本，按北京时间自然日计算，不代表模型供应商实际账单。
- 选择“审批后投递到本地测试群”，在“待审批”查看内容。首次安装生成的 REVIEW_TOKEN 位于仅本机可读的 .env，请勿复制到聊天或代码中。没有设置时不允许申请模拟投递。此处只验证独立密钥，尚无成员身份系统，不能保证发起人与审批人为两个人。
- 测试收件箱是 mock_inbox 表。发送意图、模拟受理、回执确认分别提交。已有发送意图时只查回执，无法查明时冻结为 RECONCILING。暂未实现人工核对界面。空结果不投递。

## 系统监控和故障演练

Compose 默认运行独立的 monitor 进程。打开 [系统监控](http://127.0.0.1:8787/#monitor) 查看当前告警、最近 24 小时数据库读写记录、最近一次巡检草稿及告警恢复时间。轻量模式只启动 API 时显示未启用独立巡检。

| 检查项 | 触发条件 | 处理方式 |
|---|---|---|
| 业务接口 | 每 10 秒请求一次，持续 2 分钟不可用 | 紧急告警。保留上次成功获取的业务状态 |
| 数据库读写 | 每分钟通过 HTTP 写入一个巡检编号，再按编号读回。连续两个采样分钟不能在 5 秒内完成 | 紧急告警。失败、缺测、首次启动前分开统计 |
| Worker | 心跳中断 30 秒 | 紧急告警。检查 Worker 日志、Temporal 和数据库连接 |
| 执行积压 | 2 分钟仍未派发，或最老待执行项等待 5 分钟 | 分别提醒。包括已到期重试和过期租约，界面单列巡检数量 |
| 完整草稿 | 每 5 分钟发起固定本地样本，3 分钟内未能下载正确草稿 | 首次提醒，连续两次升级为紧急。新草稿通过验证后解除 |
| 模型和回执 | 近 5 分钟至少 20 次已返回状态的请求中，错误率超过 10%，或存在待核对投递 | 分别提醒。核对不确定回执前不要重复发送 |
| 巡检自身 | 快照超过 45 秒未更新 | 控制台标记过期，Docker 健康检查单独检测进程更新 |

每分钟读写测试使用单独的巡检记录，无法替代完整的任务受理可用率统计。每 5 分钟的草稿测试使用普通队列和 Worker，校验步骤顺序、三条证据、正文、下载内容及 SHA-256。每个五分钟时段最多创建一个巡检任务，暂停派发时跳过。该任务只读，不能发布或重新运行，不占用模拟额度，不调用模型、不外发，业务任务列表和统计均排除它。下次新巡检时清理超过 24 小时的终态巡检任务，业务任务不受影响。

monitor 只通过 HTTP 访问应用。独立数据卷保存快照、最近 1,440 个分钟时段的读写结果和最近 100 条告警变化。API 以只读方式挂载该卷。状态变更时写容器日志。控制台通过 GET /v1/monitor 读取快照，通过 GET /v1/monitor/metrics 可单独检查实时队列。业务 API 停机时查看 monitor 日志。当前所有组件位于同一宿主机，宿主机断电时监控也会中断，尚无外部值班通知或独立故障域。

```sh
docker compose ps
docker compose logs --tail 100 monitor
# 临时 SQLite 和独立进程，约 40 秒。只停止脚本自己创建的测试 Worker
.venv/bin/python scripts/monitor-drill.py
# 本机 Chrome 和 Playwright，仅读取已部署环境
node scripts/monitor-smoke.cjs
```

隔离演练验证 Worker 中断时 API 保持读写能力、心跳告警、原编号任务恢复和草稿下载。3 分钟巡检超时、连续失败升级及 5 分钟积压阈值由 tests/test_monitor.py 的模拟时钟覆盖。实际 PostgreSQL 与 Temporal 的正常巡检由浏览器脚本核对。生产 T10 仍需在隔离的 Temporal 集群内完整演练停机及外部通知。

## 公开调研与资料库

打开 [公开调研](http://127.0.0.1:8787/#research)，选择“新建调研”。填写目标，勾选至少两个来源，设置 1 至 30 天的回溯窗口和 1 至 5 条结果上限。先预览计划，确认后点“联网试跑”。通过校验的配置可以发布为 Agent 版本，再绑定定时计划。试跑会访问公开网页，不调用付费模型。入口与“本地模拟”共用 API 的 model=mock 字段，在公开调研任务中表示本地检索。

- 新建调研默认选择自适应检索（`strategy=adaptive`）。本地预览按目标和来源专长选出首轮两个来源。首轮有效来源不足两个、入选篇数未达到上限，或要求多篇却只有一个发布方时，最多补查一次剩余的已选来源。合并后重新排序去重。来源充足但篇数不足时按实际结果出稿，不凑数。
- 选择固定检索（`strategy=fixed`）会一次读取全部所选来源。省略该字段的 API 请求和既有版本沿用固定模式。固定模式保持原有六步，自适应模式采用规划、首查、初筛、覆盖检查、补查、复核、正文读取、整理和校验九步。跳过补查时也记录原因。任务详情的 `research_plan` 和下载草稿可查看实际执行决策。在线运行的来源和检索词可能与本地预览不同。
- 计划按预设中英文主题词表解析目标，可用中文双引号指定原词。例如输入“推理”时仅匹配该短语。多个词组按相关度排序，优先覆盖不同来源。自由文本暂不支持复杂逻辑查询。
- 系统仅请求 OpenAI、Hugging Face、IT之家和 TechCrunch 人工智能频道的指定 RSS 地址及匹配发布方文章路径的 HTTPS 链接。每源最多使用最新 100 条。日期过滤以应执行时刻为右端点，补跑仍读取当前源可提供的资料，无法复原完整历史。
- 读取失败时分别标注来源和正文覆盖情况。任务详情在 `sources[].reason` 和 `evidence[].fallback_reason` 中记录失败类别或 HTTP 状态码，草稿同步展示。有效订阅源不足两个，或来源不完整且无结果时中止。正文不可用时退回摘要或标题。简报只校验引用与已读取材料是否相符，不独立证明报道内容真实。模型建议单列，不能当作原文。
- 步骤检查点与进度在同一事务提交。自适应流程按网络操作拆成多个 Temporal 活动，中途可能短暂显示排队中。恢复时从最后已提交的步骤继续。库中只按 URL 保存最新草稿对应的条目，含标题、短摘录、原始链接和关联任务号。可按关键词检索，历史报告仍按任务号查看。当前为单工作区共享资料库，尚无向量检索、权限隔离或自动清理。
- GET /v1/research/sources 返回来源目录（含 4 个内置公开源与当前工作区已启用的自定义数据源）。POST /v1/research/plan 只计算计划。POST /v1/trials 使用同一配置和请求键创建试跑。GET /v1/research/library 支持 search、offset，默认每页 20 条。
- **可配置真实数据源与 AI_Sales 接入**（迁移 `016_data_sources.sql`）：支持在“管理中心 → 数据源”或 `/v1/sources` 接口动态注册真实 **RSS 2.0 / Atom 1.0**、带加密认证头的 **JSON API** 及原生 **AI_Sales CRM 适配器**（商机漏斗、管理驾驶舱、优先跟进队列、客户动态等）。认证凭据经 `CREDENTIAL_KEY` 加密落库，不进入检查点与审计。完整配置步骤、一键接入脚本 `scripts/connect_ai_sales.py` 及 API 说明详见[真实数据源与 AI_Sales 接入使用指南](docs/data-sources-guide.md)。

示例配置如下。

```json
{"topic":"公开调研","strategy":"adaptive","name":"AI 行业观察","goal":"跟踪人工智能模型和智能体的最新进展","feeds":["openai","hf","ithome","tc"],"days":7,"limit":3}
```

## 模型网关

打开 [模型用量](http://127.0.0.1:8787/#models)，点“回放并校验简报”即可通过 Worker 执行历史样本。页面上的两组耗时和 token 来自之前各一次的真实接口测试，保存在 app/replay.json。回放使用已存结果，按当前任务窗口重建合成来源和出处，不访问供应商，不记入当日在线用量。仅人工智能主题、完整样本支持回放。

### 开启限时在线推理

仅在可信本机上使用。进入项目目录，执行以下命令。按提示输入阿里云 MaaS 的 HTTPS 兼容接口根地址和密钥。不要将密钥作为命令行参数。

```sh
docker compose exec worker python -m app.session
```

- 地址格式为 https://实例名.区域.maas.aliyuncs.com/compatible-mode/v1。凭证写入 Worker 的 tmpfs，不保存到镜像、任务记录或代码库。会话有效 60 分钟，Worker 重启会清空。新会话不会自动继承旧会话的在线计划。
- 刷新“模型用量”，确认会话已开启。这只表示已读取配置，供应商鉴权在实际请求时发生。在“新建任务”或“新建计划”选择 qwen4-max 或 deepseek-v4.1-flash-1017，确认可能产生费用后提交。样本任务将资料的编号、标题与事实送交供应商。公开调研在线调用会发送研究目标、入选资料的编号、短标题和摘录片段。试跑使用本地模式，旧计划沿用原有设置。
- 自适应在线任务最多调用三个阶段，分别为规划、按需补检和整理。初始规划会发送目标与允许的来源，补检会额外发送首轮扩展词和覆盖统计。规划器不接收网页正文。模型只能建议已选来源和每阶段最多 6 个附加词，无法指定任意网址或改变日期和篇数。限定原词时禁用扩词并跳过补检模型。没有入选材料时跳过整理模型，先前规划仍可能产生费用。固定模式只在整理阶段调用模型。
- 每阶段可选一次故障切换，自适应任务最多 6 次请求。仅连接建立失败、连接超时、HTTP 429 或 503 时尝试另一模型。拒绝授权、证据错配和输出截断将停止执行。读超时或结果不明时保留预留量并暂停，禁止自动重发。已确认的结果按任务和阶段分别缓存，恢复时复用。若发生未知结果，核对供应商账单后再决定是否取消及另建任务。
- LIVE_DAILY_TOKENS 默认 30000，按北京时间自然日统计。每次请求先预留 3248 tokens，其中输入预估上限 2048，最大输出 1200。收到明确的输入和输出用量后结算，缺失用量时继续预留。该阈值控制请求准入，无法保证账单金额。费用及未知用量须由供应商账单核实。
- 在线计划只在本次会话内有效。预览至多五个有效触发时间，无法在到期前执行则拒绝创建。Worker 检测到会话失效后停用关联计划。关闭会话不会撤回供应商已经接收的请求。

提前关闭在线会话可执行

```sh
docker compose exec worker python -m app.session stop
```

### API 字段

POST /v1/runs 和 POST /v1/schedules 支持 model、fallback 和 confirm_live。model 默认为 mock，离线回放可选 replay-qwen 与 replay-deepseek。在线模式传完整模型名，并显式传 confirm_live=true。fallback 默认为 false。GET /v1/operations 的 gateway 字段返回心跳、会话到期时间和今日用量。GET /v1/runs/{id} 的 calls 列表展示模型、阶段（plan、adjust、compose）、全任务尝试序号、结果、HTTP 状态、耗时、用量与预留量。模型请求不会把密钥写入 Temporal 历史。

## 回归与模型对照

在项目根目录执行。后三项集成测试需要本机已启动默认端口的 Compose 服务，界面测试还需 Node 20+、Playwright 和 Chrome。

```sh
.venv/bin/python -m pytest -q
.venv/bin/python scripts/check_delivery.py
node scripts/ui-smoke.cjs
# 下列命令会在本机创建一次公开调研试跑，不会创建定时任务
node scripts/research-smoke.cjs
```

独立脚本的真实模型测试使用三条固定合成资料，各请求 qwen4-max 和 deepseek-v4.1-flash-1017 一次。脚本在工作台会话之外独立调用，不计入工作台额度，可能按供应商计费。参数为阿里云 MaaS 的 HTTPS 兼容接口根地址，密钥在终端隐藏输入。脚本校验来源集合、逐字事实和建议长度，再用项目简报校验器生成 Markdown。结果写入被 Git 忽略的 data/model-test.json。不会把密钥保存到服务、任务或配置中。

```sh
.venv/bin/python scripts/live_models.py "$MAAS_BASE_URL"
```

## M3.1.1 升级和复验

参见 [升级检查与故障演练](docs/m3-1-1-reliability.md)。迁移 014、015 与应用代码应一起发布。升级前保存旧版数据快照，核对启用中的平台管理员和请求键冲突，避免新旧账本同时写入。

## 下一阶段能力（2026-12-16）

以下模块已落地代码、迁移、控制台入口与自动化测试。部署时请按顺序阅读环境变量说明；既有 .env 可补写新增变量，不要覆盖原有数据库口令。

### P0 数据库自动备份与恢复

- Compose 新增 `backup` 服务，执行 `python -m app.backup watch`。启动即检查最近备份，默认每 24 小时（`BACKUP_INTERVAL_SECONDS`）备份一次，保留 30 天（`BACKUP_KEEP_DAYS`），写入独立卷 `backup-data`。
- PostgreSQL 使用 `pg_dump --format=custom` 生成归档并用 `pg_restore --list` 校验；SQLite 开发模式使用在线备份 API 并执行 `PRAGMA integrity_check`。归档统一 gzip 压缩，SHA-256、字节数、表行数记录在 `manifest.json`。PostgreSQL 导出与表计数来自同一个 `REPEATABLE READ` 导出快照；并发写入时清单与归档保持一致。清单读改写使用文件锁和原子替换，并发备份不会丢失条目。
- 备份条目区分 `readable`（文件可读、摘要与完整性通过）与 `restore_verified`（隔离恢复并核对行数成功）；`verification_level` 为 `readable` 或 `restore`。PostgreSQL 恢复先恢复到临时隔离库并按清单逐表核对，SQLite 先暂存并校验完整性、摘要与行数，失败时不会替换业务库。PostgreSQL 正式恢复通过 `pg_restore --clean --if-exists --single-transaction` 原子执行并再次核对行数。
- 连续归档：Compose 的 `db` 以 `archive_mode=on`、`wal_level=replica`、`archive_timeout=60` 运行，`archive_command` 以临时文件 + 原子重命名写入 `wal-archive` 卷；`wal` 服务持续把完整 WAL 段同步到 `backup-data/wal`（忽略 `.partial` 临时文件）。同步使用唯一临时文件发布，已记录为清理或超过保留阈值的源段不会反复复制；清理只删除已退役/过期段并始终保留 `.history` 时间线文件，不破坏可恢复链。`backup` 服务同时定期生成 `pg_basebackup` 物理基础备份（`base-*.pgbase.tar.gz`），由 `PITR_BASE_INTERVAL_SECONDS`（默认 86400，设为 0 可关闭）控制；基础备份优先使用 `BASE_BACKUP_URL` 直连当前主库，避免经过连接代理。
- 异地副本使用 `OFFSITE_BACKUP_DIR`，HA 编排由 `OFFSITE_HOST_DIR` 提供挂载。同步时用清单摘要核验归档，副本经临时文件验证后发布。缺失或损坏的一侧可用另一侧修复。摘要冲突时保留双方，未登记文件保留待核对。只有保留策略明确标记到期的归档才从远端删除。仍需将归档和 WAL 放到独立故障域。
- 时间点恢复使用 `python -m app.backup pitr-restore <基础备份> --target-dir <空目录> --target-time <ISO8601> --wal-dir <WAL 目录> --confirm` 解包基础备份并生成 `recovery.signal` 与 `restore_command`/`recovery_target_time`；在隔离 PostgreSQL 实例挂载恢复目录与 WAL 目录后启动，即可恢复到目标时间点并提升为主库。`scripts/pitr-drill.py` 会在临时 Docker PostgreSQL 16 主库上执行真实归档、时间点恢复和结果校验。
- 管理员接口：`GET /v1/backups`、`POST /v1/backups`、`GET /v1/backups/{name}`、`POST /v1/backups/{name}/verify`。控制台“管理中心 → 备份恢复”可手动备份与校验。启用认证后，备份与全局派发开关只允许平台管理员操作。
- 恢复只通过 CLI 执行，防止误操作覆盖在线库：

```sh
docker compose run --rm backup python -m app.backup list
docker compose run --rm backup python -m app.backup verify <name>
# 隔离恢复演练：先准备临时目标的空库，再确认覆盖
docker compose run --rm backup python -m app.backup restore <name> \
  --target "postgresql+psycopg2://agentos:<密码>@db:5432/agentos_restore" --confirm
```

恢复前先停止 API、Worker、Monitor 等写入进程；恢复后先核对运行、产物摘要和外发回执，无法对齐的外发记录保持冻结。SQLite 恢复会保留覆盖前副本，并在覆盖后清理旧 WAL/SHM。本地可运行隔离演练脚本验证备份、校验和恢复全流程：

```sh
.venv/bin/python scripts/backup-drill.py
# 真实 PostgreSQL 备份/校验/恢复往返测试（需 pg_dump、pg_restore 与维护库连接）
TEST_POSTGRES_URL="postgresql+psycopg2://agentos:<密码>@127.0.0.1:55483/postgres" \
  .venv/bin/python -m pytest -q tests/test_backup_postgres.py
# WAL 连续归档 + 时间点恢复真实演练（需要 Docker）
.venv/bin/python scripts/pitr-drill.py
# 一次性同步主备、故障注入、受控提升和原进程重连（需要 Docker）
.venv/bin/python scripts/pg-failover-drill.py
# 临时 PostgreSQL 集成测试、备份恢复与 PITR 演练
scripts/pg-integration.sh
```

`tests/test_backup_postgres.py` 会创建隔离源库与目标库，验证源库变更不会进入旧快照、恢复后行数与关键数据一致，以及覆盖已有目标库后结果正确；未设置 `TEST_POSTGRES_URL` 时自动跳过。Compose 镜像从 PGDG 安装 PostgreSQL 16 客户端以匹配 `postgres:16-alpine` 服务端。

### M3.2 数据库就绪与故障恢复

HA 编排使用 `GET /ready` 检查写入能力。只读库或数据库不可用时返回 503。任务提交收到 503 时，请使用相同的 `Idempotency-Key` 和原请求体重试。其他有副作用的操作应先核对结果。详见[隔离主备演练与验收范围](deploy/ha/README.md#数据库受控切换演练)。

### P0 外部告警通知与跨主机监控

- `monitor` 在告警产生、解除时生成通知并外发 JSON：`ALERT_WEBHOOK_PRIMARY`、`ALERT_WEBHOOK_BACKUP`、`ALERT_WEBHOOK_TOKEN`。主渠道失败自动切换备用渠道，失败最多重试 3 次；紧急告警持续 `ALERT_ESCALATE_MS`（默认 5 分钟）未恢复时向备用渠道发送升级通知。恢复后发送解除通知。
- `REMOTE_MONITORS` 配置远端巡检节点，例如 `[{"name":"host-b","url":"http://host-b:8787"}]`。每个节点部署独立 monitor 探测本机 API，中心节点轮询其 `GET /v1/monitor`；远端不可达或快照过期超过 2 分钟触发紧急告警。状态快照只保存渠道名称和投递结果，不保存 Webhook URL 或令牌。
- 开启认证后，monitor 服务使用 `X-Monitor-Token` 调用内部接口；API 与 monitor 需配置同一个 `MONITOR_TOKEN`。

### P0 模型长期凭证管理与路由熔断

- 管理员在“管理中心 → 模型凭证”或 `GET/POST /v1/models/credentials`、`POST /v1/models/credentials/{id}/rotate`、`POST /v1/models/credentials/{id}/switch` 管理凭证。密钥使用 `CREDENTIAL_KEY` 派生的密钥加密后存储（HMAC-SHA256-CTR + MAC），接口只返回末四位提示；轮换与启停需 `If-Match`，审计日志不记录明文。
- 未开启 60 分钟会话时，任务和计划可绑定工作区内启用中的长期凭证；凭证停用或无法解密时任务失败并提示原因。临时会话默认只授权默认工作区，其他工作区必须在 `workspaces.allow_session` 显式授权后才能使用。同一模型连续 5 次可重试失败（HTTP 429/503、连接失败）后熔断 60 秒，仅在冷却结束后放行一次半开探测，探测成功才恢复；熔断状态按（工作区、供应商、路由、模型）隔离。`CIRCUIT_THRESHOLD`、`CIRCUIT_COOLDOWN_MS` 可调整；熔断期间的运行进入 `RETRY_WAIT` 等待探测窗口，启用故障切换时会跳过熔断路由。
- 每个运行阶段的主备调用共享持久化总次数上限（含首次最多 5 次），重启、等待或熔断冷却不会重置；结果未知（`PENDING`/`UNKNOWN`）时保留额度并禁止自动重发。Online token 额度预留按工作区与日期串行化，多 Worker 并发申请不会超支。网关概览 `gateway.circuits` 与“模型用量”页显示按范围隔离的熔断状态。

### P0 用户认证与权限隔离

- 设置 `AUTH_REQUIRED=1` 并首次提供 `BOOTSTRAP_ADMIN_PASSWORD`（至少 8 位）启动后会自动创建管理员；建议初始化后立即修改密码并移除初始口令环境变量。支持 `POST /v1/auth/login`（HttpOnly 会话 Cookie 或 Bearer Token）、`POST /v1/auth/logout`、`GET /v1/auth/me`、`POST /v1/auth/password`。
- 角色：`admin` 管理用户、工作区、凭证、备份、工具与全局派发开关；`operator` 创建任务、发布版本、计划、审批与记忆；`viewer` 只读；`service` 巡检身份仅有 `monitor`/`probe` 能力，只能调用巡检接口并读取自身巡检任务与产物，普通任务详情、下载与集中列表均拒绝。运行、Agent、计划、资料库、记忆、凭证、工具、幂等请求键、工具审批与模型用量均按工作区隔离；非默认工作区管理员只能管理本工作区账号。
- 平台管理员是显式字段 `users.platform_admin`（仅初始引导管理员自动置位，通过接口创建的默认工作区管理员不会获得）；只有平台管理员可管理全部工作区、创建其他工作区账号、操作全局派发开关与备份接口。启用认证后禁止审批本人提交的任务或工具操作。
- 模型调用绑定长期凭证时校验凭证所属工作区，不能跨工作区引用；模型用量与在线 token 额度按工作区计算。登录失败审计记录在账号所属工作区。
- 所有带 `If-Match` 的版本化写操作（含凭证轮换/启停、工具更新/启停、审批决定）将版本号纳入幂等摘要，同一请求键跨版本复用会返回 409；工具调用幂等摘要包含工具版本与修订号，并覆盖完整请求字段。敏感输入（口令、模型密钥、记忆正文）的比对使用目标域带密钥 HMAC 摘要，审计摘要按字段过滤并屏蔽口令/密钥字段与摘要形态字符串，因此原文和敏感摘要均不进入审计。变更输入复用同一请求键仍返回 409。
- 迁移 013 为旧库升级补齐 `workspaces.allow_session`、`users.platform_admin`、`tool_charges` 与按区/供应商/路由/模型划分的熔断表；只兼容原版 008 的已知摘要并核对实际结构，其他迁移摘要不符仍拒绝启动。默认工作区旧请求键升级时迁移到带工作区前缀键，`commands.request_key` 外键引用同步保留；新旧键并存时拒绝静默合并并返回 409。
- 历史审计影响范围：早期版本曾把用户创建口令的截断 SHA-256 或凭证幂等摘要写入 `audit_log.summary`。新代码不再写入此类摘要，但既有只追加审计记录不会被自动改写；升级后应限制 `audit_log` 访问权限、按需轮换受影响口令/密钥，并在合规要求下按保留策略归档或清理旧审计记录。
- 管理接口：`GET/POST /v1/users`、`GET/POST /v1/workspaces`、`GET /v1/audit`。审计只追加记录操作者、工作区、动作、对象和时间，不保存密码、密钥或可比对摘要。控制台提供登录框与“管理中心”页面。

### P1 长期记忆与向量知识库

- 记忆按工作区保存为文档和分块，使用本地哈希向量（128 维）做余弦检索，支持中文词组/二元组与英文词。接口：`GET /v1/memory`、`POST /v1/memory`、`POST /v1/memory/search`、`DELETE /v1/memory/{id}`、`POST /v1/runs/{id}/memory`（把已完成草稿显式入库）。
- 每条记忆带来源、来源引用、版本和到期日（默认 30 天，可设 1 至 365 天）。到期文档在读取时及 Worker 每 60 秒清理。检索严格限制在当前工作区；撤权或跨工作区不可见。
- 当前向量以 JSON 存于业务库，适合单机与中小规模；生产大数据量可平滑切换到 pgvector 与外部嵌入模型，检索接口契约不变。

### P1 MCP 工具管理中心

- 工具注册字段包含名称、版本、级别、端点、方法、输入/输出 Schema、允许目标主机、超时、费用与幂等能力。L4 高影响工具在 Schema 层直接拒绝注册；工具更新与启停使用 `If-Match` 版本检查。接口：`GET/POST /v1/tools`、`PUT /v1/tools/{id}`、`POST /v1/tools/{id}/switch`、`GET /v1/tools/{id}/calls`、`POST /v1/tools/{id}/invoke`。
- L3 对外工具采用两步独立审批：`POST /v1/tools/{id}/approvals` 生成绑定工作区、工具版本/修订、输入摘要与 24 小时内到期时间的审批单；另一操作者在 `POST /v1/tool-approvals/{id}/decisions` 携带 `If-Match`、`X-Review-Token` 与审批单摘要批准或拒绝（启用认证后禁止本人审批）；调用时通过 `X-Approval-Id` 提交已批准且未过期的审批单，每张审批单只能授权一次实际调用。工具更新或启停会立即撤销未使用审批；版本、修订或输入变化会使旧审批失效。接口还提供 `GET /v1/tools/{id}/approvals` 与 `GET /v1/tool-approvals/{id}` 查询。
- 调用前先校验输入 JSON Schema 子集并预留费用；派发前在串行化事务中再次复核停发、关联运行状态（暂停/取消/终态会阻止）、账号权限是否仍有效、工具启停与版本、审批状态/摘要/过期、目标主机、Schema 与工作区/任务预算。任一失败记录阻止原因、释放预留且不发起外发；成功或明确失败只结算一次费用，超时/连接中断按未知结果保留预留并禁止重发。工具调用的 L3 审批单通过唯一索引保证竞争下最多一次外发。
- 调用禁止重定向与环境代理，响应上限 64KB。每次调用按工作区幂等键去重并记录状态、HTTP 状态码、审批单号和耗时；幂等摘要包含工具版本与修订，跨版本复用同一请求键返回 409。控制台“管理中心 → MCP 工具”支持申请、审批、拒绝与调用。

### 新增环境变量与测试

`.env.example` 已补充 `CREDENTIAL_KEY`、`SENSITIVE_DIGEST_KEY`（可选，默认回退 `CREDENTIAL_KEY`）、`AUTH_REQUIRED`、`BOOTSTRAP_ADMIN_USER`、`BOOTSTRAP_ADMIN_PASSWORD`、`MONITOR_TOKEN`、`SESSION_HOURS`、`BACKUP_INTERVAL_SECONDS`、`BACKUP_KEEP_DAYS`、`BASE_BACKUP_URL`、`OFFSITE_BACKUP_DIR`、`OFFSITE_HOST_DIR`、`ALERT_WEBHOOK_PRIMARY`、`ALERT_WEBHOOK_BACKUP`、`ALERT_WEBHOOK_TOKEN`、`ALERT_ESCALATE_MS`、`REMOTE_MONITORS`。完整测试命令：

```sh
.venv/bin/python -m pytest -q
```

新增测试覆盖认证与工作区隔离、禁止自批、审计脱敏、备份校验与恢复（含真实 PostgreSQL 往返测试）、WAL 归档同步与 PITR 恢复、凭证加密/轮换/停用与跨版本幂等、熔断与半开探测、模型可用性重试、认证模式下巡检、工作区预算/token 隔离、记忆隔离与到期清理、工具注册/审批/版本化幂等调用，以及外部通知主备切换、重试、升级与远端主机告警恢复。

PostgreSQL 自动化集成测试位于 `tests/test_postgres_integration.py` 与 `tests/test_backup_postgres.py`，覆盖真实 PostgreSQL 上的迁移幂等、并发请求幂等、认证与工作区隔离、审批、`FOR UPDATE SKIP LOCKED` 并发领取、记忆/工具审批、预算隔离以及逻辑备份与物理恢复；`scripts/pg-integration.sh` 在没有 `TEST_POSTGRES_URL` 时会启动临时 `postgres:16-alpine` 容器并自动提供客户端 shim。`TEST_POSTGRES_PITR=1 .venv/bin/python -m pytest -q tests/test_postgres_pitr.py` 可通过 Docker 运行真实 PITR 演练。

### 生产加固：重试、认证巡检、预算隔离与多实例部署

- 模型重试：HTTP 408/429/503、连接错误视为可重试不可用；同一阶段等待熔断窗口后可重新尝试主模型或备选模型，不再在首次等待后直接判定失败。超时/未知账单仍保持 `PAUSED` 与额度冻结，不自动重发。
- 认证巡检：独立 monitor 的指标、回执、探测与草稿下载请求都携带 `X-Monitor-Token`；`AUTH_REQUIRED=1` 时仍能完成端到端巡检与校验。登录失败审计写入账号所属工作区。
- 预算隔离：任务与工具共用 `cost_entries`，同时计算同一任务上限和工作区当日上限。在线 token 用量单独计入 `model_calls`。
- 多实例高可用参考部署位于 [`deploy/ha/`](deploy/ha/README.md)：Nginx 负载均衡多个无状态 API 副本，多个 Temporal Worker/派发器依靠 PostgreSQL 行锁与工作流去重，PostgreSQL 主备通过 repmgr 自动切换并由 pgpool 路由，备份与 WAL 同步共享备份卷。详细启动、故障切换演练和生产边界见该目录说明。

## 尚未完成

当前版本用于本机或小规模多主机开发。剩余生产化工作包括：

- 跨故障域自动切换与异地备份/对象存储复制；WAL 归档与 PITR 已落地，生产仍需把 `backup-data` 复制到独立故障域并定期演练恢复核对回执缺口。
- 外部通知渠道的真实值班系统联调与确认回执（当前支持 Webhook 失败升级，尚无人工确认回调）；跨主机聚合目前采用中心轮询远端快照，生产可接入独立监控域。
- 长期记忆的 pgvector 索引、外部嵌入模型与大规模分片；MCP 工具目前覆盖 HTTP 注册/调用、输入 Schema 子集校验与费用预留结算，尚未实现 stdio/SSE 传输与完整 JSON Schema 关键字。
- 计划日期补跑界面、人工回执核对、按供应商实际账单对账、Temporal 生产集群、对象存储、全流程步数/时长上限、70+ 小时压测与 7 天试运行验收。生产验收仍须按需求文档第 13 至 16 节执行。
