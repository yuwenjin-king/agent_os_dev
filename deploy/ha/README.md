# 多实例高可用部署

本目录提供可验证的 HA 参考编排 `compose.yaml`，在单台 Docker 主机上运行多实例进程与数据库主备；跨故障域生产环境应将数据库和 Temporal 替换为托管或独立集群，并在各节点复用同一镜像和无状态配置。

## 拓扑

| 组件 | 实例 | 说明 |
|---|---|---|
| `edge` | 1 | Nginx 反向代理，使用 Docker DNS 动态发现所有 `api` 副本，失败自动重试下一实例 |
| `api` | 2+ | 无状态 API/控制台，会话与幂等键保存在数据库；通过 `--scale api=N` 扩展。所有副本共享只读 `monitor-data` 与 `backup-data` 卷，`/v1/monitor` 与 `/v1/backups` 读取同一份监控状态和备份清单 |
| `worker` | 2+ | Temporal Worker + SQL 派发器，PostgreSQL `FOR UPDATE SKIP LOCKED` 保证任务只领取一次 |
| `pg-0` / `pg-1` | 2 | PostgreSQL 16 流复制主备（repmgr），自动选举与切换；`archive_command` 以临时文件 + 原子重命名发布完整 WAL 段 |
| `pgpool` | 1 | PostgreSQL 连接代理，健康检查后端并路由到主库，API/Worker 只连接它 |
| `wal` | 1 | 以可写方式挂载 `wal-archive`，把完整 WAL 段同步到 `backup-data/wal`；只清理已退役或过期的源段，始终保留 `.history` 时间线文件 |
| `backup` | 1 | 定期逻辑备份（经 pgpool）；物理 PITR 基础备份通过 `BASE_BACKUP_URL` 直接连接当前主库，并把清单与已验证归档镜像到 `OFFSITE_BACKUP_DIR` 绑定的 `OFFSITE_HOST_DIR` |
| `monitor` | 1 | 独立巡检进程；跨主机可用性通过 `REMOTE_MONITORS` 与外部 Webhook 覆盖 |
| `temporal` | 可选 | 仅供本地联调的 `--profile local-temporal`；生产必须配置外部 HA Temporal 地址 |

## 启动

```sh
# 在仓库根目录 .env 中额外设置 REPMGR_PASSWORD 与 PGPOOL_ADMIN_PASSWORD
docker compose --env-file .env -f deploy/ha/compose.yaml up -d --build \
  --scale api=2 --scale worker=2
curl -fsS http://127.0.0.1:8787/health
```

本地没有 HA Temporal 时，可临时启用开发服务器（不具备高可用）：

```sh
docker compose --env-file .env -f deploy/ha/compose.yaml \
  --profile local-temporal up -d --build --scale api=2 --scale worker=2
```

生产部署时设置 `TEMPORAL_ADDRESS` 指向 Temporal Cloud 或独立 HA 集群，不启用 `local-temporal` profile。

## 数据库受控切换演练

在仓库根目录执行以下命令。演练使用本机 Docker、`postgres:16-alpine` 和项目 Python 环境。脚本只使用自己创建的随机命名网络、两个新容器和回环端口，退出时回收临时容器、匿名卷及网络。它不读取业务数据库作为演练目标。

```sh
.venv/bin/python scripts/pg-failover-drill.py
# 也可单独运行对应的验收用例
TEST_POSTGRES_FAILOVER=1 .venv/bin/python -m pytest -q tests/test_postgres_pitr.py -k primary_crash
```

1. 从临时主库制作物理副本，检查流复制的同步状态及提交设置。通过同一个 FastAPI 进程提交 20 个不同键的合成任务。关闭内嵌 Worker，任务保留在队列中。
2. 终止临时主库并确认它已停止。检查就绪探针和新任务提交均返回 503。仅在旧主已隔离后受控提升副本。
3. 原 API 通过 libpq 多主机连接与 `target_session_attrs=read-write` 重新连接。用故障窗口中的原请求键重试并确认新任务受理。从发起故障到新任务受理须不超过 300 秒。
4. 逐一读取并重放旧请求，要求全部返回原编号，变更内容复用旧键返回 409。核对 21 条测试任务和唯一编号，任何缺失或重复均判失败。

