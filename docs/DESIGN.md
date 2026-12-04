# arachne 设计文档

> 版本：v0.13.2 · 受众：维护者与调用方（AI Agent 系统）  
> 仓库：https://github.com/Ever12349/arachne  
> 状态：0.13.2 抽取 stderr 与结果日志增加 `fetch_ms` / `extract_ms` / `render_launch_ms` / `render_goto_ms` / `render_wait_ms`（不进响应体、响应头、`/stats` 或 Prometheus）。进程内复用一个 Chromium，`ARACHNE_RENDER_CONCURRENCY` 默认 2。401/403 与挑战/未授权自动回退跳过 selector 等待。同一份 httpx HTML 的通用抽取只跑一次 trafilatura。0.13.1 连接错误的 `detail.reason` 不再为空（沿 `__cause__` 再 `__context__` 取原文）。401/403 的 DataDome 页改为 `challenge_detected`，API 返回 HTTP 403。成功 JSON 不新增字段。0.13.0 把每次实际执行的抽取（含缓存命中和 jobs item）的摘要与完整响应写到 `ARACHNE_RESULT_LOG_DIR`（默认 `./data/logs`；显式空则关闭；不自动删除）。stderr 仍是一行，不含正文。`bad_url`、校验 400 和取消不写文件。0.12.1 在 `empty` 令牌开启时，抽取路径可对空页或过短 trafilatura 正文自动渲染一次；未接受的 httpx 薄页不进缓存。0.12.0 把默认 UA 换成当前桌面 Chrome，httpx 在调用方未给时补齐 Accept 与 Accept-Language，Playwright 只收调用方/会话头，并可带 locale / timezone，DCL 之后有限等待正文节点。0.11.1 把 extract / suggest 的同步 CPU 与会话文件 fsync 放到 4 线程池，并在 fetch/render 之后释放抽取并发槽。0.11.0 在 `render: false` 缓存未命中时回退同一指纹的 `render: true` 条目；HTTP `GET`/`POST /extract` 在正文来自 Playwright（含这类缓存命中）时设置 `X-Arachne-Render: 1`，成功 JSON 不新增字段。0.10.1 在 httpx `/extract` 路径上对不完整 TLS 链做一次 AIA 补齐，并可选加载 `./data/ca-bundle.pem`。不关闭校验，不默认信任代理 MITM CA。P10′ 调用方文档契约仍有效。P9′ 已落地（调用方仍只 POST `url`；`challenge_detected` / `unauthorized_upstream` 可各回退一次 Playwright，并把浏览器 Cookie 写成 Fernet `auto-<host>`）。P8′（QPS 排队、`ARACHNE_HTTP_PROXY`、挑战页自动 Playwright）仍有效。单实例 / 内网 sidecar。P7a（可选 API key、`/ready`、httpx pin-IP、egress allowlist、JSON 日志、Prometheus `/metrics`）与 0.8.1 正文区域 `images` 仍有效。P6 半自动 profiles 与 P5 SQLite jobs 仍有效。Worker 仍为进程内 asyncio。**不要**多副本（无 Postgres/Redis）。TLS 终止在反向代理，应用本身只讲 HTTP。默认镜像仍不含浏览器（Compose profile `playwright` 才构建 `Dockerfile.playwright`）。无 OAuth / webhook / 密钥绑定客户端。会话仍为 Fernet 文件。可选 OpenAI 兼容 LLM（`ARACHNE_LLM_*`）仅用于 suggest。复用自动会话需要配置 `ARACHNE_SESSION_KEY`。有状态浏览器会话推迟；外部浏览器池不计划。

## 1. 定位

arachne 是一个 **Python HTTP 爬虫/抽取服务**：接收 URL（及后续可选的会话与策略参数），返回 **结构化、对 LLM/Agent 友好的 JSON**，而不是原始 HTML dump。

**主调用方**：AI Agent 系统（工具调用 / Function calling）。设计优先保证：

- 契约稳定、字段语义清晰
- 错误可机读（`error.code`）
- 延迟与体量可控（超时、响应上限、链接封顶、QPS/并发、缓存）
- 可在 Agent 工作流里同步调用（P0–P3），或提交批量 jobs 后轮询（P4）；任务与结果落 SQLite（P5）；半自动生成站点 profile（P6）

**非定位**：通用浏览器自动化 IDE、恶意爬虫框架、认证攻击工具。

## 2. 目标与边界

### 2.1 要做的事

| 能力 | 说明 |
|------|------|
| URL → 结构化页 | title、main_text、metadata、links、images、truncated |
| 稳定 HTTP API | FastAPI，供 Agent 工具层调用 |
| 生产可用性（P1） | POST 会话注入、速率/并发、TTL 缓存、`max_chars`、`/stats` |
| 登录态与反爬韧性（P2） | 加密 `session_id`、超时/连接重试、UA 策略、挑战页识别、可选 `render` |
| 站点专用规则（P3） | `ARACHNE_PROFILES_DIR` 下 JSON profiles；POST `site_profile` 或按最终 URL host 自动匹配 |
| 批量队列（P4） | 进程内 `asyncio.Queue`；`POST /jobs` / `GET /jobs/{id}` / `POST /jobs/{id}/cancel`；轮询，无 list、无 webhook |
| 任务持久化（P5） | SQLite（SQLAlchemy 2.x async + aiosqlite）；DB 为 jobs 唯一真源；`X-Arachne-Client` 隔离；`GET /jobs/search`；`DELETE /jobs/{id}` |
| 半自动 profiles（P6） | `POST /profiles/suggest`（heuristic / 可选 LLM，不写盘）+ `POST /profiles`（校验后写入 `{id}.json`，`overwrite`） |
| 单实例生产加固（P7a） | 可选 API key、`GET /ready`、httpx pin-IP、egress allowlist、`ARACHNE_LOG_JSON`、Prometheus `/metrics`、profiles 写盘闸门、job TTL 默认 7 天 |
| 软墙回退与自动会话（P9′） | `unauthorized_upstream` 与挑战页可各回退一次 Playwright；非空浏览器 Cookie 写入 `auto-<host>.bin`。不解验证码，不保证站点成功 |

### 2.2 安全与合规边界（硬约束）

- **不做**凭证窃取、撞库、验证码农场、漏洞利用类「认证绕过」
- **登录态**：仅支持调用方显式注入其有权使用的 Cookie / Authorization（POST `cookies` / `headers`），或引用事先写入磁盘的 **Fernet 加密会话文件**（`session_id`）。服务端不代为破解登录墙，也没有会话管理 HTTP API
- **robots / 站点条款**：实现阶段遵守可配置策略；默认尊重合理速率与体积极限
- 不把 Cookie / Authorization / cookies / 会话明文写入日志（会话指纹 sha256 前缀可以）

「以后需要的规则库 / 队列 / 存储」见 §6 路线图；其中原「认证绕过」诉求落地为 **受控会话注入 + 合法授权访问**，不实现攻击型绕过。

## 3. API 契约（面向 Agent）

契约版本 **0.13.2**。响应 JSON 不新增字段，也不新增响应头、`/stats` 或 Prometheus 计数。阶段耗时只进抽取 stderr 与结果日志。`X-Arachne-Render` 不变。`GET`/`POST /extract` 在正文来自 Playwright 时设置 `X-Arachne-Render: 1`（httpx 成功与错误响应省略该头）。不完整 TLS 链在 httpx 路径上最多补齐一次；成功体不变。连接失败的 `detail.reason` 为原因链原文，不再是空串。401/403 的 DataDome 页为 `challenge_detected`（HTTP 403）。

### 3.0 调用方契约（P10′，仅文档）

arachne 是给 AI Agent 用的 **URL → 结构化页** 服务。主入口仍是 `POST /extract`。没有 `/browse`。`POST /jobs` 的每条 item 复用同一条 fetch（httpx，软墙时至多一次 Playwright）。

**访问策略**（`render` 省略或 `false`）：

1. 先 httpx。成功即返回。
2. 该次错误码属于 `ARACHNE_AUTO_RENDER_ON`，且 `ARACHNE_AUTO_RENDER` 开、本机可 import Playwright → **最多一次** Playwright。仍在同一次 QPS acquire 与抽取 semaphore 内。
3. 显式 `render: true` 跳过 httpx，只走浏览器。未安装 Playwright → `render_unavailable`。

| 变量 | 默认 | 调用方需要知道的 |
|------|------|------------------|
| `ARACHNE_AUTO_RENDER` | `true` | 软墙自动渲染总开关。关掉只禁回退；显式 `render: true` 仍可用浏览器 |
| `ARACHNE_AUTO_RENDER_ON` | `challenge,unauthorized,empty` | `challenge` → `challenge_detected`；`unauthorized` → `unauthorized_upstream`；`empty` → `extract_empty`（抽取路径还包含过短正文）。显式空字符串 = 没有码。未知 token 忽略 |
| `ARACHNE_THIN_MAIN_CHARS` | `80` | trafilatura 正文短于此长度时可自动渲染一次。`<=0` 只关长度检查。未设置或空白仍是 80 |
| `ARACHNE_SESSION_PERSIST` | `true` | 浏览器页被接受且 Cookie 非空时，写入 Fernet `auto-<host>`。`false` 只关写入 |
| `ARACHNE_SESSION_KEY` | 空 | 加载 `session_id` 与复用 `auto-<host>` 都需要合法 Fernet 密钥。服务不生成密钥 |
| `ARACHNE_HTTP_PROXY` | 空 | 可选 HTTP(S) 代理，httpx 与 Playwright 共用。空 = 关。请求体没有 proxy 字段 |
| `ARACHNE_QPS` / `ARACHNE_QPS_MODE` / `ARACHNE_QPS_WAIT_SECONDS` | `5` / `queue` / `30` | 全局抽取限速。`queue` 等到下一窗口；`reject` 立即 `rate_limited` |

验证码页和登录墙仍要人来处理。服务不解验证码、不代登录、不做挑战绕过工具。软墙回退是多一次抓取，不保证任一站点成功。

**未做（记录在案，不是 0.10.0 行为）**：有状态浏览器会话（多步操作、把活浏览器交给人）推迟，不新增 API。外部浏览器池不计划。

### 3.1 端点（P7）

| 方法 | 路径 | 作用 |
|------|------|------|
| `GET` | `/health` | 探活（**免** QPS、抽取并发、鉴权） |
| `GET` | `/ready` | 就绪：DB `SELECT 1` + job worker 任务仍存活（**免**鉴权） |
| `GET` | `/stats` | 进程内计数器（**免** QPS 与抽取并发；鉴权见 §3.12） |
| `GET` | `/metrics` | Prometheus 文本（与 `/stats` 双写；鉴权见 §3.12） |
| `GET` | `/extract?url=&max_chars=` | 同步抽取；可选 `max_chars`。**无** cookies/headers/`session_id`/`ua_strategy`/`render`/`site_profile` |
| `POST` | `/extract` | 同步抽取；见下表 JSON 字段 |
| `POST` | `/jobs` | 提交批量抽取；HTTP 202；**创建本身不消耗**全局 QPS |
| `GET` | `/jobs/{id}` | 从 DB 读任务状态、计数、每条 item 的 status/result（按 `client_id` 隔离） |
| `GET` | `/jobs/search?url=&limit=` | 按 URL 精确匹配搜索（见 §3.10）；默认 `limit=20`，最大 100 |
| `DELETE` | `/jobs/{id}` | 删除该 client 下的任务；成功 204 |
| `POST` | `/jobs/{id}/cancel` | 取消仍为 pending 的 item；running 跑完并记录结果；已终态幂等 200 |
| `POST` | `/profiles/suggest` | 拉取页面并建议 P3 profile；**不写盘**；走全局 QPS + 抽取 semaphore（见 §3.11） |
| `POST` | `/profiles` | 校验并写入 `ARACHNE_PROFILES_DIR/{id}.json`；`overwrite` 默认 false（见 §3.11） |

POST `/extract` JSON：

| 字段 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `url` | string | 必填 | http(s) URL |
| `headers` | `dict[str,str]` | 省略 | 允许名单请求头；覆盖会话头 |
| `cookies` | `dict[str,str]` | 省略 | 上游 Cookie；覆盖会话 Cookie。Cookie **不能**走 headers |
| `max_chars` | int | 省略 | `main_text` 截断 |
| `session_id` | string | 省略 | 引用 `ARACHNE_SESSIONS_DIR/{id}.bin` |
| `ua_strategy` | `"default"` \| `"rotate"` | `"default"` | `rotate` 使用内置小型 UA 池；调用方/会话里的 `User-Agent` 仍优先 |
| `render` | bool | `false` | `true` 时用 Playwright 取 HTML；未安装 → `render_unavailable` |
| `site_profile` | string | 省略 | 按 profile id **强制**加载；缺文件或非法 id → `profile_invalid`（400）。省略则按最终 URL host 自动匹配 |

