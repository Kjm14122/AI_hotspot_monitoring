# Signal Harbor

<div align="center">

**面向本地使用的 AI 热点监控与证据评估平台**

[快速开始](#快速开始) · [功能特性](#功能特性) · [数据来源](#数据来源) · [配置说明](#配置说明) · [Agent Skill](#agent-skill) · [开发与测试](#开发与测试)

</div>

Signal Harbor 是一个轻量、local-first 的热点监控工具。它从公开 RSS、公开 JSON API 和允许访问的公开页面中收集候选内容，通过关键词匹配、去重、来源合并及 SiliconFlow 证据评估，帮助用户持续发现与关注主题相关的 AI 信息，并可通过邮件发送可信的新发现。

> 本项目面向个人或小团队的本地部署场景，默认只使用公开数据、保持 TLS 验证开启，并避免绕过登录、验证码、限流或站点访问规则。

---

## 功能特性

- **多来源聚合**：整合官方博客、中文科技媒体、热榜、社区讨论和公开 RSS/Atom。
- **关键词与主题监控**：最多同时启用 8 个监控项，并支持关键词、主题和相关查询匹配。
- **证据感知评估**：使用 SiliconFlow 评估相关性、置信度、证据质量和独立来源支持。
- **来源去重与合并**：按规范化标题和规范链接合并重复内容，保留原始来源、发布者和发现时间。
- **来源健康状态**：显示抓取成功、失败、禁用、冷却及上次检查时间。
- **热度与可信度**：展示可获取的来源原生热度、四级热度标识、AI 重要性和证据状态。
- **邮件通知**：仅针对新出现、相关且达到配置要求的可信故事发送通知，避免重复告警。
- **本地存储**：使用 SQLite 保存监控项、故事、来源健康、扫描状态和通知状态。
- **Agent Skill**：提供 `今日AI热点`、`AI日报` 等实时热点问答能力，共用 Web 的采集器和配置。

---

## 界面

Signal Harbor 使用“资讯港口”式的深色新闻控制台：左侧管理监控项，中部展示故事流，右侧展示来源健康与证据信息，并在移动端自动收起为紧凑布局。

Web 面板默认地址：

```text
http://127.0.0.1:8000
```

---

## 快速开始

### 环境要求

- Python 3.13+
- Windows PowerShell（以下命令以 Windows 为例）
- 可选：SiliconFlow API Key
- 可选：SMTP 邮件服务

### 1. 创建虚拟环境并安装依赖

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
```

### 2. 配置环境变量

复制示例配置：

```powershell
Copy-Item .env.example .env
```

至少先配置 SiliconFlow 才能启用 AI 相关性和证据评估：

```dotenv
SILICONFLOW_API_KEY=your_api_key
SILICONFLOW_MODEL=deepseek-ai/DeepSeek-V4-Flash
SILICONFLOW_BASE_URL=https://api.siliconflow.cn/v1
```

邮件通知可选：

```dotenv
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_USERNAME=your_username
SMTP_PASSWORD=your_password
SMTP_FROM=sender@example.com
SMTP_STARTTLS=true
```

完整变量说明见 [环境变量配置](#环境变量配置)。请勿提交 `.env`、API Key、代理凭据或真实用户数据。

### 3. 启动应用

```powershell
python -m uvicorn app.main:app --reload
```

打开 <http://127.0.0.1:8000>，即可：

1. 添加关键词或主题监控；
2. 设置邮件接收地址；
3. 点击 **立即扫描**；
4. 在故事流中查看来源、证据、置信度和热度；
5. 根据来源健康状态排查抓取失败。

---

## 核心流程

```mermaid
flowchart LR
    A[公开 RSS / JSON / HTML 来源] --> B[SourceCollector]
    B --> C[标准化与去重]
    C --> D[关键词与主题匹配]
    D --> E[SiliconFlow 证据评估]
    E --> F[SQLite 持久化]
    F --> G[Web 面板]
    F --> H[符合条件时发送邮件]
    B --> I[Agent Skill 今日AI热点]
```

Web 面板和 Agent Skill 共用：

- `SourceCollector`
- `sources.yaml`
- `.env` 与项目环境变量
- 来源代理、超时、限速、失败阈值和冷却配置
- 来源解析器与健康状态记录

Skill 不自行实现另一套 HTTP 抓取逻辑，以避免两条路径行为分叉。

---

## 功能说明

### 监控与故事管理

- 创建、启用、停用和删除关键词或主题。
- 最多同时启用 8 个监控项。
- 查询、筛选、排序和分页由服务端执行。
- 支持按来源、重要性、监控项、时间范围和邮件状态筛选。
- 每条故事保留原始链接、发布者、发现时间及可用发布/更新时间。

### AI 证据评估

- 候选标题、摘要、发布者、链接和时间会提交给 SiliconFlow。
- 模型输出需符合约定的数据结构，并经过应用端校验。
- 支持区分相关、置信度、证据质量和独立来源支持。
- 缺少 API Key、请求超限、模型不可用或响应格式异常时，应用会保留可见的失败状态，不会伪造“已验证”结果。
- 原始关键词始终保留在匹配与评估语义中；AI 查询扩展只用于检索。

### 去重与故事保留

- 相同规范化标题或规范链接的内容会合并来源与记录。
- 故事保留最近 7 天。
- 已知发布日期超过 7 天时，即使刚被发现也会清理。
- 无发布日期的故事按首次发现时间保留和清理。
- 重复扫描不会重复发送同一条通知。

### 热度与来源指标

热度按实际可用信号计算，不会伪造点赞、浏览、评论或评分：

- 百度热榜保存真实榜位。
- 微博热榜保存可获取的榜位或热度。
- Hacker News 保存公开 API 提供的分数或讨论量。
- 开源中国可补充公开页面中的浏览、点赞、收藏和评论指标。
- 没有可比热度信号时，界面和 Skill 明确说明按发布时间或来源覆盖度排序。

热度分级为 1 至 4 级：

| 等级 | 来源信号阈值 |
|---:|---|
| 1 | 低于 10 |
| 2 | 10–24 |
| 3 | 25–49 |
| 4 | 50 或更高 |

---

## 数据来源

| 来源 | 类型 | 状态 |
|---|---|---|
| OpenAI News | 官方 RSS | 已启用 |
| 百度热搜 | 热榜 JSON | 已启用 |
| IT之家 | RSS/Atom 或公开适配器 | 已启用 |
| InfoQ 中文 | RSS/公开数据 | 已启用 |
| 开源中国 | 公共 RSS | 已启用 |
| Hacker News | Algolia 公共 JSON API | 已启用 |
| 量子位 | 公共 RSS | 已启用 |
| AI HOT | 公共 JSON API | 已启用 |
| 微博热搜 | 热榜 JSON API | 已启用 |
| GitHub Releases | GitHub JSON API | 已禁用 |
| 知乎热榜 | RSSHub | 已禁用 |

GitHub Releases 因长期 SSL 证书验证问题保持禁用，配置项仍保留，修复代理或网络问题后方可手动启用。知乎热榜因连接或 robots 检查受限保持禁用。

以下来源不再作为采集目标：

- 阮一峰的网络日志
- 少数派
- 今日头条热榜
- Google News RSS
- Bing News RSS

采集规则：

- 只抓取公开、允许访问的资源。
- robots 检查只适用于 HTML 页面，不适用于公共 JSON API 和 RSS/Atom。
- HTTP 请求启用 TLS 证书验证，不使用 `verify=False`。
- 不绕过登录、验证码、限流、重定向限制或访问控制。
- 请求前会识别爬虫并应用来源级代理、超时、限速和退避策略。
- 三次连续失败后进入配置的冷却时间，冷却结束后自动复查。
- 单一来源失败不会阻止其他来源继续采集。

---

## 配置说明

### 环境变量配置

| 变量 | 用途 | 默认值 |
|---|---|---|
| `SILICONFLOW_API_KEY` | SiliconFlow API 密钥 | 空 |
| `SILICONFLOW_MODEL` | AI 模型 | `deepseek-ai/DeepSeek-V4-Flash` |
| `SILICONFLOW_BASE_URL` | SiliconFlow API 基址 | `https://api.siliconflow.cn/v1` |
| `SMTP_HOST` | SMTP 服务地址 | 空 |
| `SMTP_PORT` | SMTP 端口 | `587` |
| `SMTP_USERNAME` | SMTP 用户名 | 空 |
| `SMTP_PASSWORD` | SMTP 密码 | 空 |
| `SMTP_FROM` | 发件人地址 | 空 |
| `SMTP_STARTTLS` | 是否启用 STARTTLS | `true` |
| `APP_BASE_URL` | 应用公开地址 | `http://127.0.0.1:8000` |
| `POLL_INTERVAL_MINUTES` | 最小轮询间隔 | `15` |
| `DATABASE_PATH` | SQLite 文件路径 | `data/hotspots.sqlite3` |
| `SOURCE_CONFIG_PATH` | 来源配置文件路径 | `sources.yaml` |
| `FETCH_TIMEOUT_SECONDS` | 默认抓取超时 | `15` |
| `CRAWLER_CONTACT` | 爬虫联系信息或备注后缀 | 空 |

### 来源配置

来源启用状态、代理、超时、轮询间隔、失败阈值、冷却时间、端点和仓库列表集中保存在 [sources.yaml](sources.yaml)。

示例：

```yaml
sources:
  ai_hot:
    enabled: true
    proxy: null
    timeout_seconds: 10
    failure_threshold: 3
    cooldown_seconds: 3600
    endpoint: https://aihot.news/api/v1/items
```

来源级代理可通过环境变量覆盖：

```text
SOURCE_<SOURCE_KEY>_PROXY
```

例如：

```dotenv
SOURCE_OPENAI_NEWS_PROXY=http://127.0.0.1:7890
```

代理中请勿写入真实凭据并提交到仓库。

### SQLite 数据

默认数据位于：

```text
data/hotspots.sqlite3
```

应用启动时会初始化数据结构，并清理超过保留期限的故事。

---

## Agent Skill

项目内置了热点监控 Agent Skill：

```text
.agents/skills/hotspot-monitor/
```

可在支持 Agent Skills 的对话环境中触发：

- `今日AI热点`
- `AI日报`
- `看看今天有哪些 AI 热点`

Skill 的抓取流程直接复用 `app.sources.SourceCollector`、项目配置和来源健康记录，不会独立实现 HTTP 请求逻辑。

当前输出遵循以下规则：

- 最多返回 20 条。
- 来源状态准确区分成功、失败、禁用和冷却。
- 成功来源少于 3 个时提示“本次数据覆盖不完整”。
- 去重后保留原始来源链接。
- 不把社区讨论、媒体转载或单一来源宣称当作已证实事实。
- 可信度标签保持为官方一手、官方转载、社区讨论或媒体报道/聚合。

Skill 定义和执行说明位于 [`.agents/skills/hotspot-monitor/SKILL.md`](.agents/skills/hotspot-monitor/SKILL.md)。

---

## 开发与测试

### 普通测试

```powershell
.\.venv\Scripts\python.exe -m pytest
```

普通测试使用确定性模拟，不依赖真实 SiliconFlow、SMTP 或实时外部网络。

### 相关性评估

需要显式配置 SiliconFlow 后运行：

```powershell
python tests/evaluate_relevance.py
```

评估用例位于 `tests/relevance_cases.json`。

### 来源连通性与解析探测

```powershell
python tests/test_cn_sources.py
```

该探测会检查响应格式、可解析标题、链接、时间和条目数量，不会把单纯的 HTTP 200 当作成功抓取。

### Skill 测试

```powershell
Set-Location .agents\skills\hotspot-monitor
..\..\..\.venv\Scripts\python.exe -m pytest tests -v
```

Skill 只有在本地启用网络访问时才应执行实时采集；离线测试套件不会主动向来源发起实时请求。

---

## 安全与隐私

- 不提交 `.env`、API Key、SMTP 凭据或代理凭据。
- 默认启用 TLS 证书验证，不关闭证书校验。
- 只接收公开数据，不绕过站点访问控制。
- 抓取故障、冷却和禁用状态必须显式展示。
- AI 结论只能作为证据辅助，不会被当作事实自动验证。
- 邮件仅发送给数据库中配置的接收地址。

---

## 项目结构

```text
app/
  main.py          # FastAPI 路由与应用生命周期
  sources.py       # 共享来源采集器与解析适配器
  scanner.py       # 扫描、轮询、AI 评估与通知流程
  database.py      # SQLite 数据访问
  ai.py            # SiliconFlow 评估
  mailer.py        # SMTP 邮件发送
  templates/       # Jinja2 页面模板
  static/          # CSS 与浏览器脚本
.agents/
  skills/
    hotspot-monitor/
docs/
  requirements-and-plan.md
tests/
sources.yaml
.env.example
```

---

## 设计与交付文档

- [需求与交付方案](docs/requirements-and-plan.md)
- [Hotspot Monitor Skill](.agents/skills/hotspot-monitor/SKILL.md)
- [来源配置](sources.yaml)
- [环境变量示例](.env.example)
