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

The local MVP uses SQLite at `data/hotspots.sqlite3`. Never commit `.env`, API keys, mail credentials, or live user data. The crawler honors `robots.txt`, uses a descriptive User-Agent, and spaces requests to each host.

## Configure email

Set `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_FROM`, and `SMTP_STARTTLS` in `.env`. The recipient is configured in the dashboard. For a local test, use a test SMTP service or the automated tests' mock transport; do not put real credentials in the repository.

## Development

Run tests with:

```powershell
python -m pytest
```

Current scope, architecture, design direction, source policy, MCP-verified API references, and acceptance gates are documented in [docs/requirements-and-plan.md](docs/requirements-and-plan.md).