**没有** `GET /jobs` 列表，也没有 webhook / OAuth / PostgreSQL / Redis。可选共享 API key（`ARACHNE_API_KEYS`）见 §3.12，**不是**按 key 绑定客户端。GET 会话、成功响应上的 `cached` 字段、错误结果缓存：**不做**。可选请求头 `X-Arachne-Client` 标识租户（缺省 `"default"`）；GET / DELETE / search / cancel 均按同一 `client_id` 过滤，不匹配时一律 `job_not_found`（404），避免泄漏。

### 3.2 成功响应

`links` 与 `images` 使用对象列表。`url` 为重定向后的最终地址；`requested_url` 为调用方原始 URL。metadata 字符串字段缺省为 `""`。`truncated` 默认 `false`：仅在 `main_text` 因 `max_chars` 或硬上限被截断时为 `true`。成功体 **没有** `cached`、`auto_render`、`render_used` 字段；命中只计入日志与 `/stats`。HTTP `GET`/`POST /extract` 在正文来自 Playwright（本请求自动渲染、显式 `render: true`，或命中这类缓存）时设置 `X-Arachne-Render: 1`；httpx 成功与错误响应不带该头。Job 存档与 `GET /jobs/{id}` 不记录该标志。

`profile_id` / `profile_version` 在未选中 profile 时为 `""`。`profile_fallback` 仅在**已选中** profile、但 title/main 选择器未抽到内容、因而回退 trafilatura/generic 时为 `true`；无 profile 或 profile 选择器成功时为 `false`。

```json
{
  "url": "https://example.com/final",
  "requested_url": "https://example.com",
  "status_code": 200,
  "title": "Example Domain",
  "main_text": "…可读正文…",
  "metadata": {
    "description": "…",
    "language": "en",
    "content_type": "text/html; charset=utf-8",
    "og": {
      "title": "…",
      "description": "…",
      "image": "…"
    }
  },
  "links": [
    {"href": "https://example.com/a", "text": "A"}
  ],
  "images": [
    {"url": "https://example.com/photo.jpg", "alt": "A photo"}
  ],
  "truncated": false,
  "profile_id": "",
  "profile_version": "",
  "profile_fallback": false
}
```

无 profile 时正文由 trafilatura 从已下载（或已渲染）HTML 抽取；若 `title` 与 `main_text` 均为空 → `extract_empty`。有 profile 时见 §3.9。

`max_chars` / 硬上限（在缓存写入**之后**应用）：

- 省略 `max_chars`：只应用 `MAIN_TEXT_MAX_CHARS=100_000`；若被硬截断则 `truncated=true`
- 提供 `max_chars`：先夹到 `[1, MAIN_TEXT_MAX_CHARS]`，再截断；发生截断则 `truncated=true`

链接：全页 lxml `<a>`；跳过空 href、裸 `#` fragment、`javascript:` / `mailto:` / `tel:`、非 `http(s)`；锚文本上限 `LINK_TEXT_MAX_CHARS=200`；最多 50 条；同 host 优先（比较 host 时去掉前导 `www.`）。

图片（`images`）：只扫**正文区域**的 `<img>`，不是整页 chrome。若站点 profile 的 `main_selector` 命中节点，只扫该子树；否则优先 `<article>`，再 `<main>`，最后 `body`（仍做像素过滤）。`url` 相对页面最终 URL 解析为绝对 `http`/`https`；跳过 `data:`、空/缺失 `src`、以及明显跟踪像素（`width` 或 `height` 属性 ≤ 2，或宽高都像 1×1）。`alt` 取 `img[alt]`，否则 `""`。按最终绝对 URL 去重，上限 `ARACHNE_MAX_IMAGES`（默认 10）。没有任何合格图时返回 `images: []`，**不**因此失败抽取。

**`metadata.og.image` 保持独立**：og 图只写 metadata，**绝不**合并进 `images`。调用方若需要封面图，读 `metadata.og.image`；正文插图只看 `images`。

### 3.3 错误响应（机读）

HTTP 状态与业务码分离；body 统一：

```json
{
  "error": {
      "code": "bad_url | session_invalid | profile_invalid | profile_exists | unauthorized | forbidden | egress_blocked | challenge_detected | fetch_failed | timeout | unsupported_content | too_large | unauthorized_upstream | extract_empty | rate_limited | render_unavailable | render_failed | llm_unavailable | llm_failed | job_not_found | not_ready | internal",
    "message": "人类可读短句",
    "detail": {}
  }
}
```

错误码 → HTTP：

| code | HTTP |
|------|------|
| `bad_url` | 400 |
| `session_invalid` | 400 |
| `profile_invalid` | 400 |
| `profile_exists` | 409 |
| `unauthorized` | 401 |
| `forbidden` | 403 |
| `egress_blocked` | 403 |
| `challenge_detected` | 403 |
| `not_ready` | 503 |
| `unsupported_content` / `extract_empty` / `too_large` | 422 |
| `rate_limited` | 429 |
| `job_not_found` | 404 |
| `timeout` | 504 |
| `fetch_failed` / `unauthorized_upstream` / `render_failed` / `llm_failed` | 502 |
| `render_unavailable` / `llm_unavailable` | 501 |
| `internal` | 500 |

上游 `status >= 400` **不抽取**（挑战页除外，见 §3.7）：401/403 → `unauthorized_upstream`，其余 → `fetch_failed`；`detail` 含 `status_code`。

Agent 应根据 `error.code` 分支（重试 / 换 `ua_strategy` 或 `render` / 向用户要 Cookie），而不是解析 `message` 字符串。

### 3.4 会话注入与加密会话（仅 POST）

**请求体注入（P1，仍有效）**

- `cookies`：`dict[str, str]` → 上游请求 cookies
- `headers`：仅允许 `Authorization`、`Accept`、`Accept-Language`、`User-Agent`、`Referer`、`Cache-Control`（大小写不敏感，转发时用规范名）
- 拒绝/剥离：`Host`、`Content-Length`、`Transfer-Encoding`、`Connection`、`Cookie`（Cookie **只能**走 `cookies` 字段或会话文件的 `cookies`）
- 调用方 `User-Agent` 覆盖默认 `ARACHNE_USER_AGENT`，也覆盖 `ua_strategy=rotate`。未设置或只含空白的 `ARACHNE_USER_AGENT` 使用内置桌面 Chrome 158。调用方未给 `Accept` / `Accept-Language` 时，httpx 按实际 UA 补 Accept，并补 `ARACHNE_ACCEPT_LANGUAGE`（默认 `zh-CN,zh;q=0.9`；空白同样回默认）。这两项不注入 Playwright
- GET `/extract` 不接受 cookies/headers/`session_id`/`ua_strategy`/`render`/`site_profile`

**加密会话引用（P2）**

- 可选 `session_id`，必须匹配 `^[A-Za-z0-9_-]{1,64}$`
- 文件：`{ARACHNE_SESSIONS_DIR}/{id}.bin`（默认目录 `./data/sessions`）
- 明文 JSON：`{"cookies": {…}, "headers": {…}}`，Fernet 加密；密钥 `ARACHNE_SESSION_KEY`
- 合并顺序：会话 cookies/headers 为底，请求体覆盖，再走现有 header 允许名单
- 缺密钥 / id 非法 / 解密失败 / 文件不存在 → `session_invalid`（HTTP 400）。错误信息不区分原因，避免侧信道
- **没有**会话增删改 HTTP API。用 `scripts/write_session.py` 离线写入
- 日志禁止 Cookie / Authorization / 会话明文

**自动会话（P9′，`auto-<host>.bin`）**

- id：请求 URL 的 hostname，经 `normalize_host` 与 `profile_id_from_host` 清洗后加前缀 `auto-`，再截断到 64 并去掉末尾 `-`，以匹配 `SESSION_ID_RE`。`www.example.com` 与 `example.com` 共用 `auto-example-com`
- 请求**没有** `session_id`：文件存在则加载，再与 body 合并（body 胜）。解密/解析失败 → 当作空会话，日志 `auto_session=ignored_invalid`，**不** 400
- 请求**有** `session_id`：只走原来的 `load_session`。文件缺失或损坏仍是 `session_invalid`。不另读 auto，浏览器成功后也不写 auto
- `ARACHNE_SESSION_PERSIST` 默认 true，**只关写入**。读现有 auto 文件不受影响
- 无密钥或密钥不是合法 Fernet：跳过写入，抽取仍可成功，日志 `session_persist=skipped_no_key`。服务**不**生成密钥。要真正复用必须配置 `ARACHNE_SESSION_KEY`
- Playwright `goto` 之后、关闭 context 之前取 `context.cookies()`，展平为 `name → value`（同名后者胜，**不过滤 domain**）。落盘 headers 为 `{}`
- `_accept_page` 通过后写入：自动回退成功和显式 `render=true` 成功都写。与随后 `extract_with_profile` 是否抽出正文无关
- 浏览器 Cookie 为空则不写，旧文件保留。失败路径不改旧文件。非空成功写入**覆盖** `auto-<host>.bin`
- `write_session_file` 同目录临时文件 + `os.replace`
- `POST /profiles/suggest` 可以读 auto，**不写**。`run_extract`（含 jobs）可以写
- 抽取日志 `session_persist=0|1|skipped_empty|skipped_disabled|skipped_no_key`。不新增 Prometheus 计数；成功的自动回退仍计入已有 `auto_renders`

生成密钥并写入会话：

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
export ARACHNE_SESSION_KEY='…'
export ARACHNE_SESSIONS_DIR=./data/sessions
python scripts/write_session.py --id demo \
  --cookies '{"sid":"abc"}' \
  --headers '{"Authorization":"Bearer …"}'
