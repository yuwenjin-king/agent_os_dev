# Agent OS 修复复验与下一阶段任务

2026-12-16 · `feature/next-stage-p0-p1` · 基线 `f78833f` 加本地未提交改动

**暂缓升级和真实外发。** PostgreSQL 16 已可从空库启动，静态备份还原和时间点恢复均已跑通。当前版本仍可能在升级时重复受理任务、在停发后发出已批准的请求，以及在有写入时生成与备份内容不符的清单。建议留在 [PRD 的 M3 生产候选阶段](Agent-OS-PRD.md#L280)，先补齐 M2 遗留的停发和幂等要求。

## 1. 对照上次审查的 9 项问题

以下按原始故障场景统计。4 项原故障未再出现，4 项部分修复，1 项仍可原样复现。每项剩余风险单独列出，不能据此换算生产完成度。

|编号|复验结果|证据与剩余风险|任务|
|---|---|---|---|
|R1 · P0 迁移|部分修复|[008 索引名](../migrations/versions/008_auth.sql#L24) 已兼容 PostgreSQL 16。用 `f78833f` 建立 SQLite 库后升级，[摘要校验](../app/db.py#L83) 中止启动并报 `Migration modified: 008_auth.sql`。|A1|
|R2 · P0 还原命令|原故障通过|[pg_restore 归档参数](../app/backup.py#L364) 已更正，真实 PostgreSQL 16 往返成功。并发写入下的清单问题另见 N1。|A3|
|R3 · P0 跨版本幂等|仍可复现|从 `385e8a5` 升级后，相同请求产生第二个运行编号。[mutate](../app/main.py#L63) 仅查询新键。|A1|
|R4 · P0 管理权限|原故障通过|[权限测试](../tests/test_auth.py#L132) 覆盖非默认区管理员的跨区建号和全局操作限制。当前约定是 [default 管理员兼任平台管理员](../app/auth.py#L76)，应限制该工作区的管理员授权。|B2|
|R5 · P0 L3 外发|部分修复|独立审批、禁止自批、过期、版本绑定及一次性消费已有覆盖。[调用路径](../app/tools.py#L393) 未复查停发状态。双人审批后停发仍调用模拟发送器一次。输入 Schema、费用准入与回执核对仍待补齐。|A2|
|R6 · P1 认证巡检|原故障通过|[开启认证的下载巡检](../tests/test_monitor.py#L187) 已通过。巡检身份还可读普通任务，见 N2。|B2|
|R7 · P1 限流恢复|部分修复|模拟一次 429 后第二次成功。连续 429 时 [模型网关](../app/gateway.py#L243) 缺少跨调度、主备共用的持久总次数限制，实测超过 [PRD 的五次上限](Agent-OS-PRD.md#L119)。|B1|
|R8 · P1 工作区隔离|部分修复|额度与用量统计已分区。实测无本区凭证的工作区可绑定 [全局临时会话](../app/gateway.py#L123)。[熔断表](../migrations/versions/009_model_gateway.sql#L16) 仅按模型区分，多 Worker 还共用一条网关心跳记录。|B1|
|R9 · P1 请求摘要|原故障通过|[记忆](../app/memory.py#L230)、[工具](../app/tools.py#L119)、[凭证](../app/credentials.py#L93) 的变更冲突检查已补强。审计仍复用幂等输入，见 N3。|B2|

## 2. 补充实测与复现方法

全部使用临时库、测试身份和模拟发送器。没有调用付费模型、投递真实消息或覆盖现有服务数据。下面的补充用例独立于仓库原有 110 项测试，需随修复纳入持续集成。

|用例|操作与观测|应满足的条件|
|---|---|---|
|R1 / R3 历史库|分别用上述两个历史版本建库。以 `ai-v1` 提交一次任务后用新版打开同一库，再以相同内容和键提交。较新库卡在 008，较早库同时出现 `existing-request` 和 `default:existing-request`。|升级可重复执行。重放返回原运行编号，不新增任务、命令或费用。|
|R5 已批准后停发|设置 `AUTH_REQUIRED=1`，工作区操作员甲申请，乙批准。平台管理员通过 `/v1/controls` 停发，确认 `stopped=1`，再调用 L3。返回 HTTP 200、`OK`，模拟发送器计数 1。|停发确认后新调用的渠道请求数为 0。已在途且回执未知的动作冻结待核对。|
|R7 持续限流|不启用备用模型，模拟每次返回 429，每轮仅提前重试到期时间。默认配置下连续 4 次仍等待，`retries=0`。为单独验证任务上限，将熔断阈值设为 10，连续执行到第 7 次仍为 `RETRY_WAIT`。|含首次最多 5 次，重启或熔断冷却不能重置次数。未知结果禁止自动重发。|
|R8 临时会话|临时网关发布模拟会话，team-b 有独立 Agent 版本且未配置凭证。该区提交在线任务返回 202，数据库记录绑定全局会话。未执行模型请求。|未明确授权的工作区不能使用临时会话。两区凭证、用量、熔断和路由互不影响。|
|N1 · P0 备份一致性|真实 PostgreSQL 16 中，在 [导出完成与另开连接计数](../app/backup.py#L183) 之间提交一条新任务。清单标记 `verified`，记录 4 条，实际还原 3 条。[还原后的校验](../app/backup.py#L369) 在事务提交后报行数不符。|归档与清单来自同一快照。第 4 条是快照后的写入，不能据此认定丢数。先在隔离库恢复并核对，失败时保留原目标。|
|N2 · P1 巡检权限|认证开启后，用 [巡检服务身份](../app/auth.py#L22) 读取默认工作区普通业务运行详情，返回 HTTP 200。|仅允许巡检所需操作和对应产物，普通任务读请求拒绝。|
|N3 · P1 审计摘要|在临时库创建测试用户，确认 [密码的截断 SHA-256](../app/auth.py#L295) 经 [通用审计入口](../app/main.py#L84) 写入 `audit_log.summary`。|审计按事件字段白名单构造，禁止记录口令或密钥及其可比对摘要。敏感输入的幂等比对单独使用带密钥摘要。|

## 3. 下一阶段任务单

建议先用 5 个工作日完成修复和复验，按后端、平台、测试三条线并行估算。D1 为实际开工日。角色是建议分工，未指定个人或承诺发布日期。若人手有限，优先按 A1、A2、A3、B1、B2、B3 的顺序推进，C1 从首日开始补测试。

|任务与排期|建议负责人|交付与验收条件|依赖|
|---|---|---|---|
|A1 · P0 · D1–D2 升级与幂等|后端 / 数据库|仅兼容原版 008 的已知摘要并核验实际结构，其他摘要不符仍拒绝。兼容默认区旧键，保留 `commands.request_key` 引用，新旧键冲突时阻止静默合并。覆盖空库、007、原 008、当前库及二次启动。同键并发 100 次只生成一个运行，内容变化返回 409，不同工作区互不影响。|立即开始|
|A2 · P0 · D1–D3 发送前检查|后端 / 工具|在派发前复核停发、关联运行状态、权限、审批、目标、Schema 和额度。覆盖暂停、取消、撤权、超额、审批竞争、同键重放与丢回执。禁止场景发送 0 次，合法操作最多 1 次，费用只结算一次。|立即开始，真实外发保持关闭|
|A3 · P0 · D1–D3 备份和恢复|平台 / 数据库|统一导出与计数快照，或从隔离还原库生成核对数据。区分文件可读与已验证恢复，串行化清单更新。并发写入与并发备份时，清单无丢项，运行、草稿摘要、审批、回执与快照一致。损坏归档和校验失败均不切换业务库。|立即开始|
|B1 · P1 · D2–D4 模型调用|后端 / 网关|按运行和步骤持久化主备总次数。验证 429 恢复、连续限流、重启、主备切换、熔断冷却与未知结果。临时会话显式授权到工作区，按区、供应商、路由隔离熔断。两个工作区、两个 Worker、十路并发申请额度不超支。|沿用 A1 的请求回放夹具|
|B2 · P1 · D2–D4 身份与审计|后端 / 测试|巡检只读自身产物，普通任务详情与下载均拒绝。确认平台管理员的授权范围。用户创建、凭证写入及轮换测试同时校验原文和敏感摘要均不入审计，变更输入仍返回 409。登记历史审计影响范围。|与 A2 共同复验权限|
|B3 · P1 · D3–D5 部署与归档|平台 / 运维|补齐 [HA API](../deploy/ha/compose.yaml#L129) 读取监控状态和备份清单的配置与卷，核验各副本结果一致。为 [WAL 源目录](../compose.yaml#L24) 增加完整发布和安全清理机制，验证 [同步与清理](../app/backup.py#L434) 不反复复制已过期段、不破坏可恢复链。确认 HA 基础备份来源与异地副本。|A3 的快照与保留策略|
|C1 · D1–D5 发布复验|测试 / 发布|先固化本报告中的失败用例，再在干净检出中运行 SQLite、PostgreSQL 16、PITR、旧工作流重放与回退。记录提交号、镜像、运行编号、故障注入时间、耗时和核对结果。|A1–B3 完成后决定是否进入故障演练|

**本轮退出条件**为 A1–B3 全部满足验收条件，新增回归与原有测试通过，[PRD T01–T07、T09](Agent-OS-PRD.md#L265) 有逐项可追溯结果。出现重复或越权投递、已受理任务缺失、旧库无法升级、恢复核对失败时停止发布，保留验证数据并回退候选版本。

## 4. 后续生产验收顺序

|阶段|执行与放行依据|目前证据|
|---|---|---|
|M3 故障演练|至少两个独立故障域。完成 T03、T08、T10，运行中 Worker 在 3 分钟内接管，主库切换 5 分钟内恢复受理且已确认提交零丢失。整站 60 分钟内恢复，数据库、对象、编排记录最差回退不超过 5 分钟。主告警故障切备用，5 分钟未确认升级。|单库 PITR 已通。HA 仅检查编排配置，缺跨故障域、整站恢复和告警确认演练。|
|M3 容量与质量|4 个工作区、20 个活动槽、每天 1,000 项，连续 72 小时共 3,000 项。只读、草稿、需审批占 70%、20%、10%，每小时 20 项集中提交，模拟审批 2 分钟内处理。受理 P95 ≤ 500 ms，详情 P95 ≤ 800 ms。核对积压、费用和回执，重复及未授权外发均为 0。另在批准预算内抽检 30 份报告，虚构来源为 0。|[Worker 并发设置](../app/orchestrator.py#L103) 每进程 5 槽，[HA 默认两个副本](../deploy/ha/compose.yaml#L151) 共 10 槽。压测前先补到 20 槽并核实实际并发。尚无合格窗口和抽检报告。|
|M4 内部试运行|通过 M3 后，开放一个内部工作区，限一个已授权渠道，未授权时只产草稿。连续 7 天每日核对费用、审批、渠道回执及异常，无未解决严重事故再扩面。|尚未进入。|
|30 天正式复核|[按 PRD 第 14 节统计](Agent-OS-PRD.md#L243)。从候选版本开始逐分钟提交并在 5 秒内读回，缺测算失败。受理可用率 ≥ 99.9%，30 天最多 43 个失败分钟。定时任务 60 秒内准点率 ≥ 99.5%，自动任务按到期日统计成功率 ≥ 99%，仅排除主动取消。|本机 8787 服务缺新版用户、备份和工具审批接口。旧版数据库巡检不能计入新版受理可用率。|

## 5. 测试记录与交付范围

- 全量运行在一次性 PostgreSQL 16 容器中完成，`TEST_POSTGRES_PITR=1` 下 110 项通过，无跳过，1 条 Starlette / AnyIO 弃用警告。另跑无 PostgreSQL 环境的基础套件为 105 项通过、5 项跳过，两个数字有重叠。
- [独立集成脚本](../scripts/pg-integration.sh) 完成 4 项 PostgreSQL 集成测试及 [真实时间点恢复演练](../scripts/pitr-drill.py)。恢复库保留基础备份前及备份后目标时间前的两条记录，排除目标时间后的第三条记录。
- 默认和 HA Compose 配置解析、`git diff --check` 通过。本次没有重启运行服务或部署候选版本。
- 本次测的是整个工作树。复验时已有 25 个已跟踪文件改动，另有 `deploy/ha/`、[012 迁移](../migrations/versions/012_tool_approvals.sql)、PostgreSQL 脚本和测试尚未纳入 Git。[调度器](../app/scheduler.py#L96) 已依赖新审批表，发布前应把这些文件与对应代码一起纳入候选提交，在干净检出上重新验证。

## 6. M3.1 修复交付与 C1 复验（2026-12-16）

本轮已按 A1–B3 完成代码、迁移、部署编排与回归用例。真实外发继续关闭，所有发送/模型用例使用模拟发送器或 `httpx` 替换。除原始失败用例固化外，新增回归覆盖迁移矩阵、旧键冲突、发送前复核、快照一致性、持久重试上限、熔断隔离、临时会话授权、巡检权限、审计脱敏、HA 共享卷与 WAL 清理。

|任务|验收条件对应实现|新增/更新回归证据|
|---|---|---|
|A1 升级与幂等|[db.py](../app/db.py) 仅接受原版 008 的已知 SHA-256 并核验实际表/索引结构，其他摘要与结构损坏均拒绝；`requests` 旧键迁移到 `default:` 时先建新键、同步 `commands.request_key` 再删旧键，新旧键并存返回 409；[main.py](../app/main.py) 运行期也检查旧键并按工作区隔离|[test_migrations.py](../tests/test_migrations.py)（空库/007/原 008/当前库/二次启动、坏摘要/坏结构拒绝、旧键重放与冲突、外键保留）、[test_m1.py](../tests/test_m1.py) 同键 100 并发仅一个运行与内容变化 409、[test_auth.py](../tests/test_auth.py) 跨工作区同键互不影响、PostgreSQL 集成并发幂等|
|A2 发送前检查|[tools.py](../app/tools.py) 与 [delivery.py](../app/delivery.py) 在派发前复核停发、运行状态、提交人权限、审批状态/摘要/过期、允许目标、输入 Schema 与预算；审批单唯一绑定，竞争与重复派发最多一次；未知回执冻结，成功/明确失败只结算一次，阻止时发送 0 次并释放费用|[test_tools.py](../tests/test_tools.py)（费用单次结算/未知保留、阻止零外发、暂停/取消/撤权/超额/审批竞争/同键重放/目标与 Schema、工具审批权限隔离）、[test_m2.py](../tests/test_m2.py)（停发/取消/撤权/预算复核、落盘丢失回执只投递一次、并发派发与审批竞争）|
|A3 备份与恢复|[backup.py](../app/backup.py) PostgreSQL 在 `REPEATABLE READ` 导出快照上同时执行导出与计数，SQLite 使用在线快照后计数；清单文件锁 + 原子替换；区分 `readable` 与 `restore_verified`，恢复先隔离校验/暂存，失败不替换业务库；PostgreSQL 行数核对覆盖运行、草稿摘要、审批、回执、收件箱等表|[test_backup.py](../tests/test_backup.py)（并发写入快照一致、并发备份清单不丢项、损坏/清单不符不替换目标、PITR 配置、HA 共享卷、WAL 源清理、异地镜像）、[test_backup_postgres.py](../tests/test_backup_postgres.py)（真实 PostgreSQL 16 往返及并发写入快照一致）|
|B1 模型调用|[gateway.py](../app/gateway.py) 按运行与阶段持久化主备共享总次数（含首次最多 5 次），重启与熔断冷却不重置；临时会话需 `workspaces.allow_session` 显式授权；熔断主键按工作区/供应商/路由/模型隔离；未知结果禁止自动重发；PostgreSQL advisory lock 串行化 token 额度预留|[test_gateway.py](../tests/test_gateway.py)（429 恢复、连续限流上限、重启/冷却不重置、主备共享次数、熔断隔离、未知结果冻结、两区两 Worker 十路并发额度不超支、临时会话授权隔离）、[test_credentials.py](../tests/test_credentials.py)（凭证轮换、熔断与探测、跨工作区绑定拒绝）|
|B2 身份与审计|[auth.py](../app/auth.py) 巡检服务仅保留 `monitor`/`probe` 能力且只读自身探针任务/产物，普通详情、下载与列表拒绝；平台管理员为显式 `users.platform_admin`，仅引导管理员自动置位；敏感输入幂等采用带密钥 HMAC，`audit_summary` 字段脱敏并屏蔽口令/密钥/摘要形态字符串；历史审计影响已登记到 [README](../README.md)|[test_auth.py](../tests/test_auth.py)（用户创建审计不含原文/摘要、变更输入 409、默认区管理员非平台管理员、平台管理员范围）、[test_credentials.py](../tests/test_credentials.py)（凭证写入/轮换审计不含原文与摘要、跨版本 409）、[test_monitor.py](../tests/test_monitor.py)（巡检仅读自身产物）、[test_tools.py](../tests/test_tools.py)（审批列表与操作权限隔离）|
|B3 部署与归档|[deploy/ha/compose.yaml](../deploy/ha/compose.yaml) 为 API 补齐 `MONITOR_FILE`/`BACKUP_DIR` 与共享卷，WAL 可写挂载并原子归档；[backup.py](../app/backup.py) WAL 同步使用唯一临时文件发布、只清理已退役/过期源段并保留 `.history`，基础备份优先 `BASE_BACKUP_URL` 直连主库，清单与已校验归档镜像到 `OFFSITE_BACKUP_DIR` 并清理过期异地副本；[deploy/ha/README.md](../deploy/ha/README.md) 记录切换、共享卷、基础备份来源与异地边界|[test_backup.py](../tests/test_backup.py)（HA 编排契约、双 API 副本读取一致备份清单与监控状态、WAL 不反复复制/清理后链可恢复、异地镜像与清理、基础备份 URL 优先）|

### C1 干净工作树复验记录

当前仓库未为 M3.1 创建候选提交，因此以干净临时副本运行（`rsync` 复制工作树，排除 `.git`、`.venv` 链接复用、`data`、缓存与生成文件），记录基线提交和工作树快照校验值如下：

- 基线提交：`f78833f690117e2aa7f1602492444f75fcc6b2d3`
- 工作树快照 SHA-256（全部受控及新增源码/测试/部署/文档文件的相对路径与内容排序聚合，排除 `.git`、`.venv`、`data`、缓存、生成文件和本复验报告自身）：`18318fd7df6bf7f1c375246354cb1b8ccdbd4b5d8c7d8dc33ecb1585b82fae25`
- SQLite 全套（干净副本）：`128 passed, 6 skipped, 1 warning in 7.09s`（整命令 7.52 秒）。6 项跳过均为需 PostgreSQL/PITR 环境变量的用例，已在下一项真实 PostgreSQL 16 运行中覆盖；仅有 1 条既有 Starlette/AnyIO 弃用警告。
- PostgreSQL 16 + 真实 Docker PITR（同一干净副本执行 `scripts/pg-integration.sh`）：集成测试 `5 passed, 1 warning in 5.50s`，整脚本 17.12 秒；使用镜像 `postgres:16-alpine`，镜像/仓库摘要 `sha256:16bc17c64a573ef34162af9298258d1aec548232985b33ed7b1eac33ba35c229`（`postgres@sha256:16bc17c64a573ef34162af9298258d1aec548232985b33ed7b1eac33ba35c229`）。
- PITR 演练运行编号/结果：基础备份 `base-20261216T134601-ce1669.pgbase.tar.gz`，基础 WAL LSN `0/2027E30`–`0/4000000`，故障注入目标时间 `2026-12-16 13:46:04.029123+00:00`，同步 WAL 段 5 个，恢复容器端口 `56755`；恢复库核对结果 `[[1, "before-base"], [2, "after-base-before-target"]]`，目标时间后的第 3 条记录被正确排除。
- 旧工作流重放与回退：干净全套中通过 [test_migrations.py](../tests/test_migrations.py) 的 007/原 008/旧请求键重放与冲突、[test_planner.py](../tests/test_planner.py) 的旧试跑请求键兼容、[test_m1.py](../tests/test_m1.py) 的发布版本保留旧任务配置、重启读回、暂停/取消/重跑命令，以及 [test_backup.py](../tests/test_backup.py) 的失败恢复不替换业务库与成功恢复核对。
- 默认与 HA Compose YAML 解析通过，`git diff --check` 通过；本轮未部署或重启运行中的服务，未调用付费模型或发送真实消息。

### PRD T01–T07、T09 可追溯结果

|PRD 用例|对应自动化证据|当前结果|
|---|---|---|
|T01 工作区、试跑、发布、审批、回滚、来源与回执|[test_auth.py](../tests/test_auth.py) 工作区与发布/审批隔离、[test_m1.py](../tests/test_m1.py) 试跑/发布/重启/命令/重跑、[test_auth.py](../tests/test_auth.py) 与 [test_m2.py](../tests/test_m2.py) 下载与来源/回执、[test_research.py](../tests/test_research.py) 来源与回执归档|通过（真实渠道关闭，使用模拟投递）|
|T02 同键 100 并发、终止派发、停机两天|[test_m1.py](../tests/test_m1.py#L58) 同键 100 并发与内容变化 409、[test_m2.py](../tests/test_m2.py#L228) 两天停机只补最近允许时段并记录跳过原因、[test_migrations.py](../tests/test_migrations.py#L119) 旧键重放与冲突|通过|
|T03 Worker 步骤提交前后失败与迟到提交接管|[test_m1.py](../tests/test_m1.py#L79) 提交后终止后接管、代次递增与旧代次写入失败、[test_planner.py](../tests/test_planner.py#L102) 阶段重启恢复与缓存不重复请求、[test_postgres_integration.py](../tests/test_postgres_integration.py#L122) PostgreSQL 并发领取只一次|通过（本机进程级故障注入；跨主机 3 分钟恢复演练归入 M3）|
|T04 并发批准/拒绝、变更、过期、自批、取消后批准|[test_m2.py](../tests/test_m2.py#L88) 并发批准/拒绝仅一次有效、[test_m2.py](../tests/test_m2.py#L96) 内容变化与过期、[test_m2.py](../tests/test_m2.py#L109) 取消后批准零外发、[test_auth.py](../tests/test_auth.py) 禁止自批、[test_tools.py](../tests/test_tools.py#L304) 工具审批竞争与停发/取消|通过|
|T05 渠道受理后丢回包，可查单补录与不可查单冻结|[test_m2.py](../tests/test_m2.py#L74) 丢回包后再次对账只投递一次并补录回执、[test_tools.py](../tests/test_tools.py#L200) 工具未知结果保留预留且不重发、[test_m2.py](../tests/test_m2.py#L109) 在途未知回执冻结|通过（模拟渠道）|
|T06 限流、连续失败、无进展与十路并发额度|[test_gateway.py](../tests/test_gateway.py#L222) 429 等待后同模型恢复、[test_gateway.py](../tests/test_gateway.py#L298) 重启/冷却不重置总次数上限、[test_gateway.py](../tests/test_gateway.py#L356) 主备共享上限、[test_gateway.py](../tests/test_gateway.py#L407) 两区两 Worker 十路并发额度不超支、[test_gateway.py](../tests/test_gateway.py#L114) 未知结果不重发、[test_m2.py](../tests/test_m2.py#L197) 预算并发、[test_gateway.py](../tests/test_gateway.py#L248) 临时会话显式授权与按区隔离|通过|
|T07 跨区读取、改变收件人、撤权、到期清理与密钥不入日志|[test_auth.py](../tests/test_auth.py) 跨工作区不可见、[test_memory.py](../tests/test_memory.py) 跨区检索拒绝与到期清理、[test_memory.py](../tests/test_memory.py#L85) 记忆内容与来源变更 409、[test_tools.py](../tests/test_tools.py) 越权审批/目标复核与变更内容拒绝、[test_auth.py](../tests/test_auth.py#L134) 与 [test_credentials.py](../tests/test_credentials.py#L210) 审计和幂等不留原文/摘要|通过（真实渠道关闭）|
|T09 三空来源成功无投递，两空一失败报告不完整|[test_m1.py](../tests/test_m1.py#L41) `empty` 成功零证据与 `partial_empty` 失败、[test_planner.py](../tests/test_planner.py#L39) 两来源失败/一来源失败与非完整来源核查、[test_m2.py](../tests/test_m2.py#L192) 空来源无审批投递|通过|
