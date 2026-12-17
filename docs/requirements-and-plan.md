# AI Hotspot Monitor: requirements and delivery plan

## Status

- Requirements and MVP approach: confirmed by the user on 2026-12-13.
- Delivery order: finish and verify the web MVP first; request user acceptance; only then create the Agent Skill.
- UI: skip UX Pilot canvas; implement a distinctive, responsive interface following the installed `ui-design` skill.
- Notifications: email.
- Discovery: combine permitted domestic hot-list JSON, public RSS/Atom feeds, and two international keyword-search feeds. Do not rely on one source or crawl sources disallowed by robots.txt.
- Web MVP: implemented; 24 automated tests pass; local health endpoint returns `ok`.
- Acceptance: awaiting user review. No live scan was run during testing; add SiliconFlow and SMTP settings to `.env` before expecting AI assessments or email delivery.
- AI provider: migrated from OpenRouter to SiliconFlow on 2026-12-14; no real API key was migrated or reused.

## Product goal

Provide a lightweight local web tool that monitors user-defined keywords and topic areas, collects fresh stories from multiple independent public sources, uses SiliconFlow to assess relevance and evidence, and emails credible new findings. Users can also browse recent topic trends in the dashboard.

## MVP requirements

### Keyword monitoring

- Create, list, enable/disable, and remove monitored keywords.
- Show when each source was last checked and report source/configuration failures visibly.
- Deduplicate stories by canonical URL and normalized title; avoid duplicate notifications while merging source provenance.
- Keep original source links, publisher, and publication/observation times visible.

### Topic discovery

- Allow a user to enter a topic area (for example, “AI programming”) and browse recent matching findings.
- Aggregate across independent source categories:
  - RSS/Atom, especially primary sources and official product/research blogs.
  - GitHub Trending and public GitHub release/news pages.
  - Search-result feeds/pages (not a paid search API).
  - Chinese technology/news publishers and public feeds.
- Seed sources are editable; a failing or blocked source must not silently look like a successful scan.
- Show the source mix and number of distinct publishers, not just a single combined score.

### Evidence-aware AI assessment

- Send candidate title, excerpt, publisher, URL, and dates to SiliconFlow; never treat an unsupported model assertion as proof.
- Ask for schema-constrained output covering keyword relevance, summary, confidence, evidence quality, and whether the item is corroborated by independent sources.
- Prefer primary sources and independent corroboration. Label single-source or unverified claims as such; do not send them as confirmed alerts.
- Preserve evidence URLs and explain the confidence label in the UI.
- If SiliconFlow is missing, unavailable, rate-limited, or returns malformed output, surface the failure and do not silently mark the story verified.

### Email and dashboard

- Send email only for new, relevant, sufficiently corroborated findings matching enabled keywords.
- Configure SMTP credentials through environment variables; never store or commit secrets in the repository.
- Let the user configure the recipient address in the app.
- Include the headline, short summary, confidence/evidence status, source links, and event time in the email.
- Provide visible empty/loading/error states and a manual “scan now” action.

### Story search, filtering, and sorting

- Place search above the story list and put only the agreed filters and sorting directly below it; do not expose advanced filters.
- Filter by source/publisher, AI-assessed importance, matched monitor, time range, and email delivery status.
- Sort by aggregate heat, AI relevance, publication time, discovery time, or AI-assessed importance. Keep each ordering direction fixed: high-to-low for scores/importance and newest-first for dates.
- Apply search, filters, sorting, and pagination on the server.
- Persist Baidu rank, Toutiao hot value, and any actual engagement counts as structured, per-source story metrics. For OSCHINA articles, collect public view, vote/like, favorite, and comment counts from its article-detail API, with per-host pacing and cached results; backfill up to three saved stories without metrics per scan. Do not invent likes, shares, views, or ratings when the source does not provide them. Show that heat is an estimate based on available signals and cross-publisher coverage when engagement metrics are unavailable.
- Display available source-specific likes, favorites, and views next to each story's source links. Heat levels use relaxed thresholds: level 1 below 10, level 2 from 10 to 24, level 3 from 25 to 49, and level 4 at 50 or above.
- Display a four-level, color-coded flame and the 0–100 aggregate heat score on every story. AI importance uses critical/high/medium/low levels.

### Story retention

