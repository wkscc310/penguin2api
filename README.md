# Penguin2API

> go.penguin.ooo 账号池管理面板 + OpenAI 兼容网关（内置 MMSP 协议转换）

把多个 Penguin 账号的 API Key 汇聚成一个 OpenAI 兼容端点，并提供账号池管理、一键签到、额度展示。
无 npm 构建、无数据库服务依赖（SQLite），单文件后端 + 单文件前端。

```
┌──────────────┐   OpenAI 格式   ┌───────────────┐   MMSP 协议   ┌──────────────┐
│ 任意 OpenAI  │ ───────────────▶│  Penguin Pool │ ────────────▶ │  上游 MMSP   │
│ 客户端/SDK   │ ◀───────────────│   (本服务)    │ ◀──────────── │ /api/v1/stream│
└──────────────┘   SSE / JSON    └───────────────┘   事件流       └──────────────┘
```

## ✨ 功能

- **账号池**：四种导入方式（邮箱链接登录 / 密码登录 / Cookie 导入 / 仅 API Key）、删除、余额刷新
- **密钥管理**：单条/批量添加、自动验活、失效自动打入死名单、后台可复检
- **一键签到**：单人签到 / 全员签到 / 定时自动签到（可配 systemd timer）
- **协议转换**：OpenAI `chat/completions` ⇄ MMSP `/api/v1/stream`，支持流式与非流式
- **额度看板**：账号数、有效 Key 数、Gemini 专用额度、通用余额、今日已签
- **错误脱敏**：上游地址/域名/原始报错**永不返回给调用方**，只回 `upstream_error (ref xxxxx)`，明细仅落本地日志
- **密钥轮询**：随机选取有效 Key，遇到 401/403 自动标记失效并换下一个（最多 4 次）
- **网关密钥**：面板内一键签发 `sk-pg-…` 自己的统一 Key，含调用次数/最近使用统计、可随时撤销
- **限流与并发**：每个网关 Key 可独立设置 RPM 与最大并发，超限返回 429 + retry_after
- **用量统计**：按账号维度统计请求数/成功率/Token/额度，支持 24h/7d/30d 区间
- **CSV 导出**：请求日志与账号台账一键导出

## 🚀 快速开始

```bash
git clone <repo> && cd penguin-panel
pip install -r requirements.txt

export PG_PANEL_TOKEN=$(openssl rand -hex 16)   # 面板登录令牌
python app.py                                    # 默认 127.0.0.1:8810
```

浏览器打开 `http://127.0.0.1:8810`，输入 `PG_PANEL_TOKEN` 登录（默认 `admin`）。

### 可选：GitHub OAuth 登录

1. 打开 https://github.com/settings/developers → New OAuth App
2. `Homepage URL` 填面板地址，`Authorization callback URL` 填 `<面板地址>/oauth/github/callback`
3. 拿到 Client ID / Secret 后设置环境变量：

```bash
export PG_GH_CLIENT_ID=xxx
export PG_GH_SECRET=yyy
export PG_GH_ALLOW=你的github用户名    # 留空则任何 GitHub 用户都能登录
```

### 生产部署（systemd + nginx）

```bash
cp deploy/penguin-panel.service.example /etc/systemd/system/penguin-panel.service
# 编辑其中 PG_PANEL_TOKEN / 路径 / Python 解释器
systemctl enable --now penguin-panel
```

nginx 反代（务必关闭缓冲，否则 SSE 流式会被攒包）：

```nginx
location / {
    proxy_pass http://127.0.0.1:8810;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_buffering off;          # ← 流式必需
    proxy_read_timeout 600s;
}
```

## ⚙️ 配置

