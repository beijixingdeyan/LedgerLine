// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/// @title IERC20（最小接口）
/// @notice 仅为参考实现提供无第三方依赖的 ERC20 视图/转账接口。
interface IERC20 {
    function balanceOf(address account) external view returns (uint256);
    function transfer(address to, uint256 amount) external returns (bool);
    function transferFrom(address from, address to, uint256 amount) external returns (bool);
    function approve(address spender, uint256 amount) external returns (bool);
    function allowance(address owner, address spender) external view returns (uint256);
}