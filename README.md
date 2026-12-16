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

The local MVP uses SQLite at `data/hotspots.sqlite3`. Never commit `.env`, API keys, mail credentials, or live user data. The collector uses a stable descriptive User-Agent, honors `robots.txt`, and spaces requests to each host. Public Chinese hot lists are combined with free RSS/Atom feeds, including OpenAI News; keyword search feeds request a 24-hour window, and dated items older than 72 hours are filtered out. Source health and per-source polling settings are visible in the dashboard. No search-source API key or browser binary is required.

Stories are automatically removed when they were first discovered more than seven days ago or have a known publication time more than seven days ago. Undated stories are retained according to their discovery time.

The source registry and per-source polling/retry settings live in `app/sources.py`. The collector does not bypass login, robots, rate limits, or anti-bot controls; some social account feeds may therefore remain unavailable unless a permitted public no-login source exists.

## Configure email

Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, and `SMTP_STARTTLS` in `.env`. The recipient is configured in the dashboard. For a local test, use a test SMTP service or the automated tests' mock transport; do not put real credentials in the repository.

## Development

Run tests with:

```powershell
python -m pytest
```

Current scope, architecture, design direction, source policy, MCP-verified API references, and acceptance gates are documented in [docs/requirements-and-plan.md](docs/requirements-and-plan.md).