- Keep stories discovered within the last seven days only.
- Also remove a story when its known publication time is older than seven days, even if it was discovered recently.
- For stories without a publication timestamp, use the discovery time; clean stale stories on application startup and every scan, and remove their browser notifications with them.

## Responsible source collection

- Use public feeds and public pages only. Do not bypass authentication, CAPTCHAs, access controls, or anti-bot protections.
- Check and honor each host’s `robots.txt`; identify the crawler with a clear User-Agent; apply per-host pacing, caching/conditional requests, timeouts, and backoff.
- Treat search-result pages as a best-effort adapter: their HTML/layout may change or access may be disallowed. Prefer RSS/Atom endpoints where available.
- Do not crawl a source that forbids access. Make a blocked/unavailable source visible and continue with the other configured sources.
- Keep source and crawl settings configurable rather than coupling the app to a single provider.

### Current source mix

- OpenAI News RSS is enabled as a first-party primary source.
- Domestic public hot lists: 百度热搜 and 今日头条热榜. These are trend lists rather than arbitrary keyword-search APIs; each entry is locally matched against enabled monitor text.
- Domestic free RSS/Atom feeds: IT之家, 少数派, InfoQ 中文, 开源中国, and 阮一峰的网络日志. 36氪 and 虎嗅 are not active until their candidate feed URLs return parseable feeds through the compliant collector.
- The only international keyword-search sources are Google News RSS and Bing News RSS; query URLs request a 24-hour window. RSS entries with a parseable publication time older than 72 hours are discarded. Undated hot-list entries are retained because their endpoints do not publish item timestamps.
- Static feeds and hot-list entries are matched against normalized query terms in any order in the title and excerpt before AI assessment. This handles versioned names such as `codex 5.3` matching `GPT-5.3-Codex`. Similar titles from separate feeds are grouped, and persisted records merge normalized-title matches and source provenance.
- Every source has independent polling/retry settings. Source health is persisted in SQLite with last attempt/success, consecutive failures and result count; three failures mark a source abnormal. Transient errors receive bounded exponential retries/backoff. A stable, descriptive User-Agent is used; robots restrictions, 429s and access controls are never bypassed.
- The Baidu and Toutiao JSON routes returned public JSON and were permitted by their robots.txt at verification time. Endpoint contracts can change; health errors remain visible and other sources continue.
- Weibo, Zhihu and Bilibili candidate JSON paths were disallowed by robots.txt in verification and are not crawled. Direct account following on those platforms is deferred until a public, permitted, no-login/no-key feed or endpoint can be verified. Account names are not silently mapped to ambiguous profiles.
- Playwright is intentionally excluded from the initial implementation because its browser runtime requires a separate download beyond pip.

## UI direction

Create a distinctive “Signal Harbor” newsroom console rather than a generic admin template:

- Deep ink/navy shell with warm paper surfaces, signal-coral accents, and restrained acid-lime status indicators.
- Editorial typography, compact source badges, visible evidence/confidence markers, and a clear “latest signals” visual hierarchy.
- Desktop: left navigation/keyword rail, central story feed, and a narrow source-health/evidence panel.
- Mobile: collapse navigation and evidence panels into accessible drawers/stacked cards; keep the scan and add-keyword actions easy to reach.
- Use semantic HTML, keyboard-visible focus, labeled form controls, and responsive layouts.

## MVP architecture

- Python 3.13 environment already exists; keep the project lightweight.
- FastAPI serves the application and JSON endpoints; Jinja templates plus plain CSS/JavaScript implement the UI.
- SQLite stores keywords, sources, stories, evidence/corroboration, scan state, and notification state.
- A bounded in-process polling loop runs with the FastAPI lifespan and supports manual scans. MVP is a single local app process; multi-instance job coordination is out of scope.
- Feedparser handles RSS/Atom; HTTPX fetches public sources; Beautiful Soup parses allowed HTML pages. Source adapters isolate the different feed and page formats.
- SiliconFlow Chat Completions provides AI assessment, with API base URL, model, and credentials configurable via environment variables.
- Python SMTP libraries send mail using environment-configured SMTP settings.
- Tests use local fixture feeds/pages, a mocked SiliconFlow response, and a mocked SMTP transport; normal tests do not require live credentials or external network access.

## Delivery stages and acceptance gates

