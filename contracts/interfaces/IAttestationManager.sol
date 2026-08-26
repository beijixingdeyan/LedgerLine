// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/// @title IAttestationManager
/// @notice 见证人（持牌机构）角色与凭证的查询接口，供 InvoiceRegistry 依赖。
///         链上只存指纹/承诺/状态；KYC、税务、贸易背景等事实由见证人签名背书。
interface IAttestationManager {
    /// 见证类型枚举
    /// @dev TAX_AUTHENTICITY  = 税务验真回执（官方接口）
    ///      TRADE_BACKGROUND = 贸易背景真实性（发货/签收/对账佐证）
    ///      KYC_COMPLETED    = 融资主体已完成持牌机构尽职调查
    enum AttestationKind { NONE, TAX_AUTHENTICITY, TRADE_BACKGROUND, KYC_COMPLETED }

    /// @notice 某指纹在某类型上是否已获得足够见证人签名（满足多签阈值）
    function hasValidAttestation(bytes32 fingerprint, AttestationKind kind)
        external
        view
        returns (bool valid, uint8 signatures, uint8 requiredQuorum);
}