| 变量 | 必填 | 说明 |
|---|---|---|
| `PG_PANEL_TOKEN` | | 面板登录令牌，默认 `admin`（同时作为内部 API 的 `x-panel-token`） |
| `PG_GH_CLIENT_ID` / `PG_GH_SECRET` | | GitHub OAuth App 凭据，配置后登录页出现「GitHub 登录」 |
| `PG_GH_ALLOW` | | OAuth 白名单，逗号分隔 GitHub 用户名（留空=任何 GitHub 用户可登录） |
| `PG_PUBLIC_URL` | | 对外访问地址，用于拼接 OAuth 回调（默认取请求 Host） |
| `PG_BASE` | | 上游地址，默认 `https://go.penguin.ooo` |
| `PG_QY` | | OAuth 提供方，默认 `https://qying.site` |
| `PG_PANEL_PORT` | | 监听端口，默认 `8810` |
| `PG_DB` | | SQLite 路径 |
| `PG_DETAIL_LOG` | | 上游错误明细日志（不含敏感信息外泄风险） |
| `PG_MAIL_WORKER` / `PG_MAIL_TOKEN` / `PG_MAIL_DOMAINS` | | 可选：域名邮箱取信服务，用于会话过期自动重登 |
| `PG_INVITE` | | 可选：注册邀请码 |

## 🔌 对外接口（OpenAI 兼容）

```bash
curl https://<your-host>/v1/chat/completions \
  -H "Authorization: Bearer any" \
  -H "Content-Type: application/json" \
  -d '{"model":"gemini-3.5-flash","messages":[{"role":"user","content":"你好"}]}'
```

- `GET /v1/models` — 模型列表
- `POST /v1/chat/completions` — 支持 `stream: true/false`
- 鉴权：用面板「网关密钥」页签发的 `sk-pg-…`；**一条都没创建时放行任意 Key**（便于内网直连），创建后强制校验

> 提示：`max_tokens` 建议 ≥ 600，模型为推理型，思考 token 也计入配额。

## 🧩 面板内部 API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/login` | `{token}` 换 cookie |
| GET | `/api/overview` | 汇总看板 |
| GET/POST/DELETE | `/api/accounts` | 账号增删查 |
| POST | `/api/accounts/import` | 批量导入（JSONL / key 行） |
| POST | `/api/accounts/{id}/refresh` | 刷新余额（需登录态 cookie） |
| POST | `/api/accounts/{id}/checkin` | 单人签到 |
| POST | `/api/checkin/all` | 全员签到 |
| GET | `/api/checkin/logs` | 签到日志 |
| GET/POST/DELETE | `/api/keys` | Key 增删查 |
| POST | `/api/keys/import` | 批量导入并验活 |
| POST | `/api/keys/validate_all` | 全量复检 |
| GET/POST/DELETE | `/api/gwkeys` | 签发/列出/撤销网关密钥 |
| PATCH | `/api/gwkeys/{id}` | 调整 RPM / 最大并发 |
| GET | `/api/usage/accounts` | 账号维度用量（hours 可调） |
| GET | `/api/export/requests.csv` | 导出请求日志 |
| GET | `/api/export/accounts.csv` | 导出账号台账 |

## 🗂 数据

`panel.db`（SQLite）：

- `accounts(email, uid, balance, gemini, status, cookies, checkin_date, ...)`
- `keys(account_id, key, alias, status, fail_count, ...)`
- `checkin_log(account_id, email, ts, ok, amount, msg)`

## 🔐 安全说明

- 上游地址、域名、错误原文不会出现在任何对外响应中；错误细节只写 `PG_DETAIL_LOG`
- 面板需令牌登录，Cookie 为 HMAC 签名
- 建议：放在内网或加 Basic Auth / IP 白名单；不要直接公网裸奔

## ❓FAQ

**Q：为什么签到要 cookie，Key 不够吗？**
签到是账号维度的操作，走的是登录态接口；Key 只能用于推理。面板两者都存，Key 用于网关，cookie 用于签到/看额度。

**Q：Key 会失效吗？**
会（上游风控）。面板会在请求失败时自动标记失效并跳过，也可手动「全部校验」。

## 📄 License

MIT
