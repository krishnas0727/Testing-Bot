// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/**
 * @title V3ToV2RouterAdapter
 * @notice Exposes a Uniswap V2-compatible router interface (swapExactTokensForTokens + getAmountsOut)
 *         backed by Uniswap V3 SwapRouter02 or PancakeSwap V3 SmartRouter/SwapRouter + QuoterV2.
 * @dev Allows DexArbitrage.sol to route V3 <-> V2 atomic legs seamlessly once deployed and
 *      configured via PANCAKESWAP_V3_ADAPTER_ADDRESS / UNISWAP_V3_ADAPTER_ADDRESS.
 */

interface IERC20V3Adapter {
    function allowance(address owner, address spender) external view returns (uint256);
    function approve(address spender, uint256 amount) external returns (bool);
    function transfer(address recipient, uint256 amount) external returns (bool);
    function transferFrom(address sender, address recipient, uint256 amount) external returns (bool);
}

interface IV3SwapRouter02 {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint24 fee;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }

    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256 amountOut);
}

interface IPancakeV3SwapRouter {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint24 fee;
        address recipient;
        uint256 deadline;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }

    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256 amountOut);
}

interface IV3QuoterV2 {
    struct QuoteExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint256 amountIn;
        uint24 fee;
        uint160 sqrtPriceLimitX96;
    }

    function quoteExactInputSingle(
        QuoteExactInputSingleParams calldata params
    ) external returns (uint256 amountOut, uint160 sqrtPriceX96After, uint32 initializedTicksCrossed, uint256 gasEstimate);
}

