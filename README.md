# arachne

**URL → structured JSON** extract service for AI agents, with optional SQLite-backed batch jobs.

The service fetches HTML with `httpx` (optional headless Playwright) and extracts `title` / `main_text` / metadata / links / content-area `images`. Optional JSON site profiles in `ARACHNE_PROFILES_DIR` override CSS title/main/meta. `POST /profiles/suggest` proposes a profile from a live page (no disk write); `POST /profiles` saves one (requires `ARACHNE_PROFILES_WRITE=1`). POST `/extract` may inject caller `cookies` / allowlisted `headers`, reference a Fernet-encrypted `session_id`, set `ua_strategy`, set `render`, or force `site_profile`. `POST /jobs` queues many URLs; poll `GET /jobs/{id}` (reads SQLite). Default install has **no** browsers, Redis, PostgreSQL, or webhooks. Job rows **survive process restart**; sessions stay Fernet files.

This is a **trusted single-instance / intranet sidecar**. Do not run multiple replicas (SQLite + in-process worker). Terminate TLS at a reverse proxy; the app speaks HTTP. Optional shared API keys are not OAuth and are not bound to a client.

API contract version **0.13.2**.

## Caller contract

Arachne is an AI-agent service: one URL in, one structured page out (`title`, `main_text`, metadata, links, content-area `images`). The primary call stays `POST /extract`. There is no `/browse` API. `POST /jobs` runs the same fetch once per item.

Access when `render` is omitted or `false`:

1. httpx fetches the page. A successful fetch returns immediately.
2. If that attempt's error code is in `ARACHNE_AUTO_RENDER_ON`, auto-render is on, and Playwright imports, the server tries Playwright **once** (same QPS slot, same concurrency slot).
3. `render: true` skips httpx and uses Playwright only.

| Knob | Default | What the caller should assume |
|------|---------|-------------------------------|
| `ARACHNE_AUTO_RENDER` | `true` | Master switch for that one Playwright retry |
| `ARACHNE_AUTO_RENDER_ON` | `challenge,unauthorized,empty` | `challenge` → `challenge_detected`; `unauthorized` → `unauthorized_upstream`; `empty` → `extract_empty` (also a thin httpx page). Explicit empty selects no codes. Unknown tokens are ignored |
| `ARACHNE_THIN_MAIN_CHARS` | `80` | Trafilatura main shorter than this can auto-render once when `empty` is on. `<=0` disables only that length check. Unset or whitespace keeps 80 |
| `ARACHNE_SESSION_PERSIST` | `true` | After an accepted browser page, non-empty cookies may be written to Fernet `auto-<host>`. `false` disables writes only |
| `ARACHNE_SESSION_KEY` | empty | Required to load `session_id` and to reuse `auto-<host>`. The server does not generate a key |
| `ARACHNE_HTTP_PROXY` | empty | Optional http(s) proxy for httpx and Playwright. Empty is off |
| `ARACHNE_QPS` / `ARACHNE_QPS_MODE` / `ARACHNE_QPS_WAIT_SECONDS` | `5` / `queue` / `30` | Global extract rate limit. `queue` waits; `reject` returns `rate_limited` immediately |

httpx uses a current desktop Chrome User-Agent unless `ARACHNE_USER_AGENT` is set to a non-empty value. Unset or whitespace keeps that Chrome default. The same request gets a Chrome document `Accept`, and `Accept-Language: zh-CN,zh;q=0.9` unless `ARACHNE_ACCEPT_LANGUAGE` is a non-empty override (unset or whitespace keeps the default). A caller or session header still wins. `ua_strategy=rotate` picks one of four desktop UAs and `Accept` follows that UA. Playwright receives only the caller/session headers: it does not get the default UA, `Accept`, or `Accept-Language`. `ARACHNE_RENDER_LOCALE` defaults to `zh-CN` and `ARACHNE_RENDER_TIMEZONE` to `Asia/Shanghai`; an explicit empty value omits that argument. After `domcontentloaded`, the browser waits up to `ARACHNE_RENDER_WAIT_SECONDS` (default 3) for `article, main, [role=main]`, limited by the time left in `ARACHNE_RENDER_TIMEOUT` (default 15). That timeout starts after a render concurrency slot is acquired and before the shared browser is ensured, so time queued on `ARACHNE_RENDER_CONCURRENCY` (default 2; values below 1 are treated as 1) counts toward `latency_ms` but not toward the render budget. Extra renders queue; there is no new error code. Chromium is started lazily and reused by explicit `render: true`, auto-render, and `/profiles/suggest`. Each render still opens its own context. A value `<= 0` skips the selector wait. The wait is also skipped when the navigation status is 401 or 403, or when the render is the auto-fallback after httpx already returned `challenge_detected` or `unauthorized_upstream`. Thin or empty upgrades, and an explicit `render: true` with any other status, still wait. `page.content()` still runs when the wait is skipped. A selector timeout still returns the HTML. There is no viewport override. Extract stderr and the result-log envelope record `fetch_ms`, `extract_ms`, `render_launch_ms`, `render_goto_ms`, and `render_wait_ms` (a missing stage is `-` / `null`, including every stage on a cache hit). Suggest does not add those fields. With `ARACHNE_LOG_JSON=1` they stay inside the `message` string.

CAPTCHA pages and login walls still need a human. Arachne does not solve captchas, log in, or ship challenge-bypass tooling. A soft-wall retry is one extra fetch, not a guarantee that a site will succeed.

Stateful browser sessions (multi-step navigation, handing a live browser to a person) are deferred. An external browser pool is not planned.

## Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

