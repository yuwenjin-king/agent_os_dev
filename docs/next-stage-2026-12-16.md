# Agent OS 下一阶段开发与验收记录

日期：2026 年 12 月 16 日。依据 [需求文档](Agent-OS-PRD.md)、[运行说明](../README.md) 与当前代码，本轮完成以下 P0/P1 模块的落地实现。默认本地单用户模式保持兼容，生产化差距在文末列出。

## 交付清单

| 优先级 | 模块 | 实现要点 | 自动化测试 |
|---|---|---|---|
| P0 | 数据库自动备份与恢复 | `app/backup.py` 定时备份服务（SQLite 在线快照 / PostgreSQL `pg_dump`+`pg_restore --list`）、gzip+SHA-256 清单、30 天轮换、隔离校验与 CLI 恢复；`app/backup_api.py` 管理员接口；Compose `backup` 服务与 `backup-data` 卷 | `tests/test_backup.py` |
| P0 | 外部告警通知与跨主机监控 | `app/monitor.py` 主备 Webhook 外发、失败重试、紧急告警 5 分钟升级、恢复通知；`REMOTE_MONITORS` 轮询远端快照并在 2 分钟后告警；状态不保存密钥 | `tests/test_monitor_external.py`、`tests/test_monitor.py` |
| P0 | 模型长期凭证管理与熔断 | `app/vault.py` 标准库加密；`app/credentials.py` 写-only 凭证 CRUD/轮换/停用与审计脱敏；`app/gateway.py` 会话或长期凭证解析、连续失败熔断 60 秒与单次半开探测、故障切换跳过熔断路由 | `tests/test_credentials.py`、`tests/test_gateway.py` |
| P0 | 用户认证与权限隔离 | `app/auth.py` PBKDF2 口令、会话 Cookie/Bearer、角色能力、工作区隔离、禁止自批、只追加审计；迁移 008 给业务表增加工作区与创建人列 | `tests/test_auth.py` |
| P1 | 长期记忆与向量知识库 | `app/memory.py` 分块、128 维本地哈希向量、余弦检索、工作区隔离、到期清理、草稿显式入库；迁移 010 | `tests/test_memory.py` |
| P1 | MCP 工具管理中心 | `app/tools.py` 工具注册/版本/启停、允许主机、超时/费用/幂等元数据、L3 两步独立审批（绑定工具版本/修订/输入摘要、单人一次、变更撤销）、调用记录与未知结果冻结；迁移 011/012 | `tests/test_tools.py` |

## 迁移与兼容

- 新增迁移：`008_auth.sql`、`009_model_gateway.sql`、`010_memory.sql`、`011_tools.sql`、`012_tool_approvals.sql`。008 的会话索引名避开 PostgreSQL 保留字 `session_user`。
- 初始样例数据在全部迁移执行后写入，适配新增工作区列；既有数据库升级默认归入 `default` 工作区。
- 本地开发默认 `AUTH_REQUIRED=0`，所有旧接口测试与冒烟流程保持可用；启用认证后可同时使用 Cookie 会话与 Bearer Token。
- Compose 新增 `backup` 与 `wal` 服务，API 挂载独立备份卷，PostgreSQL 开启 WAL 连续归档；镜像从 PGDG 安装 PostgreSQL 16 客户端供 `pg_dump/pg_restore/pg_basebackup` 使用，与数据库服务版本一致。
- PostgreSQL 恢复修复为 `pg_restore --clean --if-exists --no-owner --no-privileges --single-transaction <目标连接参数> <归档文件>`，恢复后按清单核对表行数；`tests/test_backup_postgres.py` 使用真实 PostgreSQL 创建隔离源/目标库完成备份、校验与覆盖恢复测试。
- 版本化写操作与工具调用将版本/修订号、完整内容和非敏感摘要纳入幂等键摘要；非默认工作区管理员不能创建其他工作区账号，备份与全局派发开关仅默认工作区管理员可用，模型用量、token 额度与绑定凭证按工作区隔离。

## 验收与操作摘要

1. **故障发现**：配置 `ALERT_WEBHOOK_PRIMARY/BACKUP`，停止 Worker，核对主渠道告警、5 分钟升级备班与恢复通知；配置 `REMOTE_MONITORS` 模拟远端不可达核对跨主机告警。
2. **恢复验证**：`python -m app.backup run` 生成备份；`verify` 校验摘要；在隔离目标执行 `restore --confirm` 并对比任务数、关键数据与草稿摘要；运行 `TEST_POSTGRES_URL=... pytest -q tests/test_backup_postgres.py` 验证真实 PostgreSQL 恢复；每月重复并记录恢复耗时。
3. **凭证与熔断**：设置 `CREDENTIAL_KEY`，在管理中心录入长期凭证并轮换；模拟同一模型连续 429/503 验证 60 秒熔断、单探测恢复与故障切换绕行。
4. **权限隔离**：设置 `AUTH_REQUIRED=1` 与初始管理员口令，创建工作区和操作员/只读账号，验证跨工作区不可见、只读不可写、禁止审批本人任务与审计脱敏。
5. **记忆与工具**：写入带到期日的记忆验证跨工作区不可检索与到期清理；注册 L1-L3 工具并验证 L4 拒绝、允许目标校验、幂等重放、跨版本请求键冲突、L3 申请/独立审批/一次性消耗与审批撤销，以及超时冻结。

