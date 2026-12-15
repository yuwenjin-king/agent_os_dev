# Agent OS

[需求文档](docs/Agent-OS-PRD.md) 中的 M3 自适应调研开发版。FastAPI 提供控制台和 API，独立 Worker 执行合成样本与公开调研两种流程。公开调研默认使用本地匹配和摘录。可保存草稿或经审批写入本地模拟收件箱。工作台支持离线回放和按需启用在线推理。没有账号认证，仅供可信的单用户本机环境使用，请勿通过反向代理公开服务。

## Docker 快速启动

在本目录执行。首次创建的 .env 存放随机数据库口令，已有环境不要覆盖。PostgreSQL 持久化到 Compose 数据卷。需要 Docker Compose v2，首次构建需要访问 Python 包索引。

```sh
test -f .env || (umask 077 && python3 -c 'import secrets;print("POSTGRES_PASSWORD="+secrets.token_hex(24)); print("REVIEW_TOKEN="+secrets.token_hex(24))' > .env)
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

## 公开调研与资料库

打开 [公开调研](http://127.0.0.1:8787/#research)，选择“新建调研”。填写目标，勾选至少两个来源，设置 1 至 30 天的回溯窗口和 1 至 5 条结果上限。先预览计划，确认后点“联网试跑”。通过校验的配置可以发布为 Agent 版本，再绑定定时计划。试跑会访问公开网页，不调用付费模型。入口与“本地模拟”共用 API 的 model=mock 字段，在公开调研任务中表示本地检索。

- 新建调研默认选择自适应检索（`strategy=adaptive`）。本地预览按目标和来源专长选出首轮两个来源。首轮有效来源不足两个、入选篇数未达到上限，或要求多篇却只有一个发布方时，最多补查一次剩余的已选来源。合并后重新排序去重。来源充足但篇数不足时按实际结果出稿，不凑数。
- 选择固定检索（`strategy=fixed`）会一次读取全部所选来源。省略该字段的 API 请求和既有版本沿用固定模式。固定模式保持原有六步，自适应模式采用规划、首查、初筛、覆盖检查、补查、复核、正文读取、整理和校验九步。跳过补查时也记录原因。任务详情的 `research_plan` 和下载草稿可查看实际执行决策。在线运行的来源和检索词可能与本地预览不同。
- 计划按预设中英文主题词表解析目标，可用中文双引号指定原词。例如输入“推理”时仅匹配该短语。多个词组按相关度排序，优先覆盖不同来源。自由文本暂不支持复杂逻辑查询。
- 系统仅请求 OpenAI、Hugging Face、IT之家和 TechCrunch 人工智能频道的指定 RSS 地址及匹配发布方文章路径的 HTTPS 链接。每源最多使用最新 100 条。日期过滤以应执行时刻为右端点，补跑仍读取当前源可提供的资料，无法复原完整历史。
- 读取失败时分别标注来源和正文覆盖情况。任务详情在 `sources[].reason` 和 `evidence[].fallback_reason` 中记录失败类别或 HTTP 状态码，草稿同步展示。有效订阅源不足两个，或来源不完整且无结果时中止。正文不可用时退回摘要或标题。简报只校验引用与已读取材料是否相符，不独立证明报道内容真实。模型建议单列，不能当作原文。
- 步骤检查点与进度在同一事务提交。自适应流程按网络操作拆成多个 Temporal 活动，中途可能短暂显示排队中。恢复时从最后已提交的步骤继续。库中只按 URL 保存最新草稿对应的条目，含标题、短摘录、原始链接和关联任务号。可按关键词检索，历史报告仍按任务号查看。当前为单工作区共享资料库，尚无向量检索、权限隔离或自动清理。
- GET /v1/research/sources 返回来源目录。POST /v1/research/plan 只计算计划。POST /v1/trials 使用同一配置和请求键创建试跑。GET /v1/research/library 支持 search、offset，默认每页 20 条。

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

## 尚未完成

当前版本用于本机开发。Temporal 使用开发服务器，业务调度和 Worker 共用进程。仍需实现多用户身份与角色隔离、计划日期补跑界面、人工回执核对、可靠告警、按供应商实际账单对账、长期模型凭证托管、故障域冗余和备份恢复。生产验收仍须按需求文档第 13 至 16 节执行。