```

### 3.5 `/stats`

```json
{
  "requests_total": 0,
  "errors_by_code": {},
  "cache_hits": 0,
  "cache_misses": 0,
  "in_flight": 0,
  "latency_ms_sum": 0.0,
  "latency_ms_count": 0,
  "qps_waits": 0,
  "qps_wait_ms_sum": 0.0,
  "auto_renders": 0
}
```

计数只覆盖抽取流水线（含 `rate_limited` / `session_invalid` 等，以及 `POST /profiles/suggest`）。`/health`、`/ready`、`/stats`、`/metrics` 自身不计入。`POST /profiles` 写盘不计入。同一套计数双写到 Prometheus（`GET /metrics`）：`arachne_requests_total`、`arachne_errors_total{code=}`、`arachne_in_flight`、`arachne_cache_hits_total`、`arachne_cache_misses_total`、`arachne_request_latency_seconds`（Histogram，秒）。0.9.0 追加：`qps_waits` → `arachne_qps_waits_total`；`qps_wait_ms_sum`（毫秒）→ `arachne_qps_wait_seconds_sum`（Histogram 的 `_sum`，**秒**）；`auto_renders` → `arachne_auto_renders_total`。`qps_waits` 只在实际等待（`wait_ms > 0`）时 +1。

### 3.6 调用约定（给 Agent 集成）

- 需要会话、UA 策略、`render` 或 `site_profile` 时必须 `POST /extract`；GET 只有 `url` + 可选 `max_chars`
- 设置客户端超时略大于服务端读超时 / 渲染超时（建议服务端 15s，Agent 侧 ≥ 20s；`render=true` 时按 `ARACHNE_RENDER_TIMEOUT` 再留余量）
- 把 `main_text` 当作模型上下文的主输入；用 `max_chars` 控制 prompt 体积
- 同一规范化 URL + 合并后会话指纹 + `render` + `ua_strategy` + `profile_id@version` 在 TTL 内命中进程内缓存（响应体仍无 `cached` 字段）。`render: false` 先查自身键，未命中再查同一指纹的 `render: true` 键；`render: true` 不回退到 `render: false`。`ARACHNE_AUTO_RENDER` 关闭只表示此刻不启动浏览器，已缓存的渲染正文仍可复用
- 全局限流：固定 1 秒窗口 QPS=5。`ARACHNE_QPS_MODE=queue`（默认）在窗口满时睡到下一窗口边界，最长 `ARACHNE_QPS_WAIT_SECONDS`（默认 30）；超时仍 `rate_limited` / 429。`reject` 为立即 429。非法 mode 视为 `queue`。`wait<=0` 不等待。每次 `run_extract` / `run_suggest` 只 acquire 一次
- 遇到 `challenge_detected` 或（默认）`unauthorized_upstream`：`ARACHNE_AUTO_RENDER=true` 且该错误码在 `ARACHNE_AUTO_RENDER_ON` 中、请求 `render=false`、本机能 import Playwright 时，服务端在同一次 semaphore 持有内再渲染一次（不占第二个 QPS 名额）。未安装 Playwright 则原样返回该错误，不改成 `render_unavailable`。显式 `render=true` 只走浏览器。调用方仍可换 Cookie、`ua_strategy=rotate`，或依赖已写入的 `auto-<host>`。不要指望服务端解验证码。`empty` 在默认 CSV 中：仅 `run_extract`（含 jobs）可对空页或过短 trafilatura 正文再渲染一次；suggest 与显式 `render: true` 不做这次检查。Playwright 缺失或渲染失败时保留 httpx 页，且该薄页不写入缓存。不保证任一具体站点成功
- 遇到 `session_invalid`：检查 id、密钥、会话文件；不要把密钥放进 prompt

### 3.7 防御性反爬（P2）

- **重试**：仅超时与连接错误。默认 `ARACHNE_MAX_RETRIES=2`（共 3 次尝试），退避 `ARACHNE_RETRY_BACKOFF_SECONDS` 默认 `0.5,1`（秒）
- **不重试**：4xx、`challenge_detected`、已成功取到的挑战页、`too_large`、过多跳转
- **UA**：`ua_strategy=default` 使用 `ARACHNE_USER_AGENT`（未设置或空白 → 桌面 Chrome 158 Windows）。`rotate` 从四个同代桌面 UA（Chrome、Safari、两枚 Firefox，无移动端）里随机选取。调用方或会话里的 `User-Agent` 始终优先。选定 UA 之后，若调用方没有 `Accept`，按 UA 填文档 Accept（先看 `Chrome/`，再 `Firefox/`，再同时有 `Version/` 与 `Safari/`，其余用 Chrome Accept）；没有 `Accept-Language` 则填 `ARACHNE_ACCEPT_LANGUAGE`。不设置 `Accept-Encoding`，不设置 `sec-ch-ua`
- **挑战检测**（拉取**之后**，抽取之前）：高精度标记（`just a moment`、`cf-challenge`、`_cf_chl`、`attention required`、`challenge-platform`、`please enable js and disable any ad blocker` 等，见 `app/antibot.py` `CHALLENGE_MARKERS`），宁可漏报不误报。`datadome` 与 `var dd=` 只在状态码 401 或 403 时匹配（`STATUS_CHALLENGE_MARKERS`），不用于 2xx。仅有公司名 DataDome 的 200 页不是挑战页
  - 401/403 且 body 像挑战页 → `challenge_detected`（403）
  - 401/403 且不像挑战页 → 仍为 `unauthorized_upstream`（502）
  - 2xx **HTML** 像挑战页 → `challenge_detected`（403），不走正常抽取
  - `ARACHNE_AUTO_RENDER_ON` 若只含 `unauthorized`、不含 `challenge`，DataDome 这类页改判 `challenge_detected` 后不再自动渲染。默认 `challenge,unauthorized,empty` 仍包含两者，至多渲染一次
- **不做**：验证码破解、自动登录/撞库、站点指纹攻击

### 3.8 可选渲染 `render`（仅 POST）

- `render: false`（默认）：httpx 拉取。若错误码属于 `ARACHNE_AUTO_RENDER_ON`（`challenge` → `challenge_detected`，`unauthorized` → `unauthorized_upstream`，`empty` → `extract_empty`；未设置默认这三项；显式空字符串表示没有码；未知 token 忽略）且 `ARACHNE_AUTO_RENDER`（默认 true）且 `playwright_available()`：同一 helper 内再走一次 Playwright，成功则 `auto_render=1`（只写日志与 `/stats`，**响应不加字段**，不新增 Prometheus 计数）。缓存写入时 render 位为 **1**（本次查找键仍按请求的 `render=false`）。Playwright 不可用或意外 `render_unavailable` 则跳过回退，返回**原来的**错误码；`render_failed` 仍替换原错误。仅 `run_extract` 在 httpx 页已通过闸门、且 `empty` 被选中时，再用同一套标题来源与 trafilatura 正文判断空页或过短（`ARACHNE_THIN_MAIN_CHARS`，默认 80，`<=0` 只关长度）。检查在 CPU 池里做，不把完整抽取放回 semaphore。`fetch_ready_page` 只做这一次通用解析；未选 profile 时正式抽取复用其中的 trafilatura 文本和 metadata，不复用 lxml 树。选中 profile 时不复用。渲染成功后只抽新的浏览器 HTML。已是 Playwright 页则不再查、不再渲。缺 Playwright、`render_unavailable`、`render_failed` 都保留该 httpx 页（真正空则仍 `extract_empty`），并且 `auto_render` 仍为 0 时不 `cache.set`。渲染页若过不了 `_accept_page` 则抛该错误，不退回薄 httpx 页。接受后的 Playwright 页仍先 `persist_auto_session` 再抽取。日志每条 extract / suggest 都有 `render_attempted=0|1`、`first_error=`、`render_error=`（空为 `-`）。`render_attempted=1` 仅当实际调用了 `render_url`
- `true` 且未安装 Playwright → `render_unavailable`（501）。默认 `requirements.txt` / `Dockerfile` **不含**浏览器；Playwright 动态 import，缺包时进程仍能启动。显式 `render=true` **不**先走 httpx
- `true` 且已安装：进程内共享的 headless Chromium，首次真正渲染时懒启动，FastAPI lifespan 在 job worker 停止后 `shutdown_browser()`。每次请求仍新建并关闭 context；代理只在 launch 时读取。`ARACHNE_RENDER_CONCURRENCY`（`_env_int`，未设置或空白为 2，小于 1 当作 1，非整数在 import 时失败）限制同时渲染，多出来的排队，不新增错误码。排队时间计入总 `latency_ms`，不计入渲染预算。SSRF 与 import 之后、拿到并发槽之后、确保浏览器可用之前开始计算 `ARACHNE_RENDER_TIMEOUT`（默认 15s），启动计入预算。已有健康浏览器时 `render_launch_ms` 为 0。`goto(..., wait_until="domcontentloaded")` 的超时是剩余毫秒，至少 1（Playwright 把 0 当成自己的默认）。DCL 之后 `wait_for_selector('article, main, [role=main]')`（Playwright 1.55 默认 `state=visible`），超时为 `min(ARACHNE_RENDER_WAIT_SECONDS, 剩余时间)`。`ARACHNE_RENDER_WAIT_SECONDS` 经 `_env_float` 默认 3；`<=0`、goto 之后剩余时间为 0、导航状态为 401/403、或这次渲染是 httpx 已报 `challenge_detected` / `unauthorized_upstream` 之后的自动回退，则跳过等待，仍 `page.content()`。薄正文升级和显式 `render: true`（状态不是 401/403）仍等待。浏览器在导航中被关闭时丢掉共享实例并在同一次渲染里冷启动一次；超时、挑战页、SSRF 和普通业务失败不重启。两次失败仍是原来的 `render_failed`。只捕获 selector 等待的 `playwright.async_api.TimeoutError`，然后仍取 HTML。goto 超时和其他异常仍是 `render_failed`。不用 `networkidle`。context 可带 `locale`（`ARACHNE_RENDER_LOCALE`，未设置 `zh-CN`，显式空则省略）和 `timezone_id`（`ARACHNE_RENDER_TIMEZONE`，未设置 `Asia/Shanghai`，显式空则省略）。不设 viewport。Playwright 只收到调用方/会话头：`User-Agent` 进 `user_agent`，其余进 `extra_http_headers`，不补默认 UA / Accept / Accept-Language。**仍做 SSRF 检查**；得到 HTML 后走同一套挑战检测 + 抽取
- 渲染失败（启动/导航/超时等）→ `render_failed`（502），不映射为通用 `timeout`。自动渲染路径上若意外得到 `render_unavailable`，改回原来的错误（`challenge_detected` 或 `unauthorized_upstream`）
- 浏览器页通过 `_accept_page` 后，可按 §3.4 把 Cookie 写入 `auto-<host>.bin`（需要 `ARACHNE_SESSION_PERSIST` 与合法 `ARACHNE_SESSION_KEY`）。suggest 使用同一个 `fetch_ready_page` 但不写 auto
- 渲染（含自动回退）走**同一**抽取 `asyncio.Semaphore`，且不第二次 acquire QPS。`POST /profiles/suggest` 使用同一个 `fetch_ready_page`
- 独立依赖：`requirements-playwright.txt` + `Dockerfile.playwright`。Compose profile `playwright` 构建该 Dockerfile；默认 `docker compose up` 仍是瘦镜像

### 3.9 站点 profiles（P3）

JSON 文件，一 profile 一文件，目录由 `ARACHNE_PROFILES_DIR` 指定（默认 `./data/profiles`）。目录为空或不存在时合法：全部走通用抽取。**不要**把 `profiles/examples/` 配成默认目录；该目录只作文档样例。

文件名 `{profile_id}.json`，`profile_id` 必须匹配 `^[A-Za-z0-9_-]{1,64}$`，且与 JSON 内 `id` 一致。

```json
{
  "id": "example-com",
  "version": "1",
  "hosts": ["example.com"],
  "title_selector": "h1.article-title",
  "main_selector": "article .content",
  "remove_selectors": [".ads", "nav"],
  "meta": { "description": "meta[name='description']" },
  "strict": false,
  "disable_links": false
}
```

- `hosts` 必填且至少 1 个；匹配时用 `normalize_host`（去前导 `www.`、小写）
- 多个 profile 声明同一 host：`profile_id` **字典序最大**者胜出，并打 warning 日志
- 热加载：轮询目录及 `*.json` 的 mtime，debounce 1s；坏 JSON / 非法 schema / id 与文件名不符 → 跳过并打日志，这些 host 回退通用抽取
- 选择器仅为 CSS（lxml + cssselect）。非法选择器视为该字段失败，不 500
- **不做**：host glob、XPath、DB、远程拉取、profile 内自定义 Python

**解析与应用（fetch + 挑战检测之后）**

1. 解析 profile：POST `site_profile` 强制按 id；省略则按**最终 URL** host 自动匹配。显式 id 缺失/非法 → `profile_invalid`（400），不 fetch 之后的抽取
2. lxml 解析 HTML，执行 `remove_selectors`
3. 对已设置的 title / main / meta 做 CSS 选取（meta 支持 `description`、`language`；`meta` 标签优先 `content`）
4. title 与 main **都空**：`strict=true` → `extract_empty`；否则回退现有 trafilatura/generic（在已 remove 的 HTML 上）并 `profile_fallback=true`
5. `disable_links=true` → `links=[]`；否则用现有全页 `<a>` 收集（基于 remove 后的树）

GET `/extract` 仍可按 host 自动匹配，但不能传 `site_profile`。

修改选择器后应递增 `version`：缓存键含 `profile_id@version`，未升版本时可能在 TTL 内命中旧结果。

### 3.10 批量 jobs（P4）与持久化（P5）

进程内 worker：`asyncio.Queue` + **单** consumer loop。**SQLite 为 jobs 唯一真源**（每次 job/item 状态变更 `await` 写入）。默认 `ARACHNE_DATABASE_URL=sqlite+aiosqlite:///./data/arachne.db`（启动时确保 `data/` 存在并用 `create_all` 建表）。**无 Alembic**；破坏性 schema 变更时再引入迁移。会话仍为 Fernet 文件（`ARACHNE_SESSIONS_DIR`），不进 DB。无 Redis、无 PostgreSQL、无 webhook、无 `GET /jobs` 列表。可选共享 API key 见 §3.12（不是按 key 绑定客户端）。**单实例**：不要水平扩展副本。

进程重启后：库中的 job 行仍在，`GET /jobs/{id}` 可读到最后一次写入的状态。启动时会把中断的 `running` item 重置为 `pending`，并把未完成 job 重新入队。Compose 挂载 `./data:/app/data`，库文件与会话目录都落在该卷上。

`job_id` 为 `str(uuid.uuid4())`。可选头 `X-Arachne-Client` → `client_id`（缺省 `"default"`），写入 job 行。

**创建 `POST /jobs` → HTTP 202**

```json
{
  "defaults": {
    "headers": null,
    "cookies": null,
    "max_chars": null,
    "session_id": null,
    "ua_strategy": "default",
    "render": false,
    "site_profile": null
  },
  "items": [
    {"url": "https://example.com"},
    {"url": "https://example.com/other", "render": true}
  ]
}
```

