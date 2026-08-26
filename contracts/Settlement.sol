// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import { IERC20 } from "./interfaces/IERC20.sol";

/// @title Settlement（合规结算闸门）
/// @notice 平台资金出境/入境的统一闸门：
///         - 仅允许白名单稳定币与白名单收付方
///         - 单笔按发票指纹设置金额上限（与登记簿状态联动，防御异常大额）
///         - 冻结开关（司法/监管指令）
///         - 全量审计日志（链上事件）
contract Settlement {
    address public admin;
    mapping(address => bool) public whitelistedCoins;
    mapping(address => bool) public whitelistedParties;
    mapping(bytes32 => uint256) public perInvoiceCap; // 指纹 -> 金额上限
    bool public frozen;
    uint256 public totalSettled;
    uint256 public settledCount;

    event Settled(address indexed coin, address indexed to, uint256 amount, bytes32 indexed refFingerprint);
    event CapSet(bytes32 indexed fingerprint, uint256 cap);
    event Frozen(bool frozen);
    event WhitelistChanged(address indexed who, bool enabled);

    modifier onlyAdmin() {
        require(msg.sender == admin, "ST: not admin");
        _;
    }

    constructor(address admin_) {
        admin = admin_;
    }

    function setCoin(address coin, bool enabled) external onlyAdmin {
        whitelistedCoins[coin] = enabled;
        emit WhitelistChanged(coin, enabled);
    }

    function setParty(address party, bool enabled) external onlyAdmin {
        whitelistedParties[party] = enabled;
        emit WhitelistChanged(party, enabled);
    }

    function setCap(bytes32 fingerprint, uint256 cap) external onlyAdmin {
        perInvoiceCap[fingerprint] = cap;
        emit CapSet(fingerprint, cap);
    }

    function setFrozen(bool f) external onlyAdmin {
        frozen = f;
        emit Frozen(f);
    }

    /// 单笔清算（如买方回款入池、平台收费归集）。参考实现的用途为审计留痕。
    function settle(address coin, address to, uint256 amount, bytes32 refFingerprint)
        external onlyAdmin
        returns (bool)
    {
        require(!frozen, "ST: frozen");
        require(whitelistedCoins[coin], "ST: coin not whitelisted");
        require(whitelistedParties[to], "ST: party not whitelisted");
        uint256 cap = perInvoiceCap[refFingerprint];
        require(cap == 0 || amount <= cap, "ST: cap exceeded");
        require(IERC20(coin).transferFrom(msg.sender, to, amount), "ST: transfer failed");
        totalSettled += amount;
        settledCount++;
        emit Settled(coin, to, amount, refFingerprint);
        return true;
    }

    function stats() external view returns (uint256, uint256) {
        return (totalSettled, settledCount);
    }
}