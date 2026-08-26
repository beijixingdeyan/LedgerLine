// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import { IAttestationManager } from "./interfaces/IAttestationManager.sol";

/// @title InvoiceRegistry（链单登记簿）
/// @notice 应收账款/发票的全局唯一性登记与状态机。跨所有接入机构共享同一账本，
///         合约级强制不变量：同一发票指纹至多融资一次（financingNonces <= 1）。
///         这是"防一票多融"的最终防线——不是事后审计，而是事前不可能。
contract InvoiceRegistry {
    /* ============ 状态 ============ */

    enum InvoiceStatus {
        None,          // 未登记
        Open,          // 已提交承诺，待税务验真
        Authenticated, // 税务验真通过
        Verified,      // 贸易背景验证通过，可融资
        Financed,      // 已融资（锁定唯一融资人）
        Repaid,        // 已还款
        Defaulted,     // 违约
        Closed         // 归档
    }

    struct Invoice {
        bytes32 fingerprint;    // 规范化发票指纹 sha256(税号,发票号,金额,日期,盐)
        bytes32 taxIdHash;      // 开票方税号哈希（明文不出链）
        address custodian;      // 资产托管方（持牌机构）
        InvoiceStatus status;
        address financier;      // 唯一融资人（Financed 后不可变）
        address createdBy;
        uint256 registeredAt;
        uint256 financedAt;
        uint256 closedAt;
        uint256 repayVersion;   // 还款/归档版本号（防重放）
    }

    address public admin;
    address public attestationManager;

    mapping(bytes32 => Invoice) public invoices;
    /// 指纹 -> 融资次数。核心不变量：任何时刻该值 <= 1。
    mapping(bytes32 => uint256) public financingNonces;
    /// 指纹 -> 最近一次状态变更序号
    mapping(bytes32 => uint256) public stateVersion;

    bytes32 public constant ROLE_FINANCE_OPERATOR = keccak256("ROLE_FINANCE_OPERATOR");
    bytes32 public constant ROLE_SETTLEMENT_OPERATOR = keccak256("ROLE_SETTLEMENT_OPERATOR");
    bytes32 public constant ROLE_ARBITRATOR = keccak256("ROLE_ARBITRATOR");

    mapping(bytes32 => mapping(address => bool)) public roles;

    event InvoiceRegistered(bytes32 indexed fingerprint, address indexed custodian, uint256 at);
    event InvoiceAuthenticated(bytes32 indexed fingerprint, address indexed attester, uint256 at);
    event InvoiceVerified(bytes32 indexed fingerprint, uint256 at);
    event Financed(bytes32 indexed fingerprint, address indexed financier, uint256 at);
    event Repaid(bytes32 indexed fingerprint, uint256 version, uint256 at);
    event Defaulted(bytes32 indexed fingerprint, address indexed arbitrator, uint256 at);
    event Closed(bytes32 indexed fingerprint, uint256 at);

    modifier onlyAdmin() {
        require(msg.sender == admin, "IR: not admin");
        _;
    }

    modifier onlyRole(bytes32 role) {
        require(roles[role][msg.sender], "IR: role required");
        _;
    }

    constructor(address attestationManager_, address admin_) {
        attestationManager = attestationManager_;
        admin = admin_;
        roles[ROLE_FINANCE_OPERATOR][admin_] = true;
        roles[ROLE_SETTLEMENT_OPERATOR][admin_] = true;
        roles[ROLE_ARBITRATOR][admin_] = true;
    }

    /* ============ 管理 ============ */

    function setRole(bytes32 role, address who, bool enabled) external onlyAdmin {
        roles[role][who] = enabled;
    }

    function setAttestationManager(address m) external onlyAdmin {
        attestationManager = m;
    }

    /* ============ 状态机 ============ */

    /// 1) 登记：提交发票指纹承诺（任何人可提交，但后续推进需要见证人凭证）
    function registerInvoice(bytes32 fingerprint, bytes32 taxIdHash, address custodian) external {
        require(fingerprint != bytes32(0), "IR: empty fingerprint");
        require(custodian != address(0), "IR: zero custodian");
        Invoice storage inv = invoices[fingerprint];
        require(inv.status == InvoiceStatus.None, "IR: already registered");
        inv.fingerprint = fingerprint;
        inv.taxIdHash = taxIdHash;
        inv.custodian = custodian;
        inv.status = InvoiceStatus.Open;
        inv.createdBy = msg.sender;
        inv.registeredAt = block.timestamp;
        stateVersion[fingerprint] = 1;
        emit InvoiceRegistered(fingerprint, custodian, block.timestamp);
    }

    /// 2) 税务验真：需见证人对 TAX_AUTHENTICITY 的多签凭证
    function authenticateInvoice(bytes32 fingerprint) external {
        _requireEnoughAttestations(fingerprint, IAttestationManager.AttestationKind.TAX_AUTHENTICITY);
        Invoice storage inv = invoices[fingerprint];
        require(inv.status == InvoiceStatus.Open, "IR: not open");
        inv.status = InvoiceStatus.Authenticated;
        stateVersion[fingerprint]++;
        emit InvoiceAuthenticated(fingerprint, msg.sender, block.timestamp);
    }

    /// 3) 验证（贸易背景）：需 TRADE_BACKGROUND 多签（>= 2/3 见证人），进入可融资态
    function verifyInvoice(bytes32 fingerprint) external {
        _requireEnoughAttestations(fingerprint, IAttestationManager.AttestationKind.TRADE_BACKGROUND);
        Invoice storage inv = invoices[fingerprint];
        require(inv.status == InvoiceStatus.Authenticated, "IR: not authenticated");
        inv.status = InvoiceStatus.Verified;
        stateVersion[fingerprint]++;
        emit InvoiceVerified(fingerprint, block.timestamp);
    }

    /// 4) 融资：核心唯一性拦截点。
    ///    无论哪家机构、哪个通道调用，只要该指纹已被融过资即 revert。
    function finance(bytes32 fingerprint, address financier) external onlyRole(ROLE_FINANCE_OPERATOR) {
        require(financier != address(0), "IR: zero financier");
        Invoice storage inv = invoices[fingerprint];
        require(financingNonces[fingerprint] < 1, "IR: ALREADY_FINANCED"); // 防一票多融的硬约束（优先于状态检查，语义更清晰）
        require(inv.status == InvoiceStatus.Verified, "IR: not verified");
        inv.status = InvoiceStatus.Financed;
        inv.financier = financier;
        inv.financedAt = block.timestamp;
        financingNonces[fingerprint] = 1;
        stateVersion[fingerprint]++;
        emit Financed(fingerprint, financier, block.timestamp);
    }

    /// 5) 还款确认（结算运营方/见证人触达买方回款后调用）
    function confirmRepaid(bytes32 fingerprint, bytes32 repayEvidenceHash) external onlyRole(ROLE_SETTLEMENT_OPERATOR) {
        require(repayEvidenceHash != bytes32(0), "IR: empty evidence");
        Invoice storage inv = invoices[fingerprint];
        require(inv.status == InvoiceStatus.Financed, "IR: not financed");
        inv.status = InvoiceStatus.Repaid;
        inv.repayVersion++;
        stateVersion[fingerprint]++;
        emit Repaid(fingerprint, inv.repayVersion, block.timestamp);
    }

    /// 6) 违约（仲裁角色裁决）
    function markDefaulted(bytes32 fingerprint) external onlyRole(ROLE_ARBITRATOR) {
        Invoice storage inv = invoices[fingerprint];
        require(
            inv.status == InvoiceStatus.Verified || inv.status == InvoiceStatus.Financed,
            "IR: invalid state"
        );
        inv.status = InvoiceStatus.Defaulted;
        stateVersion[fingerprint]++;
        emit Defaulted(fingerprint, msg.sender, block.timestamp);
    }

    /// 7) 归档（终态清理，仅管理员）
    function archive(bytes32 fingerprint) external onlyAdmin {
        Invoice storage inv = invoices[fingerprint];
        require(
            inv.status == InvoiceStatus.Repaid || inv.status == InvoiceStatus.Defaulted,
            "IR: not terminal"
        );
        inv.status = InvoiceStatus.Closed;
        inv.closedAt = block.timestamp;
        stateVersion[fingerprint]++;
        emit Closed(fingerprint, block.timestamp);
    }

    /* ============ 查询 ============ */

    function statusOf(bytes32 fingerprint) external view returns (InvoiceStatus) {
        return invoices[fingerprint].status;
    }

    function isFinanced(bytes32 fingerprint) external view returns (bool) {
        return invoices[fingerprint].status == InvoiceStatus.Financed;
    }

    function financingNonceOf(bytes32 fingerprint) external view returns (uint256) {
        return financingNonces[fingerprint];
    }

    /* ============ 内部 ============ */

    function _requireEnoughAttestations(bytes32 fingerprint, IAttestationManager.AttestationKind kind)
        internal view
    {
        (bool valid, uint256 signatures, uint256 required) = IAttestationManager(attestationManager)
            .hasValidAttestation(fingerprint, kind);
        require(valid, "IR: attestation insufficient");
        require(signatures >= required, "IR: quorum not reached");
    }
}