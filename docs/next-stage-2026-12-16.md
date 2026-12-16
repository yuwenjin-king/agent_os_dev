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
| P1 | MCP 工具管理中心 | `app/tools.py` 工具注册/版本/启停、允许主机、超时/费用/幂等元数据、L3 审批令牌、调用记录与未知结果冻结；迁移 011 | `tests/test_tools.py` |

## 迁移与兼容

- 新增迁移：`008_auth.sql`、`009_model_gateway.sql`、`010_memory.sql`、`011_tools.sql`。既有迁移摘要不修改。
- 初始样例数据在全部迁移执行后写入，适配新增工作区列；既有数据库升级默认归入 `default` 工作区。
- 本地开发默认 `AUTH_REQUIRED=0`，所有旧接口测试与冒烟流程保持可用；启用认证后可同时使用 Cookie 会话与 Bearer Token。
- Compose 新增 `backup` 服务，API 挂载独立备份卷；镜像安装 `postgresql-client` 供 `pg_dump/pg_restore` 使用。

## 验收与操作摘要

1. **故障发现**：配置 `ALERT_WEBHOOK_PRIMARY/BACKUP`，停止 Worker，核对主渠道告警、5 分钟升级备班与恢复通知；配置 `REMOTE_MONITORS` 模拟远端不可达核对跨主机告警。
2. **恢复验证**：`python -m app.backup run` 生成备份；`verify` 校验摘要与行数；在隔离目标执行 `restore --confirm` 并对比任务数与草稿摘要；每月重复并记录恢复耗时。
3. **凭证与熔断**：设置 `CREDENTIAL_KEY`，在管理中心录入长期凭证并轮换；模拟同一模型连续 429/503 验证 60 秒熔断、单探测恢复与故障切换绕行。
4. **权限隔离**：设置 `AUTH_REQUIRED=1` 与初始管理员口令，创建工作区和操作员/只读账号，验证跨工作区不可见、只读不可写、禁止审批本人任务与审计脱敏。
5. **记忆与工具**：写入带到期日的记忆验证跨工作区不可检索与到期清理；注册 L1-L3 工具并验证 L4 拒绝、允许目标校验、幂等重放与超时冻结。

## 仍需生产化的工作

- 持续 WAL 归档与时间点恢复（PITR）、跨故障域数据库切换、恢复时人工重放删除清单。
- 值班系统人工确认回调与真实渠道联调；当前升级依赖超时未恢复而非显式确认。
- pgvector 索引与外部嵌入模型；MCP stdio/SSE 传输、输入 Schema 强制校验、工具费用接入账本扣减。
- Temporal 生产集群、对象存储、多主机实际部署与 72 小时压测/7 天试运行验收。
