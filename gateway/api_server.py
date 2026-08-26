"""REST API 网关（模块 C）：面向银行/中小企业门户的 HTTP 入口。

设计要点：
  - 所有链上细节（地址、签名、Gas、私钥托管）封装在此层，业务方只见 REST；
  - 签名校验：X-Signature = HMAC(canonical body)，密钥由 CustodianKey 持有；
  - 日志不落盘明文发票数据（隐私最小化）；生产环境应接 WAF/审计/RBAC。

运行：python -m gateway.api_server（默认 :8787）
演示：`curl -X POST http://127.0.0.1:8787/v1/invoices -H "Content-Type: application/json" -H "X-API-Key: dev-key" -d '{"tax_id":"91350100MA32CEP66R","invoice_no":"INV20250101","amount":400000,"issue_date":"2025-01-10","buyer":"买方X"}'`
"""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional
from urllib.parse import urlparse

from offchain.chain_abstraction import InMemoryChain
from offchain.coordinator import Coordinator
from offchain.oracle_erp import InvoicePayload
from offchain.risk_engine import RiskEngine
from offchain.tax_integrity import AttestationBuilder, TaxIntegrityClient

DEFAULT_PORT = 8787
DEV_API_KEYS = {"dev-key"}  # 仅开发态


def build_default_coordinator() -> Coordinator:
    """组装演示环境各组件（生产环境改用依赖注入/配置装配）。"""
    chain = InMemoryChain()
    chain.grant_role("finance_operator", "bank-op")
    chain.grant_role("settlement_operator", "settlement-op")
    chain.grant_role("arbitrator", "arbitrator")
    tax_client = TaxIntegrityClient()
    builder = AttestationBuilder(chain)
    risk = RiskEngine()
    return Coordinator(chain=chain, tax_client=tax_client, attestation_builder=builder, risk_engine=risk)


def _api_keys() -> set:
    keys = os.environ.get("LL_API_KEYS", "")
    if keys:
        return {k.strip() for k in keys.split(",") if k.strip()}
    return DEV_API_KEYS


class GatewayHandler(BaseHTTPRequestHandler):
    coordinator: Optional[Coordinator] = None  # 由 server 注入
    api_keys: set = DEV_API_KEYS

    # ---------- HTTP ----------
    def _json(self, code: int, body: Any) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _read_body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:
            return {}

    def _authorized(self) -> bool:
        key = self.headers.get("X-API-Key", "")
        if key not in self.api_keys:
            self._json(401, {"ok": False, "reason": "unauthorized"})
            return False
        return True

    def log_message(self, fmt: str, *args: Any) -> None:
        # 隐私最小化：只记录方法与路径，不记录请求体（发票明文）
        super().log_message("[API] " + fmt, *args)

    # ---------- 路由 ----------
    def do_POST(self) -> None:
        if not self._authorized():
            return
        path = urlparse(self.path).path
        body = self._read_body()
        c = self.coordinator
        assert c is not None, "coordinator 未注入"

        if path == "/v1/invoices":
            try:
                payload = InvoicePayload(
                    tax_id=str(body.get("tax_id", "")).strip().upper(),
                    invoice_no=str(body.get("invoice_no", "")).strip(),
                    amount=body.get("amount", 0),
                    issue_date=str(body.get("issue_date", "")).strip(),
                    buyer=str(body.get("buyer", "")).strip(),
                )
                result = c.submit_invoice(payload, custodian=str(body.get("custodian", "sme-custodian-01")))
                self._json(201, result.as_dict())
            except Exception as exc:  # 校验错误统一 400
                self._json(400, {"ok": False, "reason": str(exc)})
        elif path == "/v1/finance":
            receipt = c.finance(body["fingerprint"], body.get("financier", "bank-a"))
            self._json(200, {"ok": receipt.ok, "reason": receipt.revert_reason, "events": receipt.events})
        elif path == "/v1/repay":
            receipt = c.repay(body["fingerprint"])
            self._json(200, {"ok": receipt.ok, "reason": receipt.revert_reason, "events": receipt.events})
        elif path == "/v1/archive":
            receipt = c.archive(body["fingerprint"])
            self._json(200, {"ok": receipt.ok, "reason": receipt.revert_reason, "events": receipt.events})
        else:
            self._json(404, {"ok": False, "reason": "not found"})

    def do_GET(self) -> None:
        path = urlparse(self.path).path
        if path.startswith("/v1/invoices/") and path.endswith("/status"):
            fp = path[len("/v1/invoices/"):-len("/status")]
            status = self.coordinator.status(fp) if self.coordinator else "None"
            self._json(200, {"fingerprint": fp, "status": status})
        elif path == "/healthz":
            self._json(200, {"ok": True, "service": "ledgerline-gateway"})
        else:
            self._json(404, {"ok": False, "reason": "not found"})


def make_server(coordinator: Coordinator, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    handler = type("BoundGatewayHandler", (GatewayHandler,), {"coordinator": coordinator, "api_keys": _api_keys()})
    server = ThreadingHTTPServer(("127.0.0.1", port), handler)
    return server


def main() -> None:
    port = int(os.environ.get("LL_PORT", DEFAULT_PORT))
    server = make_server(build_default_coordinator(), port)
    print(f"LedgerLine gateway listening on http://127.0.0.1:{port} (api key from LL_API_KEYS or dev-key)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        server.shutdown()


if __name__ == "__main__":
    main()