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

## 故障与切换检查

1. **API 实例故障**：`docker compose ... kill api` 后轮询 `/health`，`edge` 应自动转发到其余副本；重新 `--scale api=2` 恢复。
2. **Worker 故障**：停掉一个 worker，任务租约到期后由另一个 worker 接管；PostgreSQL `FOR UPDATE SKIP LOCKED` 与运行 `generation` 确保不重复提交。
3. **数据库主库故障**：`docker ... kill pg-0`，repmgr 提升 `pg-1`，`pgpool` 健康检查把连接切到新主库；API 重试请求即可继续。恢复 `pg-0` 后检查它重新作为备库加入。
4. **会话与凭证**：多 Worker 不共享 `/run/agent-session` 临时目录；HA 模式下使用数据库中的长期模型凭证（`CREDENTIAL_KEY`），避免短会话凭据只存在于单个 Worker。
5. **备份与 PITR**：`backup` 与 `wal` 共享 `backup-data` 卷；WAL 归档卷同时挂载到 PostgreSQL 节点，归档命令写入 `/wal-archive`，`wal` 服务需要可写挂载才能发布临时文件并安全清理源目录中的过期段。时间点恢复使用 `python -m app.backup pitr-restore`，并在隔离实例挂载 `backup-data/wal` 到 `/wal-archive` 后启动校验。
6. **HA API 一致性**：`api` 副本共享 `monitor-data`/`backup-data` 卷和相同环境变量，任一副本生成的备份清单、监控快照在其余副本读取结果一致；`backup` 容器更新清单时使用文件锁和原子替换，避免并发写入丢项。
7. **异地副本与基础备份来源**：在 `.env` 设置 `BASE_BACKUP_URL` 指向当前主库直连地址（默认 `pg-0:5432`，切换后应更新为主库节点），并设置 `OFFSITE_HOST_DIR` 到宿主机独立磁盘路径；备份服务会把清单和已验证归档同步到 `OFFSITE_BACKUP_DIR`，清理过期归档时同步移除异地旧副本。跨故障域部署仍建议由宿主机任务把该目录复制到对象存储或另一故障域。

## 边界

- Compose 适合单机多实例与演练；跨主机容灾需使用 Kubernetes/编排平台或云托管 PostgreSQL/Temporal，并让各 API/Worker 实例跨故障域分布。
- `pgpool` 与 `monitor` 当前为单实例（容器自动重启）；生产应将 `pgpool` 置于负载均衡后或使用云数据库代理，并通过 `REMOTE_MONITORS` 从独立主机巡检。
- WAL 归档目录与基础备份需按 `BACKUP_KEEP_DAYS` 轮换；生产还应将 `backup-data` 或 `OFFSITE_BACKUP_DIR` 复制到独立对象存储或异地存储。当前编排验证的是单机多实例与共享卷一致性，不代表已经完成跨故障域切换或整站恢复演练。