- `items` 长度 `1..ARACHNE_JOB_MAX_URLS`（默认 50）；超出或空列表 → `bad_url`（400）
- item 字段省略时继承 `defaults`（`url` 每条必填）
- 创建**不**走全局 QPS；每条 item 执行时调用现有 `run_extract`（同一 limiter + 抽取 semaphore + 缓存 + profiles）
- 响应：`{ "job_id", "status": "queued", "total" }`

**查询 `GET /jobs/{id}`**

任务状态：`queued` | `running` | `completed` | `cancelled`（终态只有后两者）。

Item 状态：`pending` | `running` | `succeeded` | `failed` | `cancelled`。

顶层计数：`total`、`succeeded_count`、`failed_count`、`cancelled_count`。

- 成功 item：`result` 为完整 `ExtractResponse`
- 失败 item：`result` 为与同步 API 相同的 `{ "error": { "code", "message", "detail" } }` 信封（例如 `bad_url` / `rate_limited` / `profile_invalid`）。单条失败**不**把 job 标为失败：其余跑完后 job 仍为 `completed`
- 未知 id、或 `client_id` 不匹配 → `job_not_found`（HTTP 404）

**搜索 `GET /jobs/search?url=&limit=`**

- `url` 必填：与 item 的 `requested_url` **或** 成功结果的最终 `url` **精确相等**
- 只返回同一 `client_id` 的 jobs；默认 `limit=20`，最大 100
- 按 `created_at` 降序

**删除 `DELETE /jobs/{id}`**

- 仅同一 `client_id`；成功 HTTP 204
- 不匹配或未知 → `job_not_found`（404）

**取消 `POST /jobs/{id}/cancel`**

- pending → `cancelled`，不再执行
- 已 `running` 的 item 跑完并记录 succeeded/failed
- 出现取消后 job 终态为 `cancelled`
- 已是 `completed` / `cancelled` → 幂等 200，原终态不变
- 未知 id 或 client 不匹配 → `job_not_found`（404）

**保留 `ARACHNE_JOB_DB_TTL_SECONDS`**

- 默认 `604800`（7 天）：删除 `updated_at` 早于 TTL 的已终态 job（访问时清理 + 简单周期任务）
- `0`：completed / cancelled 永久保留

**执行**

- 单 consumer：同一时刻跑一个 job
- 每个 job 内 `asyncio.Semaphore(ARACHNE_JOB_CONCURRENCY)`，默认 3
- 不复制抽取逻辑

**轮询示例**

```bash
JOB=$(curl -s -X POST http://127.0.0.1:8000/jobs \
  -H 'Content-Type: application/json' \
  -d '{"items":[{"url":"https://example.com"},{"url":"https://example.com/x"}]}')
JOB_ID=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["job_id"])' <<<"$JOB")
while true; do
  BODY=$(curl -s "http://127.0.0.1:8000/jobs/$JOB_ID")
  STATUS=$(python3 -c 'import json,sys; print(json.load(sys.stdin)["status"])' <<<"$BODY")
  echo "$STATUS"
  case "$STATUS" in completed|cancelled) echo "$BODY"; break ;; esac
  sleep 0.5
done
```

### 3.11 半自动站点 profiles（P6）

两步：**建议**（只读、不写盘）再由调用方 **确认写入**。手写 JSON 可直接 `POST /profiles`，不要求先 suggest。目录全局共用（**无** per-client 子目录）。写入后走现有 ProfileRegistry 热加载（`force` reload，不等 debounce）。

**`POST /profiles/suggest`（不写盘）**

与 `POST /extract` 共用全局 QPS 与抽取 `asyncio.Semaphore`；复用 session / headers / cookies / `render` / SSRF / 挑战检测 / HTML 闸门。不走 extract 结果缓存。找不到可用选择器 → `extract_empty`（422）。

| 字段 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `url` | string | 必填 | http(s) URL |
| `headers` / `cookies` / `session_id` / `render` | 同 extract | 省略 | 可选；`ua_strategy` **不**出现在 suggest body（上游 UA 为 default） |
| `strategy` | `"heuristic"` \| `"llm"` \| `"auto"` | `"heuristic"` | 见下 |

成功：

```json
{
  "profile": { "id": "example-com", "version": "1", "hosts": ["example.com"], "title_selector": "h1.headline", "main_selector": "div.entry-content", "remove_selectors": ["nav"], "meta": {"description": "meta[name='description']"}, "strict": false, "disable_links": false },
  "evidence": {
    "strategy_used": "heuristic",
    "title_preview": "…",
    "main_preview": "…",
    "alternatives": [
      {"title_selector": "h1", "main_selector": "article.post", "remove_selectors": ["nav"]}
    ]
  }
}
```

- `profile` 为完整 P3 schema。`id` 由最终 URL 的 `normalize_host` 得到（点 → 短横，非法字符剔除，最长 64）
- `evidence.strategy_used` 为实际采用的 `"heuristic"` 或 `"llm"`
- `evidence.alternatives` 最多 3 条选择器变体（可省略）
- `evidence.llm_skipped` 仅在 auto 未走成 LLM 时出现：`no_key`（无 `ARACHNE_LLM_API_KEY`）或 `llm_failed`（调用/校验失败后回退 heuristic）

**策略**

- `heuristic`：DOM 打分 → CSS 选择器；用 lxml 自测。默认 `title` ≥ 2 字符、`main` ≥ 80 字符（`ARACHNE_SUGGEST_MIN_TITLE_CHARS` / `ARACHNE_SUGGEST_MIN_MAIN_CHARS`），且与页面正文有重叠（`ARACHNE_SUGGEST_OVERLAP_RATIO`，默认 0.6，或为原文子串）
- `llm`：OpenAI 兼容 `POST {ARACHNE_LLM_BASE_URL}/chat/completions`（`ARACHNE_LLM_API_KEY`、`ARACHNE_LLM_MODEL`）。请求带 DOM skeleton（约 200 节点 / 30k 字符，`ARACHNE_SUGGEST_SKELETON_MAX_*`）与 heuristic 草稿。解析 JSON 选择器后 **必须** lxml 自测。无 key → `llm_unavailable`（501）。调用失败或自测失败 → `llm_failed`（502），不回退
- `auto`：有 key 则先 LLM（同样必须 lxml 校验）；失败则回退 heuristic 并 `llm_skipped=llm_failed`。无 key 则只跑 heuristic，`llm_skipped=no_key`

LLM 走独立 httpx 客户端（**不做** SSRF 拦截，便于运营商配置的 API 端点）；超时 `ARACHNE_LLM_TIMEOUT` 默认 30s。不在日志中写 API key。

**`POST /profiles`（写盘）**

```json
{ "profile": { "id": "example-com", "version": "1", "hosts": ["example.com"], "title_selector": "h1.article-title", "main_selector": "article .content", "remove_selectors": [".ads"], "meta": {}, "strict": false, "disable_links": false }, "overwrite": false }
```

- `profile` 用现有 `SiteProfile` schema 校验；非法 → 400（校验信封 `bad_url`，与其它 POST 一致）
- 写入 `{ARACHNE_PROFILES_DIR}/{id}.json`（文件名 stem 必须等于 `id`）
- 文件已存在且 `overwrite` 不为 `true` → `profile_exists`（409）；`overwrite: true` 则替换
- **无** per-client 子目录；手写合法。写成功后 `ProfileRegistry.maybe_reload(force=True)`
- **写盘闸门**：即使鉴权关闭，也必须 `ARACHNE_PROFILES_WRITE=1`，否则 `forbidden`（403）

### 3.12 单实例生产加固（P7a）

面向**可信单实例 / 内网 Agent sidecar**。不做多副本、OAuth、应用内 TLS、webhook、或 key→client 绑定。TLS 放在前面的反向代理；本进程只讲 HTTP。

**鉴权**

- `ARACHNE_API_KEYS`：逗号分隔，trim，跳过空段
- 接受 `Authorization: Bearer <key>` **或** `X-Arachne-Key: <key>`
- `hmac.compare_digest`；长度不同则不算匹配，试下一把 key
- `ARACHNE_REQUIRE_AUTH` 默认 **false**。为 **true** 且没有有效 key → lifespan **拒绝启动**（fail-closed）
- `REQUIRE_AUTH=false`：完全忽略鉴权头（错误 key 也当匿名）
- `REQUIRE_AUTH=true`：除 `/health`、`/ready` 外所有路由要有效 key。`/metrics` 仅当 `ARACHNE_METRICS_PUBLIC=1` 时免鉴权；`/stats` 仅当 `ARACHNE_STATS_PUBLIC=1` 时免鉴权
- 缺 key / 错 key → HTTP 401，`unauthorized`

**Egress allowlist**

- `ARACHNE_EGRESS_ALLOWLIST`：逗号分隔域名后缀；空 = 关闭
- 在 `normalize_host` 之后：`host == suffix` 或 `host.endswith('.' + suffix)`，避免 `evil-example.com` 误匹配 `example.com`
- **只**约束用户抓取 URL（extract / jobs / suggest / render 目标）。**不**约束 `ARACHNE_LLM_BASE_URL`
- 失败 → HTTP 403，`egress_blocked`

**就绪**

- `GET /ready`：`SELECT 1` + job worker asyncio task 仍存活。成功 `{status: ok}`。失败 HTTP 503，`not_ready`

**请求 ID 与日志**

- 读 `X-Request-Id` 或生成 UUID4；回写到响应；写入日志。默认仍为文本 formatter；`ARACHNE_LOG_JSON=1` 时每行一个 JSON 对象。禁止记录 API key / Cookie

## 4. 架构

### 4.1 P3 同步流水线

```
Agent → FastAPI /extract
          → 加载/合并 session_id（若有）
          → 解析 site_profile（显式 id）或按请求 URL host 预匹配（缓存键）
          → QPS（全局固定 1s 窗口）
          → cache lookup（规范化 URL + 会话指纹 + render + ua_strategy + profile_id@version）
          → (miss) asyncio.Semaphore
               → headers_for_upstream (UA 策略)
               → fetch(httpx + 超时/连接重试) 或 render(Playwright)
               → 挑战检测 → 状态码拒绝
               → 按最终 URL host（或显式 id）应用 profile → extract
          → store cache（仅成功 ExtractResponse）
          → apply max_chars / 硬上限 + truncated
          → ExtractResponse JSON
```

`/health`、`/ready`、`/stats`、`/metrics` 不经过 QPS 与抽取信号量。`POST /jobs` 创建本身也不经过 QPS；job item 调用 `run_extract` 时才计入。`POST /profiles` 写盘不走 QPS。`POST /profiles/suggest` **计入**全局 QPS，fetch/render 占用抽取 semaphore；heuristic/LLM 在释放 semaphore 之后运行。

### 4.1.2 P6 suggest 流水线

```
Agent → POST /profiles/suggest
          → 加载/合并 session_id（若有）
          → QPS（全局固定 1s 窗口，与 /extract 共用）
          → asyncio.Semaphore
               → fetch(httpx) 或 render(Playwright)
               → 挑战检测 → 状态码拒绝 → HTML 闸门
          → heuristic DOM 打分 + lxml 自测
          → （strategy=llm|auto 且有 key）LLM chat + lxml 再测
          → { profile, evidence }（不写盘、不写 extract 缓存）
Agent → POST /profiles {profile, overwrite}
          → SiteProfile 校验 → 写 {id}.json → force reload
```

### 4.1.1 P4/P5 批量流水线（进程内 worker + SQLite）

```
Agent → POST /jobs（校验条数、写入 SQLite、入队）→ 202 {job_id, queued, total}
          → 单 consumer 出队
          → job status=running（await 写库）
          → 每条 item：job Semaphore(ARACHNE_JOB_CONCURRENCY)
               → run_extract（QPS + cache + 抽取 Semaphore + profiles）
               → succeeded: ExtractResponse（await 写库，索引 result url）
                 failed: {error:{code,message,detail}}（await 写库）
          → 全部终态 → completed；若曾 cancel → cancelled
Agent → GET /jobs/{id} 从 DB 轮询（X-Arachne-Client）
Agent → GET /jobs/search?url= 精确匹配 requested_url 或最终 url
Agent → DELETE /jobs/{id}（同一 client）
Agent → POST /jobs/{id}/cancel（pending 取消；running 收尾）
```

### 4.2 模块划分