## 生产加固（同日第二轮）

- 模型重试：等待/冷却后的 `UNAVAILABLE` 运行可重新选择主模型或备选模型，避免重试后直接失败；保持结果未知冻结与熔断半开探测。
- 认证巡检：monitor 下载草稿校验携带 `X-Monitor-Token`，`AUTH_REQUIRED=1` 端到端巡检通过；登录失败审计按账号所属工作区记录。
- 预算隔离：模拟账本与在线 token 额度按工作区隔离，新增跨工作区回归测试。
- PostgreSQL 自动化集成测试：`tests/test_postgres_integration.py`、`tests/test_backup_postgres.py`、`tests/test_postgres_pitr.py` 与 `scripts/pg-integration.sh` 覆盖迁移、并发幂等、工作区隔离、任务领取、备份恢复及 PITR。
- WAL 连续归档与 PITR：Compose PostgreSQL 开启 `archive_mode=on` 与共享 WAL 卷，`wal` 服务同步完整 WAL 段；`app.backup` 支持 `create_base_backup`、`sync_wal_archive`、`prune_wal`、`pitr_restore` 与 CLI；`scripts/pitr-drill.py` 使用真实 Docker PostgreSQL 16 验证；迁移到目标时间前后的数据可见性正确。
- 多实例高可用部署：`deploy/ha/` 提供 Nginx 边缘负载均衡、API/Worker 多副本、repmgr 主备与 pgpool 路由、WAL/备份共享卷及故障切换说明。

## M3.1 生产可靠性修复（2026-12-16）

| 任务 | 落地要点 | 回归测试 |
|---|---|---|
| A1 升级与幂等 | 迁移仅接受原版 008 已知摘要并校验实际结构，其他摘要仍拒绝；默认区旧请求键迁移保留 `commands.request_key` 外键，新旧键并存时返回 409；同键并发仅生成一个运行，跨工作区键隔离 | `tests/test_migrations.py`、`tests/test_m1.py::test_idempotent`、`tests/test_auth.py::test_workspace_isolation_roles_and_self_approval`、`tests/test_postgres_integration.py` |
| A2 发送前检查 | 工具与投递派发前复核停发、运行状态、权限、审批/目标/Schema、额度；审批竞争与重复派发最多一次；未知结果冻结；失败释放费用、成功/明确失败仅结算一次，禁止场景 0 外发 | `tests/test_tools.py`、`tests/test_m2.py` |
| A3 备份与恢复 | PostgreSQL 导出与计数同一 `REPEATABLE READ` 快照；SQLite 在线快照计数一致；清单文件锁与原子替换；区分可读与隔离恢复验证，损坏或清单不符不替换业务库 | `tests/test_backup.py`、`tests/test_backup_postgres.py` |
| B1 模型调用 | 按运行与阶段持久化主备总次数上限 5（含首次），重启与熔断冷却不重置；临时会话需 `workspaces.allow_session` 显式授权；熔断按工作区/供应商/路由/模型隔离；未知结果禁止自动重发；PostgreSQL advisory lock 串行化工作区 token 预留 | `tests/test_gateway.py`、`tests/test_credentials.py` |
| B2 身份与审计 | 巡检服务身份仅可读巡检接口及自身探针任务产物，普通任务详情/下载拒绝；平台管理员为显式字段，仅引导管理员自动获得；敏感输入幂等比对使用带密钥 HMAC，审计摘要脱敏且不含原文或可比对摘要；历史审计影响写入 README | `tests/test_auth.py`、`tests/test_credentials.py`、`tests/test_monitor.py`、`tests/test_tools.py` |
| B3 部署与归档 | HA API 共享 `monitor-data`/`backup-data` 卷与环境变量；WAL 原子发布、安全清理源段并保留 `.history`；基础备份优先 `BASE_BACKUP_URL` 直连主库；清单与已验证归档异步/同步镜像到 `OFFSITE_BACKUP_DIR` | `tests/test_backup.py`、`tests/test_backup_postgres.py` |
| C1 发布复验 | 固化失败用例并在独立工作树快照中运行 SQLite 全套、PostgreSQL 16 集成、真实 Docker PITR、旧工作流重放与回退测试；证据见 `docs/recheck-and-next-stage-2026-12-16.md` 第 6 节 | 全部测试及 `scripts/pg-integration.sh` |

## 仍需生产化的工作

- 跨故障域数据库切换与异地备份/WAL 复制；`deploy/ha` 为单机多实例参考编排，生产需使用托管/跨可用区数据库与 HA Temporal，并完成真实故障演练。
- 恢复时人工重放删除清单；恢复实例提升后的回执/外发记录核对。
- 值班系统人工确认回调与真实渠道联调；当前升级依赖超时未恢复而非显式确认。
- pgvector 索引与外部嵌入模型；MCP stdio/SSE 传输与完整 JSON Schema 关键字（当前已实现常用子集校验与工具费用预留/结算）。
- Temporal 生产集群、对象存储、多主机实际部署与 72 小时压测/7 天试运行验收。