1. **Requirements documentation** — this document captures the agreed scope, design, architecture, and stage gates.
2. **Web MVP** — build the dashboard, source and keyword management, polling, AI assessment, deduplication, email, configuration, and error reporting.
3. **Web validation and acceptance** — run focused automated tests, start the app, verify the key workflow, then present it to the user for acceptance. Do not start the Agent Skill before acceptance.
4. **Agent Skill** — create a portable Agent Skill that accepts keywords/topic scope, gathers current information across multiple public sources, uses evidence-first AI assessment, and reports citations, confidence, and uncertainty. Package and validate the skill after the web MVP is accepted.

## Acceptance criteria

- A user can add a keyword and a topic scope, trigger a scan, and see matching stories with publisher and source links.
- Results from multiple independent sources are deduplicated and their provenance remains visible.
- AI output distinguishes corroborated information from single-source/unverified claims; failures are visible and never produce success-shaped verification.
- A matching, corroborated, previously unnotified story produces one email; repeated scans do not send it again.
- The story feed supports server-side filtering, the confirmed sort options, and pagination; hot-list metrics are ranked only within their own source.
- Every story displays a four-level heat indicator with an honest explanation of which source signals are available; AI importance is filterable and sortable.
- Stale stories are removed on startup and during scans according to both discovery and known publication times.
- The dashboard is usable at desktop and mobile widths and includes loading, empty, and error states.
- Automated tests pass without real SiliconFlow or SMTP credentials.
- Before Agent Skill work begins, the user has a chance to inspect and accept the web MVP.

## Current implementation references (checked 2026-12-14 via MCP)

- SiliconFlow official Chat Completions endpoint, Bearer authentication, request body, model examples, and JSON Schema response format: <https://docs.siliconflow.cn/en/api-reference/chat-completions/chat-completions>
- SiliconFlow official JSON mode guide and model compatibility notes: <https://docs.siliconflow.cn/en/userguide/guides/json-mode>
- Default SiliconFlow base URL in this app: `https://api.siliconflow.cn/v1`; model is configurable, defaulting to `deepseek-ai/DeepSeek-V4-Flash`, which appears in the current official API examples. JSON-object mode is used for broad model compatibility; the application validates the expected response shape itself.
- Existing local `.env` files are intentionally not rewritten: replace the old provider settings yourself and enter a SiliconFlow-issued API key. OpenRouter credentials are not portable and must not be copied to `SILICONFLOW_API_KEY`.
- FastAPI lifespan and startup/shutdown guidance: <https://fastapi.tiangolo.com/advanced/events/>
- FastAPI Jinja templates: <https://fastapi.tiangolo.com/advanced/templates/>
- Feedparser RSS/Atom entry fields and date variants: <https://feedparser.readthedocs.io/en/latest/common-rss-elements.html>
- Python `urllib.robotparser` for robots permissions and crawl-delay: <https://docs.python.org/3/library/urllib.robotparser.html>
- Active first-party feed: OpenAI News <https://openai.com/news/rss.xml>. Active domestic hot-list endpoints: Baidu Hot Search and Toutiao hot board. Active domestic feeds: IT之家 <https://www.ithome.com/rss/>, 少数派 <https://sspai.com/feed>, InfoQ 中文 <https://www.infoq.cn/feed>, 开源中国 <https://www.oschina.net/news/rss>, and 阮一峰 <https://www.ruanyifeng.com/blog/atom.xml>.
- The previous OpenAI, Google DeepMind, NVIDIA China, 机器之心, and GitHub Trending sources are no longer polled. Google News RSS and Bing News RSS remain the only international sources and receive monitor queries directly.
- Search-result RSS candidates: Google News RSS search (`https://news.google.com/rss/search?q={query}&hl=zh-CN&gl=CN&ceid=CN:zh-Hans`) and Bing News RSS (`https://www.bing.com/news/search?q={query}&format=RSS`). These are public web endpoints, not a guarantee of stable contracts; failures must be reported and other source adapters must continue. Local access, robots rules, and the providers' terms still apply.

## Operational configuration

The app must run without secrets in the repository. Provide a local `.env.example` with names and safe placeholders for:

- `SILICONFLOW_API_KEY`, `SILICONFLOW_MODEL`, `SILICONFLOW_BASE_URL`
- `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, `SMTP_STARTTLS`
- `APP_BASE_URL`, `POLL_INTERVAL_MINUTES`, `DATABASE_PATH`

Real `.env` files and SQLite data files must be excluded from version control.
