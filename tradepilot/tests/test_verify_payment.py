# Copyright 2026 TradePilot project. Apache-2.0.
"""支付链路自测脚本的编排测试（httpx MockTransport，不联网、不产生真实订单）。

与 test_verify_shopify.py 同一范式：把脚本编排固化，下次改脚本时有人守护。
  1) setup：注册+下单成功 → 状态文件落盘、打印支付页地址，密码不回显；
  2) setup 遇 503（服务端支付未配置）→ 退 3，不写状态文件；
  3) verify 缺状态文件 → 退 3，且绝不发网络请求；
  4) verify 仍待付款 → 退 2（可重复），不写结论文件；
  5) verify 已付款 → 全项核验通过、退 0、结论落盘（含幂等与不发权益检查）；
  6) verify 已付款但自测单误发权益 → 核验失败、退 3。
"""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import verify_payment as vp  # noqa: E402


def _json_resp(request: httpx.Request, payload: dict, status: int = 200
               ) -> httpx.Response:
    return httpx.Response(status, json=payload,
                          request=request)  # pragma: no cover - 装配辅助


class TestVerifyPaymentScript(unittest.TestCase):
    BASE = "https://tradepilot.example.test"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        transfers = {"STATE_FILE": "state.json", "RESULT_FILE": "result.json"}
        for name, filename in transfers.items():
            patch = mock.patch.object(vp, name, self.tmp / filename)
            patch.start()
            self.addCleanup(patch.stop)
        self.state_file = vp.STATE_FILE
        self.result_file = vp.RESULT_FILE

    def _run(self, argv, handler) -> tuple[int, str]:
        """用 MockTransport 替换真实客户端，捕获 stdout 后跑 main()。"""
        transport = httpx.MockTransport(handler)
        captured = io.StringIO()
        with mock.patch.object(vp, "build_client",
                               lambda: httpx.AsyncClient(transport=transport)):
            with redirect_stdout(captured), redirect_stderr(captured):
                code = vp.main(argv)
        return code, captured.getvalue()

    # ---- setup ----

    def test_setup_writes_state_and_prints_pay_url(self):
        order = {"out_trade_no": "TP202612010001", "plan": "self_test",
                 "amount": 0.01, "subject": "自测单", "test": True,
                 "pay_url": f"{self.BASE}/pay/TP202612010001"}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/auth/register":
                return httpx.Response(200, json={"access_token": "atok"},
                                      request=request)
            if request.url.path == "/api/me/usage":
                return httpx.Response(200, json={
                    "quota": {"limited": True, "limit": 100}}, request=request)
            if request.url.path == "/api/billing/create-order":
                return httpx.Response(200, json=order, request=request)
            raise AssertionError(f"意外请求: {request.url.path}")

        code, out = self._run(["setup", "--base", self.BASE], handler)
        self.assertEqual(code, vp.EXIT_OK)
        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["out_trade_no"], "TP202612010001")
        self.assertEqual(state["amount"], 0.01)
        self.assertEqual(state["base"], self.BASE)
        self.assertEqual(state["quota_before"], {"limited": True, "limit": 100})
        self.assertIn(order["pay_url"], out)
        self.assertNotIn(state["password"], out)  # 密码绝不回显

    def test_setup_refuses_when_payment_unconfigured(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/auth/register":
                return httpx.Response(200, json={"access_token": "atok"},
                                      request=request)
            return httpx.Response(503, json={"detail": "支付未配置"},
                                  request=request)

        code, _ = self._run(["setup", "--base", self.BASE], handler)
        self.assertEqual(code, vp.EXIT_CONFIG)
        self.assertFalse(self.state_file.exists())

    # ---- verify ----

    def test_verify_without_state_refuses_without_network(self):
        with mock.patch.object(vp, "build_client",
                               side_effect=AssertionError("不应发网络请求")):
            with redirect_stdout(io.StringIO()):
                code = vp.main(["verify"])
        self.assertEqual(code, vp.EXIT_CONFIG)

    def test_verify_pending_returns_two_without_result(self):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps({
            "base": self.BASE, "email": "pay-selftest-1@selftest.tradepilot.local",
            "password": "pw", "out_trade_no": "TP1", "amount": 0.01}), "utf-8")

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/auth/login":
                return httpx.Response(200, json={"access_token": "atok"},
                                      request=request)
            if request.url.path == "/api/billing/orders/TP1/sync":
                return httpx.Response(200, json={"status": "PENDING"},
                                      request=request)
            raise AssertionError(f"意外请求: {request.url.path}")

        code, _ = self._run(["verify", "--wait", "0"], handler)
        self.assertEqual(code, vp.EXIT_PENDING)
        self.assertFalse(self.result_file.exists())

    def _paid_flow(self, quota_limit: int):
        """已付款全链路 mock；返回 (exit_code, result_json, sync 调用数)。"""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps({
            "base": self.BASE, "email": "pay-selftest-2@selftest.tradepilot.local",
            "password": "pw", "out_trade_no": "TP2", "amount": 0.01,
            "quota_before": {"limited": True, "limit": 100}}), "utf-8")
        order = {"out_trade_no": "TP2", "status": "PAID", "plan": "self_test",
                 "amount": 0.01, "test": True, "trade_no": "ALIPAY2026120100001",
                 "via": "query"}
        calls = {"sync": 0}

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/auth/login":
                return httpx.Response(200, json={"access_token": "atok"},
                                      request=request)
            if request.url.path == "/api/billing/orders/TP2/sync":
                calls["sync"] += 1
                return httpx.Response(200, json=order, request=request)
            if request.url.path == "/api/me/usage":
                # 正常：配额与下单前快照一致；异常：被误升到 pro 的 2000 点。
                return httpx.Response(200, json={
                    "quota": {"limited": quota_limit > 0, "limit": quota_limit}},
                                      request=request)
            raise AssertionError(f"意外请求: {request.url.path}")

        code, _ = self._run(["verify", "--wait", "0"], handler)
        result = (json.loads(self.result_file.read_text(encoding="utf-8"))
                  if self.result_file.exists() else None)
        return code, result, calls

    def test_verify_paid_all_checks_pass(self):
        code, result, calls = self._paid_flow(quota_limit=100)   # 配额与下单前一致
        self.assertEqual(code, vp.EXIT_OK)
        self.assertTrue(result["verified"])
        self.assertTrue(all(result["checks"].values()))
        self.assertEqual(result["trade_no"], "ALIPAY2026120100001")
        # 两次 sync：第二次是幂等复核，不触发重复履约。
        self.assertEqual(calls["sync"], 2)

    def test_verify_paid_but_quota_granted_fails(self):
        code, result, _ = self._paid_flow(quota_limit=2000)  # 自测单误升 pro 配额
        self.assertEqual(code, vp.EXIT_CONFIG)
        self.assertFalse(result["verified"])
        self.assertFalse(result["checks"]["no_quota_granted"])
        self.assertTrue(result["checks"]["status_paid"])  # 其他项仍然通过


class TestMaskEmail(unittest.TestCase):
    def test_mask_keeps_prefix_and_domain(self):
        self.assertEqual(vp.mask_email("pay-selftest-12345@selftest.tradepilot.local"),
                         "pay…@selftest.tradepilot.local")

    def test_mask_without_at(self):
        self.assertEqual(vp.mask_email("nonsense"), "***")


if __name__ == "__main__":
    unittest.main()
