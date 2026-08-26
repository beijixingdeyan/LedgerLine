"""风控引擎（模块 B）：在发票上链前后输出风险分，拦截异常融资请求。

检查项（演示范围）：
  1. 指纹已在历史融资记录中出现 —— 重复融资意图，直接拒绝（100 分）；
  2. 同一卖方周开票笔数超过阈值（开票速度异常）；
  3. 单笔金额超过该卖方历史 P95 显著水平；
  4. 买卖方关联/自融信号（脱敏名称碰撞近似判断）；
  5. 发票号连号重复风险。

生产环境：接入企业图谱、司法/税务处罚数据、设备指纹与代理检测。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from offchain.oracle_erp import InvoicePayload

APPROVE_THRESHOLD = 60  # <= 60 自动入池；> 60 转人工复核；100 直接拒绝


@dataclass
class RiskResult:
    score: int
    decision: str  # APPROVE / REVIEW / REJECT
    reasons: List[str] = field(default_factory=list)

    def __str__(self) -> str:
        return f"[{self.decision}] score={self.score} reasons={self.reasons}"


class RiskEngine:
    """history: fingerprint -> {seller, amount, invoice_no, buyer_name, financed, weekly}"""

    def __init__(self, history: Optional[Dict[str, Dict]] = None) -> None:
        self.history: Dict[str, Dict] = history or {}

    def record(
        self,
        fingerprint: str,
        seller: str,
        amount: float,
        invoice_no: str,
        buyer_name: str = "",
        financed: bool = False,
    ) -> None:
        self.history[fingerprint] = {
            "seller": seller,
            "amount": amount,
            "invoice_no": invoice_no,
            "buyer_name": buyer_name,
            "financed": financed,
        }

    def _seller_records(self, tax_id: str) -> List[Dict]:
        return [r for r in self.history.values() if r["seller"] == tax_id]

    def score(self, payload: InvoicePayload) -> RiskResult:
        reasons: List[str] = []
        score = 0
        fp = payload.fingerprint()
        amount = float(payload.amount)

        # 1) 唯一性红线：历史中已被融资 -> 拒绝（与链上不变量一致，双保险）
        past = self.history.get(fp)
        if past and past.get("financed"):
            return RiskResult(100, "REJECT", ["指纹已存在融资记录（重复融资意图）"])

        seller_recs = self._seller_records(payload.tax_id)

        # 2) 开票速度异常（按周口径近似）
        weekly = len(seller_recs) + 1
        if weekly > 20:
            score += 30
            reasons.append(f"卖方周开票笔数异常（{weekly}）")

        # 3) 金额显著高于历史水平
        if seller_recs:
            amounts = sorted(r["amount"] for r in seller_recs)
            p95 = amounts[min(len(amounts) - 1, int(len(amounts) * 0.95))]
            if amount > p95 * 3:
                score += 20
                reasons.append(f"单笔金额远超历史 P95（{amount:,.0f} 元）")

        # 4) 自融信号：买卖方名称碰撞
        if payload.buyer and payload.buyer.lower() == "self":
            score += 25
            reasons.append("买卖方为同一主体（自融信号）")
        elif payload.buyer and any(r["buyer_name"].lower() == payload.buyer.lower() for r in seller_recs):
            score += 10
            reasons.append("买卖方高度关联")

        # 5) 连号风险（发票号为数字时检查重复）
        if payload.invoice_no.isdigit():
            seen = {r["invoice_no"] for r in seller_recs}
            if payload.invoice_no in seen:
                score += 15
                reasons.append("发票号码与历史重复")

        if score >= 100:
            decision = "REJECT"
        elif score > APPROVE_THRESHOLD:
            decision = "REVIEW"
        else:
            decision = "APPROVE"
        return RiskResult(score, decision, reasons)