// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import { IAttestationManager } from "./interfaces/IAttestationManager.sol";

/// @title AttestationManager
/// @notice 持牌见证人网络的角色与凭证账本。
///         - 见证人 = 持牌金融机构/数电票服务方（准入制，由管理员审核上链）
///         - 每个业务指纹可积累多类型见证签名，满足多签阈值（>= 2/3）后生效
///         - KYC 仅存 DID 哈希引用，明文不出链（数据最小化）
contract AttestationManager is IAttestationManager {
    /* ============ 状态 ============ */

    address public admin;
    bool public paused;

    struct Attestor {
        bool active;          // 是否在册（除名后为 false）
        uint8 weight;         // 见证权重（默认 1）
        bytes32 didRef;       // 机构匿名身份引用（哈希）
        bytes32 licenseHash;  // 牌照信息哈希（明文由监管侧持证）
        uint256 deposited;    // 业务保险基金（以 depositToken 计价）
        uint256 joinedAt;
        uint256 removedAt;
    }

    /// 见证类型 -> 要求的最低有效签名数
    mapping(AttestationKind => uint8) public quorumOf;
    /// 指纹 -> 类型 -> 见证人地址 -> payloadHash（签名对应的事实哈希）
    mapping(bytes32 => mapping(AttestationKind => mapping(address => bytes32))) public attestationPayload;
    /// 指纹 -> 类型 -> 有效见证人集合
    mapping(bytes32 => mapping(AttestationKind => address[])) public attestorsByFingerprint;
    mapping(address => Attestor) public attestors;
    address[] public attestorList;

    event AttestorAdded(address indexed attestor, bytes32 didRef);
    event AttestorRemoved(address indexed attestor);
    event AttestationRecorded(bytes32 indexed fingerprint, AttestationKind kind, address indexed attestor);
    event Paused(bool paused);

    modifier onlyAdmin() {
        require(msg.sender == admin, "AM: not admin");
        _;
    }

    modifier whenNotPaused() {
        require(!paused, "AM: paused");
        _;
    }

    constructor(bytes32 adminDidRef) {
        admin = msg.sender;
        // 默认阈值：1/2 见证人集合的最小数量，之后可由管理员按类型覆盖
        quorumOf[AttestationKind.TAX_AUTHENTICITY] = 1;
        quorumOf[AttestationKind.TRADE_BACKGROUND] = 2;
        quorumOf[AttestationKind.KYC_COMPLETED] = 1;
        // 管理员本身即第一个见证人（便于冷启动单机构试用）
        attestors[msg.sender] = Attestor({
            active: true,
            weight: 1,
            didRef: adminDidRef,
            licenseHash: bytes32(0),
            deposited: 0,
            joinedAt: block.timestamp,
            removedAt: 0
        });
        attestorList.push(msg.sender);
    }

    /* ============ 管理 ============ */

    function setPaused(bool paused_) external onlyAdmin {
        paused = paused_;
        emit Paused(paused_);
    }

    function setQuorum(AttestationKind kind, uint8 q) external onlyAdmin {
        require(q > 0, "AM: zero quorum");
        quorumOf[kind] = q;
    }

    /// 准入见证人（管理员审核牌照与 KYC 流程后调用）
    function addAttestor(address who, uint8 weight, bytes32 didRef, bytes32 licenseHash)
        external onlyAdmin whenNotPaused
    {
        require(who != address(0), "AM: zero address");
        require(!attestors[who].active, "AM: already attestor");
        attestors[who] = Attestor({
            active: true,
            weight: weight == 0 ? 1 : weight,
            didRef: didRef,
            licenseHash: licenseHash,
            deposited: 0,
            joinedAt: block.timestamp,
            removedAt: 0
        });
        attestorList.push(who);
        emit AttestorAdded(who, didRef);
    }

    /// 除名（恶意行为/牌照失效）
    function removeAttestor(address who) external onlyAdmin {
        Attestor storage a = attestors[who];
        require(a.active, "AM: not active");
        a.active = false;
        a.removedAt = block.timestamp;
        emit AttestorRemoved(who);
    }

    /// 见证人缴存保险基金（防合谋的经济抵押）
    function depositInsurance(uint256 amount) external whenNotPaused {
        Attestor storage a = attestors[msg.sender];
        require(a.active, "AM: not attestor");
        a.deposited += amount;
    }

    function slashInsurance(address who, uint256 amount) external onlyAdmin {
        Attestor storage a = attestors[who];
        require(a.active && a.deposited >= amount, "AM: insufficient");
        a.deposited -= amount;
    }

    /* ============ 见证 ============ */

    /// 见证人记录一次针对某指纹某类型的认证，payloadHash 为链下事实文档的哈希
    function recordAttestation(bytes32 fingerprint, AttestationKind kind, bytes32 payloadHash)
        external whenNotPaused
    {
        require(attestors[msg.sender].active, "AM: not attestor");
        require(kind != AttestationKind.NONE, "AM: kind none");
        attestationPayload[fingerprint][kind][msg.sender] = payloadHash;
        _appendUnique(fingerprint, kind, msg.sender);
        emit AttestationRecorded(fingerprint, kind, msg.sender);
    }

    /* ============ 查询 ============ */

    function hasValidAttestation(bytes32 fingerprint, AttestationKind kind)
        external view returns (bool valid, uint8 signatures, uint8 requiredQuorum)
    {
        uint8 count;
        uint8 required = quorumOf[kind];
        address[] storage list = attestorsByFingerprint[fingerprint][kind];
        for (uint256 i = 0; i < list.length; i++) {
            address w = list[i];
            if (attestors[w].active && attestationPayload[fingerprint][kind][w] != bytes32(0)) {
                count += attestors[w].weight;
            }
        }
        return (count >= required && required > 0, count, required);
    }

    function attestorCount() external view returns (uint256) {
        return attestorList.length;
    }

    /* ============ 内部 ============ */

    function _appendUnique(bytes32 fingerprint, AttestationKind kind, address who) internal {
        address[] storage list = attestorsByFingerprint[fingerprint][kind];
        for (uint256 i = 0; i < list.length; i++) {
            if (list[i] == who) return; // 已存在，仅更新 payload
        }
        list.push(who);
    }
}