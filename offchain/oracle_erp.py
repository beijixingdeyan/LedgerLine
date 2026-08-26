"""ERP 连接器：从企业 ERP / 数电票系统的导出数据中抽取并规范化发票，
生成与链上登记一致的可复现指纹（模块 B 的第一环）。

规范化约定（与链上承诺一致）：
    fingerprint = sha256( canonical_json({ tax_id, invoice_no, amount, issue_date, salt }) )
其中 canonical_json 使用固定 key 排序，保证同票同指纹、不同系统同结果。
"""
from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, asdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, Mapping, Optional


@dataclass
class InvoicePayload:
    tax_id: str          # 开票方统一社会信用代码（18 位，含数字与字母）
    invoice_no: str      # 发票号码
    amount: Decimal      # 含税金额（元）
    issue_date: str      # 开具日期 ISO 格式 YYYY-MM-DD
    buyer: str           # 购货方名称（脱敏存储）
    salt: str = ""       # 防重放/防预判盐（由平台生成）

    def canonical_json(self) -> str:
        """固定 key 顺序 + 无冗余空格，保证指纹可复现。"""
        return json.dumps(
            {
                "tax_id": self.tax_id,
                "invoice_no": self.invoice_no,
                "amount": str(self.amount),
                "issue_date": self.issue_date,
                "buyer": self.buyer,
                "salt": self.salt,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    def fingerprint(self) -> str:
        return hashlib.sha256(self.canonical_json().encode("utf-8")).hexdigest()

    def as_dict(self) -> Dict[str, Any]:
        return asdict(self)


class InvoiceValidationError(ValueError):
    pass


TAX_ID_LENGTH = 18


def _validate(p: InvoicePayload) -> None:
    if len(p.tax_id) != TAX_ID_LENGTH:
        raise InvoiceValidationError(f"税号长度必须为 {TAX_ID_LENGTH} 位（实际 {len(p.tax_id)}）")
    if not p.tax_id.isalnum():
        raise InvoiceValidationError("税号含非法字符")
    if not p.invoice_no or len(p.invoice_no) > 20:
        raise InvoiceValidationError("发票号码格式异常")
    if p.amount <= 0:
        raise InvoiceValidationError("金额必须大于 0")
    try:
        datetime.strptime(p.issue_date, "%Y-%m-%d")
    except ValueError as exc:
        raise InvoiceValidationError("开具日期格式非法（需 YYYY-MM-DD）") from exc


class ErpConnector:
    """从 ERP 导出数据构造规范化的 InvoicePayload。"""

    def __init__(self, salt_provider: Optional[Any] = None) -> None:
        # 生产环境由安全随机源提供盐；demo 可用固定盐保证可复现
        self._salt_provider = salt_provider or (lambda: os.urandom(8).hex())

    def from_mapping(self, raw: Mapping[str, Any]) -> InvoicePayload:
        p = InvoicePayload(
            tax_id=str(raw["tax_id"]).strip().upper(),
            invoice_no=str(raw["invoice_no"]).strip(),
            amount=Decimal(str(raw["amount"])).quantize(Decimal("0.01")),
            issue_date=str(raw["issue_date"]).strip(),
            buyer=str(raw.get("buyer", "")).strip(),
            salt=str(raw.get("salt") or self._salt_provider()),
        )
        _validate(p)
        return p

    def from_json_file(self, path: str) -> InvoicePayload:
        with open(path, "r", encoding="utf-8") as fh:
            raw = json.load(fh)
        return self.from_mapping(raw)

    def from_csv_row(self, row: Dict[str, str]) -> InvoicePayload:
        """兼容 ERP 导出的 CSV（表头为 tax_id,invoice_no,amount,issue_date,buyer）。"""
        cleaned = {
            "tax_id": str(row.get("tax_id", "")).strip(),
            "invoice_no": str(row.get("invoice_no", "")).strip(),
            "amount": str(row.get("amount", "0")).strip(),
            "issue_date": str(row.get("issue_date", "")).strip(),
            "buyer": str(row.get("buyer", "")).strip(),
        }
        return self.from_mapping(cleaned)


def amount_to_locked_units(amount: Decimal, decimals: int = 6) -> int:
    """金额 -> 链上最小单位（演示稳定币 6 位小数口径）。"""
    return int(amount * Decimal(10) ** decimals)


def units_to_amount(units: int, decimals: int = 6) -> Decimal:
    """链上最小单位 -> 金额。"""
    return (Decimal(units) / Decimal(10) ** decimals).quantize(Decimal("0.01"))