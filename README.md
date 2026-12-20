# Signal Harbor

A small, local-first hotspot monitor. It combines public feeds and permitted public pages, asks SiliconFlow to assess evidence, and can email newly corroborated findings.

## Run locally

1. Use Python 3.13 or newer.
2. Create and activate a virtual environment, then install dependencies:

   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env`. Add a SiliconFlow API key (`SILICONFLOW_API_KEY`) and SMTP settings if you want AI assessment and email alerts. Choose a model available to your SiliconFlow account with JSON mode support; the default is `deepseek-ai/DeepSeek-V4-Flash`.
4. Start the server:

   ```powershell
   python -m uvicorn app.main:app --reload
   ```

5. Open <http://127.0.0.1:8000>, add a keyword or topic, configure the recipient email, and choose **Scan now**.

The local MVP uses SQLite at `data/hotspots.sqlite3`. Never commit `.env`, API keys, mail credentials, proxy credentials, or live user data. The collector uses a stable descriptive User-Agent and spaces requests to each host; `robots.txt` is checked for HTML scraping, not public JSON APIs or RSS/Atom feeds. Sources include OpenAI News, Baidu hot search, IT之家, InfoQ, OSCHINA, Hacker News (Algolia API), QbitAI, AI HOT, and Weibo hot search. GitHub Releases remains configured but is disabled due to persistent SSL certificate validation failures. Zhihu's RSSHub route is disabled. Dated feed entries older than 72 hours are filtered out; undated Weibo trends remain undated. Source health and per-source polling settings are visible in the dashboard.

Stories are automatically removed when they were first discovered more than seven days ago or have a known publication time more than seven days ago. Undated stories are retained according to their discovery time.

Source endpoints, enable flags, optional source-specific proxies, timeouts, failure thresholds, cooldowns, and GitHub repositories are configured in `sources.yaml`. Proxy environment overrides use `SOURCE_<SOURCE_KEY>_PROXY`; keep proxy credentials out of committed files and logs. A source is skipped after three consecutive failures for its configured cooldown, then probed again. The standalone connectivity/parse probe is `python tests/test_cn_sources.py`. Collection never bypasses login, robots, rate limits, or TLS verification.

Monitor queries are expanded by the configured AI provider before source-item matching; the original query remains included, and the AI relevance assessment still judges the original intent rather than treating an expanded phrase as proof. To evaluate relevance behavior against the predefined positive/negative cases in `tests/relevance_cases.json`, configure SiliconFlow and run `python tests/evaluate_relevance.py`. The regular pytest suite uses deterministic mock responses and does not make live model calls.

## Configure email

Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, and `SMTP_STARTTLS` in `.env`. The recipient is configured in the dashboard. For a local test, use a test SMTP service or the automated tests' mock transport; do not put real credentials in the repository.

## Development

Run tests with:

```powershell
python -m pytest
```

Current scope, architecture, design direction, source policy, MCP-verified API references, and acceptance gates are documented in [docs/requirements-and-plan.md](docs/requirements-and-plan.md).