For tests:

```bash
pip install -r requirements-dev.txt
```

Optional Playwright (only if you need `render: true`):

```bash
pip install -r requirements-playwright.txt
playwright install chromium
```

The default process still starts if Playwright is missing; `render: true` then returns `render_unavailable`.

## Run

```bash
uvicorn app.main:app --reload
```

Optional settings (defaults shown):

```bash
# Built-in default is desktop Chrome 158 on Windows. A non-empty value overrides it; empty or whitespace keeps the default.
export ARACHNE_USER_AGENT="MyAgent/1.0"
export ARACHNE_ACCEPT_LANGUAGE="zh-CN,zh;q=0.9"
export ARACHNE_MAX_CONCURRENCY=10
export ARACHNE_QPS=5
export ARACHNE_QPS_MODE=queue             # queue (default) | reject
export ARACHNE_QPS_WAIT_SECONDS=30        # queue only; <=0 does not wait
export ARACHNE_AUTO_RENDER=true           # soft-wall codes → one Playwright try when installed
export ARACHNE_AUTO_RENDER_ON=challenge,unauthorized,empty
# explicit empty ARACHNE_AUTO_RENDER_ON selects no codes; unknown tokens are ignored
# empty also covers a thin httpx page (trafilatura main shorter than this). <=0 disables only the length check
export ARACHNE_THIN_MAIN_CHARS=80
export ARACHNE_SESSION_PERSIST=true       # write auto-<host> after an accepted browser page
export ARACHNE_HTTP_PROXY=                # empty = off; http(s) proxy for httpx and Playwright
export ARACHNE_CACHE_TTL_SECONDS=60
export ARACHNE_CACHE_MAXSIZE=256
export ARACHNE_SESSIONS_DIR=./data/sessions
export ARACHNE_SESSION_KEY=""          # Fernet key; required to load session_id and to reuse auto-<host>
export ARACHNE_MAX_RETRIES=2
export ARACHNE_RETRY_BACKOFF_SECONDS=0.5,1
export ARACHNE_RENDER_TIMEOUT=15            # starts after the render concurrency slot, before the browser is ensured
export ARACHNE_RENDER_CONCURRENCY=2         # shared Chromium; <1 is treated as 1; extra renders queue
export ARACHNE_RENDER_WAIT_SECONDS=3        # <=0 skips the post-domcontentloaded selector wait
export ARACHNE_RENDER_LOCALE=zh-CN          # explicit empty omits Playwright locale
export ARACHNE_RENDER_TIMEZONE=Asia/Shanghai # explicit empty omits timezone_id
export ARACHNE_PROFILES_DIR=./data/profiles
export ARACHNE_LLM_BASE_URL=https://api.openai.com/v1
export ARACHNE_LLM_API_KEY=""        # required for strategy=llm; auto without key stays heuristic
export ARACHNE_LLM_MODEL=gpt-4o-mini
export ARACHNE_LLM_TIMEOUT=30
export ARACHNE_SUGGEST_MIN_TITLE_CHARS=2
export ARACHNE_SUGGEST_MIN_MAIN_CHARS=80
export ARACHNE_MAX_IMAGES=10
export ARACHNE_JOB_MAX_URLS=50
export ARACHNE_JOB_CONCURRENCY=3
export ARACHNE_DATABASE_URL=sqlite+aiosqlite:///./data/arachne.db
export ARACHNE_JOB_DB_TTL_SECONDS=604800  # 7 days; 0 = keep completed jobs forever
export ARACHNE_REQUIRE_AUTH=false
export ARACHNE_API_KEYS=""               # comma-separated; required if REQUIRE_AUTH=true
export ARACHNE_METRICS_PUBLIC=false      # /metrics anonymous only when REQUIRE_AUTH and this is true
export ARACHNE_STATS_PUBLIC=false
export ARACHNE_PROFILES_WRITE=false      # POST /profiles needs this even when auth is off
export ARACHNE_EGRESS_ALLOWLIST=""       # comma-separated domain suffixes; empty = off
export ARACHNE_LOG_JSON=false            # 1/true/yes → one JSON object per log line
export ARACHNE_RESULT_LOG_DIR=./data/logs # explicit empty disables; files are not auto-deleted
uvicorn app.main:app
```

`ARACHNE_REQUIRE_AUTH=true` with an empty `ARACHNE_API_KEYS` **refuses to start**. Boolean env vars accept `1` / `true` / `yes` (case-insensitive).

### API keys

When `ARACHNE_REQUIRE_AUTH=true`, every route except `/health` and `/ready` needs a valid key. `/metrics` is anonymous only if `ARACHNE_METRICS_PUBLIC=1`; `/stats` only if `ARACHNE_STATS_PUBLIC=1`. Send either header:

```bash
export ARACHNE_REQUIRE_AUTH=true
export ARACHNE_API_KEYS='key-one,key-two'
curl -H 'Authorization: Bearer key-one' 'http://127.0.0.1:8000/extract?url=https://example.com'
curl -H 'X-Arachne-Key: key-two' 'http://127.0.0.1:8000/stats'
```

When auth is off, Authorization / `X-Arachne-Key` are ignored (wrong keys still work as anonymous).

### Ops warnings

- **Single instance only.** SQLite and the in-process job worker are not safe behind a replica count > 1.
- **TLS belongs on the reverse proxy.** This process stays HTTP.
- **Profile writes are gated.** `POST /profiles` needs `ARACHNE_PROFILES_WRITE=1` even with auth off.
- **Egress allowlist** (`ARACHNE_EGRESS_ALLOWLIST`) applies to crawl URLs only (extract / jobs / suggest / render), not `ARACHNE_LLM_BASE_URL`.