```
app/
  main.py            # 路由、lifespan（鉴权 fail-closed、DB、job worker）、错误映射、request id
  db.py              # SQLAlchemy async engine / session / create_all
  models.py          # Pydantic 请求/响应/Error/Stats
  config.py          # 超时、UA、体积、并发、QPS、缓存、会话、重试、渲染、profiles、LLM、jobs、鉴权、allowlist
  errors.py          # ArachneError 与 HTTP 映射
  auth.py            # 可选 API key（Bearer 或 X-Arachne-Key）
  ssrf.py            # getaddrinfo + 非公网地址拒绝
  egress.py          # 用户抓取 URL 的域名后缀 allowlist
  transport.py       # httpx pin-IP（TCP 连解析到的公网 IP；TLS server_hostname=原 host）
  fetch.py           # httpx 异步拉取（可选 headers/cookies）；不完整链时一次临时 client
  tls_aia.py         # 叶子证书 / AIA 下载 / 信任上下文（certifi + 可选 bundle + 中间证书）
  extract.py         # HTML → 字段；apply_max_chars
  headers_policy.py  # 请求头允许名单
  cache.py           # URL 规范化、会话指纹、TTLCache
  limits.py          # 固定窗口 QPS、信号量、Stats（双写 Prometheus）
  metrics.py         # prometheus-client 指标
  logging_setup.py   # 文本或 JSON 日志（无密钥）；request id
  service.py         # QPS → cache → fetch/render/extract → 截断
  sessions.py        # Fernet 会话读写与合并（仍为文件，不进 DB）
  antibot.py         # 重试、UA 池、挑战标记
  render.py          # 可选 Playwright（动态 import；不 pin-IP）
  profiles/          # P3+P6：schema / loader / apply / suggest / llm / router
  jobs/              # models / tables / store（SQLite） / worker / router
scripts/
  write_session.py   # 离线写入 {id}.bin
profiles/
  examples/          # 文档样例；不是默认 ARACHNE_PROFILES_DIR
```

### 4.3 技术选型

| 层 | 选择 | 理由 |
|----|------|------|
| API | FastAPI + uvicorn | 异步、OpenAPI、适合工具调用 |
| 拉取 | httpx（async） | 超时/重定向清晰 |
| 抽取 | trafilatura（首选）+ lxml CSS profiles | 正文质量好；P3 站点选择器走 cssselect |
| 缓存 | cachetools.TTLCache | 进程内短 TTL；`requirements.txt` 用 `==` 钉死 |
| 会话加密 | cryptography Fernet | 对称加密会话文件；密钥仅环境变量 |
| 渲染 | 可选 Playwright | 独立 `requirements-playwright.txt`；默认镜像无浏览器 |
| 任务存储 | SQLAlchemy 2.x async + aiosqlite | SQLite 文件；`==` 钉死；启动 `create_all`，破坏性变更再上 Alembic |
| 指标 | prometheus-client | `/metrics` 与 `/stats` 双写；`==` 钉死 |

依赖保持薄；每加一个库要能说明它服务哪条流水线步骤。

### 4.4 运行参数

- 仅允许 `http` / `https`
- `httpx.Timeout(connect=5, read=15, write=15, pool=5)`（httpx 要求四项都给；connect/read 为锁定值）
- 响应体上限 2MB（`Content-Length` 超限或实际读取超限 → `too_large`）
- `main_text` 硬上限 `MAIN_TEXT_MAX_CHARS=100_000`（缓存之后应用）
- 链接最多 50；锚文本 `LINK_TEXT_MAX_CHARS=200`
- 正文图片最多 `ARACHNE_MAX_IMAGES=10`（不与 `metadata.og.image` 合并）
- User-Agent：`ARACHNE_USER_AGENT`，未设置或空白为桌面 Chrome 158 Windows；POST 调用方或会话可覆盖；`ua_strategy=rotate` 在未显式 UA 时从四个桌面 UA 中选取。httpx 默认头还有 Chrome 文档 Accept 与 `ARACHNE_ACCEPT_LANGUAGE`（默认 `zh-CN,zh;q=0.9`，空白回默认）。请求头在调用方未设置时再按实际 UA 填 Accept、按该默认填 Accept-Language。Playwright 不接收这些补齐值
- 共享 `httpx.AsyncClient`（FastAPI lifespan）
- 全局固定窗口 QPS=5（`ARACHNE_QPS`，窗口 1s，逻辑只在 `app/limits.py`）。`ARACHNE_QPS_MODE=queue|reject`，默认 `queue`；`ARACHNE_QPS_WAIT_SECONDS` 默认 30。`acquire` 返回 `wait_ms`。抽取并发 `asyncio.Semaphore(10)`（`ARACHNE_MAX_CONCURRENCY`），仅 cache miss（含 `render=true` 与自动渲染）
- 缓存：`TTLCache` TTL=60s、maxsize=256（`ARACHNE_CACHE_TTL_SECONDS`、`ARACHNE_CACHE_MAXSIZE`）
- 缓存键：规范化 URL（scheme/host 小写、去掉默认端口与 fragment、**保留 query 原顺序**）+ 会话指纹（合并后的 headers/cookies canonical JSON 再 sha256）+ `render` 标志 + `ua_strategy` + `profile_id@version`（无 profile 时该段为空字符串）。自动渲染成功后**写入**的 render 位为 `1`
- HTTP 代理：只读 `ARACHNE_HTTP_PROXY`（`app/config.py`，空=关）。有值时 httpx 走 proxy transport、**不用** `PinIPAsyncTransport`，`trust_env=false`（忽略 `HTTP_PROXY`/`HTTPS_PROXY`）。请求前仍 `assert_public_http_url` + egress。Playwright `launch(proxy=…)` 使用同一 URL（userinfo 拆成 username/password）。日志与错误 detail 去掉 userinfo。非法 URL → `fetch_failed`。请求体没有 proxy 字段
- 不完整 TLS 链（0.10.1）：仅当 connect 失败文本是缺中间证书（`unable to get local issuer` 等，不是过期或主机名不匹配）时，**最多一次** AIA。叶子用 arachne httpx 抓（同一代理 / pin-IP / SSRF；`CERT_NONE` 只用于读叶子，不带调用方 Cookie，不把响应当正文）。AIA URL 用 5s httpx 下载并 `assert_public_http_url`。不用 aia-chaser 的 `make_ssl_context_for_url`（叶子是直连 socket，AIA 走 urllib）。追到的中间证书必须能验回 certifi 或 bundle 里的根。临时 `SSLContext` = certifi + 可选 `./data/ca-bundle.pem` + 这些中间证书。共享 lifespan client 的 verify 仍是默认（加上合法 bundle），不写回补齐结果。进程内缓存键为 issuer/AKI，没有 AKI 时用 issuer。bundle 缺失或空 = 现行为；非法 PEM 记日志后忽略。没有 `ARACHNE_CA_BUNDLE`、没有 YAML、没有 AIA 开关。失败 `detail.kind=ssl`（antibot 不当 connect 重试，也不进 `AUTO_RENDER_ON`）；AIA 失败保留原始错误。成功日志 `host` + `aia_recovered=1`，成功 JSON 不新增字段。这是不完整链恢复，不是默认信任 Clash 或其他 MITM CA
- 只缓存成功 `ExtractResponse`，不缓存错误（含 `challenge_detected` / `render_*` / `session_invalid` / `profile_invalid`）
- 会话：`ARACHNE_SESSIONS_DIR`（默认 `./data/sessions`）、`ARACHNE_SESSION_KEY`
- 站点规则：`ARACHNE_PROFILES_DIR`（默认 `./data/profiles`，可为空）；热加载 debounce 1s
- Suggest 自测：`ARACHNE_SUGGEST_MIN_TITLE_CHARS=2`、`ARACHNE_SUGGEST_MIN_MAIN_CHARS=80`、`ARACHNE_SUGGEST_OVERLAP_RATIO=0.6`；skeleton `ARACHNE_SUGGEST_SKELETON_MAX_NODES=200`、`ARACHNE_SUGGEST_SKELETON_MAX_CHARS=30000`
- LLM（可选）：`ARACHNE_LLM_BASE_URL`（默认 `https://api.openai.com/v1`，再拼 `/chat/completions`）、`ARACHNE_LLM_API_KEY`（空则 llm 不可用）、`ARACHNE_LLM_MODEL`（默认 `gpt-4o-mini`）、`ARACHNE_LLM_TIMEOUT=30`
- 重试：`ARACHNE_MAX_RETRIES=2`，`ARACHNE_RETRY_BACKOFF_SECONDS=0.5,1`
- 渲染超时：`ARACHNE_RENDER_TIMEOUT=15`（拿到渲染并发槽之后、确保浏览器可用之前开始；排队不计入）。`ARACHNE_RENDER_CONCURRENCY=2`（小于 1 当作 1）。`ARACHNE_RENDER_WAIT_SECONDS=3`（DCL 后等待 `article, main, [role=main]`；401/403 与挑战/未授权自动回退跳过）。`ARACHNE_RENDER_LOCALE=zh-CN`，`ARACHNE_RENDER_TIMEZONE=Asia/Shanghai`（显式空字符串省略对应参数；与 UA / Accept-Language 的「空白回默认」不是同一个 helper）
- 薄正文：`ARACHNE_THIN_MAIN_CHARS=80`（`_env_int`；空白回 80；`<=0` 只关长度检查）。仅抽取在 `empty` 令牌开启时用它决定是否再渲染一次。未接受的 httpx 薄页不缓存
- 批量 jobs：`ARACHNE_JOB_MAX_URLS=50`、`ARACHNE_JOB_CONCURRENCY=3`
- 任务库：`ARACHNE_DATABASE_URL` 默认 `sqlite+aiosqlite:///./data/arachne.db`；`ARACHNE_JOB_DB_TTL_SECONDS=604800`（7 天；`0`=永久保留终态 job）
- 鉴权：`ARACHNE_REQUIRE_AUTH=false`、`ARACHNE_API_KEYS`、`ARACHNE_METRICS_PUBLIC`、`ARACHNE_STATS_PUBLIC`、`ARACHNE_PROFILES_WRITE=false`
- Egress：`ARACHNE_EGRESS_ALLOWLIST`（空=关闭）；只约束用户抓取 URL
- 日志：`ARACHNE_LOG_JSON=false`（默认文本）；`X-Request-Id`；结果文件 `ARACHNE_RESULT_LOG_DIR`（默认 `./data/logs`，显式空或空白关闭，不自动删除）
- Docker volume：`./data:/app/data`（库文件 + 会话目录 + profiles + 结果日志）
- **单实例**：SQLite + 进程内 worker，不要扩副本。TLS 在反向代理。

### 4.5 SSRF（P0 + P7a pin-IP）

流程：解析 URL → 可选 egress allowlist → `getaddrinfo` → 只在解析结果里没有任何公网地址时 `bad_url`。private / loopback / link-local / unspecified（含 IPv4-mapped IPv6）若和公网地址混在一起，不因此拒绝；pin-IP 只连公网地址。

**httpx**：未设置 `ARACHNE_HTTP_PROXY` 时，自定义 `AsyncBaseTransport` 在现有公网检查之后，按 getaddrinfo 顺序对每个仍通过 `is_blocked_ip` 的 A/AAAA 做 TCP 连接；TLS 的 `server_hostname` / SNI 为**原始 host**；HTTP `Host` 仍为原始 hostname。连接/读超时沿用现有值。每个请求与每次跳转仍走 SSRF hook。设置了代理时改走 httpx proxy transport，不做 pin-IP；hook 与 `fetch_url` 里的公网 / allowlist 检查仍在。

**Playwright（`render=true` 与自动渲染）**：只做 `assert_public_http_url` + allowlist，**不**在浏览器里 pin-IP。浏览器仍按 hostname 建连；`ARACHNE_HTTP_PROXY` 非空时，共享 Chromium 在 launch 时传入同一代理。不是每次渲染都 `chromium.launch`。

每次跳转前同样做 scheme / 公网 / allowlist 校验（httpx `request` hook）。`render=true` 在使用共享浏览器前对目标 URL 做同一检查。

**残留风险（DNS rebinding，render 路径）**：Playwright 在校验与浏览器实际连接之间，DNS 仍可能被换成内网地址；跟随跳转时同样存在窗口。httpx 路径通过 pin-IP 闭合该窗口。P7a 接受 render 残留并在此记录。

### 4.6 可观测性

