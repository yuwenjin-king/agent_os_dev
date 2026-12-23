# Agent OS 真实数据源与 AI_Sales 接入使用指南

本文档说明如何在 Agent OS 中配置和使用**自定义真实数据源**（RSS 2.0 / Atom 1.0、通用认证 JSON API、以及原生 `AI_Sales` CRM 适配器），涵盖控制台操作、命令行一键接入、REST API 规范与常见问题排查。

---

## 1. 能力概览与安全边界

Agent OS 保留原有的 4 个内置公开订阅源（`openai`、`hf`、`ithome`、`tc`），并在工作区维度新增可动态管理的 `data_sources` 数据源体系：

| 类型 (`kind`) | 适用场景 | 核心能力 |
|---|---|---|
| `ai_sales` | 对接企业销售数字员工平台 `AI_Sales` | 原生适配 6 种 CRM 数据集（商机漏斗、管理驾驶舱、优先跟进队列、客户动态、知识库、总览），自动保留精确金额/超期天数与直达客户画像的溯源链接，不拉取邮件正文 |
| `json_api` | 对接内部 BI、ERP、CRM、工单或外部 JSON 接口 | 支持点路径提取数组与字段映射、静态查询参数、Bearer / 自定义请求头认证 |
| `rss` | 对接真实公开或内网订阅源 | 同时支持 **RSS 2.0** 与 **Atom 1.0**（如 arXiv、GitHub Blog、Cloudflare Blog、Hacker News），支持 `allowed_hosts` 与外链摘要模式 |

### 内置安全与防幻觉保障
- **凭据加密只写**：`auth_token` 使用 `CREDENTIAL_KEY` 通过 `app/vault.py` 加密落库，API 仅返回末四位 `key_hint`；执行期仅在 HTTP 请求瞬间内存中解密，**绝不写入** `runs.checkpoint`、`steps`、`artifacts` 或 `audit_log`。
- **工作区隔离与 RBAC**：启用 `AUTH_REQUIRED=1` 后，只有本工作区 `admin` 可创建/修改/轮换/测试数据源，`operator` / `viewer` 可在调研中使用已启用源，跨工作区完全不可见。
- **防 SSRF 与防幻觉**：`rss` 仅允许 HTTPS，禁止凭据与路径穿越；开启 `allow_external_links` 时屏蔽内网/回环 IP 且不抓取第三方网页正文；所有接口数值进入简报前须通过出处逐字校验，在线模型仅可生成建议，不可篡改原始金额、日期或统计口径。

---

## 2. 前置准备

### 2.1 启动 Agent OS
确保环境变量中已配置至少 16 位长度的 `CREDENTIAL_KEY`（用于加密存储外部数据源 Token）：

- **Docker Compose 模式**：首次运行已自动在 `.env` 中生成 `CREDENTIAL_KEY`，直接启动即可：
  ```sh
  docker compose up -d --build --wait
  ```
  控制台地址：`http://127.0.0.1:8787/`

- **轻量本地开发模式（SQLite）**：
  ```sh
  export CREDENTIAL_KEY="dev-credential-key-please-change-123456"
  .venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8788
  ```
  控制台地址：`http://127.0.0.1:8788/`

### 2.2 启动 AI_Sales 并准备 API Token（如需对接 AI_Sales）
在 `/Users/ywj/Documents/codex_pro/AI_Sales` 目录启动服务（默认端口 `5088`）：
```sh
python app.py
```

根据运行模式选择鉴权方式：
- **注册企业模式（推荐生产/试点）**：登录 `AI_Sales` 工作台 → 在企业治理 / API Token 管理页创建一个**只读权限（`read`）** Token，形如 `ais_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx`。
- **本地匿名演示空间模式**：若仅测试 `AI_Sales` 默认演示数据，可直接留空 Token。

---

## 3. 方式一：命令行一键接入（推荐最快上手）

使用仓库内置脚本 [scripts/connect_ai_sales.py](../scripts/connect_ai_sales.py)（仅依赖 Python 标准库），一键注册 `AI_Sales` 4 个预置数据源、测试连通性并直接跑出一份销售简报：

```sh
# 1) 连接 AI_Sales 注册企业（带只读 API Token），同时注册公开真实 RSS 并立即试跑一份销售简报
.venv/bin/python scripts/connect_ai_sales.py \
  --agent-os http://127.0.0.1:8787 \
  --ai-sales http://127.0.0.1:5088 \
  --sales-token "ais_你的只读Token" \
  --with-rss \
  --run-brief

# 2) 连接 AI_Sales 本地演示空间（无需 Token）
.venv/bin/python scripts/connect_ai_sales.py \
  --agent-os http://127.0.0.1:8788 \
  --ai-sales http://127.0.0.1:5088 \
  --run-brief
```

