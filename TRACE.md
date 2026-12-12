# 全流程追踪：一次登录到底发生了什么

> 以下每一步都来自本机实测（2026-12-12，真号跑通）。示例值已脱敏，但结构是原样。

---

## 0. 先明确"抓包"这件事的能力边界

| 想抓的对象 | 我能不能 | 说明 |
|---|---|---|
| 你**正在用的 Chrome** 的流量 | ❌ | 我没有浏览器扩展、没装系统级代理/MITM 证书，看不到你现有标签页和 cookie |
| 你导出的 **HAR / Copy as cURL** | ✅ | 已解析过 3 份（`admin.openai.com.har`、`next`、示例 cURL），自动还原 base_url/account_id/cookie/token |
| **我自己发的请求** | ✅ | `logs/req-YYYYMMDD.log` 全量记录（token/cookie 已脱敏） |
| **我用 Playwright 起的隔离浏览器** | ✅ | 能挂 `request`/`response` 监听，导出完整 network trace（做 UI 截图时就是这么跑的） |
| 你手机 App / 其他程序 | ❌ | 需要设备侧代理 + 证书 |

想做到"全量可回放"，三条路：①浏览器导出 HAR；②我用 Playwright 跑并导出 trace；③本地起 mitmproxy（要装证书）。

---

## 1. 传输层准备

- HTTP 客户端是 `curl_cffi`，`impersonate="chrome131"`：TLS/JA3 指纹、header 顺序、UA 三者一致。
  （普通 `requests` 的指纹和 UA 是矛盾的，Cloudflare 一眼就能看出来。）
- 每次会话生成 `oai-did`（UUID），同时写进 cookie 和 `oai-device-id` 头。
- 通过 Cloudflare 后拿到 `__cf_bm`、`cf_clearance`、`_cfuvid` 等 cookie。
- 走代理时是**二跳链**：本地 `127.0.0.1:31300` → 第一跳 `7897` → 上游住宅代理。

## 2. NextAuth 握手（chatgpt.com）

| # | 请求 | 作用 |
|---|---|---|
| 1 | `GET /api/auth/providers` | 预热 NextAuth 会话 |
| 2 | `GET /api/auth/csrf` → `{"csrfToken":"9171a8d4…"}` | 拿 CSRF |
| 3 | `POST /api/auth/signin/openai` （form：csrfToken、callbackUrl、json=true） | 返回授权 URL，并 **Set-Cookie**：`__Host-next-auth.csrf-token`、`__Secure-next-auth.state`、`__Secure-next-auth.pkce.code_verifier`、`__Secure-next-auth.callback-url` |

第 3 步返回的授权 URL 长得是：

```
https://auth.openai.com/oauth/authorize
  ?client_id=app_X8zY6vW2pQ9tR3dE7nK1jL5gH        ← chatgpt.com 网页端的 client
  &scope=openid email profile offline_access model.request model.read organization.read organization.write
  &response_type=code&redirect_uri=https://chatgpt.com/api/auth/callback/openai
  &code_challenge=…&state=…
  &prompt=login&ext-oai-did=<device>&auth_session_logging_id=<uuid>
  &ext-passkey-client-capabilities=11111&screen_hint=login_or_signup&login_hint=<email>
```

## 3. 授权落点（这一步有个坑）

```
GET .../oauth/authorize  →  302 Location: /email-verification
```

**只取 302 和它带来的 cookie，不要跟进那个 HTML 页面。**
跟进 `/email-verification` 或 `/log-in` 会立刻吃 Cloudflare：`HTTP 403` + `cf-mitigated: challenge`。
（库作者原注释也是这么写的，我这边三次实测都复现。）

## 4. 提交邮箱（第一次 Sentinel 挑战）

```
POST auth.openai.com/api/accounts/authorize/continue
body: {"username":{"kind":"email","value":"<email>"}}
header: openai-sentinel-token: {"p":"gAAAAAB…~S","t":"<turnstile dx>","c":"<challenge token>","id":"<device>","flow":"authorize_continue"}
```

Sentinel 内部是两跳：

```
POST sentinel.openai.com/backend-api/sentinel/req
     {"p":"gAAAAAC<base64(25槽指纹数组)>~S","id":"<device>","flow":"authorize_continue"}
  ←  {"token":"gAAAAAB…","proofofwork":{"required":true,"seed":"…","difficulty":"0fff"},
      "turnstile":{…},"so":{…}}
本地解 PoW：找 attempt 使 fnv1a(seed + base64(指纹数组))[:4] <= "0fff"
```

响应：`{"page":{"type":"email_otp_verification"}, "login_methods":[{"type":"password"},…], "continue_url":…}`
→ 账号要求邮箱验证码，但同时开放密码通道，所以我们继续走密码。

## 5. 提交密码

```
POST /api/accounts/password/verify   {"password":"…"}   + sentinel(flow=password_verify)
← {"page":{"type":"mfa_challenge","payload":{"factors":[{"id":"6b115402…","factor_type":"totp"}]}}}
```

