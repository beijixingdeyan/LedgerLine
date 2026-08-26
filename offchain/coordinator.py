"""链下协调器（模块 B 的核心编排）：把"ERP 抽取 -> 风控 -> 承诺上链 ->
见证人认证 -> 状态推进 -> 融资/还款"串成一条幂等、可重放、断点续跑的流水线。

生产环境对接消息队列 + 索引器；本实现同步执行并返回结构化结果，便于演示与单测。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List

from offchain.chain_abstraction import ChainClient, ChainError, Receipt
from offchain.oracle_erp import InvoicePayload
from offchain.risk_engine import RiskEngine, RiskResult
from offchain.tax_integrity import AttestationBuilder, TaxIntegrityClient

TAX_WITNESS = "witness-tax-service"     # 数电票服务方见证人
TRADE_WITNESSES = ["witness-bank-01", "witness-bank-02"]  # 两家持牌机构见证贸易背景


@dataclass
class PipelineResult:
    fingerprint: str
    status: str
    risk: RiskResult
    transcript: List[str] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        return {
            "fingerprint": self.fingerprint,
            "status": self.status,
            "risk": {"score": self.risk.score, "decision": self.risk.decision, "reasons": self.risk.reasons},
        }


class Coordinator:
    """状态机推进器。所有 observable 副作用集中在链上（chain.submit），
    保证"链上状态 = 业务事实"的重放一致性与审计可追溯。"""

    def __init__(
        self,
        chain: ChainClient,
        tax_client: TaxIntegrityClient,
        attestation_builder: AttestationBuilder,
        risk_engine: RiskEngine,
        platform_salt: str = "ledgerline-salt-v1",
    ) -> None:
        self.chain = chain
        self.tax_client = tax_client
        self.attestation_builder = attestation_builder
        self.risk_engine = risk_engine
        self.platform_salt = platform_salt  # 生产环境由安全随机源生成

    # ---------- 主流程 ----------

    def submit_invoice(self, payload: InvoicePayload, custodian: str) -> PipelineResult:
        """发票上链全流程：风控 -> 登记 -> 税务验真认证 -> 贸易背景验证。"""
        transcript: List[str] = []

        # 若无盐，注入平台盐（防止客户端预判指纹抢跑）
        payload.salt = payload.salt or self.platform_salt
        fp = payload.fingerprint()

        # 1) 风控前置：拦截明显异常
        risk = self.risk_engine.score(payload)
        transcript.append(f"风控评分={risk.score} 决策={risk.decision} 原因={risk.reasons}")
        if risk.decision == "REJECT":
            return PipelineResult(fp, "REJECTED", risk, transcript)

        # 2) 承诺上链
        receipt = self.chain.submit("registerInvoice", fingerprint=fp, custodian=custodian)
        assert receipt.ok, receipt.revert_reason

        # 3) 税务验真 + 见证认证
        tax = self.tax_client.verify(payload)
        if not tax.ok:
            return PipelineResult(fp, "TAX_REJECTED", risk, transcript + [f"税务验真失败：{tax.code}"])
        self.attestation_builder.submit_tax_attestation(fp, tax, TAX_WITNESS)
        receipt = self.chain.submit("authenticateInvoice", fingerprint=fp)
        assert receipt.ok, receipt.revert_reason
        transcript.append("税务验真通过（官方回执已见证）")

        # 4) 贸易背景多签验证（>= 2 见证人）
        for witness in TRADE_WITNESSES:
            self.attestation_builder.submit_trade_attestation(fp, witness)
        receipt = self.chain.submit("verifyInvoice", fingerprint=fp)
        assert receipt.ok, receipt.revert_reason
        transcript.append("贸易背景验证通过（两家见证人多签）")

        # 5) 记录风控历史
        self.risk_engine.record(fp, payload.tax_id, float(payload.amount), payload.invoice_no, payload.buyer)

        return PipelineResult(fp, self.chain.query("statusOf", fp), risk, transcript)

    # ---------- 融资/还款/违约 ----------

    def finance(self, fingerprint: str, financier: str, operator: str = "bank-op") -> Receipt:
        """发起融资（唯一性拦截在链上；失败返回 Receipt.ok=False 与原因）。"""
        receipt = self.chain.submit("finance", fingerprint=fingerprint, financier=financier, sender=operator)
        if receipt.ok:
            rec = self.risk_engine.history.setdefault(
                fingerprint, {"seller": "", "amount": 0.0, "invoice_no": "", "buyer_name": ""}
            )
            rec["financed"] = True  # 风控历史同步置为已融资（双保险）
        return receipt

    def repay(self, fingerprint: str, evidence_hash: str = "", operator: str = "settlement-op") -> Receipt:
        receipt = self.chain.submit(
            "confirmRepaid", fingerprint=fingerprint, evidence_hash=evidence_hash or "0x" + "0" * 64, sender=operator
        )
        return receipt

    def default(self, fingerprint: str, operator: str = "arbitrator") -> Receipt:
        return self.chain.submit("markDefaulted", fingerprint=fingerprint, sender=operator)

    def archive(self, fingerprint: str) -> Receipt:
        return self.chain.submit("archive", fingerprint=fingerprint)

    def status(self, fingerprint: str) -> str:
        return self.chain.query("statusOf", fingerprint)

    # ---------- 报表/审计 ----------

    def audit_report(self) -> Dict[str, Any]:
        return {
            "invoices": len(self.chain.invoices),
            "financed": sum(1 for v in self.chain.invoices.values() if v.get("status") == 4),
            "attestations": len(getattr(self.chain, "attestation_records", [])),
            "chain_events": list(getattr(self.chain, "events", [])),
        }

    # ---------- 导出 ----------

    def export_pending(self, path: str) -> None:
        """导出待融资清单（供银行侧批量拉取），仅含指纹与状态，无明文数据。"""
        rows = [
            {"fingerprint": fp, "status": self.chain.query("statusOf", fp)}
            for fp in self.chain.invoices
        ]
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(rows, fh, ensure_ascii=False, indent=2)