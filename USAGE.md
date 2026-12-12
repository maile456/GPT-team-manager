# 使用手册（teamctl / ChatGPT Team 席位管理）

> 示例工作区 ID：`00000000-0000-4000-8000-000000000001`（plan=team），
> 纯协议登录 + 代理池 + 401 自愈全部实测通过。当前 profile：`main`、`alt2`。

---

## 0. 一句话理解

`teamctl` 就是一个**命令行的 Team 后台**：用协议登录拿到网页会话 token，然后直接调
`chatgpt.com/backend-api` 完成「看席位 → 拉人 → 踢人 → 轮换 → 账号运维」。
不需要浏览器、不需要天天抓包。

```
账号密码+2FA ──login──► accessToken + session_token ──► backend-api ──► 席位/成员/账号
                                  ▲                        │
                                  └──── 401 自动续期 ◄─────┘  （1.4 秒，免密）
```

---

## 1. 三种用法，按场景选

| 场景 | 用哪个 | 入口 |
|---|---|---|
| 偶尔点几下、要看列表 | **网页面板** | `python web.py` → http://127.0.0.1:8787 |
| 批量/脚本/定时任务 | **CLI** | `python -m teamctl ...` |
| 塞进你自己的系统 | **Python API** | `from teamctl.api import TeamAPI` |

三条路共用同一套 `config/config.json` 和代理池，互不冲突。

---

## 2. 第一次用（只需做一次）

```powershell
cd D:\GPT-team-manager
pip install -r requirements.txt          # requests / curl_cffi / pyotp

# 2.1 建账号表（一行一个号，格式：邮箱----密码----2FA密钥）
notepad accounts.txt
#   user@example.com----YourPassword123!----JBSWY3DPEHPK3PXP

# 2.2 配代理（auth.openai.com 必过 Cloudflare，直连大概率 403）
python -m teamctl proxy set "http://127.0.0.1:7897"     # 单条
python -m teamctl proxy set --file proxies.txt          # 多条，一行一个
python -m teamctl proxy probe                           # 探活，坏的会被冷却
python -m teamctl proxy set --clear                     # 清空回直连

# 2.3 登录 + 验证（会自己落 token 到 profile）
python -m teamctl --account main login --file accounts.txt --verify

# 2.4 看结果
python -m teamctl --account main list
```

成功的话第 2.3 步会打印：

```
✓ token 获取成功  account=00000000-…  到期=2027-03-12 来源=web 会话
✓ 后台接口验证通过，成员 3 人
```

---

## 3. 日常怎么用

### 3.1 看现状

```powershell
python -m teamctl list                 # 成员 + 待接受邀请 + 席位占用
python -m teamctl seats                # 已购/已用/可用、按席位类型、续费日
python -m teamctl info                 # 套餐、角色、token 剩余时间
python -m teamctl seats --quote 6      # 改成 6 个席位要多少钱（只报价，不扣钱）
```

### 3.2 拉人（邀请）

```powershell
python -m teamctl add a@x.com
python -m teamctl add a@x.com b@x.com --seat usage_based   # 按量席位
python -m teamctl add --file emails.txt                     # 一行一个
```

对方会收到邀请邮件；他自己点接受才真正入席。

### 3.3 踢人

```powershell
python -m teamctl kick a@x.com --yes          # 是成员→移除；是邀请→撤销（自动判别）
python -m teamctl kick --all-invites --yes    # 清空所有未接受的邀请
```

撤销邀请是异步的，工具会轮询约 2 秒确认真的消失。

### 3.4 改角色 / 重发邀请

```powershell
python -m teamctl role a@x.com --role owner      # owner / admin / member
python -m teamctl resend a@x.com
```

⚠️ 不能改自己的角色（服务端 400 `Cannot change own role.`），要另一个 owner 操作。

### 3.5 名单对齐（推荐的主用法）

```powershell
# 目标名单 targets.txt：希望工作区里正好是这些人
python -m teamctl sync --file targets.txt                 # 只拉缺的
python -m teamctl sync --file targets.txt --kick-extra --yes   # 缺的拉、多的踢
python -m teamctl sync --file targets.txt --keep boss@x.com    # 保护特定号
```

### 3.6 踢旧拉新（一个席位轮换给不同人）

```powershell
python -m teamctl rotate new1@x.com --count 1 --yes
#   → 踢掉创建时间最早的那个，再拉新号
python -m teamctl rotate new1@x.com new2@x.com --count 2 --strategy newest --yes
```

### 3.7 账号运维（不是席位，是账号本身）

