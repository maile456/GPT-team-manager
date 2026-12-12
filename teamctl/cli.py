"""teamctl 命令行入口。"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

from . import capture, config
from .api import TeamAPI
from .client import ApiError, Client

ROLE_ALIASES = {
    "admin": "account-admin",
    "account-admin": "account-admin",
    "owner": "account-owner",
    "account-owner": "account-owner",
    "member": "standard-user",
    "user": "standard-user",
    "standard": "standard-user",
    "standard-user": "standard-user",
    "employee": "standard-user",
}
ROLES = ("account-owner", "account-admin", "standard-user")


# ---------------- 输出工具 ----------------
def _w(s: str) -> int:
    return sum(2 if ord(ch) > 0x2E80 else 1 for ch in str(s))


def table(rows: list[list[str]], headers: list[str]) -> str:
    cols = len(headers)
    widths = []
    for i in range(cols):
        w = _w(headers[i])
        for r in rows:
            if i < len(r):
                w = max(w, _w(r[i]))
        widths.append(min(w, 42))
    def fmt(cells):
        out = []
        for i, c in enumerate(cells):
            pad = widths[i] - _w(c)
            out.append(str(c)[:42] + " " * max(0, pad))
        return "  ".join(out).rstrip()
    lines = [fmt(headers), "  ".join("-" * w for w in widths)]
    lines += [fmt(r) for r in rows]
    return "\n".join(lines)


def _money(cents, currency: str | None) -> str:
    """账单金额是分；格式化成人话。"""
    try:
        val = float(cents) / 100.0
    except (TypeError, ValueError):
        return str(cents)
    cur = (currency or "").upper()
    symbol = {"USD": "$", "CNY": "¥", "EUR": "€"}.get(cur, "")
    return f"{symbol}{val:,.2f}{'' if symbol else (' ' + cur)}"

def read_emails(args_file: str | None, args_list: list[str]) -> list[str]:
    emails: list[str] = []
    if args_file:
        p = Path(args_file)
        if not p.exists():
            raise SystemExit(f"文件不存在: {args_file}")
        for line in p.read_text("utf-8-sig").splitlines():
            line = line.split("#", 1)[0].strip()
            for part in line.replace(";", ",").split(","):
                part = part.strip().lower()
                if part and "@" in part:
                    emails.append(part)
    for e in args_list:
        for part in e.replace(";", ",").split(","):
            part = part.strip().lower()
            if part:
                emails.append(part)
    seen, out = set(), []
    for e in emails:
        if e not in seen:
            seen.add(e)
            out.append(e)
    return out


def confirm(prompt: str, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    try:
        return input(f"{prompt} [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False


# ---------------- 命令实现 ----------------
def cmd_init(args, api: TeamAPI | None = None) -> int:
    from .proxy_router import parse_proxy_pool

    prof = config.load_profile(args.account)
    if args.base_url:
        prof["base_url"] = args.base_url
    if args.account_id:
        prof["account_id"] = args.account_id
    if args.cookie:
        prof["cookie"] = args.cookie
    if args.authorization:
        prof["authorization"] = args.authorization
    if getattr(args, "proxy", None) is not None:
        prof["proxy"] = args.proxy.strip()
        if prof["proxy"] and not prof.get("proxy_pool"):
            prof["proxy_pool"] = parse_proxy_pool(prof["proxy"])
    if getattr(args, "proxy_pool", None) is not None:
        pool = parse_proxy_pool(args.proxy_pool)
        prof["proxy_pool"] = pool
        prof["proxy"] = pool[0] if pool else ""
    name = config.save_profile(prof)
    print(f"已写入 profile: {name} -> {config.CONFIG_FILE}")
    print(f"base_url={prof['base_url']} account_id={prof['account_id'] or '(空)'} proxies={len(config.get_proxy_pool(prof))}")
    return 0


def cmd_import(args, api: TeamAPI | None = None) -> int:
    text = Path(args.file).read_text("utf-8", errors="ignore") if args.file else sys.stdin.read()
    if not text.strip():
        raise SystemExit("没有输入内容（--file 或 stdin）")
    req = capture.parse_capture_text(text)
    if req.get("error"):
        raise SystemExit(req["error"])
    info = capture.summarize(req)
    token = ""
    if text.lstrip().startswith("{"):
        try:
            token = capture.har_access_token(json.loads(text))
        except ValueError:
            token = ""
    prof = capture.build_profile(req, name=args.account or "default", token=token)

    config.ensure_dirs()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    obs = config.OUT_DIR / f"capture-{stamp}.json"
    obs.write_text(json.dumps({"summary": info, "request": req}, ensure_ascii=False, indent=2), "utf-8")

    print("解析结果:")
    print(json.dumps(info, ensure_ascii=False, indent=2))
    print(f"\n原始抓包已存档: {obs}")
    if not prof["account_id"]:
        print("⚠ 没识别到 account_id，请手动 `teamctl init --account-id <uuid>` 补上")
    if args.print_only:
        print(json.dumps(prof, ensure_ascii=False, indent=2))
        return 0
    name = config.save_profile(prof)
    print(f"已保存 profile: {name}（headers {len(prof['headers'])} 个，cookie {'有' if prof['cookie'] else '无'}）")
    return 0


def cmd_session(args, api: TeamAPI | None = None) -> int:
    from .api import EP

    cli = Client(config.load_profile(args.account))
    data = cli.get(EP["session"], route="/api/auth/session")
    token = (data or {}).get("accessToken") or (data or {}).get("access_token") or ""
    if not token:
        print("session 返回里没有 accessToken：")
        print(json.dumps(data, ensure_ascii=False)[:1200])
        return 1
    prof = config.load_profile(args.account)
    prof["authorization"] = f"Bearer {token}"
    expire = (data or {}).get("expires")
    config.save_profile(prof)
    print(f"token 已刷新（{token[:18]}...{token[-6:]}），expires={expire}")
    email = ((data or {}).get("user") or {}).get("email")
    if email:
        print(f"当前登录账号: {email}")
    return 0


def cmd_info(args, api: TeamAPI) -> int:
    from . import jwtinfo

    prof = config.load_profile(args.account)
    info = jwtinfo.decode(prof.get("authorization") or "")
    if info:
        print(f"登录账号: {info.get('email') or '-'}")
        print(f"套餐: {info.get('plan') or '-'}   token 剩余: {jwtinfo.human_expiry(info)}")
        print(f"user_id: {info.get('user_id') or '-'}")
    print(f"account_id: {api.c.account_id}\n")
    data = api.account_info()
    acct = data.get("account") or {}
    au = data.get("account_user") or {}
    if acct:
        print(f"工作区: {acct.get('name')}   plan={acct.get('deactivated') and 'deactivated' or 'active'}")
    if au:
        print(f"我的角色: {au.get('role')}   席位: {au.get('seat_type')}")
    print(json.dumps(data, ensure_ascii=False, indent=2)[:2500])
    return 0


def cmd_list(args, api: TeamAPI) -> int:
    members = api.members()
    invites = api.invites()
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    data = {"fetched_at": stamp, "members": members, "invites": invites}
    if args.save:
        path = Path(args.save)
    else:
        path = config.OUT_DIR / f"roster-{stamp}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str), "utf-8")

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2, default=str))
        return 0

    if not args.invites_only:
        rows = [[m["email"], m["role"] or "-", m["seat_type"] or "-", m["status"] or "-", m["id"][:8]]
                for m in members]
        print(f"成员 {len(members)} 人")
        if rows:
            print(table(rows, ["email", "role", "seat", "status", "id"]))
    if not args.members_only:
        rows = [[i["email"], i["role"] or "-", i["status"] or "-", i["id"][:8]] for i in invites]
        print(f"\n待接受邀请 {len(invites)} 个")
        if rows:
            print(table(rows, ["email", "role", "status", "id"]))
    try:
        rep = api.seat_report()
    except Exception:
        rep = {}
    if rep:
        print(f"\n席位: 已用 {rep.get('in_use')} / 已购 {rep.get('entitled')}，剩余可用 {rep.get('available')}"
              f"（plan={rep.get('plan') or '-'}，续费 {str(rep.get('renews_at') or '')[:10]}）")
        if rep.get("by_type"):
            print("  按类型: " + "  ".join(f"{k}: 已购{v.get('paid')}/可用{v.get('available')}"
                                          for k, v in rep["by_type"].items()))
        if rep.get("assigned"):
            print("  已分配: " + "  ".join(f"{k}={v}" for k, v in rep["assigned"].items() if v))
    else:
        print(f"\n席位占用: 成员 {len(members)} + 邀请 {len(invites)} = {len(members) + len(invites)}")
    print(f"快照: {path}")
    return 0


def cmd_add(args, api: TeamAPI) -> int:
    emails = read_emails(args.file, args.emails)
    if not emails:
        raise SystemExit("没有要邀请的邮箱")
    role = ROLE_ALIASES.get((args.role or "member").lower(), args.role or "standard-user")
    members = {m["email"] for m in api.members()}
    invited = {i["email"] for i in api.invites()}
    todo = [e for e in emails if e not in members and e not in invited]
    skip = [e for e in emails if e in members or e in invited]
    if skip:
        print(f"跳过已存在 {len(skip)}: {', '.join(skip[:10])}{' ...' if len(skip) > 10 else ''}")
    if not todo:
        print("没有需要新邀请的邮箱")
        return 0
    print(f"邀请 {len(todo)} 个，role={role} seat={args.seat}：")
    ok = fail = 0
    for e in todo:
        try:
            res = api.invite([e], role=role, resend_emails=args.resend, seat_type=args.seat)
            created = len(res.get("account_invites") or []) if isinstance(res, dict) else 0
            errored = res.get("errored_emails") if isinstance(res, dict) else None
            already = res.get("already_member_emails") if isinstance(res, dict) else None
            if created:
                ok += 1
                print(f"  ✓ {e}")
            elif errored:
                fail += 1
                print(f"  ✗ {e} 服务端拒收: {json.dumps(errored, ensure_ascii=False)[:200]}")
            elif already:
                print(f"  = {e} 已在工作区")
            else:
                ok += 1
                print(f"  ✓ {e} -> {json.dumps(res, ensure_ascii=False)[:160]}")
        except ApiError as exc:
            fail += 1
            print(f"  ✗ {e} -> {exc.status} {json.dumps(exc.body, ensure_ascii=False)[:300]}")
    print(f"完成: 成功 {ok} / 失败 {fail}")
    return 0 if fail == 0 else 2


def cmd_kick(args, api: TeamAPI) -> int:
    emails = read_emails(args.file, args.emails)
    members = api.members()
    invites = api.invites()
    targets = []
    if args.all_invites:
        targets = [("invite", i) for i in invites]
    else:
        if not emails:
            raise SystemExit("没有指定邮箱（或 --all-invites）")
        idx_m = {m["email"]: m for m in members}
        idx_i = {i["email"]: i for i in invites}
        for e in emails:
            if e in idx_m:
                targets.append(("member", idx_m[e]))
            elif e in idx_i:
                targets.append(("invite", idx_i[e]))
            else:
                print(f"  ? {e} 不在成员/邀请列表里")
    if not targets:
        print("没有可踢的目标")
        return 0

    protected = args.keep_owner and [t for t in targets if t[0] == "member" and t[1]["role"] in ("account-owner", "owner")]
    if protected:
        print(f"跳过 owner {len(protected)} 个（--keep-owner）")
        targets = [t for t in targets if t not in protected]

    print("将执行踢除/撤销：")
    for kind, obj in targets:
        print(f"  - {kind:6s} {obj['email']} ({obj['id'] or 'no-id'})")
    if not confirm(f"确认执行 {len(targets)} 个操作？", args.yes):
        print("已取消")
        return 1

    ok = fail = 0
    for kind, obj in targets:
        try:
            if kind == "member":
                res = api.remove_member(obj["id"]) or {}
                ok += 1
                print(f"  ✓ member {obj['email']}")
                for note in ("billing_notice", "policy_notice"):
                    if res.get(note):
                        print(f"      {note}: {json.dumps(res[note], ensure_ascii=False)[:200]}")
            else:
                api.revoke_invite(email=obj["email"], invite_id=obj["id"])
                ok += 1
                print(f"  ✓ invite {obj['email']}")
        except ApiError as exc:
            fail += 1
            print(f"  ✗ {kind} {obj['email']} -> {exc.status} {json.dumps(exc.body, ensure_ascii=False)[:300]}")

    # 撤销邀请是异步的，轮询确认
    for kind, obj in targets:
        if kind == "invite" and ok:
            if api.wait_invite_gone(obj["email"]):
                print(f"  · 已确认邀请失效: {obj['email']}")
            else:
                print(f"  ! {obj['email']} 撤销后仍在列表，稍后用 list 复查")
    if any(k == "member" for k, _ in targets):
        still = {m["email"] for m in api.members()}
        for kind, obj in targets:
            if kind == "member" and obj["email"] in still:
                print(f"  ! {obj['email']} 仍在成员列表")
    print(f"完成: 成功 {ok} / 失败 {fail}")
    return 0 if fail == 0 else 2


def cmd_resend(args, api: TeamAPI) -> int:
    emails = read_emails(args.file, args.emails)
    invites = {i["email"]: i for i in api.invites()}
    ok = fail = 0
    for e in emails:
        inv = invites.get(e)
        if not inv:
            print(f"  ? {e} 无待接受邀请")
            continue
        try:
            api.resend_invite(inv["id"], [e])
            ok += 1
            print(f"  ✓ 重发 {e}")
        except ApiError as exc:
            fail += 1
            print(f"  ✗ {e} -> {exc.status} {json.dumps(exc.body, ensure_ascii=False)[:200]}")
    print(f"完成: 成功 {ok} / 失败 {fail}")
    return 0 if fail == 0 else 2


def cmd_role(args, api: TeamAPI) -> int:
    role = ROLE_ALIASES.get(args.role.lower(), args.role)
    emails = read_emails(None, args.emails)
    members = {m["email"]: m for m in api.members()}
    for e in emails:
        m = members.get(e)
        if not m:
            print(f"  ? {e} 不是成员")
            continue
        try:
            api.set_role(m["id"], role)
            print(f"  ✓ {e} -> {role}")
        except ApiError as exc:
            print(f"  ✗ {e} -> {exc.status} {json.dumps(exc.body, ensure_ascii=False)[:200]}")
    return 0


def cmd_rotate(args, api: TeamAPI) -> int:
    """踢旧拉新：按策略踢掉 N 个老席位，再拉 N 个新邮箱。"""
    new_emails = read_emails(args.file, args.emails)
    if not new_emails:
        raise SystemExit("没有要拉的邮箱")
    members = api.members()
    invites = api.invites()
    keep = {e.lower() for e in (args.keep or [])}
    owners = {m["email"] for m in members if m["role"] in ("account-owner", "owner")}

    removable: list[tuple[str, dict]] = []
    for i in invites:
        if i["email"] not in new_emails and i["email"] not in keep and i["email"] not in owners:
            removable.append(("invite", i))
    for m in members:
        if m["email"] not in new_emails and m["email"] not in keep and m["email"] not in owners:
            removable.append(("member", m))

    def key(t):
        created = t[1].get("created") or ""
        return created or ""

    if args.strategy == "newest":
        removable.sort(key=key, reverse=True)
    elif args.strategy == "first":
        pass
    else:
        removable.sort(key=key)

    count = args.count or len(new_emails)
    victims = removable[:count]
    print(f"现有成员 {len(members)} / 邀请 {len(invites)}；计划踢 {len(victims)}，拉 {len(new_emails)}")
    for kind, obj in victims:
        print(f"  踢 {kind:6s} {obj['email']} created={obj.get('created') or '?'}")
    if not confirm("确认执行轮换？", args.yes):
        print("已取消")
        return 1

    for kind, obj in victims:
        try:
            if kind == "member":
                api.remove_member(obj["id"])
            else:
                api.revoke_invite(email=obj["email"], invite_id=obj["id"])
            print(f"  ✓ 已踢 {obj['email']}")
        except ApiError as exc:
            print(f"  ✗ 踢 {obj['email']} 失败 {exc.status} {json.dumps(exc.body, ensure_ascii=False)[:200]}")

    members_now = {m["email"] for m in api.members()}
    invites_now = {i["email"] for i in api.invites()}
    role = ROLE_ALIASES.get((args.role or "member").lower(), args.role or "standard-user")
    for e in new_emails:
        if e in members_now or e in invites_now:
            print(f"  = {e} 已存在，跳过")
            continue
        try:
            api.invite([e], role=role, resend_emails=args.resend, seat_type=getattr(args, "seat", "default"))
            print(f"  ✓ 已拉 {e}")
        except ApiError as exc:
            print(f"  ✗ 拉 {e} 失败 {exc.status} {json.dumps(exc.body, ensure_ascii=False)[:200]}")
    return 0


def cmd_sync(args, api: TeamAPI) -> int:
    targets = read_emails(args.file, args.emails)
    if not targets:
        raise SystemExit("目标名单为空")
    keep = {e.lower() for e in (args.keep or [])}
    members = api.members()
    invites = api.invites()
    have = {m["email"] for m in members} | {i["email"] for i in invites}
    missing = [e for e in targets if e not in have]
    extras = [("member", m) for m in members
              if m["email"] not in targets and m["email"] not in keep
              and m["role"] not in ("account-owner", "owner")]
    extras += [("invite", i) for i in invites
               if i["email"] not in targets and i["email"] not in keep]

    print(f"目标 {len(targets)}；已有 {len(have)}；需拉 {len(missing)}；多余 {len(extras) if args.kick_extra else 0}")
    if args.kick_extra:
        for kind, obj in extras:
            print(f"  踢 {kind:6s} {obj['email']}")
    for e in missing:
        print(f"  拉 {e}")
    if not confirm("确认执行同步？", args.yes):
        print("已取消")
        return 1

    role = ROLE_ALIASES.get((args.role or "member").lower(), args.role or "standard-user")
    for e in missing:
        try:
            api.invite([e], role=role, resend_emails=args.resend, seat_type=getattr(args, "seat", "default"))
            print(f"  ✓ 已拉 {e}")
        except ApiError as exc:
            print(f"  ✗ 拉 {e} 失败 {exc.status}")
    if args.kick_extra:
        for kind, obj in extras:
            try:
                if kind == "member":
                    api.remove_member(obj["id"])
                else:
                    api.revoke_invite(email=obj["email"], invite_id=obj["id"])
                print(f"  ✓ 已踢 {obj['email']}")
            except ApiError as exc:
                print(f"  ✗ 踢 {obj['email']} 失败 {exc.status}")
    return 0


def cmd_seats(args, api: TeamAPI) -> int:
    rep = api.seat_report()
    if not rep or rep.get("_sub_error"):
        print(f"席位信息获取失败: {rep.get('_sub_error') if rep else 'empty'}")
    print(f"套餐: {rep.get('plan') or '-'}（{rep.get('plan_name') or '-'}）   续费: {str(rep.get('renews_at') or '-')[:19]}")
    print(f"已用席位: {rep.get('in_use')}   已购席位: {rep.get('entitled')}   剩余可用: {rep.get('available')}   "
          f"最低席位: {rep.get('minimum')}")
    if rep.get("by_type"):
        print("\n按席位类型:")
        for k, v in rep["by_type"].items():
            print(f"  {k:12} 已购 {v.get('paid')}  可用 {v.get('available')}  预留 {v.get('held')}")
    if rep.get("assigned"):
        print("\n已分配:")
        for k, v in rep["assigned"].items():
            print(f"  {k:12} {v}")
    if rep.get("maximum_seats"):
        print(f"\n套餐席位上限: {rep['maximum_seats']}")
    if getattr(args, "quote", None) is not None:
        q = api.seat_quote(int(args.quote), seat_type=args.seat_type)
        cur = ((q.get("current_recurring") or {}).get("amount_due") or {})
        due = ((q.get("proposed_recurring") or {}).get("amount_due") or {})
        print(f"\n改到 {args.quote} 个 {args.seat_type} 席位的报价：")
        print(f"  当前每期: {_money(cur.get('amount'), q.get('currency'))}（含税 {_money(cur.get('tax_amount'), q.get('currency'))}）")
        print(f"  改后每期: {_money(due.get('amount'), q.get('currency'))}（含税 {_money(due.get('tax_amount'), q.get('currency'))}）")
        print(f"  立即需付: {_money((q.get('amount_due') or {}).get('amount'), q.get('currency'))}   "
              f"生效: {q.get('change_effective_at')}   "
              f"卡: {(q.get('default_payment_method') or {}).get('card_brand')} "
              f"{(q.get('default_payment_method') or {}).get('card_last4')}")
        if getattr(args, "json", False):
            print(json.dumps(q, ensure_ascii=False, indent=2))
    if getattr(args, "json", False):
        print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0


def _accounts_from_args(args) -> list[dict]:
    from . import authflow

    accounts: list[dict] = []
    if getattr(args, "line", None):
        accounts.append(authflow.parse_line(args.line))
    if getattr(args, "file", None):
        accounts.extend(authflow.read_accounts(args.file))
    if getattr(args, "email", None):
        accounts.append({"email": args.email, "password": args.password or "",
                         "totp": args.totp or ""})
    return [a for a in accounts if a]


def _run_auth_with_pool(pool: list[str], forced_proxy: str, fn):
    """使用代理池运行认证函数，遇到可重试错误时自动冷却并切换下一个节点。"""
    from . import authflow
    from .proxy_router import get_router

    if forced_proxy or not pool:
        return fn(forced_proxy)
    router = get_router()
    tried: set[str] = set()
    max_attempts = min(3, max(1, len(pool)))
    last_exc: authflow.AuthError | None = None
    for idx in range(max_attempts):
        proxy = router.pick(pool, exclude=tried)
        try:
            res = fn(proxy)
            if proxy:
                router.record_success(proxy)
            return res
        except authflow.AuthError as exc:
            last_exc = exc
            if proxy and exc.retryable:
                router.record_failure(proxy, reason=f"{exc.code}: {exc}")
                tried.add(proxy)
                if idx + 1 < max_attempts:
                    continue
            raise
    assert last_exc is not None
    raise last_exc


def cmd_login(args, api: TeamAPI | None = None) -> int:
    from . import authflow

    accounts = _accounts_from_args(args)
    if not accounts:
        raise SystemExit("需要账号：--line '邮箱----密码----2FA' 或 --file 账号表 或 --email/--password/--totp")
    prof = config.load_profile(args.account)
    pool = config.get_proxy_pool(prof)
    rc = 0
    for acc in accounts:
        print(f"=== 登录 {acc['email']} ===")
        try:
            logf = (lambda m: print(f"  {m}")) if args.verbose else (lambda _m: None)
            if getattr(args, "no_web", False):
                result = _run_auth_with_pool(
                    pool,
                    args.proxy or "",
                    lambda p: authflow.login(acc, workspace_id=args.workspace or "", proxy=p, log=logf, web=False),
                )
            else:
                # OAuth 被 add_phone 挡住时自动切网页会话登录
                result = _run_auth_with_pool(
                    pool,
                    args.proxy or "",
                    lambda p: authflow.login_or_web(acc, workspace_id=args.workspace or "", proxy=p, log=logf),
                )
        except authflow.AuthError as exc:
            rc = 1
            print(f"  ✗ 登录失败 [{exc.code}]: {exc}")
            continue
        authflow.save_token(result)
        print(f"  ✓ token 获取成功  plan={result.get('plan_type') or '?'}  "
              f"account={result.get('account_id') or '?'}  到期={str(result.get('expires_at'))[:19]}  "
              f"来源={'web 会话' if result.get('web_access_token') else 'oauth'}")
        if args.no_apply:
            continue
        name = authflow.apply_to_profile(args.account, result)
        print(f"  已写入 profile: {name}")
        if args.verify:
            try:
                client = Client(config.load_profile(name))
                members = TeamAPI(client).members()
                print(f"  ✓ 后台接口验证通过，成员 {len(members)} 人")
            except ApiError as exc:
                rc = 2
                print(f"  ! 后台接口不可用 [{exc.status}]: {str(exc.body)[:200]}")
                print("    （该 token 可能只对 Codex 接口有效，后台仍需 web 会话 token）")
    return rc


def cmd_heal(args, api: TeamAPI | None = None) -> int:
    from . import authflow, jwtinfo

    accounts = authflow.read_accounts(args.file) if args.file else _accounts_from_args(args)
    prof = config.load_profile(args.account)
    if not accounts:
        email = prof.get("login_email") or jwtinfo.decode(prof.get("authorization") or "").get("email") or ""
        if not email:
            raise SystemExit("无法确定账号：给 --file / --line / --email")
        accounts = [{"email": email, "password": args.password or "", "totp": args.totp or ""}]

    tokens = authflow.load_tokens()
    rc = 0
    for acc in accounts:
        email = acc["email"].lower()
        info = jwtinfo.decode(prof.get("authorization") or "")
        same_profile = (prof.get("login_email") or "").lower() == email or \
                       (info.get("email") or "").lower() == email
        print(f"=== {email} ===")
        if same_profile and info.get("expires_in") is not None and info["expires_in"] > 3 * 86400 \
                and not args.force:
            print(f"  token 还有 {jwtinfo.human_expiry(info)}，跳过（--force 强制执行）")
            continue

        result = None
        pool = config.get_proxy_pool(prof)
        rt = (tokens.get(email) or {}).get("refresh_token") or (prof.get("refresh_token") if same_profile else "")
        if rt:
            try:
                result = _run_auth_with_pool(
                    pool,
                    args.proxy or "",
                    lambda p: authflow.refresh(rt, proxy=p, log=lambda _m: None),
                )
                print("  ✓ refresh_token 续期成功")
            except authflow.AuthError as exc:
                print(f"  · refresh 失败 [{exc.code}]，转完整登录")
                result = None
        if result is None:
            if not acc.get("password"):
                print("  ✗ 缺密码，无法重登")
                rc = 1
                continue
            try:
                result = _run_auth_with_pool(
                    pool,
                    args.proxy or "",
                    lambda p: authflow.login(
                        acc, workspace_id=args.workspace or "", proxy=p,
                        log=lambda _m: None, web=not getattr(args, "no_web", False),
                    ),
                )
                print("  ✓ 完整登录成功")
            except authflow.AuthError as exc:
                print(f"  ✗ 登录失败 [{exc.code}]: {exc}")
                rc = 1
                continue

        authflow.save_token(result)
        if same_profile or args.account:
            name = authflow.apply_to_profile(args.account or prof.get("name"), result)
            print(f"  已写回 profile: {name}")
            try:
                members = TeamAPI(Client(config.load_profile(name))).members()
                print(f"  ✓ 验证通过，成员 {len(members)} 人")
            except ApiError as exc:
                print(f"  ! 后台接口 [{exc.status}]：token 可用但不具备后台权限？")
                rc = 2
    return rc


def cmd_proxy(args, api: TeamAPI | None = None) -> int:
    from .proxy_chain import ProxyChainManager
    from .proxy_router import get_router, mask_proxy_url, parse_proxy_pool, probe_proxies

    prof = config.load_profile(args.account)
    action = args.action
    if action == "set":
        if args.clear:
            pool: list[str] = []
        else:
            raw_parts: list[str] = []
            if args.file:
                p = Path(args.file)
                if not p.exists():
                    raise SystemExit(f"文件不存在: {args.file}")
                raw_parts.append(p.read_text("utf-8-sig"))
            raw_parts.extend(args.proxies or [])
            try:
                pool = parse_proxy_pool("\n".join(raw_parts))
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
        prof["proxy_pool"] = pool
        prof["proxy"] = pool[0] if pool else ""
        name = config.save_profile(prof)
        config.set_global_proxy_pool(pool)  # 同时设为全局默认，新建 profile 自动继承
        print(f"profile={name} 已保存代理池 {len(pool)} 条（已设为全局默认，所有 profile 继承）")
        for u in pool:
            print(f"  - {mask_proxy_url(u)}")
        return 0

    pool = config.get_proxy_pool(prof)
    if action == "probe":
        if not pool:
            print("代理池为空（当前直连）")
            return 0
        target = args.url or (str(prof.get("base_url") or "https://chatgpt.com").rstrip("/") + "/api/auth/session")
        print(f"并发探活 {len(pool)} 条代理 -> {target}")
        res = probe_proxies(pool, target_url=target, timeout=args.timeout)
        rows = [
            [
                r["masked"],
                "OK" if r["ok"] else "FAIL",
                str(r["status"] or "-"),
                f"{r['latency_ms']}ms",
                r["reason"] or "-",
            ]
            for r in res["results"]
        ]
        print(table(rows, ["proxy", "state", "http", "latency", "detail"]))
        print(f"\n健康 {res['healthy']} / 总计 {res['total']}")
        return 0 if res["healthy"] > 0 else 2

    # status
    snap = get_router().snapshot(pool)
    print(f"profile={prof.get('name')} 代理池共 {len(pool)} 条：")
    if snap:
        rows = [
            [
                s["masked"],
                "健康" if s["healthy"] else f"冷却 {s['cooldown_remaining']}s",
                f"{s['latency_ms']}ms" if s["latency_ms"] else "-",
                f"{s['successes']}/{s['failures']}",
                s["last_error"] or "-",
            ]
            for s in snap
        ]
        print(table(rows, ["proxy", "state", "latency", "ok/fail", "last_error"]))
    else:
        print("  (空 - 直连)")
    chain_cfg = ProxyChainManager(config.PROXY_CHAIN_FILE).load_config()
    print(f"\n链式代理配置 ({config.PROXY_CHAIN_FILE}): "
          f"enabled={chain_cfg['enabled']} first_hop={mask_proxy_url(chain_cfg['first_hop']) or '(直连)'} "
          f"base_port={chain_cfg['base_port']} upstreams={len(chain_cfg['upstreams'])}")
    return 0


def cmd_ops(args, api: TeamAPI | None = None) -> int:
    """账号级运维：登录会话 / 2FA / 对话 / 强制下线（走 chatgpt.com，不需要 admin 控制台）。"""
    from .account_ops import AccountOps

    client = Client(config.load_profile(args.account))
    ops = AccountOps(client)
    action = args.action

    if action == "sessions":
        data = ops.sessions()
        devices = data.get("devices") or []
        rows = [
            [
                d.get("display_name") or "-",
                d.get("human_readable_description") or "-",
                "当前" if d.get("is_current_device") else ("可信" if d.get("is_trusted_device") else "-"),
                "是" if d.get("can_untrust") else "-",
                str(d.get("render_id") or "")[:10],
            ]
            for d in devices
        ]
        print(f"登录会话 {len(devices)} 个")
        if rows:
            print(table(rows, ["device", "desc", "当前", "可下线", "id"]))
        return 0

    if action == "mfa":
        info = ops.mfa_info()
        print(f"mfa_enabled={info.get('mfa_enabled')}  sms={info.get('show_sms')}  passkey={info.get('show_passkey')}")
        factors = ops.totp_factors()
        print(f"TOTP 因子 {len(factors)} 个")
        for f in factors:
            print(f"  id={f.get('id')}  type={f.get('factor_type')}  name={f.get('name') or '-'}")
        return 0

    if action == "conversations":
        items = ops.conversations(args.limit or 20)
        print(f"对话 {len(items)} 条（最近 {args.limit or 20}）")
        for c in items:
            print(f"  {str(c.get('id') or '')[:16]}  {str(c.get('title') or '(无标题)')[:60]}")
        return 0

    if action == "logout-all":
        if not confirm(f"把 {args.account or '当前 profile'} 名下所有设备全部踢下线？", args.yes):
            print("已取消")
            return 1
        print(json.dumps(ops.logout_all(), ensure_ascii=False))
        print("已强制下线全部设备（浏览器也要重新登录）")
        return 0

    if action == "clear-conversations":
        if not confirm("隐藏该账号的全部对话？", args.yes):
            print("已取消")
            return 1
        print(json.dumps(ops.hide_all_conversations(), ensure_ascii=False))
        return 0

    raise SystemExit(f"未知 action: {action}")


def cmd_dump(args, api: TeamAPI) -> int:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out = Path(args.dir or config.OUT_DIR)
    out.mkdir(parents=True, exist_ok=True)
    m = api.members()
    i = api.invites()
    (out / f"members-{stamp}.json").write_text(json.dumps(m, ensure_ascii=False, indent=2, default=str), "utf-8")
    (out / f"invites-{stamp}.json").write_text(json.dumps(i, ensure_ascii=False, indent=2, default=str), "utf-8")
    print(f"已导出 members={len(m)} invites={len(i)} -> {out}")
    return 0


# ---------------- 入口 ----------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="teamctl", description="ChatGPT Team 席位管理：拉人/踢人/轮换")
    p.add_argument("--account", help="profile 名（默认用 active）")
    p.add_argument("--dry-run", action="store_true", help="只打印请求，不发真包")
    p.add_argument("--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="写入/更新 profile")
    s.add_argument("--base-url")
    s.add_argument("--account-id")
    s.add_argument("--cookie")
    s.add_argument("--authorization")
    s.add_argument("--proxy", help="单条代理地址，如 http://127.0.0.1:7897")
    s.add_argument("--proxy-pool", help="代理池（逗号/换行分隔或 JSON 数组）")
    s.set_defaults(func=cmd_init, need_api=False)

    s = sub.add_parser("proxy", help="代理池管理与探活（status / set / probe）")
    s.add_argument("action", nargs="?", default="status", choices=["status", "set", "probe"])
    s.add_argument("proxies", nargs="*", help="set 时传入的代理地址列表")
    s.add_argument("--file", help="set 时从文件读取代理列表（每行一条）")
    s.add_argument("--clear", action="store_true", help="set 时清空代理池（恢复直连）")
    s.add_argument("--url", help="probe 时自定义探测目标 URL")
    s.add_argument("--timeout", type=float, default=10.0, help="probe 超时秒数")
    s.set_defaults(func=cmd_proxy, need_api=False)

    s = sub.add_parser("import", help="导入抓包（cURL 文本或 HAR）")
    s.add_argument("--file", help="抓包文件；不给则读 stdin")
    s.add_argument("--print-only", action="store_true")
    s.set_defaults(func=cmd_import, need_api=False)

    s = sub.add_parser("session", help="用 cookie 刷新 accessToken")
    s.set_defaults(func=cmd_session, need_api=False)

    s = sub.add_parser("login", help="纯协议登录：邮箱----密码----2FA → 新 token")
    s.add_argument("--line", help="'邮箱----密码----2FA' 单行")
    s.add_argument("--file", help="账号表文件，每行 邮箱----密码----2FA")
    s.add_argument("--email")
    s.add_argument("--password")
    s.add_argument("--totp")
    s.add_argument("--workspace", help="登录后选择的 workspace/account id")
    s.add_argument("--proxy")
    s.add_argument("--no-apply", action="store_true", help="只存到 config/tokens.json，不改 profile")
    s.add_argument("--verify", action="store_true", help="登录后验证后台接口权限")
    s.add_argument("--no-web", action="store_true", help="不尝试建立 chatgpt.com 网页会话")
    s.set_defaults(func=cmd_login, need_api=False)

    s = sub.add_parser("heal", help="自愈：token 快过期/失效时自动续期或重登")
    s.add_argument("--file")
    s.add_argument("--line")
    s.add_argument("--email")
    s.add_argument("--password")
    s.add_argument("--totp")
    s.add_argument("--workspace")
    s.add_argument("--proxy")
    s.add_argument("--force", action="store_true", help="即使 token 还很久也强制刷新")
    s.add_argument("--no-web", action="store_true", help="不尝试建立 chatgpt.com 网页会话")
    s.set_defaults(func=cmd_heal, need_api=False)

    s = sub.add_parser("info", help="查看账号信息")
    s.set_defaults(func=cmd_info)

    s = sub.add_parser("list", help="列出成员与待接受邀请")
    s.add_argument("--json", action="store_true")
    s.add_argument("--members-only", action="store_true")
    s.add_argument("--invites-only", action="store_true")
    s.add_argument("--save")
    s.set_defaults(func=cmd_list)

    s = sub.add_parser("add", help="邀请（拉人）")
    s.add_argument("emails", nargs="*")
    s.add_argument("--file")
    s.add_argument("--role", default="member")
    s.add_argument("--seat", default="default", choices=["default", "usage_based", "prolite"],
                   help="席位类型：default=ChatGPT 席位，usage_based=按量")
    s.add_argument("--resend", action="store_true", help="重发邀请邮件")
    s.set_defaults(func=cmd_add)

    s = sub.add_parser("seats", help="查看席位容量（已购/已用/可用）")
    s.add_argument("--json", action="store_true")
    s.add_argument("--quote", type=int, help="预览把席位数量改成 N 个的价格（不扣钱）")
    s.add_argument("--seat-type", default="default", choices=["default", "prolite"])
    s.set_defaults(func=cmd_seats)

    s = sub.add_parser("kick", help="踢人（成员移除 / 撤销邀请）")
    s.add_argument("emails", nargs="*")
    s.add_argument("--file")
    s.add_argument("--all-invites", action="store_true", help="撤销全部待接受邀请")
    s.add_argument("--keep-owner", action=argparse.BooleanOptionalAction, default=True,
                   help="跳过 owner 账号（默认开）")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_kick)

    s = sub.add_parser("resend", help="重发邀请邮件")
    s.add_argument("emails", nargs="*")
    s.add_argument("--file")
    s.set_defaults(func=cmd_resend)

    s = sub.add_parser("role", help="改角色")
    s.add_argument("emails", nargs="+")
    s.add_argument("--role", required=True, help="owner/admin/member")
    s.set_defaults(func=cmd_role)

    s = sub.add_parser("rotate", help="踢旧拉新（固定席位轮换）")
    s.add_argument("emails", nargs="*")
    s.add_argument("--file")
    s.add_argument("--count", type=int, default=0)
    s.add_argument("--strategy", default="oldest", choices=["oldest", "newest", "first"])
    s.add_argument("--keep", action="append", help="保护不踢的邮箱，可多次")
    s.add_argument("--role", default="member")
    s.add_argument("--seat", default="default", choices=["default", "usage_based", "prolite"])
    s.add_argument("--resend", action="store_true")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_rotate)

    s = sub.add_parser("sync", help="对齐目标名单（缺的拉，多的踢）")
    s.add_argument("emails", nargs="*")
    s.add_argument("--file")
    s.add_argument("--kick-extra", action="store_true")
    s.add_argument("--keep", action="append")
    s.add_argument("--role", default="member")
    s.add_argument("--seat", default="default", choices=["default", "usage_based", "prolite"])
    s.add_argument("--resend", action="store_true")
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_sync)

    s = sub.add_parser("ops", help="账号级运维：会话/2FA/对话/强制下线")
    s.add_argument("action", choices=["sessions", "mfa", "conversations", "logout-all", "clear-conversations"])
    s.add_argument("--limit", type=int, default=20)
    s.add_argument("--yes", action="store_true")
    s.set_defaults(func=cmd_ops, need_api=False)

    s = sub.add_parser("dump", help="导出完整 JSON")
    s.add_argument("--dir")
    s.set_defaults(func=cmd_dump)
    return p


def _force_utf8() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _is_port_listening(host: str, port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex((host, port)) == 0


def _ensure_cli_chain():
    """若配置了二跳链式代理且本地端口尚未由 web.py 启动，则为本次 CLI 临时拉起。"""
    from .proxy_chain import ProxyChainManager

    mgr = ProxyChainManager(config.PROXY_CHAIN_FILE)
    cfg = mgr.load_config()
    if not cfg.get("enabled") or not cfg.get("upstreams"):
        return None
    if _is_port_listening("127.0.0.1", int(cfg["base_port"])):
        return None
    try:
        mgr.start_from_config()
        return mgr
    except Exception as exc:
        print(f"[警告] 自动启动二跳链式代理失败: {exc}", file=sys.stderr)
        return None


def main(argv: list[str] | None = None) -> int:
    _force_utf8()
    args = build_parser().parse_args(argv)
    config.ensure_dirs()
    chain_mgr = None if args.cmd == "init" else _ensure_cli_chain()
    try:
        if args.cmd in ("init", "import", "session", "login", "heal", "proxy"):
            return args.func(args, None)
        client = Client(config.load_profile(args.account), verbose=args.verbose, dry_run=args.dry_run)
        api = TeamAPI(client)
        try:
            return args.func(args, api)
        except ApiError as exc:
            print(f"[API 错误] {exc}", file=sys.stderr)
            if exc.status == 401:
                print("→ 先 `python -m teamctl session` 刷新 token，或重新导抓包", file=sys.stderr)
            if exc.status == 403:
                print("→ 403 常见于 cf_clearance 过期 / 非 owner 权限 / 缺 x-openai-target-route", file=sys.stderr)
            if exc.status == 404:
                print("→ 404 说明路径或 account_id 与真实接口不一致，核对抓包里的 path", file=sys.stderr)
            return 3
        except KeyboardInterrupt:
            print("\n已中断")
            return 130
    finally:
        if chain_mgr is not None:
            chain_mgr.stop()


if __name__ == "__main__":
    raise SystemExit(main())