contract V3ToV2RouterAdapter {
    address public immutable owner;
    address public immutable v3Router;
    address public immutable quoterV2;
    uint24 public immutable defaultFee;
    bool public immutable usesDeadlineParam;

    uint24[3] public feeTiers = [uint24(100), uint24(500), uint24(3000)];
    mapping(bytes32 => uint24) public pairFeeOverrides;

    error Unauthorized();
    error ZeroAddress();
    error InvalidPath();
    error ExpiredDeadline();
    error InsufficientOutput(uint256 amountOut, uint256 amountOutMin);
    error TransferFailed();

    event PairFeeUpdated(address indexed tokenA, address indexed tokenB, uint24 fee);

    modifier onlyOwner() {
        if (msg.sender != owner) revert Unauthorized();
        _;
    }

    constructor(
        address _v3Router,
        address _quoterV2,
        uint24 _defaultFee,
        bool _usesDeadlineParam
    ) {
        if (_v3Router == address(0) || _quoterV2 == address(0)) revert ZeroAddress();
        owner = msg.sender;
        v3Router = _v3Router;
        quoterV2 = _quoterV2;
        defaultFee = _defaultFee > 0 ? _defaultFee : uint24(500);
        usesDeadlineParam = _usesDeadlineParam;
    }

    function setPairFee(address tokenA, address tokenB, uint24 fee) external onlyOwner {
        if (tokenA == address(0) || tokenB == address(0)) revert ZeroAddress();
        bytes32 key = _pairKey(tokenA, tokenB);
        pairFeeOverrides[key] = fee;
        emit PairFeeUpdated(tokenA, tokenB, fee);
    }

    function getAmountsOut(
        uint256 amountIn,
        address[] calldata path
    ) external view returns (uint256[] memory amounts) {
        if (path.length < 2) revert InvalidPath();
        amounts = new uint256[](path.length);
        amounts[0] = amountIn;

        for (uint256 i = 0; i < path.length - 1; i++) {
            uint256 hopOut = _quoteBestTierView(path[i], path[i + 1], amounts[i]);
            amounts[i + 1] = hopOut;
        }
    }

    function swapExactTokensForTokens(
        uint256 amountIn,
        uint256 amountOutMin,
        address[] calldata path,
        address to,
        uint256 deadline
    ) external returns (uint256[] memory amounts) {
        if (block.timestamp > deadline) revert ExpiredDeadline();
        if (path.length < 2) revert InvalidPath();
        if (to == address(0)) revert ZeroAddress();

        bool pulled = IERC20V3Adapter(path[0]).transferFrom(msg.sender, address(this), amountIn);
        if (!pulled) revert TransferFailed();

        amounts = new uint256[](path.length);
        amounts[0] = amountIn;

        for (uint256 i = 0; i < path.length - 1; i++) {
            address tokenIn = path[i];
            address tokenOut = path[i + 1];
            uint256 hopIn = amounts[i];
            address recipient = (i == path.length - 2) ? to : address(this);
            uint256 minHopOut = (i == path.length - 2) ? amountOutMin : 0;

            uint24 fee = _selectExecutionFee(tokenIn, tokenOut, hopIn);
            _safeApprove(IERC20V3Adapter(tokenIn), v3Router, hopIn);

            uint256 hopOut;
            if (usesDeadlineParam) {
                hopOut = IPancakeV3SwapRouter(v3Router).exactInputSingle(
                    IPancakeV3SwapRouter.ExactInputSingleParams({
                        tokenIn: tokenIn,
                        tokenOut: tokenOut,
                        fee: fee,
                        recipient: recipient,
                        deadline: deadline,
                        amountIn: hopIn,
                        amountOutMinimum: minHopOut,
                        sqrtPriceLimitX96: 0
                    })
                );
            } else {
                hopOut = IV3SwapRouter02(v3Router).exactInputSingle(
                    IV3SwapRouter02.ExactInputSingleParams({
                        tokenIn: tokenIn,
                        tokenOut: tokenOut,
                        fee: fee,
                        recipient: recipient,
                        amountIn: hopIn,
                        amountOutMinimum: minHopOut,
                        sqrtPriceLimitX96: 0
                    })
                );
            }
            amounts[i + 1] = hopOut;
        }

        uint256 finalOut = amounts[path.length - 1];
        if (finalOut < amountOutMin) revert InsufficientOutput(finalOut, amountOutMin);
    }

    function _pairKey(address tokenA, address tokenB) internal pure returns (bytes32) {
        return tokenA < tokenB ? keccak256(abi.encodePacked(tokenA, tokenB)) : keccak256(abi.encodePacked(tokenB, tokenA));
    }

    function _quoteBestTierView(
        address tokenIn,
        address tokenOut,
        uint256 amountIn
    ) internal view returns (uint256 bestOut) {
        uint24 overrideFee = pairFeeOverrides[_pairKey(tokenIn, tokenOut)];
        if (overrideFee > 0) {
            return _staticQuoteTier(tokenIn, tokenOut, amountIn, overrideFee);
        }
        for (uint256 i = 0; i < 3; i++) {
            uint256 cand = _staticQuoteTier(tokenIn, tokenOut, amountIn, feeTiers[i]);
            if (cand > bestOut) {
                bestOut = cand;
            }
        }
    }

    function _staticQuoteTier(
        address tokenIn,
        address tokenOut,
        uint256 amountIn,
        uint24 fee
    ) internal view returns (uint256) {
        bytes memory payload = abi.encodeWithSelector(
            IV3QuoterV2.quoteExactInputSingle.selector,
            IV3QuoterV2.QuoteExactInputSingleParams({
                tokenIn: tokenIn,
                tokenOut: tokenOut,
                amountIn: amountIn,
                fee: fee,
                sqrtPriceLimitX96: 0
            })
        );
        (bool ok, bytes memory ret) = quoterV2.staticcall(payload);
        if (!ok || ret.length < 32) {
            return 0;
        }
        return abi.decode(ret, (uint256));
    }

    function _selectExecutionFee(
        address tokenIn,
        address tokenOut,
        uint256 amountIn
    ) internal view returns (uint24 bestFee) {
        uint24 overrideFee = pairFeeOverrides[_pairKey(tokenIn, tokenOut)];
        if (overrideFee > 0) {
            return overrideFee;
        }
        bestFee = defaultFee;
        uint256 bestOut = 0;
        for (uint256 i = 0; i < 3; i++) {
            uint256 cand = _staticQuoteTier(tokenIn, tokenOut, amountIn, feeTiers[i]);
            if (cand > bestOut) {
                bestOut = cand;
                bestFee = feeTiers[i];
            }
        }
    }

    function _safeApprove(IERC20V3Adapter token, address spender, uint256 amount) internal {
        uint256 currentAllowance = token.allowance(address(this), spender);
        if (currentAllowance < amount) {
            if (currentAllowance > 0) {
                token.approve(spender, 0);
            }
            token.approve(spender, type(uint256).max);
        }
    }
}
