"""链抽象层：ChainClient 接口 + 内存链参考实现。

生产环境请将 InMemoryChain 替换为真实 RPC 客户端（web3 / ethers）；
本实现以零依赖的方式在内存中复现 InvoiceRegistry 的状态机与唯一性不变量，
使 scripts/demo.py 无需任何工具链即可完整演示业务闭环与"防一票多融"。
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


class ChainError(RuntimeError):
    """链上交易被 revert（对应 Solidity require 失败）。"""


@dataclass
class Receipt:
    method: str
    fingerprint: str
    ok: bool
    revert_reason: str = ""
    events: List[str] = field(default_factory=list)


class ChainClient(ABC):
    """业务层所依赖的最小链接口。"""

    @abstractmethod
    def submit(self, method: str, sender: str = "", **kwargs) -> Receipt:
        ...

    @abstractmethod
    def query(self, method: str, fingerprint: str, **kwargs) -> Any:
        ...


class InMemoryChain(ChainClient):
    """复现 contracts/InvoiceRegistry.sol 核心逻辑的内存实现（仅演示用）。"""

    STATUSES = [
        "None", "Open", "Authenticated", "Verified",
        "Financed", "Repaid", "Defaulted", "Closed",
    ]

    def __init__(self) -> None:
        self.invoices: Dict[str, Dict[str, Any]] = {}
        self.financing_nonces: Dict[str, int] = {}
        self.attestations: Dict[str, List[str]] = {}  # fingerprint -> ["TAX", "TRADE", ...]
        self.roles: Dict[str, set] = {"finance_operator": set(), "settlement_operator": set(), "arbitrator": set()}
        self.events: List[str] = []
        # 见证凭证流水：(fingerprint, kind, attester, evidence_hash, verified_at)
        self.attestation_records: List[tuple] = []

    # ---------- 管理 ----------
    def grant_role(self, role: str, who: str) -> None:
        self.roles[role].add(who)

    # ---------- 链接口 ----------
    def submit(self, method: str, sender: str = "", **kwargs) -> Receipt:
        events: List[str] = []
        try:
            if method == "registerInvoice":
                events = self._register(**kwargs)
            elif method == "authenticateInvoice":
                events = self._authenticate(**kwargs)
            elif method == "verifyInvoice":
                events = self._verify(**kwargs)
            elif method == "finance":
                self._require_role("finance_operator", sender)
                events = self._finance(**kwargs)
            elif method == "confirmRepaid":
                self._require_role("settlement_operator", sender)
                events = self._confirm_repaid(**kwargs)
            elif method == "markDefaulted":
                self._require_role("arbitrator", sender)
                events = self._mark_defaulted(**kwargs)
            elif method == "archive":
                events = self._archive(**kwargs)
            else:
                raise ChainError("unknown method: " + method)
        except ChainError as exc:
            return Receipt(method=method, fingerprint=kwargs.get("fingerprint", ""), ok=False, revert_reason=str(exc))
        self.events.extend(events)
        return Receipt(method=method, fingerprint=kwargs.get("fingerprint", ""), ok=True, events=events)

    def query(self, method: str, fingerprint: str, **kwargs) -> Any:
        inv = self.invoices.get(fingerprint)
        if method == "statusOf":
            return self.STATUSES[inv["status"]] if inv else "None"
        if method == "financingNonceOf":
            return self.financing_nonces[fingerprint] if fingerprint in self.financing_nonces else 0
        if method == "invoice":
            return inv
        raise ChainError("unknown query: " + method)

    # ---------- 状态机 ----------
    def _register(self, fingerprint: str, custodian: str, **_) -> List[str]:
        if fingerprint in self.invoices:
            raise ChainError("IR: already registered")
        self.invoices[fingerprint] = {
            "status": 1,  # Open
            "custodian": custodian,
            "financier": None,
        }
        return [f"InvoiceRegistered({fingerprint})"]

    def _authenticate(self, fingerprint: str, **_) -> List[str]:
        inv = self._get(fingerprint)
        if inv["status"] != 1:
            raise ChainError("IR: not open")
        self._require_attestation(fingerprint, "TAX")
        inv["status"] = 2  # Authenticated
        return [f"InvoiceAuthenticated({fingerprint})"]

    def _verify(self, fingerprint: str, **_) -> List[str]:
        inv = self._get(fingerprint)
        if inv["status"] != 2:
            raise ChainError("IR: not authenticated")
        self._require_attestation(fingerprint, "TRADE", quorum=2)
        inv["status"] = 3  # Verified
        return [f"InvoiceVerified({fingerprint})"]

    def _finance(self, fingerprint: str, financier: str, **_) -> List[str]:
        inv = self._get(fingerprint)
        if self.financing_nonces.get(fingerprint, 0) >= 1:
            raise ChainError("IR: ALREADY_FINANCED")  # 防一票多融的硬约束（优先于状态检查）
        if inv["status"] != 3:
            raise ChainError("IR: not verified")
        inv["status"] = 4  # Financed
        inv["financier"] = financier
        self.financing_nonces[fingerprint] = 1
        return [f"Financed({fingerprint}, financier={financier})"]

    def _confirm_repaid(self, fingerprint: str, **_) -> List[str]:
        inv = self._get(fingerprint)
        if inv["status"] != 4:
            raise ChainError("IR: not financed")
        inv["status"] = 5  # Repaid
        return [f"Repaid({fingerprint})"]

    def _mark_defaulted(self, fingerprint: str, **_) -> List[str]:
        inv = self._get(fingerprint)
        if inv["status"] not in (3, 4):
            raise ChainError("IR: invalid state")
        inv["status"] = 6  # Defaulted
        return [f"Defaulted({fingerprint})"]

    def _archive(self, fingerprint: str, **_) -> List[str]:
        inv = self._get(fingerprint)
        if inv["status"] not in (5, 6):
            raise ChainError("IR: not terminal")
        inv["status"] = 7  # Closed
        return [f"Closed({fingerprint})"]

    # ---------- 见证 ----------
    def add_attestation(self, fingerprint: str, kind: str) -> None:
        self.attestations.setdefault(fingerprint, []).append(kind)

    def _require_attestation(self, fingerprint: str, kind: str, quorum: int = 1) -> None:
        if self.attestations.get(fingerprint, []).count(kind) < quorum:
            raise ChainError(f"IR: attestation insufficient ({kind})")

    # ---------- 内部 ----------
    def _get(self, fingerprint: str) -> Dict[str, Any]:
        inv = self.invoices.get(fingerprint)
        if inv is None:
            raise ChainError("IR: not registered")
        return inv

    def _require_role(self, role: str, who: str) -> None:
        if who not in self.roles.get(role, set()):
            raise ChainError(f"IR: role required ({role})")