# -*- coding: utf-8 -*-
"""支付链路线上自测工具（真实下 ¥1.00 自测单 → 线上付款 → 对账核验）。

为什么需要它：11-26 支付宝电脑网站支付已上线（双入口 health billing=true），
但自测单记录此前因魔搭重建丢库已失——"支付能用"目前只有代码与单测支撑，
缺一笔线上真实订单凭证。本工具把「跑一笔真实自测单并留证」铺到人一到
就能做完（与 verify_shopify.py 同一范式：脚本只做引导与核验，付钱这一步
必须真人在浏览器完成）。

为什么自测单价是 ¥1.00 而不是 ¥0.01：2026-12-01 实测，¥0.01 微额 + 短时
多次扫描会触发支付宝风控把付款账户额度清零（连中两个账户）。另注意
"付款人与收款人不能相同"：商户号是本人的，**必须用他人账户代付**。

两段式用法：
  1) python scripts/verify_payment.py setup --base https://<线上域名>
     → 注册专属自测账号、下 self_test 套餐单（¥1.00，不含订阅权益），
       打印应用内支付页地址；浏览器打开完成付款（他人账户，只扫一次）。
  2) python scripts/verify_payment.py verify --base https://<线上域名> [--wait 600]
     → 登录自测账号，主动对账（/api/billing/orders/{no}/sync，内含支付宝
       查单），核验 PAID 状态、金额、幂等（重复对账不复位）、自测单不发
       权益（配额不变），写脱敏结论到 assets/payment_selftest_result.json。

状态文件（assets/payment_selftest_state.json，已 gitignore）存自测账号
邮箱/密码，用来在 verify 阶段重新登录——访问令牌只有 30 分钟，跨阶段
必失效；密码仅存本机文件，不打印不外发。

退出码：0=已付款且全部核验通过；2=仍待付款（付款后可重复 verify）；
3=配置/参数错误（服务端未配支付凭证、状态文件缺失等）。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

STATE_FILE = ROOT / "assets" / "payment_selftest_state.json"
RESULT_FILE = ROOT / "assets" / "payment_selftest_result.json"

# 魔搭网关按 User-Agent 判 SDK 访问（裸 curl 会 403），所以带浏览器 UA 头。
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
SELF_TEST_PLAN = "self_test"
SELF_TEST_AMOUNT = 1.00   # 不用 ¥0.01：微额是支付宝风控"疑似测试交易"的典型特征，
                          # 自测单已被清零过两个付款账户（2026-12-01 实测）

EXIT_OK = 0
EXIT_PENDING = 2
EXIT_CONFIG = 3


def build_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=30.0, headers={"User-Agent": UA},
                             follow_redirects=True)


def mask_email(email: str) -> str:
    """日志里的邮箱只露前 3 位与域名，不全量回显。"""
    if "@" not in email:
        return "***"
    local, _, domain = email.partition("@")
    return f"{local[:3]}…@{domain}"


def _auth_headers(token: str) -> dict[str, str]:
    return {"authorization": f"Bearer {token}"}


async def register(client: httpx.AsyncClient, base: str,
                   email: str, password: str) -> str:
    """注册自测账号，返回访问令牌（409 邮箱已占用则直接失败）。"""
    resp = await client.post(f"{base}/api/auth/register",
                             json={"email": email, "password": password,
                                   "company": "支付链路自测"})
    resp.raise_for_status()
    return resp.json()["access_token"]


async def login(client: httpx.AsyncClient, base: str,
                email: str, password: str) -> str:
    """用自测账号重新登录（访问令牌 30 分钟，跨阶段必失效）。"""
    resp = await client.post(f"{base}/api/auth/login",
                             json={"email": email, "password": password})
    resp.raise_for_status()
    return resp.json()["access_token"]


async def create_order(client: httpx.AsyncClient, base: str,
                       token: str, plan: str) -> dict:
    resp = await client.post(f"{base}/api/billing/create-order",
                             json={"plan": plan, "return_path": "/app"},
                             headers=_auth_headers(token))
    if resp.status_code == 503:
        raise RuntimeError(f"服务端支付未配置：{resp.json().get('detail', '?')}")
    resp.raise_for_status()
    return resp.json()


async def sync_order(client: httpx.AsyncClient, base: str,
                     token: str, out_trade_no: str) -> dict:
    """主动对账：服务端查支付宝交易状态并幂等履约，返回订单。"""
    resp = await client.post(f"{base}/api/billing/orders/{out_trade_no}/sync",
                             headers=_auth_headers(token))
    resp.raise_for_status()
    return resp.json()


async def my_usage(client: httpx.AsyncClient, base: str, token: str) -> dict:
    resp = await client.get(f"{base}/api/me/usage", headers=_auth_headers(token))
    resp.raise_for_status()
    return resp.json()


def _save_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8")


async def cmd_setup(args: argparse.Namespace) -> int:
    base = args.base.rstrip("/")
    email = f"pay-selftest-{int(time.time())}@selftest.tradepilot.local"
    password = secrets.token_urlsafe(12)  # 16 位，满足后端 8 位下限
    async with build_client() as client:
        try:
            token = await register(client, base, email, password)
            usage = await my_usage(client, base, token)
            order = await create_order(client, base, token, SELF_TEST_PLAN)
        except RuntimeError as exc:
            print(f"❌ {exc}", file=sys.stderr)
            return EXIT_CONFIG
        except httpx.HTTPError as exc:
            print(f"❌ 网络或服务端错误：{exc}", file=sys.stderr)
            return EXIT_CONFIG
    quota = usage.get("quota", {})
    state = {"base": base, "email": email, "password": password,
             "out_trade_no": order["out_trade_no"],
             "amount": float(order.get("amount", SELF_TEST_AMOUNT)),
             # 付款前配额快照：self_test 单不含订阅权益，付款后配额应不变。
             "quota_before": {"limited": quota.get("limited"),
                              "limit": quota.get("limit")},
             "created_at": datetime.now(timezone.utc).isoformat()}
    _save_json(STATE_FILE, state)
    print(f"自测账号：{mask_email(email)}（密码仅存 {STATE_FILE.name}，不回显）")
    print(f"自测订单：{order['out_trade_no']}（{order.get('subject', SELF_TEST_PLAN)}）")
    print(f"应付金额：¥{state['amount']:.2f}（真实扣款，由本人在浏览器完成）")
    print(f"\n👉 打开支付页并付款：{order['pay_url']}")
    print(f"付款后对账核验：python scripts/verify_payment.py verify --base {base}")
    return EXIT_OK


async def cmd_verify(args: argparse.Namespace) -> int:
    if not STATE_FILE.is_file():
        print(f"❌ 状态文件不存在：{STATE_FILE}——先跑 setup 下自测单。",
              file=sys.stderr)
        return EXIT_CONFIG
    state = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    base = (args.base or state["base"]).rstrip("/")
    out_trade_no = state["out_trade_no"]
    deadline = time.time() + max(0, args.wait)
    async with build_client() as client:
        try:
            token = await login(client, base, state["email"], state["password"])
        except httpx.HTTPError as exc:
            print(f"❌ 登录自测账号失败：{exc}", file=sys.stderr)
            return EXIT_CONFIG
        order = None
        while True:
            try:
                order = await sync_order(client, base, token, out_trade_no)
            except httpx.HTTPError as exc:
                print(f"❌ 对账请求失败：{exc}", file=sys.stderr)
                return EXIT_CONFIG
            if str(order.get("status", "")).upper() == "PAID":
                break
            if time.time() >= deadline:
                print(f"⏳ 订单 {out_trade_no} 仍待付款（status="
                      f"{order.get('status')}）。", file=sys.stderr)
                print(f"付款后重跑：python scripts/verify_payment.py verify "
                      f"--base {base}", file=sys.stderr)
                return EXIT_PENDING
            print(f"… 待付款中（status={order.get('status')}），"
                  f"{min(15, max(1, int(deadline - time.time())))}s 后再查")
            await asyncio.sleep(5)
        # 已付款：逐项核验。
        checks = {
            "status_paid": str(order.get("status", "")).upper() == "PAID",
            "trade_no_present": bool(order.get("trade_no")),
            "amount_matches": round(float(order.get("amount", -1)), 2)
                              == SELF_TEST_AMOUNT,
            "plan_self_test": order.get("plan") == SELF_TEST_PLAN,
            "marked_test": order.get("test") is True,
        }
        # 幂等：重复对账不复位、不重复履约（trade_no/stable）。
        again = await sync_order(client, base, token, out_trade_no)
        checks["sync_idempotent"] = (
            str(again.get("status", "")).upper() == "PAID"
            and again.get("trade_no") == order.get("trade_no"))
        # 自测单不含订阅权益：付款后配额应与下单前快照一致（防误发 2000 点）。
        usage = await my_usage(client, base, token)
        quota = usage.get("quota", {})
        before = state.get("quota_before", {})
        checks["no_quota_granted"] = (
            quota.get("limit") == before.get("limit")
            and quota.get("limited") == before.get("limited"))
        verified = all(checks.values())
        result = {"verified": verified, "base": base,
                  "out_trade_no": out_trade_no,
                  "trade_no": order.get("trade_no"),
                  "amount": round(float(order.get("amount", 0)), 2),
                  "via": order.get("via"), "checks": checks,
                  "checked_at": datetime.now(timezone.utc).isoformat()}
        _save_json(RESULT_FILE, result)
        for name, ok in checks.items():
            print(f"  [{'OK' if ok else 'FAIL'}] {name}")
        if not verified:
            print(f"❌ 核验未全过：{[k for k, v in checks.items() if not v]}",
                  file=sys.stderr)
            return EXIT_CONFIG
    print(f"✅ 自测单 {out_trade_no} 已付款且全部核验通过"
          f"（via={result['via']}，凭证见 {RESULT_FILE.name}）")
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_setup = sub.add_parser("setup", help="注册自测账号并下 ¥1.00 自测单")
    p_setup.add_argument("--base", required=True, help="线上应用基础地址")
    p_verify = sub.add_parser("verify", help="对账核验自测单")
    p_verify.add_argument("--base", default="", help="线上应用基础地址（默认读状态文件）")
    p_verify.add_argument("--wait", type=float, default=120.0,
                          help="等待付款的轮询秒数（默认 120，0=只查一次）")
    args = parser.parse_args(argv)
    return asyncio.run(cmd_setup(args) if args.cmd == "setup"
                       else cmd_verify(args))


if __name__ == "__main__":
    raise SystemExit(main())
