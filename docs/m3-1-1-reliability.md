# M3.1.1 升级检查与故障演练

2026-12-17 · 旧版本 `786dde8` · 本地工作树验证

## 升级顺序

1. 核对所有服务使用的数据库、时区、`BOOTSTRAP_ADMIN_USER` 和摘要密钥。多副本共享稳定的 `SENSITIVE_DIGEST_KEY`。未独立配置时可沿用 `CREDENTIAL_KEY`，轮换前应评估对敏感输入幂等判断的影响。
2. 保存可恢复的旧版业务库、Temporal 历史和相关配置。先在隔离副本验证迁移。切换时暂停入口写入和派发，清点未决投递、模型调用与工具费用。旧版写入 `ledger`、`tool_charges`，新版写入 `cost_entries`，升级期间避免混用两个版本的写入进程。
3. 将 [014](../migrations/versions/014_m3_1_1_reliability.sql)、[015](../migrations/versions/015_session_availability.sql) 和应用一起发布。API 和 Worker 启动时在事务中执行迁移，014 首次执行时导入历史账目。原版 008 仅接受已知摘要并核验结构。不要手改已执行迁移文件或关闭摘要校验。
4. 核对管理员、任务、费用、命令引用与冲突记录。先执行合成任务，验证停发、审批、回执和预算，再按工作区恢复派发。遇到已受理任务丢失、重复投递或预算异常时立即停发，按动作流水对账。回退前核对快照之后发生的写入和外部回执，未确认动作继续冻结。旧应用直接指向新库会读到过时账目。

### 只读核对

```sql
SELECT name FROM migrations ORDER BY name;
SELECT username, enabled, platform_admin_source
FROM users WHERE platform_admin=1;
SELECT workspace_id, count(*) AS conflicts
FROM requests WHERE conflicted=1 GROUP BY workspace_id;
SELECT count(*) AS orphan_commands FROM commands c
LEFT JOIN requests r ON c.request_key=r.key WHERE r.key IS NULL;
SELECT workspace_id, day, kind, state, sum(cents) AS total
FROM cost_entries GROUP BY workspace_id,day,kind,state;
```

- 008 前的请求键全部按原始字符串处理，包括 `default:` 开头的键。已采用工作区前缀的旧库，遇到两条记录映射到同一工作区和原始键时，保留原记录并返回 409。历史上已经误合并或删除的记录仍需借助备份和业务流水核对。
- 013 旧权限首次迁移时优先保留指定的、已启用的原平台管理员。只有一个合格账号时保留该账号。没有可用账号或存在多个候选且无法确认时，事务中止。核对旧库并指定有效的引导管理员后再迁移。可通过 `POST /v1/users/{user_id}/platform-admin` 显式授权或撤销。最后一个可用平台管理员不可撤销。
- 合成任务的本地模拟生成费为 2 分，工具按配置价格计费。已结算、预留和未知结果冻结金额都占用预算。日额度按上海日期统计，任务额度累计整个运行。在线模型另计 token。公开调研本地处理、离线回放和模拟收件箱不加收生成费。
- Worker 默认用主机名和进程号区分，也支持设置唯一的 `AGENT_WORKER_ID`。心跳超过 15 秒的 Worker 不再接受新会话绑定。短暂失联不会使原计划立刻停用。会话文件消失后立刻停止新绑定，给已有计划最多 60 秒恢复窗口，且不超过原会话到期时间。实际调用前仍检查本地会话。跨主机持续运行优先使用工作区长期凭证。
- 清单无法解析时，异地同步保留原文件，核对已知 SHA-256，尝试从有效一侧修复。未知归档保留待核对，只有保留策略明确标记过期的文件可从异地清除。WAL 源目录通过 `init-wal` 设置为 2770。默认编排和 HA 编排中，清理进程分别加入归档组 70 和 1001。升级时应让初始化服务完成并重建清理容器以取得新组权限。

## 复验方法

在项目根目录运行。需要本地 Python 依赖和 Docker。未指定 `TEST_POSTGRES_URL` 时，集成脚本启动临时 PostgreSQL 16。Temporal 演练依赖本地 Git 对象 `786dde8` 和镜像 `temporalio/temporal:1.4.1`，使用随机回环端口和临时 SQLite 数据库，只终止脚本自己启动的旧版子进程。

```sh
.venv/bin/python -m pytest -q
env -u TEST_POSTGRES_URL sh scripts/pg-integration.sh
.venv/bin/python scripts/temporal-drill.py
```

## 本轮结果

- 项目 147 项和仓库外两组历史复验 23 项，共 170 项通过，无跳过。包含真实 PostgreSQL 16、Docker PITR、并发预留、审批和跨版本重放。保留一条 Starlette / AnyIO 弃用警告。
- 默认和 HA Compose 配置解析通过。两个独立 Linux 容器以 UID 65534 和对应补充组测试，均能读取模拟归档、删除过期文件并保留有效文件。
- [Temporal 演练](../scripts/temporal-drill.py) 同时运行两条旧版合成任务，分别在第三步写入前后阻塞并终止旧 Worker。保留实际租约和活动超时，迁移后在 **122.01 秒**内完成两条任务。两条历史均在当前工作流代码上重放成功，旧代次写入均被拒绝。

|运行编号|故障时已提交步骤|接管代次|最终步骤|结算|
|---|---:|---:|---:|---:|
|`4e10a1606cb84ecbba7c4e8692bca4f6`|2|2|4|2 分，1 笔|
|`9c0b4e64374b40af8a7f3b87589578ab`|3|2|4|2 分，1 笔|

该演练使用单机临时环境、模拟模型与收件箱。未演练跨故障域主库切换、全站恢复、生产回退或真实渠道投递。后续按 [PRD 第 13 至 16 节](Agent-OS-PRD.md#L232) 完成故障演练、72 小时容量测试、7 天试运行和 30 天服务指标复核。