## Docker

Default image stays **browser-free**:

```bash
docker compose up --build -d
```

Compose mounts `./data:/app/data` so `arachne.db`, sessions, and profiles survive container recreation. The default `ARACHNE_DATABASE_URL` is `sqlite+aiosqlite:///./data/arachne.db`. An optional `./data/ca-bundle.pem` in that directory is extra trust for incomplete TLS chains (see above); it is not a Clash CA.

Compose forwards `ARACHNE_*` settings from the host environment or a gitignored `.env` (proxy, session key, profile-write gate, auto-render). Defaults match the process defaults: proxy off, `ARACHNE_PROFILES_WRITE` off. Do not put secrets in `docker-compose.yml`. The Playwright service also adds `host.docker.internal:host-gateway` so a host-side proxy works on Docker Engine.

Playwright image (Chromium + system deps). Compose profile `playwright` builds `Dockerfile.playwright` and does not start with a plain `docker compose up`:

```bash
docker compose --profile playwright up --build arachne-playwright
```

Or build and run the image directly:

```bash
docker build -f Dockerfile.playwright -t arachne:playwright .
docker run --rm -p 8000:8000 \
  -e ARACHNE_SESSION_KEY \
  -v "$(pwd)/data:/app/data" \
  arachne:playwright
```

The slim service and `arachne-playwright` both publish host port 8000. Run one of them. Mirror overlay:

```bash
docker compose -f docker-compose.yml -f docker-compose.mirror.yml --profile playwright up --build arachne-playwright
```

China mirror overlays work the same as the default image (`PYTHON_IMAGE`, `PIP_INDEX_URL`, `PIP_TRUSTED_HOST`). See below.

Docker Hub timeouts and PyPI timeouts are independent. A DaoCloud (or other) base-image pull can still fail later at `pip install` if `files.pythonhosted.org` is unreachable. Overlay the mirror Compose file to cover **both**: Python image from a Docker Hub mirror, packages from a PyPI mirror.

```bash
docker compose -f docker-compose.yml -f docker-compose.mirror.yml up --build -d
```

Defaults in the overlay: `PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim` and Aliyun pip (`https://mirrors.aliyun.com/pypi/simple`). The Playwright image also sets `APT_MIRROR=mirrors.ustc.edu.cn` for `playwright install --with-deps` (official `deb.debian.org` often times out from mainland networks; Aliyun's Trixie index and Tsinghua's pool have returned 403 from some Docker builds). Public mirrors change; swap hosts if one is down. An empty `APT_MIRROR` keeps the image's official Debian sources. Tsinghua pip (`https://pypi.tuna.tsinghua.edu.cn/simple`) may return HTTP 403 from some networks and Docker builds; it remains an alternate: `PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple` and `PIP_TRUSTED_HOST=pypi.tuna.tsinghua.edu.cn`.

Override without editing files:

```bash
docker compose build \
  --build-arg PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
  --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple \
  --build-arg PIP_TRUSTED_HOST=mirrors.aliyun.com
docker compose up -d
```

Health / ready:

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/ready
```

Extract example:

```bash
curl 'http://127.0.0.1:8000/extract?url=https://example.com'
```

Stop:

```bash
docker compose down
```

Without Compose:

```bash
docker build -t arachne .
docker run --rm -p 8000:8000 arachne
```

Same image and pip-index overrides for a plain `docker build`:

```bash
docker build \
  --build-arg PYTHON_IMAGE=docker.m.daocloud.io/library/python:3.12-slim \
  --build-arg PIP_INDEX_URL=https://mirrors.aliyun.com/pypi/simple \
  --build-arg PIP_TRUSTED_HOST=mirrors.aliyun.com \
  -t arachne .
```

Pass `ARACHNE_USER_AGENT` and the other `ARACHNE_*` settings the same way as a local run (`-e` on `docker run`, or `environment:` in Compose). Do not bake session keys or cookies into the image. Mount a profiles directory if you use site rules:

```bash
docker run --rm -p 8000:8000 \
  -e ARACHNE_PROFILES_DIR=/app/data/profiles \
  -v "$(pwd)/data:/app/data" \
  arachne
```

## Encrypted sessions

There is **no** session HTTP API. Write files with `scripts/write_session.py`.

Generate a Fernet key (url-safe base64) and keep it only in `ARACHNE_SESSION_KEY`:

```bash
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
export ARACHNE_SESSION_KEY='…'
export ARACHNE_SESSIONS_DIR=./data/sessions
python scripts/write_session.py --id demo \
  --cookies '{"sid":"abc"}' \
  --headers '{"Authorization":"Bearer …"}'