该演练直接连接 PostgreSQL，使用进程内 HTTP 测试客户端。它覆盖单机受控提升、连接池恢复、持久化和去重。实际编排中的 repmgr 自动选主、Pgpool 路由、跨故障域复制、反向代理和整站恢复仍需单独验证。两节点同步复制在副本不可用时可能阻塞提交，不能直接将演练参数套用到生产环境。

### 探针与客户端行为

- `/health` 保留数据库可读性检查。HA 的入口和 API 健康检查使用 `/ready`。它读取控制记录并在回滚事务中执行影响零行的更新。数据库只读时返回 503，不会改动任务或创建巡检样本。这个检查不能证明同步提交延迟达标。
- 数据库连接中断时服务端不会自动重放写操作。收到带 `retryable=true` 的 503 时，可按照 `Retry-After` 等待，并以相同内容和原请求键重试 `POST /v1/runs`。不要为同一次提交生成新键。工具调用等未知结果需先查回执。

## 故障与切换检查

1. **API 实例故障**　在隔离环境中仅停止一个指定的 API 副本，轮询入口 `/ready` 并提交合成任务，核对其余副本能否继续受理。
2. **Worker 故障**：停掉一个 worker，任务租约到期后由另一个 worker 接管；PostgreSQL `FOR UPDATE SKIP LOCKED` 与运行 `generation` 确保不重复提交。
3. **数据库主库故障**　在隔离环境中先确认同步副本、已确认提交清单及旧主隔离机制。注入故障后分别记录 repmgr 选主、Pgpool 路由、入口恢复受理的时间，核对无丢失后再让原主以备库身份加入。
4. **会话与凭证**：多 Worker 不共享 `/run/agent-session` 临时目录；HA 模式下使用数据库中的长期模型凭证（`CREDENTIAL_KEY`），避免短会话凭据只存在于单个 Worker。
5. **备份与 PITR**：`backup` 与 `wal` 共享 `backup-data` 卷；WAL 归档卷同时挂载到 PostgreSQL 节点，归档命令写入 `/wal-archive`，`wal` 服务需要可写挂载才能发布临时文件并安全清理源目录中的过期段。时间点恢复使用 `python -m app.backup pitr-restore`，并在隔离实例挂载 `backup-data/wal` 到 `/wal-archive` 后启动校验。
6. **HA API 一致性**：`api` 副本共享 `monitor-data`/`backup-data` 卷和相同环境变量，任一副本生成的备份清单、监控快照在其余副本读取结果一致；`backup` 容器更新清单时使用文件锁和原子替换，避免并发写入丢项。
7. **异地副本与基础备份来源**：在 `.env` 设置 `BASE_BACKUP_URL` 指向当前主库直连地址（默认 `pg-0:5432`，切换后应更新为主库节点），并设置 `OFFSITE_HOST_DIR` 到宿主机独立磁盘路径；备份服务会把清单和已验证归档同步到 `OFFSITE_BACKUP_DIR`，清理过期归档时同步移除异地旧副本。跨故障域部署仍建议由宿主机任务把该目录复制到对象存储或另一故障域。

## 边界

- Compose 适合单机多实例与演练；跨主机容灾需使用 Kubernetes/编排平台或云托管 PostgreSQL/Temporal，并让各 API/Worker 实例跨故障域分布。
- `pgpool` 与 `monitor` 当前为单实例（容器自动重启）；生产应将 `pgpool` 置于负载均衡后或使用云数据库代理，并通过 `REMOTE_MONITORS` 从独立主机巡检。
- WAL 归档目录与基础备份需按 `BACKUP_KEEP_DAYS` 轮换；生产还应将 `backup-data` 或 `OFFSITE_BACKUP_DIR` 复制到独立对象存储或异地存储。当前编排验证的是单机多实例与共享卷一致性，不代表已经完成跨故障域切换或整站恢复演练。