### 常用参数说明

| 参数 | 环境变量 | 说明 |
|---|---|---|
| `--agent-os` | `AGENT_OS_URL` | Agent OS 地址，默认 `http://127.0.0.1:8787` |
| `--ai-sales` | `AI_SALES_URL` | AI_Sales 地址，默认 `http://127.0.0.1:5088` |
| `--sales-token` | `AI_SALES_TOKEN` | AI_Sales 企业只读 API Token（`ais_...`），演示模式可省略 |
| `--agent-token` | `AGENT_OS_TOKEN` | Agent OS 开启 `AUTH_REQUIRED=1` 时的管理员 Bearer Token |
| `--with-rss` | — | 额外注册 4 个预置公开真实 RSS（arXiv cs.AI、GitHub Blog、Cloudflare Blog、Hacker News） |
| `--run-brief` | — | 注册并测通后，自动提交一次自适应销售管线简报试跑并打印成稿 |

> 脚本支持幂等重复执行：若数据源编号已存在，会自动携带 `If-Match` 执行更新、轮换凭据并重新启用。

---

## 4. 方式二：控制台图形界面操作

### 4.1 注册与测试数据源
1. 打开 Agent OS 控制台，点击左侧「**管理中心 → 数据源**」。
2. 在顶部「**快速预置数据源**」中点击所需模板（例如 `AI Sales 商机漏斗`、`AI Sales 管理驾驶舱`、`AI Sales 优先跟进队列` 或 `arXiv cs.AI`），表单会自动填好编号、类型、配置 JSON 与亲和关键词。
3. 按需修改「地址」（如 `http://127.0.0.1:5088` 或企业内网 HTTPS 地址），在「认证凭据」框中填入 `AI_Sales` 的 `ais_...` Token（只写加密保存）。
4. 点击「**保存数据源**」，在下方列表中点击该源的「**测试**」，页面将实时显示本次拉取到的条数与前 3 条样例摘要。
5. 后续可随时在列表中点击「**停用 / 启用**」或「**更新凭据**」进行无感轮换。

### 4.2 创建每日销售 / 行业简报并设置定时任务
1. 点击左侧「**公开调研 → ＋ 新建调研**」。
2. 填写简报名称与目标，例如：
   - 名称：`AI Sales 每日销售简报`
   - 研究目标：`跟踪销售商机超期、优先跟进客户与管理驾驶舱风险`
3. 在数据源列表中**至少勾选 2 个来源**（最多 8 个），例如勾选：
   - `AI Sales 商机漏斗`
   - `AI Sales 管理驾驶舱`
   - `AI Sales 优先跟进队列`
4. 检索策略建议选择「**自适应**」（系统会根据亲和关键词先查最匹配的 2 个源，覆盖不足时自动补查剩余源）。
5. 点击「**预览计划**」确认无误后点击「**联网试跑**」。
6. 试跑完成后检查步骤、出处链接和成稿，点击「**发布此配置**」生成不可变 Agent 版本。
7. 前往「**定时计划 → ＋ 新建计划**」，绑定该已发布版本，设定 `0 8 * * *`（`Asia/Shanghai` 每日 08:00），即可无人值守每日出稿（可按需开启「审批后投递」与在线大模型总结建议）。

---

## 5. 方式三：REST API 参考

所有写操作必须携带 `Idempotency-Key` 请求头；更新、启停、轮换必须携带当前 `revision` 作为 `If-Match` 请求头。

### 5.1 接口清单

| 方法与路径 | 权限 | 用途 |
|---|---|---|
| `GET /v1/sources/presets` | `read` | 获取内置预置模板清单（AI_Sales + 真实 RSS） |
| `GET /v1/sources` | `read` | 列出工作区数据源（支持 `?include_builtin=true&include_disabled=true`） |
| `POST /v1/sources` | `admin` | 创建自定义数据源（可选加密 `auth_token`） |
| `PUT /v1/sources/{id}` | `admin` | 更新名称/地址/配置/关键词（保留已有加密凭据，需 `If-Match`） |
| `POST /v1/sources/{id}/switch` | `admin` | 启停数据源（需 `If-Match`） |
| `POST /v1/sources/{id}/rotate` | `admin` | 轮换或清空加密凭据（需 `If-Match`） |
| `POST /v1/sources/{id}/test` | `admin` | 立即连通测试，返回 `{ok, count, reason, samples}` |
| `GET /v1/research/sources` | `read` | 获取当前工作区全部可用于调研的启用数据源（内置 + 自定义） |

### 5.2 三类数据源 `config` 字段速查

