# LedgerLine 链单网络

> 供应链金融的"结算 + 唯一性"基础设施：让银行在一小时内验证一张发票的**真伪与唯一性**，让中小企业凭一张数电发票在 24 小时内拿到融资——用户全程不需要知道区块链存在。

**核心卖点一句话**：传统模式用"更多的材料、更久的时间、更高的利率"购买信任；LedgerLine 用"跨机构的共享账本 + 密码学唯一性 + 持牌见证人"把信任成本降低约九成。

- 无原生代币：收入全部来自服务费与验证费，与任何代币价格无关
- 防一票多融：同一张发票**在合约层只能被融资一次**，跨所有接入机构生效
- 零加密知识可用：银行 API 对接、中小企业上传发票即可，无钱包、无私钥、无 Gas

---

## 这是什么仓库

本仓库是 **LedgerLine 项目的完整设计交付物**，包含：

| 目录 | 内容 | 模块对应 |
| --- | --- | --- |
| [`docs/whitepaper.md`](docs/whitepaper.md) | 最终设计书（第一性原理五问、系统架构、经济模型、合规、路线图、风险、差异化） | — |
| [`contracts/`](contracts/) | 链上核心逻辑（Solidity，零第三方依赖） | 模块 A |
| [`offchain/`](offchain/) | 链下协调器 / 预言机 / 风控（Python 标准库实现） | 模块 B |
| [`gateway/`](gateway/) | 用户接入层：REST API 网关 + 业务 SDK | 模块 C |
| [`scripts/demo.py`](scripts/demo.py) | 端到端演示脚本（含防一票多融、风控拦截、REST 冒烟测试） | — |

## 架构总览

```
中小企业/银行门户
      │ REST（无钱包、无私钥、无 Gas）
      ▼
┌─────────────┐     ┌──────────────────────────────────────────┐
│ gateway/    │ ──► │ offchain/（协调器·ERP连接器·税务验真·风控） │
│ API + SDK   │     └───────────────┬──────────────────────────┘
└─────────────┘                     │ 承诺/证明/状态（链上）
                                    ▼
┌─────────────────────────────────────────────────────────────┐
│ contracts/（公共 EVM L2 上：InvoiceRegistry + Attestation    │
│ Manager + FinanceLock + Settlement；zk 隐藏明文商业数据）     │
│ 状态机：Open→Authenticated→Verified→Financed→Repaid/Defaulted  │
│ 唯一性不变量：financingNonces[fingerprint] <= 1（防一票多融） │
└─────────────────────────────────────────────────────────────┘
```

## 快速开始（零安装）

仓库代码仅依赖 **Python 3.9+ 标准库**（无 pip 依赖、无 Node 依赖、Solidity 为源码）。

```bash
# 1) 端到端演示：完整业务闭环 + 防一票多融 + 风控 + REST 冒烟
python scripts/demo.py

# 2) 启动 REST 网关（默认 127.0.0.1:8787，开发态 API Key: dev-key）
python -m gateway.api_server
```

演示输出示例（节选）：

```
[场景三] B 银行尝试对同一发票再次融资（防一票多融核心演示）
  结果: ok=False 原因='IR: ALREADY_FINANCED'
  ✔ 链上不变量：同一指纹至多融资一次，第二笔尝试在合约层 revert
```

## 关键设计（详见白皮书）

1. **链上必要性**：作弊方是融资的中小企业（一票多融）与仓储环节（重复质押）；共享账本 + 合约硬约束使重复融资从"事后审计"变为"事前不可能"。
2. **价值捕获**：银行/保理商为"链上验证调用"付费（8–15 元/笔 + SaaS），中小企业为"24 小时到账的融资服务"付费（0.2–0.5%/笔）；无代币、无"升值叙事"。
3. **监管兼容**：双层实体（持牌保理公司 + 科技公司）；KYC/AML 由持牌机构完成并作为见证人上链；链上只存承诺与状态（个保法/GDPR 数据最小化）；应收账款不构成证券。
4. **冷启动**：唯一性验证"单边价值"成立——单一银行接入即可付费；先免费 50 家中小企业、嵌入银行信贷流程、再引入第二家银行引爆跨行互认。
5. **非加密用户**：中小企业上传发票、银行 API 对接；密钥托管在持牌机构；桥接者是银行客户经理（新方案让他们业务更多、不良更低）。

## 代码地图（模块 A/B/C）

| 文件 | 职责 |
| --- | --- |
| `contracts/InvoiceRegistry.sol` | 状态机 + 唯一性不变量（防一票多融核心） |
| `contracts/AttestationManager.sol` | 持牌见证人准入、多签凭证、保险基金 |
| `contracts/FinanceLock.sol` | 融资锁定与还款/违约结算托管 |
| `contracts/Settlement.sol` | 白名单稳定币结算闸门与审计 |
| `offchain/coordinator.py` | 上链流水线编排（风控→承诺→验真→验证→融资） |
| `offchain/oracle_erp.py` | ERP/数电票数据抽取与指纹规范化 |
| `offchain/tax_integrity.py` | 税务验真回执 → 见证凭证 |
| `offchain/risk_engine.py` | 反欺诈风控（重复/自融/连号/速度） |
| `gateway/api_server.py` | REST 网关（签名校验、隐私最小化日志） |
| `gateway/sdk.py` | 业务 SDK（in-process / HTTP 双模式） |

`offchain/chain_abstraction.py` 提供 `ChainClient` 接口与 `InMemoryChain` 参考实现，用于零依赖演示；生产环境替换为真实 RPC 客户端即可。

## 隐私与安全

- 本仓库**不含任何真实个人/机构私密信息**，示例数据均为虚构（化名、虚构税号）；
- `.gitignore` 已忽略：任务需求文件、`.env`、密钥、本地数据与构建产物；提交前请再自查 `git status --ignored`；
- 生产环境密钥必须走环境变量/密钥管理服务，禁止入库。

## 许可

[MIT](LICENSE) © 2025 LedgerLine Project Contributors