抽取日志分两路。stderr 仍是一行空格分隔的 `key=value`。`ARACHNE_LOG_JSON=1` 时新增字段留在 `message` 字符串里，不另加顶层 JSON 键。原有字段：`latency_ms`、`error_code`、`cache`（hit/miss/`-`）、`session`（指纹前缀）、`profile`（`id@version` 或 `-`）、`url`、`request_id`、`qps_wait_ms`、`fetch_ms`、`extract_ms`、`render_launch_ms`、`render_goto_ms`、`render_wait_ms`（没跑的阶段 stderr 为 `-`，跑过为 `%.2f`，含 `0`；缓存命中五项都是 `-`）、`auto_render`（`0` 或 `1`，仅本请求接受了 Playwright 页）、`session_persist`、`render_used`（`0` 或 `1`，正文是否来自 Playwright，含缓存命中）、`render_attempted`（`0` 或 `1`，仅实际调用了 `render_url`）、`first_error`、`render_error`（空为 `-`）。有成功体或 `ArachneError` 时再加 `final_url`（`redact_url_userinfo`，没有则 `-`）、`status_code`（上游状态，没有则 `-`）、`http_status`（成功 200，否则 `http_status_for`）。成功再加 `title`（`json.dumps`，`ensure_ascii=False`，超过 120 字符截断并带 `…`）、`main_text_chars`、`links`、`images`、`truncated`（`0`/`1`）。错误再加 `message`（JSON 字符串）和 `detail`（紧凑 JSON，500 字符截断）。正在写文件时行末加 `log=`（文件在 cwd 下则相对路径并去掉开头的 `./`，否则绝对路径）。取消（既无成功体也无 `ArachneError`）不追加这些字段，也不合成 `cancelled`。stderr 不写 `main_text` 正文。

完整响应另存文件，不进 stderr。目录 `ARACHNE_RESULT_LOG_DIR`，经 `_env_optional_str`：未设置默认 `./data/logs`，显式空或空白则关闭。不写入 Compose `environment`。每次真正跑过的 `run_extract`（`GET`/`POST /extract` 和每条 jobs item，含缓存命中，以及除 `bad_url` 以外的错误）写一个 JSON：`{dir}/YYYY-MM-DD/{HHMMSS}-{host}-{8hex}.json`。日期、`HHMMSS` 和 `ts` 用同一次 `datetime.now().astimezone()`（进程本地时间；容器当前是 UTC，接受）。host 取请求 URL 经 `redact_url_userinfo` 之后的 hostname，IDNA，IPv6 的 `:` 换成 `-`，只留 `[A-Za-z0-9._-]`，空或非法为 `unknown`，最长 64。不处理重名后缀。文件模式 `0o600`。JSON 紧凑、UTF-8、`ensure_ascii=False`、末尾一个换行。信封含 `ts`、`request_id`、`job_id`、`index`、打码后的 `requested_url` / `final_url`、`http_status`、`upstream_status`、`cache`、`latency_ms`、`fetch_ms`、`extract_ms`、`render_launch_ms`、`render_goto_ms`、`render_wait_ms`（没跑为 JSON `null`，跑过为 float，含 `0.0`；缓存命中这五项均为 null）、`error_code`、`session`、`profile` 以及 `auto_render` / `session_persist` / `render_used` / `render_attempted` / `first_error` / `render_error`。`response` 是调用方拿到的 API 体：成功为 `apply_max_chars` 之后的 `ExtractResponse.model_dump(mode="json")`，错误为 `{error:{code,message,detail}}`（与 `arachne_error_handler` 相同）。jobs 的文件同样是这条抽取体，不是整个 JobView。`job_id` / `index` 只在信封里，非 job 为 null。Job HTTP 没有 `X-Request-Id`，`request_id` 为 `-`。`final_url` 与上游状态记的是本轮已经拿到的 page 或缓存条目（接受了页面之后的 `extract_empty` 仍有它们）；没有则为 JSON `null`（stderr 为 `-`）。不记录请求头、Cookie、HTML、`render` / `ua_strategy` / `max_chars`、`qualified_empty`。`bad_url`（`parse_http_url` 失败）、FastAPI 校验 400、取消不写文件。suggest 不写文件，stderr 保持 0.12.1 的字段，不加这五项阶段耗时。写盘在打出 stderr 之后 `create_task`，任务里 `await run_in_cpu_pool` 做 `mkdir` + 同目录 `mkstemp` + `os.replace`，不 fsync，不在返回前等待，不等待进程退出。写失败只打一条 warning，不让抽取失败，也不重试。不自动删除；按天目录手工 `rm`。

Suggest 另记 `strategy`，并带同样的 `qps_wait_ms` / `auto_render` / `render_attempted` / `first_error` / `render_error`。不新增响应 JSON 字段、响应头、`/stats` 或 Prometheus 计数。Job worker 另记 `job_id` / `total` / 终态。禁止记录 Cookie / Authorization / cookies / 会话明文 / LLM API key / `X-Arachne-Key` / `ARACHNE_SESSION_KEY` / 代理或页面 URL 的 userinfo。重试只记录 `attempt` / `delay_s` / `error_code`。代理启用时日志写打码后的 `proxy=`。默认文本 formatter。`GET /metrics` 与 `/stats` 双写。

## 5. 实现分期（开发计划）

### P0 — 可用同步抽取（已实现）

- [x] 落地 `models`（含 `links: [{href, text}]`）
- [x] `fetch`：httpx、超时、体积、Content-Type 检查
- [x] `extract`：trafilatura 抽 title / main_text；lxml 抽 links；metadata 含 description / language / content_type / og
- [x] 错误码与 HTTP 映射（含 `extract_empty`）
- [x] 用公开样例 URL 实测；README 更新 curl 与 Agent 调用说明
- [x] 单元测试（mock）+ 可选 `@pytest.mark.integration` 活测
- [x] **不含** Cookie、队列、DB、Playwright（会话在 P1）

### P1 — Agent 生产可用性（已实现）

- [x] 请求侧可选 `headers` / `cookies`（POST only；允许名单；Cookie 不走 headers）
- [x] 基础速率限制（固定 1s 窗口 QPS=5）与并发上限（cache miss 上 Semaphore(10)）
- [x] 短 TTL 结果缓存（规范化 URL + 会话指纹；只缓存成功）
- [x] 链接筛选（跳过 `#` / `tel:` / 非 http(s)）与 `max_chars` / 硬上限 + `truncated`
- [x] 结构化日志（无密钥）、`GET /stats`
- [x] **不含** Playwright、站点规则、Redis/队列/DB、GET 会话、缓存错误、成功体 `cached` 字段

### P2 — 登录态与反爬韧性（已实现）

- [x] **受控登录态**：POST 注入约定 + 可选加密 `session_id`（Fernet 文件；`scripts/write_session.py`；无会话 HTTP API）
- [x] **反爬对抗（防御性）**：超时/连接重试与退避、`ua_strategy`、挑战页 → `challenge_detected`
- [x] 可选 `render=true`（Playwright 动态 import；默认镜像无浏览器）
- [x] **不做**：验证码破解服务、自动撞登录、漏洞利用、队列（P4）、DB（P5）

### P3 — 站点专用规则库（已实现）

- [x] JSON 文件 profiles（`ARACHNE_PROFILES_DIR`）；`hosts` + CSS `title_selector` / `main_selector` / `remove_selectors` / `meta` / `strict` / `disable_links`
- [x] POST 可选 `site_profile`（强制 id）；省略则按最终 URL host 自动匹配（`normalize_host`）
- [x] 显式 id 缺失/非法 → `profile_invalid`（400）；未知站点或坏文件跳过 → 通用抽取
- [x] 同 host 冲突：字典序最大 `profile_id` 获胜 + warning
- [x] 目录 mtime 热加载（debounce 1s）
- [x] 响应 `profile_id` / `profile_version` / `profile_fallback`；缓存键含 `profile_id@version`
- [x] **不做**：host glob、XPath、DB、远程拉取、profile 内 Python

### P4 — 批量队列（已实现）

- [x] `POST /jobs` 提交 URL 列表（HTTP 202 `{job_id, status: queued, total}`）；`GET /jobs/{id}` 查状态、计数与 per-item 结果
- [x] 进程内 `asyncio.Queue` + 单 consumer；每 job `ARACHNE_JOB_CONCURRENCY`（默认 3）；每条 item 复用 `run_extract`
- [x] 创建不消耗全局 QPS；item 抽取消耗（现有 limiter + semaphore）
- [x] `POST /jobs/{id}/cancel`：pending→cancelled；running 收尾；终态幂等 200
- [x] 内存 TTL 已由 P5 SQLite 取代；未知 id / client 不匹配 → `job_not_found`（404）
- [x] 轮询约定；**无** list API、**无** webhook；单条失败 job 仍 `completed`
- [x] **P5 已落地**：SQLite 持久化；会话仍不进 DB；无 Redis / 跨进程队列 / 回调推送

### P5 — 持久化存储（已实现）

- [x] 任务与抽取结果存 SQLite（SQLAlchemy 2.x async + aiosqlite）；DB 为 jobs 唯一真源；每次状态变更同步 await 写
- [x] 启动 `create_all`（无 Alembic）；破坏性 schema 变更时再引入 Alembic
- [x] `ARACHNE_DATABASE_URL` 默认 `sqlite+aiosqlite:///./data/arachne.db`；确保 data 目录存在；Compose `./data:/app/data`
- [x] 可选 `X-Arachne-Client` → `client_id`（默认 `"default"`）；GET / DELETE / search / cancel 按 client 隔离，不匹配 → `job_not_found`
- [x] `GET /jobs/search?url=&limit=`：item `requested_url` 或结果最终 `url` 精确匹配
- [x] `DELETE /jobs/{id}`；`ARACHNE_JOB_DB_TTL_SECONDS` 默认 7 天，`0` 永久保留，`>0` 清理过期终态 job
- [x] 会话材料仍为 Fernet 文件，**不**迁入 DB
- [x] **不做**：PostgreSQL、Redis、webhooks、多副本

### P6 — 半自动站点 profiles（已实现）

- [x] `POST /profiles/suggest`：url + 可选 session/headers/cookies/render + `strategy` heuristic|llm|auto（默认 heuristic）；**不写盘**
- [x] 与 `/extract` 共用全局 QPS + 抽取 semaphore；复用 fetch/session/render/SSRF
- [x] heuristic：DOM 打分 → CSS；lxml 自测（可配置最小 title/main 长度 + 与页面文本重叠）；id 来自 normalize_host（点→短横）
- [x] llm：OpenAI 兼容 chat；DOM skeleton + heuristic 草稿；JSON 选择器必须 lxml 校验；无 key → `llm_unavailable`（501）；失败 → `llm_failed`（502）
- [x] auto：无 key 则 heuristic + `llm_skipped=no_key`；有 key 失败则回退 heuristic + `llm_skipped=llm_failed`
- [x] 一条主 profile + evidence 中最多 3 条 alternatives
- [x] `POST /profiles`：完整 P3 schema + `overwrite`（默认 false）；已存在且非 overwrite → `profile_exists`（409）；手写合法；全局目录
- [x] 写入后 force reload 现有 ProfileRegistry
- [x] **不做**：per-client 子目录、suggest 写盘、把 LLM SDK 加入默认依赖（用现有 httpx）

### P7a — 单实例生产加固（已实现）

- [x] 可选 API key（`ARACHNE_API_KEYS` + Bearer 或 `X-Arachne-Key`）；`REQUIRE_AUTH` 默认 false；true 且无 key → 拒绝启动
- [x] `/health`、`/ready` 免鉴权；`/metrics` / `/stats` 由 `*_PUBLIC` 控制
- [x] `POST /profiles` 写盘闸门 `ARACHNE_PROFILES_WRITE`（默认关，与鉴权无关）
- [x] `GET /ready`：DB `SELECT 1` + worker task 存活；失败 `not_ready` 503
- [x] httpx pin-IP transport；每请求 / 每跳转 SSRF hook 仍在
- [x] `ARACHNE_EGRESS_ALLOWLIST` 只约束用户抓取 URL，不约束 LLM
- [x] Playwright **不** pin-IP；DESIGN 记录 render DNS-rebinding 残留
- [x] `ARACHNE_LOG_JSON` + `X-Request-Id`；不记录 key / cookie
- [x] `GET /metrics`（prometheus-client==0.26.0）与 Stats 双写
- [x] `ARACHNE_JOB_DB_TTL_SECONDS` 默认 604800；`_env_bool` helper
- [x] **不做**：多副本 / Postgres / Redis、OAuth、应用内 TLS、webhook、key→client 绑定

### P8′ — 傻瓜抽取（0.9.0，已实现）

调用方继续只 POST `/extract`（或 jobs）里的 `url`。复杂度留在服务端。单实例个人使用。