```

That writes `./data/sessions/demo.bin`. POST `{"session_id":"demo", ...}` loads it. Session cookies/headers are the base; the JSON body overrides; then the header allowlist runs (`Cookie` still only via the cookies map).

`session_id` must match `^[A-Za-z0-9_-]{1,64}$`. Missing key, bad id, missing file, or decrypt failure all return `session_invalid` (400) with a generic message.

When the request omits `session_id`, the server may also load `auto-<host>.bin` for the **requested** URL host (`www.` stripped, then the same dash cleaning as a profile id, prefixed with `auto-`, cut to 64 characters). Body cookies and headers still win. A corrupt or undecryptable auto file is ignored (`auto_session=ignored_invalid`) and does not 400. A provided `session_id` uses only that file: the auto file is not read and is not updated.

After Playwright accepts a page (`render: true`, or a successful auto-render) and the cookie jar is non-empty, `ARACHNE_SESSION_PERSIST` (default true) writes that jar to the auto file with headers `{}`. The write is atomic. Empty jars and failed fetches leave the previous file alone. This happens even if title/main extraction later fails. Suggest may read an auto file and does not write one. `ARACHNE_SESSION_PERSIST=false` disables writes only. Without a valid `ARACHNE_SESSION_KEY` the write is skipped (`session_persist=skipped_no_key`) and the extract can still succeed; a later request will not reuse those cookies until a key is configured. The server does not generate a key. Logs never include cookie or Authorization plaintext.

## Site profiles

Optional per-host CSS rules. Default dir is `./data/profiles` (empty is fine). **Do not** point `ARACHNE_PROFILES_DIR` at `profiles/examples/` — that tree is docs only. Copy a file from there into your profiles dir to enable it.

One JSON file per profile: `{profile_id}.json`. The id must match `^[A-Za-z0-9_-]{1,64}$` and the `id` field inside the file.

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

Host matching lowercases and strips a leading `www.`. If two files claim the same host, the highest `profile_id` lexicographically wins (warning log). The directory is re-read when its mtime (or a `*.json` mtime) changes, with a 1s debounce. Broken JSON is skipped and those hosts use generic extract.

`POST /extract` may set `site_profile` to force an id. Missing or invalid explicit ids return `profile_invalid` (400). When omitted, the final URL host is auto-matched. GET cannot pass `site_profile` but still auto-matches.

Every success body includes `profile_id` and `profile_version` (`""` if none) and `profile_fallback` (`true` only when a profile was selected, selectors missed title and main, and trafilatura ran instead). `strict: true` turns that miss into `extract_empty` (422). `disable_links: true` sets `links` to `[]`. Selectors are CSS only; a bad selector fails that field, not the request.

Cache keys include `profile_id@version` as well as URL, session fingerprint, `render`, and `ua_strategy`. Bump `version` when you change selectors.

### Suggest a profile (`POST /profiles/suggest`)

Fetches the page (same session / headers / cookies / `render` / SSRF / QPS / extract semaphore as `/extract`) and returns a P3 profile **without writing disk**. `strategy` is `heuristic` (default), `llm`, or `auto`.

Heuristic scores the DOM, builds CSS selectors, and self-tests them with lxml: title ≥ `ARACHNE_SUGGEST_MIN_TITLE_CHARS` (2), main ≥ `ARACHNE_SUGGEST_MIN_MAIN_CHARS` (80), plus overlap with page text. `id` is the normalized host with dots turned into dashes (`www.example.com` → `example-com`).

`llm` calls an OpenAI-compatible `POST {ARACHNE_LLM_BASE_URL}/chat/completions` with `ARACHNE_LLM_API_KEY` and `ARACHNE_LLM_MODEL`. The prompt includes a DOM skeleton (~200 nodes / ~30k chars) and the heuristic draft. Parsed JSON selectors **must** pass the same lxml self-test. No key → `llm_unavailable` (501). Call or verify failure → `llm_failed` (502). `auto` without a key stays heuristic and sets `evidence.llm_skipped=no_key`; with a key, LLM failure falls back to heuristic and sets `llm_skipped=llm_failed`.

One primary `profile` plus up to three `evidence.alternatives` (selector variants).

```bash
curl -X POST http://127.0.0.1:8000/profiles/suggest \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com/article","strategy":"heuristic"}'
```

```json
{
  "profile": {
    "id": "example-com",
    "version": "1",
    "hosts": ["example.com"],
    "title_selector": "h1.headline",
    "main_selector": "div.entry-content",
    "remove_selectors": ["nav", ".ads"],
    "meta": {"description": "meta[name='description']"},
    "strict": false,
    "disable_links": false
  },
  "evidence": {
    "strategy_used": "heuristic",
    "title_preview": "Suggested Article Headline",
    "main_preview": "This is the unique main article body…"
  }
}
```

### Write a profile (`POST /profiles`)

Validates the full P3 schema and writes `ARACHNE_PROFILES_DIR/{id}.json`. Hand-authored profiles are fine (no prior suggest). Global directory only — no per-client subdirs. After a successful write the in-memory registry reloads immediately.

`POST /profiles` also requires `ARACHNE_PROFILES_WRITE=1` (default off), even when auth is disabled. Otherwise the response is `forbidden` (403).

If `{id}.json` already exists and `overwrite` is not `true`, the response is `profile_exists` (409). Pass `"overwrite": true` to replace.

```bash
curl -X POST http://127.0.0.1:8000/profiles \
  -H 'Content-Type: application/json' \
  -d '{"profile":{"id":"example-com","version":"1","hosts":["example.com"],"title_selector":"h1.article-title","main_selector":"article .content","remove_selectors":[".ads","nav"],"meta":{"description":"meta[name=\'description\']"},"strict":false,"disable_links":false},"overwrite":false}'
