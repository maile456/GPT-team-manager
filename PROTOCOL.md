# 协议笔记（从 maile456/sub2api-pool-healer 提炼 + 本地实测）

目的：让 `teamctl` 不依赖浏览器抓包就能自己拿到可用 token。三块协议：

## 1. Sentinel 反自动化 PoW（`teamctl/vendor/sentinel.py`）

```
POST https://sentinel.openai.com/backend-api/sentinel/req
body: {"p": "<fingerprint>", "id": "<device_id>", "flow": "authorize_continue|password_verify|mfa_verify"}
```

- `p` = `"gAAAAAC" + base64(json(25 槽指纹数组)) + "~S"`
- 指纹数组槽位：屏宽+高、`Date()` 字符串、jsHeapSizeLimit、**attempt 计数**、UA、script src、build_id、
  navigator.language(s)、**elapsed_ms**、navigator 原型样本、document/window key、`performance.now()`、
  device_id、search_params、hardwareConcurrency、`timeOrigin`、6 个 window feature flags
- 服务端回 `{"token": "gAAAAAB…", "proofofwork": {"required": true, "seed": …, "difficulty": …}, "so": …, "turnstile": {…}}`
- 求解：`fnv1a(seed + base64(p))[:len(difficulty)] <= difficulty` 的 `attempt` 值；
  FNV-1a 32bit + murmur 收尾（`^=h>>16; *2246822507; ^=h>>13; *3266489909; ^=h>>16`）
- 最终请求头 `openai-sentinel-token` 内容：`{"p":"gAAAAAB<answer>~S","t":turnstile.dx,"c":token,"id":device_id,"flow":flow}`
  （有 `so` 时再带 `openai-sentinel-so-token`）
- 服务端若强制 `turnstile.required` 且无 `dx` → 纯协议过不去（`turnstile_required`）

实测：本机直连即可拿到 `persona=chatgpt-noauth`、`要求=turnstile,so,proofofwork`，PoW 秒解。

## 2. 登录链（`teamctl/vendor/oauth_protocol.py`）

| 步骤 | 请求 | 请求体 |
|---|---|---|
| 授权入口 | `GET auth.openai.com/oauth/authorize` (PKCE S256, client `app_EMoamEEZ73f0CkXaXp7hrann`, redirect `http://localhost:1455/auth/callback`) | — |
| 提交邮箱 | `POST /api/accounts/authorize/continue` | `{"username":{"kind":"email","value":email}}` + sentinel(flow=authorize_continue) |
| 提交密码 | `POST /api/accounts/password/verify` | `{"password": …}` + sentinel(flow=password_verify) |
| 2FA 取挑战 | `POST /api/accounts/mfa/issue_challenge` | `{"id":factor_id,"type":"totp","force_fresh_challenge":false}` |
| 2FA 校验 | `POST /api/accounts/mfa/verify` | `{"id":factor_id,"type":"totp","code":otp}` + sentinel(flow=mfa_verify) |
| 选工作区 | `POST /api/accounts/workspace/select` | workspace id |
| 换 token | `POST auth.openai.com/oauth/token` (form) | `grant_type=authorization_code&client_id=…&code=…&redirect_uri=…&code_verifier=…` |

刷新（不触发密码/2FA）：`grant_type=refresh_token&client_id=…&refresh_token=…&scope=openid email profile offline_access`。

失败码分类（决定要不要重试）：`invalid_state`（可重试）、`password_incorrect`、`account_deactivated`、
`rate_limited`、`phone_required`（`add_phone`，纯协议过不去）、`email_otp_required`。

## 3. 出口要求

`auth.openai.com` 的授权导航会被 Cloudflare 拦（HTTP 403 / `just a moment`）。
实测：本机直连和国际代理都 302 到 `/log-in/password` 正常，说明 **能不能过 CF 取决于出口 IP**，
不是协议问题。批量跑时请准备干净的代理池（参考仓库里 403 出口会冷却换下一个）。

## 4. 改角色 / 席位变更（admin 控制台的写操作）

改角色（`PATCH` 到成员 id，body 只有 role）：

```
PATCH /backend-api/accounts/{acc}/users/{user_id}
{"role":"account-owner"}            -> {"success":true}
```
可用值：`account-owner` / `account-admin` / `standard-user`。实测幂等（设成当前值返回 success 且状态不变）。

席位数量变更**预览**（不扣钱，只报价，控制台"改席位"弹窗就这一个请求）：

```
POST /backend-api/subscriptions/update/preview
{"account_id":"…","updated_seat_quantities":[{"seat_type":"default","quantity":4},
                                             {"seat_type":"prolite","quantity":0}]}
-> {"amount_due":{"amount":13875,"tax_amount":1375},"currency":"usd",
    "change_effective_at":"renewal",
    "current_recurring":{…数量5…},"proposed_recurring":{…数量4…},
    "default_payment_method":{"card_brand":"mastercard","card_last4":"9428"}}
```
金额单位是**分**。`teamctl seats --quote 4` 就是打这个接口。

## 5. admin.openai.com 的鉴权（重要：纯 cookie，不接受 Bearer）

控制台接口只带这些头，没有 `authorization`：