## 6. 提交 2FA

```
POST /api/accounts/mfa/issue_challenge  {"id":"<factor>","type":"totp","force_fresh_challenge":false}
POST /api/accounts/mfa/verify           {"id":"<factor>","type":"totp","code":"<6位>"}  + sentinel(flow=mfa_verify)
← {"page":{"type":"workspace"}}
```

TOTP 码有个细节：如果当前 30 秒窗口只剩不到 4 秒，先等一下换窗口，否则服务端按"过期"拒。

## 7. 选择工作区（我们补的那一步）

```
POST /api/accounts/workspace/select  {"workspace_id":"00000000-…"}
← {"continue_url":"https://chatgpt.com/api/auth/callback/openai?code=ac.1.AABwTlPe…"}
```

库原版只认 `page.type == "workspace_select"`，实际返回的是 `"workspace"`，所以会去 GET 页面 → 200 无跳转 → 报 `callback_interrupted`。
我加了主动 POST，响应里直接给 `continue_url`。

## 8. 回调落地 + 取会话

```
GET https://chatgpt.com/api/auth/callback/openai?code=ac.1.…&state=…
  ← Set-Cookie: __Secure-next-auth.session-token=…（会分块成 .0 / .1）

GET /api/auth/session
  ← {"accessToken":"eyJhbGciOiJSUzI1NiIs…",   ← 2086 字符 JWT
     "expires":"2027-03-12T12:52:44.259Z",     ← 会话 3 个月
     "user":{"email":"…","id":"user-o4w…"}}
```

JWT 里 `exp` 只有 **10 天（240h）** —— 和会话的 3 个月不是一个概念。

## 9. 业务调用（真正的席位操作）

每个请求必带的头：

```
authorization: Bearer <accessToken>
chatgpt-account-id: 00000000-…      ← 决定"以哪个工作区身份"操作
oai-device-id / oai-language / origin / referer
```

| 动作 | 请求 | 响应 |
|---|---|---|
| 列成员 | `GET /backend-api/accounts/{acc}/users?offset=0&limit=100` | `{"items":[{id,email,role,seat_type,created_time,…}],"total":3}` |
| 列邀请 | `GET …/invites` | `{"items":[],"total":0}` |
| 拉人 | `POST …/invites` | `{"account_invites":[{"id":…,"status":2}],"errored_emails":[],"already_member_emails":[]}` + 邮件发出 |
| 撤销邀请 | `DELETE …/invites` `{"email_address":…}` | `{"success":true}` |
| 踢成员 | `DELETE …/users/{user_id}` | `{"success":true,"billing_notice":null,"policy_notice":null}` |
| 改角色 | `PATCH …/users/{user_id}` `{"role":"account-owner"}` | `{"success":true}` |
| 席位报价 | `POST /backend-api/subscriptions/update/preview` | 金额（单位=分）、税、生效时间、卡尾号 |

## 10. token 生命周期（实测数据）

| 事件 | 我们的观测 |
|---|---|
| JWT 有效期 | 240h（10 天） |
| NextAuth 会话 | ~3 个月 |
| 免密刷新耗时 | **1.4 秒**（拿 `session-token` cookie 直接打 `/api/auth/session`） |
| 服务端提前作废 | **会**。曾经 JWT 还剩 239h 就被判 `token_expired`（多半是浏览器端会话轮换导致） |
| 自愈链 | 401 → cookie 刷新（1.4s）→ refresh_token → 密码+2FA 重登 → 重放原请求 |

## 11. 一般会遇到什么（异常分支与概率）

| 现象 | 什么时候出现 | 我们的处理 |
|---|---|---|
| `403` + `cf-mitigated: challenge` | 跟进 authorize 的 302 页面；或出口 IP 脏 | 只取 302；代理池换节点（9/10 健康） |
| 直连 auth 域被拦 | 大陆直连几乎必现 | 默认走代理链 |
| `429 Too many requests` | 连续登录约 3 次/分钟 | 退避 5–10s；批量时把 `qps_delay` 调大 |
| `add_phone` | 只出现在 Codex 客户端那条链（2FA 之后） | 改走网页链，不触发 |
| `token_expired`（JWT 却没过期） | 服务端主动作废 | 自动免密刷新 |
| `400 Cannot change own role.` | 给自己改角色 | 要另一个 owner 操作 |
| 邀请 "已发出但进不来" | pending 邀请也占席位 | 算可用数时要减掉 pending |
| 撤销邀请"没生效" | 异步 | 轮询约 2 秒确认 |

## 12. 这个账号当前的真实画像

- 3 个成员，全是 `account-owner`，席位 3/5
- **9 个登录设备**（1 个 Mac 当前 + 1 个 Mac + 7 个 Windows）
- 1 个 TOTP 因子（`6b115402…`），同时开了 SMS、passkey 选项
- 订阅 `chatgptteamplan`，5 席 × $25/月，续费 2027-01-08