- [x] `ARACHNE_QPS_MODE=queue|reject`，默认 `queue`；等待到 1s 固定窗口有空位，`ARACHNE_QPS_WAIT_SECONDS` 默认 30，超出仍 `rate_limited`。非法 mode → `queue`。`wait<=0` 立即 `rate_limited`。排队只在 `limits.py`，`acquire` 返回 `wait_ms`
- [x] 每次 `run_extract` / `run_suggest` 只 acquire 一次；自动渲染不占第二个 QPS 名额，且留在同一次 semaphore 内
- [x] 代理仅 `ARACHNE_HTTP_PROXY`（空=关）。设置后 httpx 用 proxy transport、不用 pin-IP；仍先做公网 + egress 检查。Playwright 用同一代理。日志打码 userinfo。非法 URL → `fetch_failed`
- [x] `ARACHNE_AUTO_RENDER` 默认 true。仅当请求 `render=false` 且 `challenge_detected` 且 Playwright 可 import。没有 Playwright 则返回原错误，不改成 `render_unavailable`。显式 `render=true` 只走浏览器。成功时缓存 render 位 = 1。suggest 走同一 fetch helper
- [x] 响应不新增字段。日志 `qps_wait_ms`、`auto_render=0|1`
- [x] `/stats` 与 Prometheus 双写 `qps_waits`、`qps_wait_ms_sum`（指标侧为秒：`arachne_qps_wait_seconds_sum`）、`auto_renders`
- [x] Compose profile `playwright` 构建 `Dockerfile.playwright`；默认仍是瘦镜像
- [x] **不做**：按 host 限速、代理池、mnemo、profiles/auth/DB schema、把 Chromium 塞进默认镜像、多副本 / Redis。对 `unauthorized_upstream` 的一次浏览器回退见 P9′。对 `extract_empty` 与过短正文的一次自动渲染见 0.12.1（0.9.0 当时不做）

### P9′ — 软墙回退与自动会话（0.10.0，已实现）

调用方继续只 POST `/extract`（或 jobs）里的 `url`。不新增响应字段，不新增 Prometheus 计数，不扩大 `CHALLENGE_MARKERS`，不做站点白名单，不解验证码，不保证 Reuters 或任何站点成功。

- [x] `ARACHNE_AUTO_RENDER` 默认 true。`ARACHNE_AUTO_RENDER_ON` 默认现为 `challenge,unauthorized,empty`（0.12.1 起含 `empty`；0.10.0 当时是 `challenge,unauthorized`）。显式空字符串 → 没有自动渲染码。未知 token 忽略
- [x] `render=false` 且 httpx 错误码在集合内且 Playwright 可 import → 一次 `render_url`（同一 QPS 与 semaphore）。缺 Playwright 保持原错误，不改成 `render_unavailable`
- [x] `ARACHNE_SESSION_PERSIST` 默认 true（只关写入）。无/非法 `ARACHNE_SESSION_KEY` 跳过写入，抽取仍可成功，日志 `session_persist=skipped_no_key`。不发明密钥
- [x] 浏览器 Cookie 展平为 name→value（同名后者胜，不过滤 domain），headers 存 `{}`。`_accept_page` 通过后写：自动回退与显式 `render=true` 都写。空 jar 不覆盖旧文件
- [x] 无 `session_id` 时读 `auto-<host>`（坏文件忽略）。有 `session_id` 时只读该 id，且不写 auto。suggest 可读不可写。`run_extract` / jobs 可写
- [x] 成功非空写入覆盖文件。失败不动旧文件。`write_session_file` 同目录临时文件 + `os.replace`
- [x] **不做**：新浏览器引擎、WebFetch、代理池、指纹、jobs schema、新响应字段、新 Prometheus 计数

### P10′ — 调用方文档契约（0.10.0，仅文档）

行为与 P9′ 相同。不升到 0.11，不新增端点或响应字段。

- [x] README、DESIGN §3.0、OpenAPI 短说明：主入口 `POST /extract`；httpx → `ARACHNE_AUTO_RENDER_ON` 软墙码 → 至多一次 Playwright；`render: true` 跳过 httpx
- [x] 写明 `ARACHNE_AUTO_RENDER`、`ARACHNE_AUTO_RENDER_ON`、`ARACHNE_SESSION_PERSIST`、`ARACHNE_SESSION_KEY`，以及已有的代理 / QPS 开关
- [x] 验证码与登录墙仍需人；无绕过工具
- [x] 有状态浏览器会话（多步 / 人工交接）推迟；外部浏览器池不计划
- [x] **不做**：新 `/browse`、扩大自动渲染触发集合、新响应字段、验证码破解

### 0.10.1 — 不完整证书链（已实现）

httpx 拉取遇到缺中间证书时补齐一次。响应契约不新增字段。不把 `fetch_failed` / `ssl` 放进 `ARACHNE_AUTO_RENDER_ON`。不改 LLM 的 httpx client，不改 Playwright 行为。

- [x] 触发只限链不完整类原因（`CERTIFICATE_VERIFY_FAILED` 且 `unable to get local issuer` 等）。过期、主机名不匹配不追 AIA，但仍是 `kind=ssl`
- [x] 最多一次临时 `AsyncClient(verify=组装后的上下文)`。共享 client 保持默认校验，外加可选 `./data/ca-bundle.pem`
- [x] 叶子与 AIA 下载走同一 `ARACHNE_HTTP_PROXY` / pin-IP / SSRF。`CERT_NONE` 只用于读叶子。同步密码学与 `aia_chase_cert` 放在 `asyncio.to_thread`；AIA HTTP 留在事件循环（短超时，对齐 connect 5s）
- [x] 不用 `make_ssl_context_for_url` / `fetch_ca_chain_for_host`（后者 `[:1]` 丢掉中间证书）。中间证书要能验回已信任的根
- [x] 可选多 PEM `./data/ca-bundle.pem`。缺失或空 = 现行为。非法 PEM 软失败（日志 + 忽略，回退 certifi）。`.gitignore` 忽略该文件。Compose 只说明 PEM 放在 `./data/`，不默认挂载 Clash CA
- [x] 依赖钉 `aia-chaser==3.4.1`（tenacity 作为传递依赖即可）
- [x] **不做**：`ARACHNE_CA_BUNDLE`、YAML、AIA 开关、成功 JSON 新字段、把校验关掉去“总是信任 Clash”

### 0.11.0 — 自动渲染缓存回退（已实现）

`render: false` 在自身缓存键未命中时，读取同一指纹的 `render: true` 条目。写路径不变：自动渲染与显式 `render: true` 只写入 `render=true` 键；httpx 成功只写入 `render=false` 键。不把结果再写到 `auto-<host>` 持久化后的指纹下。TTL 仍是 `ARACHNE_CACHE_TTL_SECONDS`（默认 60），无新配置项。成功 JSON 不新增字段。HTTP `GET`/`POST /extract` 在正文来自 Playwright（含这类缓存命中）时设置 `X-Arachne-Render: 1`；httpx 成功与错误响应省略该头。Job 存档与 `GET /jobs/{id}` 不加字段、不加该头。`/profiles/suggest` 不走 extract 缓存，也不加该头。

### 0.11.1 — 抽取 CPU 离开事件循环（已实现）

`ARACHNE_MAX_CONCURRENCY` 信号量只包住 fetch/render；persist（含 `fsync`）与 `_extract_response` 在释放之后、仍按「先 persist 再 extract」的顺序执行。独立 4 线程池（无新环境变量），通过复制 `contextvars` 的 `run_in_executor` 提交，以便 `X-Request-Id` 进到工作线程。`extract_page` 的 CPU 走同一池。suggest 只把 `suggest_heuristic`、`dom_skeleton`、以及 LLM 返回后的 `selector_set_from_payload` 校验放进池；LLM 的 `await` 留在事件循环。池内抛出的 `ArachneError`（如 `extract_empty`）原样向上传，不改写成 `internal`。

### 0.12.0 — 桌面 UA、文档 Accept、渲染 context（已实现）

响应 JSON 与 `X-Arachne-Render` 不变。缓存键形状不变。不改 Playwright 版本，不加 stealth、`sec-ch-ua`、`Accept-Encoding` 或 TLS 指纹。

- [x] 默认 UA 为桌面 Chrome 158 Windows。`ARACHNE_USER_AGENT` 未设置或只有空白 → 该默认。调用方 / 会话 UA 优先于默认和 `rotate`
- [x] httpx 客户端默认头含 Chrome 文档 Accept 与 `ARACHNE_ACCEPT_LANGUAGE`（默认 `zh-CN,zh;q=0.9`，空白回默认）。`headers_for_upstream` 先定 UA，再在缺失时填 `accept_for_ua`，再填 Accept-Language。`Chrome/` 先于 `Safari/` 判断
- [x] Playwright 只收调用方/会话头。httpx 用补齐后的头。不把默认 UA 写进 `new_context`
- [x] `locale` / `timezone_id`：未设置用 `zh-CN` / `Asia/Shanghai`，显式空则省略。无 viewport。headless 保持
- [x] 渲染预算从 `chromium.launch` 前开始。goto 超时为剩余毫秒且至少 1。DCL 后有限等待正文选择器；selector `TimeoutError` 仍返回 HTML；`RENDER_WAIT_SECONDS<=0` 或 goto 后剩余为 0 则跳过等待
- [x] Compose 的 `arachne` 与 `arachne-playwright` 都转发上述变量（`${VAR:-default}`）。瘦服务不加 `AUTO_RENDER*`

### 0.12.1 — 空页与薄正文自动渲染一次（已实现）

响应 JSON、`X-Arachne-Render`、缓存键形状与 TTL 不变。不新增 `/stats` 或 Prometheus 计数。只 `run_extract`（含 jobs）升级空/薄页。suggest 与显式 `render: true` 不跑这次检查。

- [x] `empty` → `extract_empty`。未设置 `ARACHNE_AUTO_RENDER_ON` 时默认 `challenge,unauthorized,empty`。显式空字符串仍是没有码。未知 token 忽略
- [x] httpx 页通过闸门后，若 `escalate_empty` 且总开关开且选中 `empty`：在 CPU 池里做通用 HTML 检查（无站点 profile）。解析失败，或与 `extract_html` 相同的标题来源和正文都空 → 需要渲染。否则若 `ARACHNE_THIN_MAIN_CHARS > 0`（默认 80）且清洗后的 trafilatura 正文更短 → 需要渲染。长度不用 fallback 导航文本。`<=0` 只关长度检查
- [x] 只尝试一次 Playwright。渲染结果仍薄则返回它，并写入 `render=true` 缓存键。已是浏览器页不再查
- [x] Playwright 缺失、`render_unavailable`、`render_failed`：保留 httpx 页（能抽出则 200，真空则 422 `extract_empty`），不改写成 `render_unavailable`，且 `auto_render` 仍为 0 时不缓存。渲染页过不了 `_accept_page` 则抛该错误。挑战/未授权路径不变：缺失或 `render_unavailable` 保留原错误，`render_failed` 替换原错误
- [x] 接受浏览器页之后仍先 persist 再抽取。日志始终带 `render_attempted`、`first_error`、`render_error`

### 0.13.0 — 抽取结果落盘（已实现）

响应 JSON、`X-Arachne-Render`、缓存键与缓存行为不变。不新增 `/stats` 或 Prometheus 计数。不改 Playwright 版本。

- [x] `ARACHNE_RESULT_LOG_DIR` 用 `_env_optional_str`。未设置默认 `./data/logs`。显式空或空白关闭。不写入 Compose `environment`（只在文件头注释）。`.gitignore` 忽略 `data/logs/`
- [x] 每次实际执行的 `run_extract`（含 `GET`/`POST /extract`、每条 jobs item、缓存命中、以及除 `bad_url` 外的错误）写一个 JSON 文件。`bad_url`、校验 400、取消不写。suggest 不写。不合成 `cancelled`
- [x] 路径 `{dir}/YYYY-MM-DD/{HHMMSS}-{host}-{8hex}.json`。时间用 `datetime.now().astimezone()`。host 经 `redact_url_userinfo` 再取 hostname，IDNA，IPv6 `:` → `-`，只留 `[A-Za-z0-9._-]`，否则 `unknown`，最长 64。不加重名后缀。模式 `0o600`
- [x] `response` 是调用方拿到的 API 体（成功为 `apply_max_chars` 之后的 `model_dump(mode="json")`，错误为 `{error:{code,message,detail}}`）。`job_id` / `index` 只在信封。Job 的 `request_id` 为 `-`
- [x] stderr 在 0.12.1 字段之后追加 `final_url` / `status_code` / `http_status`，成功再加截断后的 JSON `title` 与计数字段，错误再加 `message` / `detail`，写文件时行末 `log=`。不把 `main_text` 打到 stderr。取消仍是原来的一行
- [x] 先算出路径并快照信封，打 stderr，再 `create_task` + CPU 池写入（`mkstemp` + `os.replace`，不 fsync）。不 await，不等退出，不自动删除。写失败只 warning