```
cookie: __Secure-next-auth.session-token=… ; __Host-next-auth.csrf-token=… ; cf_clearance=…
x-admin-portal-client: csr
x-admin-portal-tenant: tenant_xxx
x-admin-portal-user:   user-xxx
x-admin-portal-workspace-id: <acc>
```

所以带 chatgpt web token（Bearer）去请求 `/api/workspaces/...` 只会被重定向到 `auth.openai.com/log-in`。
想让 admin 控制台那套接口（`/members/users`、`/member-logout`、`/data-deletion`、`/billing/premium-seat-capacity`）也能用，
需要把控制台的 cookie 抓给我；`POST admin.openai.com/auth/workspace-token`
`{"workspaceId":…,"forceExchange":false}` 返回的 `tenantId` / `sessionKey` 是用来拼上面那几个 `x-admin-portal-*` 头的。

## 6. 两种 token 的差别（实测结论）

| token 来源 | 能读 `accounts/{id}/users` | 说明 |
|---|---|---|
| `chatgpt.com/api/auth/session` 的 accessToken | ✅ | 后台管理接口认它，登录后有效期 10 天 |
| Codex OAuth `oauth/token` 的 access_token | ✗ | audience 不同，且 2FA 后强制 `add_phone` |

---

## 7. 网页会话登录（无浏览器，2026-12-12 实测跑通）

来源：`maile456/gpt-2fa-porter` 的 `src/protocol_login.py`（已 vendor 到 `teamctl/vendor/protocol_login.py`）。
这是**唯一**能拿到后台管理权限 token 的路径。

```
1  GET  chatgpt.com/api/auth/providers              # 预热 NextAuth
2  GET  chatgpt.com/api/auth/csrf                   # csrfToken
3  POST chatgpt.com/api/auth/signin/openai          # 得到 authorize URL
        client_id = app_X8zY6vW2pQ9tR3dE7nK1jL5gH
        redirect  = https://chatgpt.com/api/auth/callback/openai
        scope     = openid email profile offline_access model.request model.read
                    organization.read organization.write
4  GET  auth.openai.com/oauth/authorize?…           # ★ 只停在 302，别跟 HTML 页（跟了就 403）
5  POST auth.openai.com/api/accounts/authorize/continue   {"username":{"kind":"email","value":…}}
6  POST auth.openai.com/api/accounts/password/verify      {"password":…}
7  POST auth.openai.com/api/accounts/mfa/verify           {"id":factor,"type":"totp","code":…}
8  POST auth.openai.com/api/accounts/workspace/select     {"workspace_id":…}
9  GET  chatgpt.com/api/auth/callback/openai?code=ac.1.…   # 落地即种 __Secure-next-auth.session-token
10 GET  chatgpt.com/api/auth/session                      # accessToken + session cookie
```

第 5/6/7 步都要带 `openai-sentinel-token`（flow = `authorize_continue` / `password_verify` / `mfa_verify`）。

**三个坑：**

1. **authorize 的 302 不要跟**。跟进去请求 `/email-verification` 或 `/log-in` 的 HTML 必吃
   Cloudflare 403（`cf-mitigated: challenge`），302 头部里的 cookie 已经够了。
2. **第 8 步必须主动发**。2FA 后 `page.type` 是 `"workspace"` 而不是 `"workspace_select"`，
   上游库只认后者 → 去 GET 页面 → 200 无跳转 → `callback_interrupted`。
   我们补了 `_finish_workspace()`：从 `oai-client-auth-session` cookie 取 workspace 列表，
   POST `{"workspace_id": …}`，响应里直接给 `continue_url = chatgpt.com/api/auth/callback/openai?code=ac.1.…`。
3. **Codex 链 2FA 后强制 `add_phone`**，纯协议过不去；**网页链不会**。所以 `login` 默认先走网页链。

## 8. Token 生命周期（实测）

| 项 | 数值 |
|---|---|
| `accessToken` JWT `exp` | 10 天（240h） |
| NextAuth session `expires` | 约 3 个月 |
| cookie 免密刷新耗时 | 1.4 s（`session_token` → `/api/auth/session`） |
| 服务端提前作废 | 会。抓包那个 token 在 JWT 还剩 239h 时被判 `token_expired` |

结论：**别信 JWT 的 exp**。只要持有 `__Secure-next-auth.session-token`，1 秒换新 token；cookie 失效才需要密码+2FA。

## 9. 自愈链路（实测）

```
请求 401
  → 有 session_token?  refresh_with_cookie  (1.4s)          ← 优先
  → 有 refresh_token?  oauth/token grant_type=refresh_token
  → 都没有             login --file（网页链：密码+2FA）
成功后写回 profile 并重放原请求
```

实测：把 profile 的 token 改成 `Bearer broken.token.value`，一次 `list` 自动续期并返回 3 名成员。

## 10. 仍然够不到的（需要 admin 控制台 cookie）

`admin.openai.com/api/workspaces/{id}/…` 全系（`members/users`、`member-logout`、`data-deletion`、
`billing/premium-seat-capacity`、`directory/presentation`）——它只认控制台 cookie，Bearer 一律 403。