#### A. `kind = "ai_sales"`
```json
{
  "dataset": "deals",
  "stage": "active",
  "bucket": "all",
  "days": 7,
  "timeout_ms": 8000
}
```
- `dataset` 可选值：
  - `deals`：调用 `/api/v1/deals`，输出商机漏斗汇总 + 每笔商机（标注超期、金额、预计签约日、负责人）
  - `dashboard`：调用 `/api/v1/dashboard`，输出管理驾驶舱风险指标（高优未处理、超期商机、待复查、待核对回执）及分销售明细
  - `priority_queue`：调用 `/api/v1/priority-queue?include_body=false`，输出优先/常规/暂缓待跟进队列及决策依据
  - `customers`：调用 `/api/v1/customers`，输出客户跟进日期与沟通摘要
  - `knowledge`：调用 `/api/v1/knowledge`，输出企业已发布销售知识条目
  - `overview`：同时聚合 `dashboard` + `deals`
- `stage`（仅 `deals`）：`all` | `active` | `late` | `0`..`5`
- `bucket`（仅 `priority_queue`）：`all` | `priority` | `normal` | `hold`
- `days`（仅 `dashboard`）：`7` | `14` | `30`

#### B. `kind = "json_api"`
```json
{
  "items_path": "data.records",
  "title_field": "subject",
  "fact_field": "detail.text",
  "url_field": "href",
  "date_field": "created_at",
  "id_field": "id",
  "query_params": {"severity": "high"},
  "auth_scheme": "bearer",
  "allow_external_links": false,
  "timeout_ms": 8000
}
```
- `items_path`：JSON 数组的点路径，留空表示根节点本身就是数组。
- `auth_scheme`：`bearer`（自动加 `Bearer ` 前缀）或 `raw`（原样发送请求头，适用于 `X-API-Key` 等）。

#### C. `kind = "rss"`
```json
{
  "allowed_hosts": ["arxiv.org", "export.arxiv.org"],
  "allow_external_links": false,
  "timeout_ms": 8000
}
```
- `allowed_hosts`：当订阅源域名与文章域名不同（如 `export.arxiv.org` → `arxiv.org`）时显式声明允许主机。
- `allow_external_links`：用于聚合类 RSS（如 Hacker News）；启用后允许引用公开 HTTPS 外链，但出于安全仅保留订阅摘要，不抓取第三方页面正文。

### 5.3 `curl` 示例：注册通用 JSON API 并测试
```sh
curl -X POST http://127.0.0.1:8787/v1/sources \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: create-erp-alerts-001" \
  -d '{
    "key": "erp-alerts",
    "name": "内部 ERP 风险告警",
    "kind": "json_api",
    "url": "https://erp.internal.example/api/v1/alerts",
    "auth_header": "Authorization",
    "auth_token": "tok_your_readonly_secret",
    "config": {
      "items_path": "data.records",
      "title_field": "subject",
      "fact_field": "detail.text",
      "url_field": "href",
      "date_field": "created_at"
    },
    "keywords": ["风险", "超期", "订单"]
  }'
```

---

## 6. 常见问题排查

| 现象 / 报错 | 原因与解决方法 |
|---|---|
| 创建带 Token 数据源返回 `409 未配置凭证主密钥 CREDENTIAL_KEY` | 需在环境中设置至少 16 字符的 `CREDENTIAL_KEY` 后重启 `api` 与 `worker`（两者必须使用相同的 `CREDENTIAL_KEY`）。 |
| 测试 `AI_Sales` 返回 `HTTP 401` 或 `HTTP 403` | Token 无效、已吊销，或所选 `dataset` 超出该成员角色权限（例如 `manager` 角色不可访问个人 `priority_queue`，请使用对应角色账号签发的 `read` Token）。 |
| Docker 容器中 Agent OS 连接宿主机 `AI_Sales` 报 `连接失败` | 容器内 `127.0.0.1` 指向容器自身。若 `AI_Sales` 跑在宿主机，请将 URL 改为 `http://host.docker.internal:5088`（或将两套服务加入同一 Docker 网络使用服务名访问）。 |
| 试跑报 `有效来源不足两个，已停止生成` | 遵循 PRD 防推测性出稿规则：每次调研必须至少有 2 个数据源成功返回。请至少勾选 2 个可连通的数据源（如 `ai-sales-deals` + `ai-sales-dashboard`）。 |
| 外链 RSS 成稿显示 `外链仅使用订阅摘要` | 属于预期安全行为：聚合类 RSS（如 HN）开启 `allow_external_links=true` 时只保留订阅摘要与原文链接，不主动请求未知第三方域名抓取 HTML。 |
| 已有已发布 Agent 的某个自定义数据源被停用 | 不会破坏历史记录；新试跑会直接返回 `422`，既有定时版本执行时会在成稿来源覆盖中明确标注 `数据源已停用或不存在`。 |