### 0.13.2 — 阶段耗时、共享 Chromium、少等一次、少解析一次（已实现）

响应 JSON、响应头、`X-Arachne-Render`、`/stats` 和 Prometheus 计数都不新增。只改 `arachne_auto_renders_total` 的 HELP，使它覆盖 `render: false` 时成功的自动 Playwright 回退（含未授权和空页，不只 `challenge_detected`）。Playwright 仍钉在 1.55.0。不使用持久化 `user_data` 目录。

- [x] `run_extract`（`GET`/`POST /extract` 和每条 jobs item）把 `fetch_ms`、`extract_ms`、`render_launch_ms`、`render_goto_ms`、`render_wait_ms` 写进 stderr（紧跟 `qps_wait_ms`，有值用 `%.2f`，含 `0`，没有则 `-`）和结果日志信封（紧跟 `latency_ms`、在 `error_code` 之前，float 或 `null`）。缓存命中五项都缺，只留总 `latency_ms`。`run_suggest` 不加这些字段，也不写结果文件。`ARACHNE_LOG_JSON=1` 时新字段留在 `message` 里
- [x] `fetch_ms` 包住 `fetch_with_retries`。显式 `render: true` 不走 httpx，因此没有 `fetch_ms`。`extract_ms` 是薄检查加正式抽取的 CPU 时间，不含渲染
- [x] 进程内一个共享 Chromium。第一次真正渲染时懒启动。每个请求仍新建并关闭 context。`shutdown_browser()` 在 lifespan 里、job worker 停止之后调用。浏览器状态只在 `app/render.py`
- [x] `ARACHNE_RENDER_CONCURRENCY` 默认 2。未设置或空白为 2，小于 1 当作 1，非整数与其他 int 设置一样在 import 时失败。超出的渲染排队，不新增错误码。排队不计入 `ARACHNE_RENDER_TIMEOUT`，计入总 `latency_ms`。超时在拿到槽之后、确保浏览器可用之前开始
- [x] 导航中浏览器或页面被关闭（Playwright 1.55 `TargetClosedError` 或同等关闭错误）时丢掉共享实例，并在同一次渲染里冷启动一次。超时、挑战页、SSRF、`TimeoutError`、`ArachneError` 和普通业务失败不重启。两次失败仍是原来的 `render_failed`。`render_launch_ms` 含拆掉再启动的时间；`render_goto_ms` / `render_wait_ms` 累加这次渲染里已经开始的阶段，包括失败的那次。已有健康浏览器时 `render_launch_ms` 为 0。跳过 selector 等待时 `render_wait_ms` 为 0
- [x] 跳过 `wait_for_selector` 但仍 `page.content()`：导航状态 401 或 403；或这次渲染是 httpx 已经报了 `challenge_detected` / `unauthorized_upstream` 之后的自动回退。薄/空升级，以及显式 `render: true` 且状态不是 401/403，仍等待。`ARACHNE_RENDER_WAIT_SECONDS` 默认仍是 3。`<=0` 或预算耗尽时的跳过行为不变。selector 超时仍返回 HTML
- [x] 同一份非薄 httpx HTML 在通用路径上只调用一次 `trafilatura.extract`。薄/空规则仍由 `html_needs_render` 的布尔结果决定，不从 profile 抽取判断。`fetch_ready_page` 做一次通用解析并复用 trafilatura 文本和 metadata，不复用 lxml 树。选中 profile 时不复用。渲染成功后只抽新的浏览器 HTML。Playwright 页不再做薄检查。未接受的薄 httpx 页不进缓存
- [x] `ResultCache.get_entry` 只接受 `CacheEntry`。其他类型是未命中。`set()` 仍只写 `CacheEntry`

### 0.13.1 — 连接错误原因与 DataDome 分类（已实现）

响应 JSON 不新增字段。不改 `app/service.py` 自动渲染（仍至多一次）。不新增依赖。

- [x] 连接失败的 `detail.reason` 不再为空。`format_error_text` 沿 `__cause__` 再 `__context__` 最多 6 层（防环），收集 `str` 与字符串参数，丢掉空串，按首次出现合并重复，保留原大小写，用 ` | ` 连接。`error_text()` 是其小写形式，SSL/AIA 分类不变。`kind` 仍由 `is_ssl_connect_error` 决定，ssl 与 connect 都走这条 reason。stderr 仍把整段 detail JSON 截到 500；API JSON 与结果日志 `response.error.detail` 不截断
- [x] DataDome 页（`please enable js and disable any ad blocker`，以及仅 401/403 上的 `datadome` / `var dd=`）改为 `challenge_detected`，API HTTP 403，不再是 `unauthorized_upstream` / 502。`detail` 仍只有上游 `status_code`。2xx 仅有公司名 DataDome，或没有那句提示的 `datadome` / `var dd=`，不是挑战页
- [x] `ARACHNE_AUTO_RENDER_ON` 若只有 `unauthorized`，这类页不再自动渲染。默认与同时包含 `challenge` 的配置仍至多渲染一次

## 6. 路线图总览

```mermaid
flowchart LR
  P0[P0 同步抽取] --> P1[P1 Agent 生产化]
  P1 --> P2[P2 会话与反爬韧性]
  P1 --> P3[P3 站点规则库]
  P2 --> P4[P4 批量队列]
  P3 --> P4
  P4 --> P5[P5 持久化]
  P3 --> P6[P6 半自动 profiles]
  P5 --> P6
  P6 --> P7[P7a 单实例加固]
  P7 --> P8[P8′ 傻瓜抽取]
  P8 --> P9[P9′ 自动会话]
  P9 --> P10[P10′ 调用方文档]
```

与用户后续需求的对应关系：

| 用户提到的能力 | 落点 | 说明 |
|----------------|------|------|
| 登录态 / Cookie 抓取 | P1 注入 + P2 会话文件 | 调用方授权后注入或引用加密文件；非服务端代登破解 |
| 反爬对抗 | P2 | 韧性与可观测，非攻击工具 |
| 站点专用规则库 | P3 | 本地 JSON；非 DB |
| 半自动生成规则 | P6 | suggest 不写盘；POST /profiles 确认写入 |
| 批量队列 | P4 | 进程内队列 + 轮询 |
| 持久化存储 | P5 | SQLite jobs；会话仍为文件 |
| 内网 sidecar 加固 | P7a | 可选 API key、pin-IP、allowlist、/ready、/metrics；非多副本 |
| 傻瓜抽取（排队 / 代理 / 自动渲染） | P8′ | 仍是单次 POST `url`；无多副本 |
| 软墙后再试一次浏览器并记住 Cookie | P9′ | 仍是单次 POST `url`；不解验证码；复用要 `SESSION_KEY` |
| 调用方怎么选入口与访问策略 | P10′ | 仅文档。主入口 `POST /extract`；无 `/browse` |
| 有状态浏览器会话（多步 / 人工交接） | 推迟 | 设计记录。不新增 API，不在 0.10.0 实现 |
| 外部浏览器池 | 不计划 | 不做 |
| 「认证绕过」 | **不实现攻击型绕过** | 以受控会话 + 明确错误码替代 |

## 7. 与当前仓库状态

- 0.13.2：抽取日志增加阶段耗时（不进成功 JSON）。进程内复用 Chromium，`ARACHNE_RENDER_CONCURRENCY` 默认 2，渲染超时在拿到并发槽之后开始。401/403 与挑战/未授权自动回退跳过 selector 等待。同一份 httpx HTML 的通用抽取只跑一次 trafilatura
- 0.13.1：连接错误 `detail.reason` 沿 `__cause__` / `__context__` 取原文，不再为空。401/403 DataDome 页改为 `challenge_detected`（API HTTP 403）。成功 JSON 不新增字段。`ARACHNE_AUTO_RENDER_ON` 若只有 `unauthorized`，这类页不再自动渲染；默认仍包含 `challenge`
- 0.13.0：抽取结果 JSON 落到 `ARACHNE_RESULT_LOG_DIR`（默认 `./data/logs`，显式空关闭）。stderr 仍是一行摘要。文件不自动删除。响应契约不新增字段
- 0.12.1：`empty` 令牌默认开启；仅抽取可对空页或过短 trafilatura 正文自动渲染一次；未接受的 httpx 薄页不缓存。响应契约不新增字段
- 0.12.0：默认桌面 Chrome UA；httpx 补 Accept / Accept-Language（调用方优先）；Playwright 只收调用方头，并可带 locale / timezone 与有限 DCL 后等待。响应契约不新增字段
- 0.11.1：extract/suggest 同步 CPU 与会话 fsync 走 4 线程池；并发槽在 fetch/render 后释放；响应契约不新增字段
- 0.11.0：`render: false` 可回退同一指纹的渲染缓存；`X-Arachne-Render: 1` 标示 Playwright 正文（含缓存命中）；成功 JSON 不新增字段
- 0.10.1：httpx 不完整 TLS 链最多 AIA 一次（`kind=ssl` 不重试、不自动渲染）；可选 `./data/ca-bundle.pem`。响应契约不新增字段。不默认信任代理 MITM CA
- 0.10.0：`ARACHNE_AUTO_RENDER_ON`（含 `unauthorized_upstream`）、Fernet `auto-<host>` 读写；响应契约不新增字段；复用需要 `ARACHNE_SESSION_KEY`。P10′ 把同一行为写成调用方契约（§3.0）：无 `/browse`，验证码/登录墙要人，有状态浏览器会话推迟，外部浏览器池不计划
- 0.9.0：QPS `queue`、`ARACHNE_HTTP_PROXY`、`challenge_detected` 自动 Playwright；响应契约不新增字段
- 0.8.1：`ExtractResponse.images` 从正文区域收集 `<img>`；`metadata.og.image` 独立、不合并
- P7a 已实现：可选 API key、`/ready`、httpx pin-IP、egress allowlist、JSON 日志、`/metrics`、profiles 写盘闸门
- P6 仍有效：`POST /profiles/suggest` 与 `POST /profiles`；suggest 不写盘；写入需 `ARACHNE_PROFILES_WRITE=1`
- P5 仍有效：同步 `/extract` 与批量 `/jobs`；jobs 落 SQLite；**单实例**，不要扩副本
- 会话仍为 Fernet 文件；**无** PostgreSQL / Redis / webhook / OAuth；TLS 在反向代理
- 运行时依赖钉死在 `requirements.txt`（`==`，含 `cachetools`、`cryptography`、`aia-chaser`、`cssselect`、`sqlalchemy`、`aiosqlite`、`prometheus-client`）；Playwright 见 `requirements-playwright.txt`；LLM 用 httpx，无额外 SDK
- 单元测试默认不访问网络、不需要浏览器；LLM / DNS / transport mock；活测：`ARACHNE_INTEGRATION=1 pytest -m integration`

## 8. 验收（P7a）

1. `uvicorn app.main:app` 可在**未安装 Playwright**、**未配置 LLM key**、**REQUIRE_AUTH=false** 时启动；OpenAPI version `0.13.2`  
2. `ARACHNE_REQUIRE_AUTH=true` 且 `ARACHNE_API_KEYS` 为空 → lifespan 拒绝启动  
3. 鉴权开：无 key / 错 key → `unauthorized`（401）；Bearer 或 `X-Arachne-Key` 均可；`/health` 与 `/ready` 免鉴权；`/metrics`、`/stats` 受 `*_PUBLIC` 控制  
4. `POST /profiles` 在 `ARACHNE_PROFILES_WRITE` 未开时 → `forbidden`（403），即使鉴权关闭  
5. `GET /ready` 在 DB 或 worker 失败时 → `not_ready`（503）  
6. allowlist 开启时 off-suffix 抓取 URL → `egress_blocked`（403）；`evil-example.com` 不匹配 `example.com`；LLM base URL 不受约束  
7. httpx 对解析到的公网 IP 建连，Host / SNI 保持原 hostname；Playwright 不 pin-IP  
8. README / DESIGN 记录 env、鉴权示例、单实例与 TLS 警告、TTL 默认 7 天  
9. `pytest -m "not integration"` 通过（mock；不要求本机有浏览器或 LLM）

---

文档变更随实现迭代；重大契约变更需升版本号并通知 Agent 集成方。