```powershell
python -m teamctl ops sessions             # 这号现在在哪些设备上登录着
python -m teamctl ops mfa                  # 2FA 因子（含 factor id）
python -m teamctl ops conversations        # 对话列表
python -m teamctl ops logout-all --yes     # 强制下线全部设备 ⚠️ 自己的浏览器也会掉
python -m teamctl ops clear-conversations --yes
```

### 3.8 保命：自愈

```powershell
python -m teamctl heal --file accounts.txt     # token 快过期/失效就自动处理
```

自愈顺序：`session_token 免密刷新(1.4s)` → `refresh_token` → `密码+2FA 重登`。
平时其实不用手动跑——**任何请求遇到 401 会自动走这条链并重放原请求**。

---

## 4. 网页面板

```powershell
python web.py --port 8787        # 或双击 面板.bat
# 浏览器 http://127.0.0.1:8787
```

界面分四块：

| 区域 | 能做什么 |
|---|---|
| 顶部 | 切换 profile（main / alt2 …）、套餐、token 剩余、代理健康数、深浅色主题、刷新 token / 刷新数据 |
| 指标卡 | 席位占用进度条、成员数（含 owner 计数）、待接受邀请、可用席位、续费日 |
| 成员表 | 搜索（按 `/` 聚焦）、勾选后批量踢出、行内改角色（点一下升/降）、复制邮箱、单元格直接踢出 |
| 邀请表 | 单条重发 / 撤销、「全部撤销」一键清空 |
| 右侧操作页签 | **拉人**（角色 + 席位类型）、**同步**（只拉缺失 / 同步并踢多余）、**轮换**（策略 + 数量）、**报价**（算价，不扣钱）、**运维**（登录设备 / 2FA 因子 / 对话 / 强制下线） |
| 代理与链路 | 折叠面板：代理池编辑、探活、清空直连、二跳链式代理启停 |
| 操作日志 | 带时间戳、按级别着色、可清空 |

细节：

- 所有破坏性操作走统一确认弹窗，不再用浏览器原生 confirm
- 成功/失败有右下角 toast；按钮请求中显示转圈并自动禁用
- 快捷键：`/` 搜索、`Ctrl/Cmd+Enter` 提交当前页签、`Ctrl/Cmd+R` 刷新数据、`Esc` 关弹窗
- 每 10 分钟自动刷新一次（页面在后台时不刷新）
- 响应式：≤1080px 单列，≤700px 表格转卡片行，≤420px 指标卡保持两列

---

## 5. 多账号怎么管（profile）

一个工作区一个 profile，`--account` 切换：

```powershell
python -m teamctl --account main  list
python -m teamctl --account alt2  list
```

新建：

```powershell
python -m teamctl --account 新名字 init --account-id 00000000-0000-4000-8000-000000000001
python -m teamctl --account 新名字 login --file accounts.txt --verify
```

代理池是**全局**的，新 profile 自动继承，不用重复配。

---

## 6. 出错了怎么查

| 现象 | 原因 | 处理 |
|---|---|---|
| `401 token_expired` | 服务端作废了 token（别看 JWT 的 exp） | 一般会自动续期；不行就 `login` 重登 |
| `403 Forbidden` | Cloudflare 拦了出口 IP / 不是 owner | 换代理：`proxy probe` 找出健康的；确认账号是 owner |
| `429 rate_limit_exceeded` | 短时间登录太多次 | 等 2–5 分钟；`qs_delay` 调大 |
| `phone_required` | 走了 Codex 链 | 默认已走网页链，不会触发；别用 `--no-web` |
| `challenge_blocked` | authorize 被 CF 拦 | 换代理重试（工具已内置退避） |
| `CONNECT tunnel failed 502` | 代理挂了 | `proxy probe` 剔掉坏节点，或 `proxy set --clear` 走直连 |

看日志：`logs/req-YYYYMMDD.log`（token/cookie 已脱敏）。
只想看请求不真发：`python -m teamctl --dry-run add a@x.com`。

---

## 7. 安全提醒

- `accounts-*.txt`：**明文密码 + 2FA 密钥**，用完删掉
- `config/config.json`、`config/tokens.json`：token 和 session cookie，别外传
- `logs/`、`out/`：里面有成员邮箱，别随手发人
- 以上都已进 `.gitignore`，但**不要**把这些文件放进任何云端同步目录

---

## 8. 命令速查

```
init      初始化 profile            proxy     代理池 status/probe/set
login     协议登录取 token          heal      自愈续期
list      成员+邀请+席位            seats     席位容量 / --quote 报价
add       邀请成员                  kick      移除成员 / 撤销邀请
resend    重发邀请                  role      改角色
sync      名单对齐                  rotate    踢旧拉新
ops       会话/2FA/对话/强制下线     dump      导出 JSON
import    导入 HAR/cURL 抓包        session   用 cookie 刷 token
info      账号概览
```
