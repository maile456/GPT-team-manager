# GPT Team Manager

> **全员 Owner 工作空间池 · 5 阶段席位最大化收敛 · Codex OAuth 凭证矩阵 · 5h/7d 实时额度监控 · Sub2API 自动入库**

[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)
[![Tests](https://img.shields.io/badge/Tests-38%20passed-06B6D4.svg)](#运行测试)

**GPT Team Manager** 是一套面向 ChatGPT Team 多工作空间场景的**纯协议自动化号池管理与 Codex OAuth 凭证最大化工作台**。  
无需浏览器自动化，基于纯 HTTP/TLS 协议 + 智能代理健康路由，将多个 Team 工作空间按 `Workspace ID` 统一编排：全员自动升为 `account-owner`，跨空间贪心填满每一个付费席位，自动接码提取每个 `(账号 × 付费空间)` 的独立 Codex OAuth 凭证，并实时监控 `5h / 7d` 额度、一键同步至 [Sub2API](https://github.com/maile456/sub2api-pool-healer)。

---

## 核心特性

### 1. 按 Workspace ID 统一调度 · 全员 Owner · 仅保留防踢锁
- 摒弃传统“母号/子号”强耦合模型：同一工作空间下支持多个登录入口热备（`入口 2/2 在线`），任一入口过期自动切换/续期。
- 新成员自动接受邀请并立刻升为 **`account-owner`**，同时提供 **防踢保护锁** 与 **最后一个可用 Owner 入口强保护（`last_owner_protected`）**，避免工作空间失联。
- 支持工作空间成员实时查看、号池归属标注、手动踢拉成员以及 **`🧹 清理待接邀请`**，且子号接受邀请失败（如 `workspace_paid_seat_capacity_exhausted`）时自动撤回刚发出的邀请，绝不留僵尸待接占坑。

### 2. 四角色状态机与 5 阶段席位最大化收敛引擎 (`SeatReconciler`)
每个导入账号按统一领域模型（`src/domain.py`）确定性划分为 4 类角色：

| 角色 | 含义 | 自动收敛策略 |
|---|---|---|
| 🟢 **产能号 (`worker`)** | Web 登录正常 + 已过 Codex OAuth / 接码 | 核心高价值账号，跨空间优先拉满全部付费空位，产出 `账号 × 空间` 凭证矩阵 |
| 🟠 **空间中转号 (`donor`)** | Web 正常、自带付费空间，但 OAuth 触发 `email_otp_required` | **自动换血交接**：拉入产能号升 Owner 接管空间后自行退出腾位（满员死锁时先踢非受保护废号破局） |
| 🟡 **待探测 (`pending`)** | 新导入或遇到 429/代理瞬时波动 | 默认不换 2FA 先 Web 探活查自带空间，自动过滤 Free 个人空间 |
| 🔴 **废号 (`dead`)** | 密码错误、账号封禁或无法登录 | 自动隔离，支持一键「🧹 清理废号」安全踢出并删除（保底空间最后入口） |

**5 阶段全自动收敛闭环（`🚀 一键最大化`）**：
```text
① 探活查席位（默认不换 2FA，过滤 Free）
   ↓
② 中转号换血交接 → 拉产能号升 Owner 接管 → 中转号退位腾坑
   ↓
②.5 自动清理在线空间僵尸待接邀请，释放真实空余席位
   ↓
③ 全局贪心拉满空余席位（产能号优先 + 负载均衡 + 实时同步防超发）
   ↓
④ 按 (账号 × 付费空间) 收割全空间 Codex OAuth（遇手机验证自动推接码机）
   ↓
⑤ 检测全空间 5h / 7d 实时 Codex 额度（可选自动推 Sub2API）
```

### 3. 灵活拆分与勾选精准执行
- **一键最大化** 与 **分步工具** 并存：支持单步执行 `仅探活查席位` / `换血退位` / `拉满空位` / `取全空间凭证` / `测全额度` / `仅换 2FA` / `清理废号`。
- **勾选专属操作条**：勾选任意账号即弹出专属操作条，支持对已选账号精准执行 `▶ 全流程`、`🔍 探活查席位`、`🧩 拉入空位升Owner`、`📱 仅接码拿凭证`、`🔑 取全空间凭证`、`📊 测额度`、`🔒 仅换 2FA`、`🚀 推 Sub2`、`🚫 踢席位`。
- **单空间单测额度**：每个空间的 `5h / 7d` 额度卡片内置 `测` 按钮，一键单测指定空间额度。

### 4. Sub2API 多分组无缝对接与 409 自动关联
- 1 份付费空间 Codex OAuth 凭证 = 1 条独立入库记录（按 `邮箱 (workspace前8位)` 命名），自动排除 `Free`、`废号` 与 `中转号`。
- 支持 `SUB2_GROUP_IDS` 逗号分隔同时推送多个分组（如 `2,10`），工具栏提供 **`自动推 Sub2API`** 可选开关。
- 遇到 `HTTP 409`（Sub2API 同账号已存在）时自动反查已有账号 ID，无缝刷新 OAuth Token 并同步最新分组。

### 5. 智能代理健康路由与工程加固
- 内置 `ProxyHealthRouter`（LRU 轮转 + 失败自动冷却 + 429/网络波动自动换线重试）与链式代理管理。
- 进程内线程锁 + 原子替换写入 `config.json`，调度器与收敛引擎互斥防并发踩踏，内嵌 WebView 友好异步弹窗（零原生 `confirm/prompt`），安全响应头与可选 `WEBUI_PASSWORD` / `API_TOKEN` 双认证。

---

## 快速开始

### 1. 环境准备
需要 **Python 3.10+**。

```bash
git clone https://github.com/maile456/GPT-team-manager.git
cd GPT-team-manager
python -m venv .venv

# Linux / macOS
source .venv/bin/activate
# Windows (PowerShell)
.\.venv\Scripts\Activate.ps1

pip install -r requirements.txt
```

### 2. 配置 `.env`
```bash
cp .env.example .env
```
按需编辑 `.env`（常用项如下）：

| 变量名 | 说明 | 默认值 |
|---|---|---|
| `HOST` / `PORT` | WebUI 监听地址与端口 | `127.0.0.1` / `5040` |
| `WEBUI_PASSWORD` | WebUI 登录密码（公网部署强烈建议设置） | 空（免登录） |
| `API_TOKEN` | API 访问令牌（`Authorization: Bearer ...` 或 `X-API-Key`） | 空 |
| `PROXY_POOL` | 代理池（JSON 数组或逗号分隔） | `[]` |
| `AUTO_REBIND_2FA` | 探活时是否默认换绑 2FA（建议 `0` 降低风控） | `0` |
| `SMS_API_BASE` / `SMS_AUTH_CODE` | 接码机 HTTP 接口地址与鉴权码 | `http://127.0.0.1:5015` |
| `SUB2API_API_BASE` / `SUB2API_API_KEY` | Sub2API 管理后台地址与 Admin API Key | 空 |
| `SUB2_GROUP_IDS` | Sub2API 目标分组 ID（逗号分隔支持多分组，如 `2,10`） | 空 |

### 3. 启动 Web 工作台
```bash
python app.py
# 或使用 Waitress 生产启动：
python web.py
```
启动后访问 `http://127.0.0.1:5040`（健康检查端点：`GET /health`）。

---

## 项目结构

```text
GPT-team-manager/
├── app.py                     # 主入口（CLI & Web 启动）
├── web.py                     # 生产 WSGI 启动脚本
├── src/
│   ├── domain.py              # AccountKind 四角色领域模型与付费空间判定
│   ├── db.py                  # SQLite WAL 持久化（账号池、矩阵凭证、工作空间快照）
│   ├── reconciler.py          # SeatReconciler 5 阶段席位最大化收敛引擎
│   ├── matrix_engine.py       # 跨空间贪心填坑、中转号换血交接、矩阵收割与测额
│   ├── scheduler.py           # 单号/批量流水线调度器
│   ├── auto_manager.py        # 后台定时巡检守护线程
│   ├── team_bridge.py         # Team 成员管理、邀请自动接受与失败撤回、清理待接
│   ├── sub2_bridge.py         # Sub2API 入库、多分组同步与 409 自动关联更新
│   ├── sms_bridge.py          # 接码机 HTTP 桥接
│   ├── rebind_service.py      # Web 登录、自带空间发现与 2FA 换绑
│   ├── webapp.py              # Flask WebUI、SSE 实时推送与 REST API
│   └── services/
│       └── proxy_service.py   # 统一代理换线重试服务
├── teamctl/                   # 纯协议 OpenAI Auth / Team API / Sentinel PoW / ProxyRouter
├── templates/index.html       # 单页控制台模板
├── static/                    # 前端脚本与深色主题样式（api.js / app.js / app.css）
├── tests/                     # 单元测试套件（test_workbench / test_reconciler / test_proxy）
├── PROTOCOL.md                # 协议接口与交互说明
├── TRACE.md                   # Web 登录与会话链路说明
└── USAGE.md                   # teamctl CLI 使用手册
```

---

## 对接接码机（codex-auto-sms-receiver）

本项目原生对接开源接码机 [**codex-auto-sms-receiver**](https://github.com/maile456/codex-auto-sms-receiver)——当账号首次获取 Codex OAuth 触发 OpenAI 手机验证（`add_phone`）时，会自动将账号推送至接码机完成手机接码并取回 `access_token / refresh_token`。

### 1. 部署并启动接码机
按 [codex-auto-sms-receiver](https://github.com/maile456/codex-auto-sms-receiver) 文档完成部署（默认监听 `5015` 端口，推荐与本项目部署在同一台服务器，通过内网 `http://127.0.0.1:5015` 通信）。

### 2. 配置对接参数（任选 `.env` 或 WebUI 配置页）

**方式一：编辑 `.env`**
```env
# 接码机 HTTP 服务地址（同机部署直接填 127.0.0.1:5015；跨机填对应 IP:端口）
SMS_API_BASE=http://127.0.0.1:5015
# 接码机鉴权码（如果接码机开启了认证，填对应的 AUTH_CODE；未开启则留空）
SMS_AUTH_CODE=
# 触发模式：
#   auto_on_phone（推荐）：先走纯协议 OAuth，仅遇手机验证(add_phone)时自动转接码机
#   always：每次拿凭证直接走接码机
#   disabled：关闭接码机，仅走纯协议
SMS_MODE=auto_on_phone
# 单次等待接码完成超时时间（秒）
SMS_TIMEOUT=180
```

**方式二：WebUI 可视化配置**
1. 打开顶部标签 **`自动引擎与配置`** → 找到 **「📱 接码机桥接配置」** 卡片；
2. 填入 **接码机地址（`SMS_API_BASE`）**、**鉴权码（`SMS_AUTH_CODE`）**，触发策略选 **`仅遇手机验证触发 (auto_on_phone)`**；
3. 点击 **`测试接码机连通`**，确认返回在线后点击 **`保存配置`**，顶部状态栏会显示绿灯 **`接码机已配`**。

---

## 运行测试

```bash
python -m pytest -v
```

---

## systemd 后台部署示例（Linux）

```ini
[Unit]
Description=GPT Team Manager
After=network.target

[Service]
Type=simple
WorkingDirectory=/opt/gpt-team-manager
ExecStart=/opt/gpt-team-manager/.venv/bin/python app.py
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```

---

## 相关项目

- [codex-auto-sms-receiver](https://github.com/maile456/codex-auto-sms-receiver) — OpenAI Codex 自动手机接码与 OAuth 取证服务（本项目原生对接）
- [gpt-2fa-porter](https://github.com/maile456/gpt-2fa-porter) — OpenAI 账号 2FA 批量换绑工具
- [sub2api-pool-healer](https://github.com/maile456/sub2api-pool-healer) — Sub2API 号池自动巡检、多空间建池与 401 重登自愈工具

---

## 免责声明

本项目仅供技术研究与自有合法工作空间的自动化运维管理使用。请遵守相关服务条款与当地法律法规，妥善保管您的账号凭证与 API Key，切勿将 `.env`、`config/`、`data/` 等敏感文件上传至公开仓库。

## License

[MIT](LICENSE)
