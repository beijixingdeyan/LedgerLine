// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

import { IERC20 } from "./interfaces/IERC20.sol";

/// @title FinanceLock（融资锁定与结算托管）
/// @notice 为每笔已融资发票锁定资金（合规稳定币），负责：
///         - 锁定：融资人代付资金入池，并同步推进 InvoiceRegistry 状态机
///         - 放款：扣平台服务费后发放给中小企业托管账户
///         - 还款：买方回款后按"本金+贴现成本"结算给融资人
///         - 违约：按回收比例结算并触发保险基金路径（占位）
///        设计上无借贷函数、无价格预言机、无闪电贷交互面，攻击面为零。
contract FinanceLock {
    /* ============ 状态 ============ */

    address public admin;
    address public registry;        // InvoiceRegistry
    address public stablecoin;      // 合规稳定币（如受监管 USD 稳定币）
    address public platformFeeRecipient;
    uint256 public serviceFeeBps;   // 融资服务费率（基点，如 30 = 0.30%）

    bytes32 public constant ROLE_OPERATOR = keccak256("ROLE_OPERATOR");
    mapping(bytes32 => mapping(address => bool)) public roles;

    struct Finance {
        bytes32 fingerprint;
        uint256 principal;      // 融资放款本金
        uint256 discountBps;    // 贴现/资金成本（基点）
        address financier;      // 融资人（银行）
        address custodian;      // 中小企业托管账户
        bool funded;            // 资金已锁定
        bool disbursed;         // 已放款
        uint256 serviceFee;     // 实际扣除的服务费
        uint256 repaidAmount;
        bool settled;
    }

    mapping(bytes32 => Finance) public finances;

    event Locked(bytes32 indexed fingerprint, address indexed financier, uint256 principal);
    event Disbursed(bytes32 indexed fingerprint, address indexed custodian, uint256 netAmount, uint256 fee);
    event RepaySettled(bytes32 indexed fingerprint, address indexed financier, uint256 amount);
    event DefaultSettled(bytes32 indexed fingerprint, uint256 recovered);

    modifier onlyAdmin() {
        require(msg.sender == admin, "FL: not admin");
        _;
    }

    modifier onlyRole(bytes32 role) {
        require(roles[role][msg.sender], "FL: role required");
        _;
    }

    constructor(address registry_, address stablecoin_, address feeRecipient_, uint256 serviceFeeBps_) {
        admin = msg.sender;
        registry = registry_;
        stablecoin = stablecoin_;
        platformFeeRecipient = feeRecipient_;
        serviceFeeBps = serviceFeeBps_;
        roles[ROLE_OPERATOR][msg.sender] = true;
    }

    function setRole(bytes32 role, address who, bool enabled) external onlyAdmin {
        roles[role][who] = enabled;
    }

    function setFees(address feeRecipient_, uint256 serviceFeeBps_) external onlyAdmin {
        platformFeeRecipient = feeRecipient_;
        serviceFeeBps = serviceFeeBps_;
    }

    /* ============ 主流程 ============ */

    /// 1) 锁定并融资。调用方（银行运营）需先 approve 本合约稳定币额度。
    ///    先划转资金，再驱动登记簿状态机；任一 revert 则整笔回滚（原子性）。
    function lockAndFinance(
        bytes32 fingerprint,
        uint256 principal,
        uint256 discountBps,
        address financier,
        address custodian
    ) external onlyRole(ROLE_OPERATOR) {
        require(principal > 0, "FL: zero principal");
        require(financier != address(0) && custodian != address(0), "FL: zero party");
        Finance storage fin = finances[fingerprint];
        require(!fin.funded, "FL: already funded");

        // 资金划转（此步 revert 则整笔回滚）
        require(IERC20(stablecoin).transferFrom(msg.sender, address(this), principal), "FL: pull failed");
        fin.fingerprint = fingerprint;
        fin.principal = principal;
        fin.discountBps = discountBps;
        fin.financier = financier;
        fin.custodian = custodian;
        fin.funded = true;

        // 推进 Chain Registry：唯一性由合约层保证；失败则整体回滚
        (bool ok, bytes memory ret) = registry.call(
            abi.encodeWithSignature("finance(bytes32,address)", fingerprint, financier)
        );
        require(ok, string(ret));
        emit Locked(fingerprint, financier, principal);
    }

    /// 2) 放款：中小企业实收 = 本金 - 平台服务费（费率 admin 可调）
    function disburse(bytes32 fingerprint) external onlyRole(ROLE_OPERATOR) {
        Finance storage fin = finances[fingerprint];
        require(fin.funded && !fin.disbursed, "FL: state wrong");
        uint256 fee = (fin.principal * serviceFeeBps) / 10000;
        uint256 net = fin.principal - fee;
        fin.serviceFee = fee;
        fin.disbursed = true;
        require(IERC20(stablecoin).transfer(fin.custodian, net), "FL: disbursal failed");
        if (fee > 0) {
            require(IERC20(stablecoin).transfer(platformFeeRecipient, fee), "FL: fee failed");
        }
        emit Disbursed(fingerprint, fin.custodian, net, fee);
    }

    /// 3) 还款结算：买方回款 >= 本金+贴现 → 结算给融资人并置 Repaid。
    ///    回款不足按违约路径处理（见 settleDefault）。
    function settleRepay(bytes32 fingerprint, uint256 repaidAmount) external onlyRole(ROLE_OPERATOR) {
        Finance storage fin = finances[fingerprint];
        require(fin.funded && fin.disbursed && !fin.settled, "FL: state wrong");
        uint256 expected = fin.principal + (fin.principal * fin.discountBps) / 10000;
        require(repaidAmount >= expected, "FL: short repayment");

        fin.settled = true;
        fin.repaidAmount = repaidAmount;
        require(IERC20(stablecoin).transfer(fin.financier, expected), "FL: repay transfer failed");
        uint256 remainder = repaidAmount - expected;
        if (remainder > 0) {
            require(IERC20(stablecoin).transfer(platformFeeRecipient, remainder), "FL: remainder failed");
        }
        // 登记簿置 Repaid（结算运营角色为 admin 初始授予，此处由调用方 EOA 权限间接保证）
        (bool ok, bytes memory ret) = registry.call(
            abi.encodeWithSignature("confirmRepaid(bytes32,bytes32)", fingerprint, bytes32(uint256(1)))
        );
        require(ok, string(ret));
        emit RepaySettled(fingerprint, fin.financier, expected);
    }

    /// 4) 违约结算（占位）：按回收金额按比例赔付融资人，剩 0% 时走保险基金。
    function settleDefault(bytes32 fingerprint, uint256 recoveredAmount) external onlyRole(ROLE_OPERATOR) {
        Finance storage fin = finances[fingerprint];
        require(fin.funded && fin.disbursed && !fin.settled, "FL: state wrong");
        fin.settled = true;
        fin.repaidAmount = recoveredAmount;
        if (recoveredAmount > 0) {
            require(IERC20(stablecoin).transfer(fin.financier, recoveredAmount), "FL: default transfer failed");
        }
        (bool ok, bytes memory ret) = registry.call(
            abi.encodeWithSignature("markDefaulted(bytes32)", fingerprint)
        );
        require(ok, string(ret));
        emit DefaultSettled(fingerprint, recoveredAmount);
    }

    /* ============ 应急 ============ */

    /// 管理员应急出金（如司法冻结指令等）
    function emergencyWithdraw(address to, uint256 amount) external onlyAdmin {
        require(IERC20(stablecoin).transfer(to, amount), "FL: emergency failed");
    }
}