```

## Extract

`GET` or `POST /extract`. Prefer `POST` when sending cookies, headers, `session_id`, `ua_strategy`, `render`, or `site_profile`.

GET query: `url` (required), `max_chars` (optional). No cookies/headers/session/render/`site_profile`.

POST JSON: `url`, optional `headers` and `cookies` (`dict[str, str]` only), optional `max_chars`, optional `session_id`, optional `ua_strategy` (`default` | `rotate`), optional `render` (bool, default `false`), optional `site_profile` (profile id).

```bash
curl 'http://127.0.0.1:8000/extract?url=https://example.com'
```

```bash
curl 'http://127.0.0.1:8000/extract?url=https://example.com&max_chars=2000'
```

```bash
curl -X POST http://127.0.0.1:8000/extract \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com"}'
```

```bash
curl -X POST http://127.0.0.1:8000/extract \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com","cookies":{"session":"…"},"headers":{"Authorization":"Bearer …","User-Agent":"MyAgent/1.0"},"max_chars":4000}'
```

```bash
curl -X POST http://127.0.0.1:8000/extract \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com","session_id":"demo","ua_strategy":"rotate"}'
```

```bash
curl -X POST http://127.0.0.1:8000/extract \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com","render":true}'
```

```bash
curl -X POST http://127.0.0.1:8000/extract \
  -H 'Content-Type: application/json' \
  -d '{"url":"https://example.com","site_profile":"example-com"}'
