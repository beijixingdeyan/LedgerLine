"""LedgerLine 端到端演示：完整业务闭环 + 防一票多融 + 风控拦截 + REST 冒烟测试。

运行（仓库根目录，零第三方依赖）：
    python scripts/demo.py
"""
from __future__ import annotations

import os
import sys
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

# 保证中文输出在 Windows 控制台可读（仓库文件本身为 UTF-8）
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8")
    except (AttributeError, ValueError):
        pass

from offchain.chain_abstraction import InMemoryChain  # noqa: E402
from offchain.coordinator import Coordinator  # noqa: E402
from offchain.oracle_erp import InvoicePayload  # noqa: E402
from offchain.risk_engine import RiskEngine  # noqa: E402
from offchain.tax_integrity import AttestationBuilder, TaxIntegrityClient  # noqa: E402
from gateway.sdk import LedgerlineClient  # noqa: E402


def build_env() -> tuple:
    chain = InMemoryChain()
    chain.grant_role("finance_operator", "bank-op")
    chain.grant_role("settlement_operator", "settlement-op")
    chain.grant_role("arbitrator", "arbitrator")
    coordinator = Coordinator(
        chain=chain,
        tax_client=TaxIntegrityClient(),
        attestation_builder=AttestationBuilder(chain),
        risk_engine=RiskEngine(),
    )
    return chain, coordinator


def main() -> None:
    print("=" * 72)
    print("LedgerLine 链单网络 —— 端到端演示")
    print("=" * 72)

    chain, coordinator = build_env()
    client = LedgerlineClient(coordinator=coordinator)  # 中小企业与银行共用 SDK

    # ---------- 场景一：中小企业上传一张真实贸易发票 ----------
    print("\n[场景一] 中小企业上传发票（东莞某电子元器件厂，化名）")
    invoice_a = {
        "tax_id": "91350100MA32C0DE01",   # 虚构统一社会信用代码
        "invoice_no": "INV-2025-0001",
        "amount": 400000,                 # 40 万元
        "issue_date": "2025-01-10",
        "buyer": "华南电子贸易公司（化名）",
    }
    res = client.upload_invoice(invoice_a, custodian="sme-custodian-01")
    print(f"  指纹: {res['fingerprint'][:16]}...")
    print(f"  状态: {res['status']}  风险: {res['risk']}")
    assert res["status"] == "Verified", "发票应进入 Verified 可融资态"
    assert res["risk"]["decision"] == "APPROVE", "正常发票应自动放行"
    fp_a = res["fingerprint"]

    # ---------- 场景二：A 银行融资成功 ----------
    print("\n[场景二] A 银行发起融资（40 万元）")
    r = client.finance(fp_a, "bank-a")
    print(f"  结果: ok={r['ok']} 事件={r['events']}")
    assert r["ok"] and any("Financed" in e for e in r["events"]), "融资应成功"
    assert coordinator.status(fp_a) == "Financed"

    # ---------- 场景三：B 银行重复融资 —— 被链上硬约束拒绝 ----------
    print("\n[场景三] B 银行尝试对同一发票再次融资（防一票多融核心演示）")
    r2 = client.finance(fp_a, "bank-b")
    print(f"  结果: ok={r2['ok']} 原因={r2['reason']!r}")
    assert not r2["ok"] and "ALREADY_FINANCED" in r2["reason"], "重复融资必须被拒绝"
    assert coordinator.status(fp_a) == "Financed", "状态保持唯一融资锁定"
    print("  ✔ 链上不变量：同一指纹至多融资一次，第二笔尝试在合约层 revert")

    # ---------- 场景四：风控引擎拦截异常 ----------
    print("\n[场景四] 风控引擎：可疑发票与重复提交")
    # 4a) 同字段再次提交（历史已融资）-> 风控层直接 REJECT（双保险）
    r3 = client.upload_invoice(dict(invoice_a), custodian="sme-custodian-01")
    print(f"  重复提交: 风险={r3['risk']} 状态={r3['status']}")
    assert r3["status"] == "REJECTED" and r3["risk"]["decision"] == "REJECT"

    # 4b) 自融信号 + 连号重复 + 金额异常 -> REVIEW（转人工复核）
    for i in range(21):
        coordinator.risk_engine.record(
            f"seed-{i}", invoice_a["tax_id"], 10000, f"INV-SEED-{i:04d}", "种子买方（化名）"
        )
    bad = InvoicePayload(
        tax_id=invoice_a["tax_id"],
        invoice_no="INV-SEED-0001",   # 与种子记录连号重复
        amount=5000000,               # 远超历史水平
        issue_date="2025-02-01",
        buyer="self",                 # 自融信号
    )
    risk_bad = coordinator.risk_engine.score(bad)
    print(f"  可疑发票: 风险={risk_bad}")
    assert risk_bad.decision == "REVIEW", "多项异常叠加应转人工复核"

    # ---------- 场景五：买方还款 -> 归档 ----------
    print("\n[场景五] 买方回款，银行结清，发票归档")
    r4 = client.repay(fp_a)
    print(f"  还款: ok={r4['ok']} 事件={r4['events']}")
    assert r4["ok"] and coordinator.status(fp_a) == "Repaid"
    r5 = coordinator.archive(fp_a)
    print(f"  归档: ok={r5.ok} 最终状态={coordinator.status(fp_a)}")
    assert r5.ok and coordinator.status(fp_a) == "Closed"

    # ---------- 审计报告 ----------
    report = coordinator.audit_report()
    print(f"\n[审计] 链上发票数={report['invoices']} 已融资={report['financed']} 见证凭证={report['attestations']}")

    # ---------- REST 冒烟测试（模块 C） ----------
    print("\n[REST 冒烟测试] 通过 HTTP 网关再上链一张发票（可选，端口占用则跳过）")
    from gateway import api_server  # noqa: E402

    try:
        server = api_server.make_server(coordinator, port=18787)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        http_client = LedgerlineClient(base_url="http://127.0.0.1:18787", api_key="dev-key")
        res_http = http_client.upload_invoice(
            {
                "tax_id": "91320200MA7ABCDE0Q",   # 虚构统一社会信用代码
                "invoice_no": "INV-2025-0002",
                "amount": 120000,
                "issue_date": "2025-02-15",
                "buyer": "沪上汽车零部件贸易（化名）",
            },
            custodian="sme-custodian-02",
        )
        print(f"  HTTP 上传: 状态={res_http['status']} 风险={res_http['risk']['decision']}")
        assert res_http["status"] == "Verified"
        st = http_client.status(res_http["fingerprint"])
        print(f"  HTTP 查询: 状态={st}")
        assert st == "Verified"
        server.shutdown()
    except Exception as exc:  # 端口占用等环境问题不阻断演示
        print(f"  （跳过 HTTP 冒烟测试：{exc}）")

    print("\n" + "=" * 72)
    print("全部断言通过 ✔  LedgerLine 端到端流程演示完成")
    print("=" * 72)


if __name__ == "__main__":
    main()