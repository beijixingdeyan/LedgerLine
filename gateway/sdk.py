"""用户接入层 SDK（模块 C）：面向银行/中小企业门户的客户端。
业务方只调用语义化方法，完全看不见地址、私钥、Gas——"零加密知识可用"。

两种模式：
  - in-process：直接驱动 Coordinator（演示/测试）；
  - HTTP：通过 gateway/api_server.py 的 REST API 访问。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import urllib.error
import urllib.request
from typing import Any, Dict, Optional

from offchain.coordinator import Coordinator
from offchain.oracle_erp import InvoicePayload

DEFAULT_API_KEY = "dev-key"  # 仅开发态；生产环境从环境变量注入


class CustodianKey:
    """银行级托管的签名密钥抽象（演示用 HMAC）。
    生产环境：私钥存放于 HSM/云 KMS，本类仅代为签发，外界永远拿不到私钥本身。"""

    def __init__(self, key_id: str = "custody-001", secret: str = "demo-secret") -> None:
        self.key_id = key_id
        self._secret = secret.encode("utf-8")

    def sign(self, canonical_payload: str) -> str:
        return hmac.new(self._secret, canonical_payload.encode("utf-8"), hashlib.sha256).hexdigest()


class LedgerlineClient:
    """业务侧 SDK：上传发票 -> 查询状态 -> 融资 -> 还款。"""

    def __init__(
        self,
        coordinator: Optional[Coordinator] = None,
        base_url: Optional[str] = None,
        api_key: str = DEFAULT_API_KEY,
        custodian_key: Optional[CustodianKey] = None,
    ) -> None:
        if coordinator is None and base_url is None:
            raise ValueError("需提供 coordinator（进程内）或 base_url（HTTP 模式）")
        self.coordinator = coordinator
        self.base_url = base_url.rstrip("/") if base_url else None
        self.api_key = api_key
        self.custodian_key = custodian_key or CustodianKey()

    # ---------- 中小企业视角 ----------

    def upload_invoice(self, raw: Dict[str, Any], custodian: str = "sme-custodian-01") -> Dict[str, Any]:
        """上传发票（文件/表单字段），返回 {fingerprint, status, risk}。"""
        if self.coordinator is not None:
            payload = InvoicePayload(
                tax_id=str(raw["tax_id"]).strip().upper(),
                invoice_no=str(raw["invoice_no"]).strip(),
                amount=raw["amount"],
                issue_date=str(raw["issue_date"]).strip(),
                buyer=str(raw.get("buyer", "")).strip(),
            )
            result = self.coordinator.submit_invoice(payload, custodian=custodian)
            return result.as_dict()
        return self._http("POST", "/v1/invoices", body=raw, extra={"custodian": custodian})

    def status(self, fingerprint: str) -> str:
        if self.coordinator is not None:
            return self.coordinator.status(fingerprint)
        resp = self._http("GET", f"/v1/invoices/{fingerprint}/status")
        return resp.get("status", "None")

    # ---------- 银行视角 ----------

    def finance(self, fingerprint: str, financier: str) -> Dict[str, Any]:
        """银行发起融资；若该发票已被他行融资，返回 ok=False 与原因（唯一性防护）。"""
        if self.coordinator is not None:
            receipt = self.coordinator.finance(fingerprint, financier)
            return {"ok": receipt.ok, "reason": receipt.revert_reason, "events": receipt.events}
        resp = self._http("POST", f"/v1/finance", body={"fingerprint": fingerprint, "financier": financier})
        return resp

    def repay(self, fingerprint: str) -> Dict[str, Any]:
        if self.coordinator is not None:
            receipt = self.coordinator.repay(fingerprint)
            return {"ok": receipt.ok, "reason": receipt.revert_reason, "events": receipt.events}
        return self._http("POST", f"/v1/repay", body={"fingerprint": fingerprint})

    # ---------- 内部 ----------

    def _sign(self, body: Dict[str, Any]) -> str:
        return self.custodian_key.sign(json.dumps(body, sort_keys=True, separators=(",", ":")))

    def _http(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, extra: Optional[Dict] = None) -> Dict[str, Any]:
        assert self.base_url is not None, "HTTP 模式需要 base_url"
        payload = dict(body or {})
        if extra:
            payload.update(extra)
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            self.base_url + path,
            data=data if method == "POST" else None,
            method=method,
            headers={
                "Content-Type": "application/json",
                "X-API-Key": self.api_key,
                "X-Signature": self._sign(payload),
                "X-Key-Id": self.custodian_key.key_id,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            return {"ok": False, "reason": f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')}"}