```

Success (200):

```json
{
  "url": "https://example.com/",
  "requested_url": "https://example.com",
  "status_code": 200,
  "title": "Example Domain",
  "main_text": "…readable text…",
  "metadata": {
    "description": "",
    "language": "",
    "content_type": "text/html; charset=UTF-8",
    "og": {
      "title": "",
      "description": "",
      "image": ""
    }
  },
  "links": [
    {"href": "https://www.iana.org/domains/example", "text": "More information..."}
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

`url` is the final URL after redirects. `requested_url` is what the caller sent. Metadata string fields default to `""`. `links` are absolute `http`/`https` anchors, same-host first (leading `www.` ignored), capped at 50. Bare `#` fragments, `tel:`, `javascript:`, `mailto:`, and non-http(s) hrefs are skipped. Link text is capped at 200 characters.

`images` are `<img>` tags from the **content region only** (not page chrome). If a site profile `main_selector` hits, that subtree is scanned; otherwise `<article>`, then `<main>`, then `body`. Each `url` is resolved to absolute `http`/`https` against the page final URL. `data:`, empty/missing `src`, and obvious tracking pixels (`width` or `height` ≤ 2, or both dimensions look like 1×1) are skipped. `alt` comes from `img[alt]` or `""`. Results are de-duplicated by final URL and capped by `ARACHNE_MAX_IMAGES` (default 10). No qualifying images → `images: []`; extract still succeeds.

`metadata.og.image` is unchanged and is **not** copied or merged into `images`. Use `metadata.og.image` for the Open Graph cover; use `images` for in-content figures.

`main_text` is hard-capped at 100_000 characters. If you pass `max_chars`, it is clamped to `[1, 100000]` and `main_text` is cut to that length. `truncated` is `true` only when text was cut. There is no `cached` field on the success body; cache hits are counted in logs and `/stats` only. Cache keys include the merged session fingerprint, `render`, `ua_strategy`, and `profile_id@version`. A `render: false` request looks up its own key first, then the same fingerprint's `render: true` key; the reverse never happens. HTTP `GET` and `POST /extract` set `X-Arachne-Render: 1` when the body came from Playwright (this request's auto-render, an explicit `render: true`, or a cache hit of such an entry). The header is omitted for httpx successes and for errors. Job records do not store this flag.

POST headers are allowlisted: `Authorization`, `Accept`, `Accept-Language`, `User-Agent`, `Referer`, `Cache-Control`. `Host`, `Content-Length`, `Transfer-Encoding`, `Connection`, and `Cookie` are stripped (`Cookie` only via the `cookies` field or session `cookies`). A caller or session `User-Agent` overrides `ARACHNE_USER_AGENT` and `ua_strategy=rotate`. When `Accept` or `Accept-Language` is absent, httpx gets a document `Accept` chosen from the UA that will actually be sent (Chrome, including any other UA, uses the Chrome 131+ document `Accept`; Firefox and Safari use the shorter document `Accept`) and `ARACHNE_ACCEPT_LANGUAGE`. Those filled-in headers are not sent to Playwright. The shared HTTP client does not store cookies across requests. Caller and session cookies are host-only for that one fetch: they follow same-host redirects, including `http` → `https`, but are not sent to a different hostname or from `https` to `http`. `Set-Cookie` on a hop is kept only for the rest of that fetch and follows httpx Domain, Path, and Secure rules. Redirects are followed only for 301, 302, 303, 307, and 308 with a non-empty `Location`; an empty or whitespace `Location` is treated as the final response. `Authorization` is dropped when the origin changes, except a same-host `http:80` → `https:443` upgrade. `Referer` is not rewritten.

A request URL may not include userinfo (`https://user:pass@host/…`). A path such as `/@alice` is not userinfo and is allowed. Port `0` is rejected; ports `1`–`65535` are allowed, and an omitted port is `443` for `https` and `80` for `http`. These checks run at the start of `/extract` and `/profiles/suggest`, before session load, QPS, or cache. `POST /jobs` still accepts the URL as submitted and stores it unchanged; that item fails at run with `bad_url`. Logs and error details redact userinfo and keep the path and query.

Timeouts and connection errors are retried (`ARACHNE_MAX_RETRIES=2`, backoff 0.5s then 1s). 4xx and challenge pages are not retried. TLS verification failures are `fetch_failed` with `detail.kind=ssl` and are not retried as connect errors. A connect failure's `detail.reason` keeps the original-case cause chain, so an empty `httpx.ConnectError` still reports the underlying SSL or socket error. stderr still cuts the whole detail JSON at 500 characters; the API body and the result-log `response.error.detail` are not cut. 2xx HTML or 401/403 bodies that match high-precision challenge markers (`cf-challenge`, `_cf_chl`, `just a moment`, `attention required`, `please enable js and disable any ad blocker`, …) are `challenge_detected` (403). On 401 and 403 only, `datadome` and `var dd=` are also markers. A 200 page that only names DataDome is not a challenge. Other 401/403 stay `unauthorized_upstream` (502). If `ARACHNE_AUTO_RENDER_ON` lists only `unauthorized`, a DataDome page is no longer auto-rendered, because it is now `challenge_detected`. The default `challenge,unauthorized,empty` still includes both, so that page is still rendered at most once.

`ARACHNE_AUTO_RENDER` defaults to on. `ARACHNE_AUTO_RENDER_ON` is a CSV of `challenge`, `unauthorized`, and/or `empty` (default `challenge,unauthorized,empty`). Unknown tokens are ignored. An explicit empty value selects no codes, so auto-render stays off even when `ARACHNE_AUTO_RENDER` is true. `challenge` means `challenge_detected`. `unauthorized` means `unauthorized_upstream` (401/403 that are not challenge pages). `empty` means `extract_empty`. A request with `render: false` whose httpx result is one of those error codes is fetched again with Playwright when Playwright imports, inside the same concurrency slot and the same QPS acquire. Success is cached with the render bit set and counted on the existing `auto_renders` stat (the JSON body has no new field). A later `render: false` request with the same session fingerprint, URL, `ua_strategy`, and profile reuses that cached body if its own key misses, even when `ARACHNE_AUTO_RENDER` is off (off means do not launch a browser now; already-cached rendered bodies may still be reused). `auto_renders` counts only requests that actually launched Playwright and accepted the page. If Playwright is not installed, a challenge or unauthorized error is returned unchanged and is not rewritten to `render_unavailable`. `render_failed` on that path still replaces the original error. `render: true` still uses the browser only and does not increment `auto_renders`.

Only `run_extract` (including jobs) may also escalate a successful httpx page when `empty` is selected: no title and no main text (the same sources as generic extract; unparseable HTML counts), or cleaned trafilatura text shorter than `ARACHNE_THIN_MAIN_CHARS` (default 80). The length check ignores fallback nav text. `<=0` disables only the length check. Suggest and an explicit `render: true` do not do this. There is one Playwright attempt. If that page is still thin, it is returned and cached under the `render: true` key. If Playwright is missing, or the render is `render_unavailable` or `render_failed`, the httpx page is kept (200 when extract succeeds, 422 `extract_empty` when it is truly empty) and is not cached. A rendered page that fails the challenge, status, or HTML gate raises that error. There is no site allowlist and no captcha solving; a particular site is not guaranteed to succeed. Suggest uses the same fetch helper for challenge and unauthorized codes and does not write an auto session. Extract and suggest logs include `render_attempted`, `first_error`, and `render_error` (`-` when empty). Success JSON and `X-Arachne-Render` are unchanged.

`ARACHNE_HTTP_PROXY` (empty = off) is the only proxy setting. There is no proxy field on the request body, and `HTTP_PROXY` / `HTTPS_PROXY` are ignored. When set, httpx uses that proxy and does not pin the upstream IP; `assert_public_http_url` and the egress allowlist still run before the fetch. Playwright uses the same proxy. Userinfo in the proxy URL is redacted in logs. An invalid proxy URL fails the client with `fetch_failed`.

Some origins omit intermediate certificates, so httpx fails with `CERTIFICATE_VERIFY_FAILED` / `unable to get local issuer certificate`. On that incomplete-chain error only, the httpx path tries AIA **once**: it reads the leaf with the same proxy, pin-IP, and SSRF checks (`CERT_NONE` is used only for that leaf capture, never for the page body), downloads the AIA URIs over httpx (5s connect/read, same proxy, public-URL check), and retries the page with a temporary client. That client's trust store is certifi, plus any certificates in `./data/ca-bundle.pem`, plus intermediates that chain to a root already in that store. The shared client is not switched over to the recovered context. If AIA fails, the original error is returned (`detail.kind=ssl`). Expired certificates and hostname mismatches are also `kind=ssl` and do not start AIA. Success JSON is unchanged; the log line includes the host and `aia_recovered=1`. `kind=ssl` is not an `ARACHNE_AUTO_RENDER_ON` code.

`./data/ca-bundle.pem` is optional (one or more PEM certificates). A missing or empty file keeps today's certifi verification. An invalid file is logged and ignored. There is no `ARACHNE_CA_BUNDLE` setting. The file is read when the HTTP client is created; restart the process after you change it. This is incomplete-chain recovery, not a mode that trusts a proxy MITM CA such as Clash. Put a CA in that file only when you intend to trust it. Compose mounts `./data` and does not mount a Clash CA.

Agent client timeout should cover the server read timeout (15s) plus `ARACHNE_QPS_WAIT_SECONDS` when mode is `queue`. **≥ 20s** is a reasonable default with `reject` or a short wait. Leave room for `ARACHNE_RENDER_TIMEOUT` when `render=true`, and for both the httpx read and the render timeout when auto-render may run.

Global extract QPS is a fixed 1-second window of 5 (override with `ARACHNE_QPS`). `ARACHNE_QPS_MODE` defaults to `queue`: a full window sleeps until the next boundary, up to `ARACHNE_QPS_WAIT_SECONDS` (default 30). Past that budget the response is still `rate_limited` (429). `reject` returns 429 immediately. An unrecognized mode is treated as `queue`. `ARACHNE_QPS_WAIT_SECONDS <= 0` does not sleep. Each `run_extract` / `run_suggest` acquires one slot; auto-render does not take a second one. Cache misses (including Playwright) are also limited by `ARACHNE_MAX_CONCURRENCY` (default 10). The semaphore is released after fetch/render, before extract CPU. Sync extract, profile suggest HTML work, and session-file fsync run on a dedicated 4-thread pool (no extra env var); the LLM HTTP call in suggest stays on the event loop. `/health`, `/ready`, `/stats`, `/metrics`, **creating** a job (`POST /jobs`), and `POST /profiles` (write) are exempt. `POST /profiles/suggest` **does** consume QPS and the extract semaphore. Each job item still goes through `run_extract` and therefore the limiter.

## Batch jobs

Submit a list of URLs, then poll. There is **no** `GET /jobs` list and **no** webhooks. Jobs live in SQLite (`ARACHNE_DATABASE_URL`, default `sqlite+aiosqlite:///./data/arachne.db`). A process restart keeps job rows; `GET /jobs/{id}` reads the database. The in-process worker re-queues unfinished jobs on startup (interrupted `running` items go back to `pending`). Sessions are **not** stored in the DB.

Optional header `X-Arachne-Client` sets `client_id` (default `"default"`). `GET /jobs/{id}`, `DELETE /jobs/{id}`, `GET /jobs/search`, and cancel only see that client's jobs. A mismatch returns `job_not_found` (404) so another tenant cannot probe ids.

`ARACHNE_JOB_DB_TTL_SECONDS` defaults to `604800` (7 days). `0` keeps completed/cancelled jobs forever. A positive value deletes terminal jobs older than that many seconds.

`items` length is `1..ARACHNE_JOB_MAX_URLS` (default 50). Per-item fields inherit `defaults` when omitted. Each item calls the same `run_extract` path as `POST /extract` (QPS, cache, profiles, render). A job runs with `ARACHNE_JOB_CONCURRENCY` (default 3) item tasks at a time.

Create (HTTP 202):

```bash
curl -X POST http://127.0.0.1:8000/jobs \
  -H 'Content-Type: application/json' \
  -d '{"defaults":{"ua_strategy":"default","render":false,"site_profile":null},"items":[{"url":"https://example.com"},{"url":"https://example.com/other","render":true}]}'
```

```json
{"job_id":"3fa85f64-5717-4562-b3fc-2c963f66afa6","status":"queued","total":2}
```

Poll until `status` is `completed` or `cancelled`:

```bash
JOB_ID=3fa85f64-5717-4562-b3fc-2c963f66afa6
curl "http://127.0.0.1:8000/jobs/$JOB_ID"
curl -H 'X-Arachne-Client: my-agent' "http://127.0.0.1:8000/jobs/$JOB_ID"
```

Job statuses: `queued` | `running` | `completed` | `cancelled`. Item statuses: `pending` | `running` | `succeeded` | `failed` | `cancelled`. Counts: `total`, `succeeded_count`, `failed_count`, `cancelled_count`. A succeeded item inlines a full extract body as `result`. A failed item uses the same error envelope as the sync API:

```json
{
  "index": 1,
  "url": "http://127.0.0.1/",
  "status": "failed",
  "result": {
    "error": {
      "code": "bad_url",
      "message": "…",
      "detail": {}
    }
  }
}
```

One failed item does **not** fail the job: remaining items finish and the job is `completed`.

Cancel pending items (`running` items finish and record a result). Already-terminal jobs return 200 with the same body:

```bash
curl -X POST "http://127.0.0.1:8000/jobs/$JOB_ID/cancel"
```

Search by exact item `requested_url` or the extract result's final `url` (`limit` default 20, max 100):

```bash
curl 'http://127.0.0.1:8000/jobs/search?url=https://example.com&limit=20'
```

Delete (HTTP 204), same client only:

```bash
curl -X DELETE "http://127.0.0.1:8000/jobs/$JOB_ID"
```

Unknown ids or a different `X-Arachne-Client` return `job_not_found` (404).

## Stats and metrics

```bash
curl http://127.0.0.1:8000/stats
curl http://127.0.0.1:8000/metrics
```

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

## Errors

Body is always:

```json
{
  "error": {
    "code": "bad_url",
    "message": "short explanation",
    "detail": {}
  }
}
```

Branch on `error.code`, not on `message`.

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
| `unsupported_content`, `extract_empty`, `too_large` | 422 |
| `rate_limited` | 429 |
| `job_not_found` | 404 |
| `timeout` | 504 |
| `fetch_failed`, `unauthorized_upstream`, `render_failed`, `llm_failed` | 502 |
| `render_unavailable`, `llm_unavailable` | 501 |
| `internal` | 500 |

Upstream 401/403 become `unauthorized_upstream` unless the body looks like a challenge (`challenge_detected`), including a DataDome page (`please enable js and disable any ad blocker`, or `datadome` / `var dd=` when the status is 401 or 403). Other `status >= 400` become `fetch_failed`. Both include `detail.status_code`. Only `http`/`https` URLs are accepted; private, loopback, link-local, and unspecified addresses are rejected as `bad_url`. Optional `ARACHNE_EGRESS_ALLOWLIST` rejects other crawl hosts as `egress_blocked`. Cookie / Authorization / session plaintext is never written to logs. Set `X-Request-Id` to correlate a request; the value is echoed on the response.

## Result logs

`ARACHNE_RESULT_LOG_DIR` defaults to `./data/logs` (`_env_optional_str`: unset keeps the default, explicit empty or whitespace disables the files). Compose does not set the variable. The process default writes into `./data`, which Compose already bind-mounts. Nothing deletes these files; remove a day folder by hand.

Every `run_extract` that actually runs writes one JSON file. That includes `GET` and `POST /extract`, every job item, cache hits, and errors other than `bad_url`. No file is written for `bad_url`, for a FastAPI request-validation 400, or for cancellation (there is no synthetic `cancelled` code, and that stderr line stays the short 0.12.1 summary). Suggest never writes a file.

The path is `{dir}/YYYY-MM-DD/{HHMMSS}-{host}-{8 hex}.json`. The date, `HHMMSS`, and `ts` are one `datetime.now().astimezone()` (process local time). The host is the requested URL's hostname after `redact_url_userinfo`: IDNA, IPv6 colons become dashes, characters outside `[A-Za-z0-9._-]` are dropped, empty or invalid becomes `unknown`, and the label is capped at 64 characters. The file mode is `0600`. JSON is compact UTF-8 (`ensure_ascii=False`) with one trailing newline.

`response` is the exact body the caller received: a success `ExtractResponse` after `max_chars`, or `{error:{code,message,detail}}`. `job_id` and `index` are envelope fields and are null outside a job. A job has no `X-Request-Id`, so `request_id` is `-`. URLs in the file are redacted the same way as stderr. The file does not include request headers, cookies, HTML, or the request knobs (`render`, `ua_strategy`, `max_chars`).

stderr stays one `key=value` line and never includes `main_text`. After `qps_wait_ms` it includes `fetch_ms`, `extract_ms`, `render_launch_ms`, `render_goto_ms`, and `render_wait_ms` (`%.2f` when that stage ran, including `0`, otherwise `-`). The same five keys are in the JSON envelope after `latency_ms` and before `error_code`, as floats or `null`. A cache hit leaves all five empty and still records `latency_ms`. Suggest does not add them and still does not write a file. `ARACHNE_LOG_JSON=1` keeps the new fields inside the `message` string. When a file is being written the line ends with `log=` and a path relative to the working directory when the file is under it (a leading `./` is dropped); otherwise the path is absolute. `log=` is omitted when logging is disabled, when no file is written, or when there is no path. The disk write is scheduled after that line and is not awaited before the HTTP or job result returns. A write failure is one warning and does not fail the extract.

## Tests

Unit tests mock DNS, HTTP, and Playwright (no live network, no browsers required):

```bash
pytest -m "not integration"
```

How the new P2/P3 codes are verified without a real site or browser:

| code | What the tests do |
|------|-------------------|
| `session_invalid` | POST `session_id` with a bad id, empty `ARACHNE_SESSION_KEY`, missing `{id}.bin`, or a file encrypted under another Fernet key (`tests/test_sessions.py`) |
| `challenge_detected` | Mock httpx to return `tests/fixtures/challenge_cf.html` / `challenge_attention.html` as 200 or 403, and `challenge_datadome.html` as 401 or 403 (`tests/test_antibot.py`) |
| `render_unavailable` | `monkeypatch` `app.render.playwright_available` to `False` and POST `"render": true` (`tests/test_render.py`) |
| `profile_invalid` | POST `site_profile` with a missing id or illegal id (`tests/test_profiles.py`) |
| `profile_exists` | POST `/profiles` twice without `overwrite` (`tests/test_profiles_write.py`) |
| `llm_unavailable` | POST `/profiles/suggest` with `"strategy":"llm"` and empty `ARACHNE_LLM_API_KEY` (`tests/test_profiles_suggest.py`) |
| `llm_failed` | Mock LLM selectors that fail lxml self-test with `"strategy":"llm"` (`tests/test_profiles_suggest.py`) |
| `job_not_found` | `GET` or cancel an unknown / expired job id (`tests/test_jobs.py`) |

`tests/test_extract.py` covers content-area `images` (relative→absolute, tracker skip, dedupe/cap, empty list, `og.image` not merged). `tests/test_jobs.py` covers create / poll / cancel / per-item errors / QPS. `tests/test_jobs_persistence.py` covers SQLite reopen, URL search, delete, `X-Arachne-Client` isolation, and TTL cleanup. `tests/test_profiles_suggest.py` covers heuristic suggest, `llm_unavailable`, mocked LLM verify/fail, auto fallback, and that suggest does not write disk. `tests/test_profiles_write.py` covers 409 / overwrite / hot-reload after write and the `ARACHNE_PROFILES_WRITE` gate. `tests/test_auth.py`, `tests/test_ready.py`, `tests/test_egress.py`, and `tests/test_transport.py` cover P7a auth, readiness, allowlist, and pin-IP. `tests/test_qps_queue.py`, `tests/test_auto_render.py`, `tests/test_auto_session.py`, and `tests/test_proxy_client.py` cover queue / reject, auto-render (including `unauthorized_upstream`), Fernet `auto-<host>` reuse, and the proxy client branch (no live network). `tests/test_tls_aia.py` covers incomplete-chain classification, CA-bundle soft-fail, the AIA cache, the one-shot recovery, and `kind=ssl` (mocked; no live origin).

`tests/test_jobs.py` covers create 202, per-item failure still `completed`, cancel, `job_not_found`, max URLs, and that creating a job does not burn QPS.

Live integration (fetches `https://example.com`):

```bash
ARACHNE_INTEGRATION=1 pytest -m integration
```

## Health

```bash
curl http://127.0.0.1:8000/health
curl http://127.0.0.1:8000/ready
```

`/health` is liveness (`{status: ok}`). `/ready` checks SQLite (`SELECT 1`) and that the job worker task is still running; failure is `not_ready` (503).

Design notes (SSRF, pin-IP, pipeline, roadmap): [docs/DESIGN.md](docs/DESIGN.md).
