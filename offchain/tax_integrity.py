"""税务验真适配器（模块 B）：把"全国统一电子发票服务平台/数电票系统"的
官方验真结果转换为链上见证凭证。

生产实现：调用官方验真接口，取得含防伪码校验结果的结构化回执，
提取关键字段（代码、成功标志、验真时间）后计算 evidence hash，
再由持牌见证人签名上链。本文件为可运行的模拟实现（确定性哈希），
接口签名与真实实现保持一致，便于替换。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from offchain.oracle_erp import InvoicePayload


@dataclass
class TaxAttestation:
    ok: bool
    code: str                 # 官方回执代码（模拟：TAX-OK / TAX-REJECT）
    verified_at: str          # ISO 时间
    evidence_hash: str        # 证据哈希（回执 -> 哈希）
    note: str = ""


class TaxIntegrityClient:
    """模拟官方数电票验真通道。生产环境替换为真实 SDK/HTTP 适配器。"""

    def __init__(self, endpoint: str = "https://invoice-verification.example.local/api/v1/verify") -> None:
        self.endpoint = endpoint  # 生产环境从环境变量注入，勿硬编码真实地址

    def verify(self, payload: InvoicePayload) -> TaxAttestation:
        # 模拟判真规则：金额为 0 或税号校验失败的发票不可验真（确定性，便于测试）
        ok = payload.amount > 0 and len(payload.tax_id) == 18
        code = "TAX-OK" if ok else "TAX-REJECT"
        verified_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        evidence = {
            "code": code,
            "tax_id": payload.tax_id,
            "invoice_no": payload.invoice_no,
            "amount": str(payload.amount),
            "issue_date": payload.issue_date,
            "verified_at": verified_at,
        }
        evidence_hash = hashlib.sha256(
            json.dumps(evidence, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return TaxAttestation(ok=ok, code=code, verified_at=verified_at, evidence_hash=evidence_hash)


class AttestationBuilder:
    """把多条见证凭证聚合成链上可提交的凭证（多签 ≥ 2/3 语义在链上校验）。"""

    def __init__(self, chain) -> None:
        self.chain = chain

    def submit_tax_attestation(self, fingerprint: str, attestation: TaxAttestation, attester: str) -> None:
        if not attestation.ok:
            raise ValueError(f"税务验真未通过（{attestation.code}），拒绝上链")
        # 生产环境：见证人用私钥对 evidence_hash 签名后调用 AttestationManager.recordAttestation
        self.chain.add_attestation(fingerprint, "TAX")
        self.chain.attestation_records.append(
            (fingerprint, "TAX", attester, attestation.evidence_hash, attestation.verified_at)
        )

    def submit_trade_attestation(self, fingerprint: str, attester: str) -> None:
        # 贸易背景真实性（发货单/签收单/对账单佐证），由 ≥2 家见证人背书
        self.chain.add_attestation(fingerprint, "TRADE")
        self.chain.attestation_records.append((fingerprint, "TRADE", attester, "0x" + "0" * 64, ""))