// SPDX-License-Identifier: MIT
pragma solidity ^0.8.20;

/**
 * @title DexArbitrage
 * @notice 100% Decentralized Atomic Multi-Hop DEX-to-DEX Arbitrage Contract.
 * @dev Supports native execution across V2 routers plus Uniswap V3 SwapRouter02,
 *      PancakeSwap V3 SmartRouter, and Camelot V3 Algebra SwapRouter (V2<->V2,
 *      V3<->V3, V3<->V2, V2<->V3). Reverts atomically with ZERO fund loss if
 *      final output token balance < balanceBefore + minProfit.
 */

interface IERC20 {
    function totalSupply() external view returns (uint256);
    function balanceOf(address account) external view returns (uint256);
    function transfer(address recipient, uint256 amount) external returns (bool);
    function allowance(address owner, address spender) external view returns (uint256);
    function approve(address spender, uint256 amount) external returns (bool);
    function transferFrom(address sender, address recipient, uint256 amount) external returns (bool);
    function decimals() external view returns (uint8);
    function symbol() external view returns (string memory);
}

interface IUniswapV2Router {
    function swapExactTokensForTokens(
        uint256 amountIn,
        uint256 amountOutMin,
        address[] calldata path,
        address to,
        uint256 deadline
    ) external returns (uint256[] memory amounts);

    function getAmountsOut(
        uint256 amountIn,
        address[] calldata path
    ) external view returns (uint256[] memory amounts);
}

interface IUniswapV3SwapRouter02 {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint24 fee;
        address recipient;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 sqrtPriceLimitX96;
    }

    // Selector: 0x04e45aaf (SwapRouter02 without deadline)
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

    // Selector: 0x414bf389 (SmartRouter / SwapRouter with deadline verified on Arbitrum 0x1b81D6...)
    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256 amountOut);
}

interface ICamelotV3SwapRouter {
    struct ExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        address recipient;
        uint256 deadline;
        uint256 amountIn;
        uint256 amountOutMinimum;
        uint160 limitSqrtPrice;
    }

    // Selector: 0xbc651188 (Algebra SwapRouter)
    function exactInputSingle(ExactInputSingleParams calldata params) external payable returns (uint256 amountOut);
}

interface IQuoterV2 {
    struct QuoteExactInputSingleParams {
        address tokenIn;
        address tokenOut;
        uint256 amountIn;
        uint24 fee;
        uint160 sqrtPriceLimitX96;
    }

    // Selector: 0xc6a5026a
    function quoteExactInputSingle(QuoteExactInputSingleParams calldata params)
        external
        returns (
            uint256 amountOut,
            uint160 sqrtPriceX96After,
            uint32 initializedTicksCrossed,
            uint256 gasEstimate
        );
}

interface IUniswapV2Pair {
    function token0() external view returns (address);
    function token1() external view returns (address);
    function getReserves() external view returns (uint112 reserve0, uint112 reserve1, uint32 blockTimestampLast);
}

contract DexArbitrage {
    address public immutable owner;
    bool public paused;
    uint256 private _status;

    uint256 private constant _NOT_ENTERED = 1;
    uint256 private constant _ENTERED = 2;

    bytes4 private constant _SELECTOR_QUOTER_V2_SINGLE = 0xc6a5026a;
    bytes4 private constant _SELECTOR_ALGEBRA_QUOTER_SINGLE = 0x2d9ebd1d;

    enum RouterType {
        V2,
        UNISWAP_V3,
        PANCAKESWAP_V3,
        CAMELOT_V3
    }

    struct ArbitrageParams {
        address routerBuy;
        address routerSell;
        address tokenIn;
        address tokenOut;
        uint256 amountIn;
        uint256 minAmountOutLeg1;
        uint256 minProfit;
        uint256 deadline;
    }

    struct ArbitrageParamsV3 {
        address routerBuy;
        address routerSell;
        address quoterBuy;
        address quoterSell;
        address tokenIn;
        address tokenOut;
        uint256 amountIn;
        uint256 minAmountOutLeg1;
        uint256 minProfit;
        uint256 deadline;
        RouterType buyRouterType;
        RouterType sellRouterType;
        uint24 buyFee;
        uint24 sellFee;
    }

    event ArbitrageExecuted(
        address indexed caller,
        address indexed routerBuy,
        address indexed routerSell,
        address tokenIn,
        address tokenOut,
        uint256 amountIn,
        uint256 finalBalance,
        uint256 netProfit,
        uint256 timestamp
    );

    event EmergencyWithdraw(address indexed token, uint256 amount, address indexed recipient);
    event PauseToggled(bool isPaused);

    error Unauthorized();
    error ContractPaused();
    error ReentrancyGuardReentrantCall();
    error ExpiredDeadline();
    error IdenticalRouters();
    error IdenticalTokens();
    error InsufficientAmountIn();
    error InsufficientAmountOutLeg1();
    error UnprofitableArbitrage(uint256 finalAmount, uint256 requiredAmount);
    error TransferFailed();
    error ZeroAddress();
    error InvalidFeeTier();

    modifier onlyOwner() {
        if (msg.sender != owner) revert Unauthorized();
        _;
    }

    modifier whenNotPaused() {
        if (paused) revert ContractPaused();
        _;
    }

    modifier nonReentrant() {
        if (_status == _ENTERED) revert ReentrancyGuardReentrantCall();
        _status = _ENTERED;
        _;
        _status = _NOT_ENTERED;
    }

    constructor() {
        owner = msg.sender;
        _status = _NOT_ENTERED;
        paused = false;
    }

    receive() external payable {}

    /// @notice Capability flag queried by Python/UI clients to distinguish V3-native deployments from V2-only contracts.
    function supportsV3() external pure returns (bool) {
        return true;
    }

    /**
     * @notice Execute legacy 2-hop atomic V2 arbitrage between two V2-compatible routers.
     * @param params Struct with V2 routers, tokens, amount, minAmountOutLeg1, minProfit and deadline.
     * @return netProfit Realized net profit in tokenIn.
     */
    function executeArbitrage(
        ArbitrageParams calldata params
    ) external onlyOwner whenNotPaused nonReentrant returns (uint256 netProfit) {
        if (block.timestamp > params.deadline) revert ExpiredDeadline();
        if (params.routerBuy == address(0) || params.routerSell == address(0)) revert ZeroAddress();
        if (params.routerBuy == params.routerSell) revert IdenticalRouters();
        if (params.tokenIn == address(0) || params.tokenOut == address(0)) revert ZeroAddress();
        if (params.tokenIn == params.tokenOut) revert IdenticalTokens();
        if (params.amountIn == 0) revert InsufficientAmountIn();
        if (params.minAmountOutLeg1 == 0) revert InsufficientAmountOutLeg1();

        netProfit = _executeDualSwap(
            ArbitrageParamsV3({
                routerBuy: params.routerBuy,
                routerSell: params.routerSell,
                quoterBuy: address(0),
                quoterSell: address(0),
                tokenIn: params.tokenIn,
                tokenOut: params.tokenOut,
                amountIn: params.amountIn,
                minAmountOutLeg1: params.minAmountOutLeg1,
                minProfit: params.minProfit,
                deadline: params.deadline,
                buyRouterType: RouterType.V2,
                sellRouterType: RouterType.V2,
                buyFee: 0,
                sellFee: 0
            })
        );
    }

    /**
     * @notice Execute atomic 2-leg arbitrage supporting V2, Uniswap V3 SwapRouter02, PancakeSwap V3, and Camelot V3 Algebra.
     * @param params Mixed V2/V3 arbitrage parameters including per-leg RouterType and V3 pool fee tiers.
     * @return netProfit Realized net profit in tokenIn.
     */
    function executeArbitrage(
        ArbitrageParamsV3 calldata params
    ) external onlyOwner whenNotPaused nonReentrant returns (uint256 netProfit) {
        netProfit = _executeArbitrageV3Internal(params);
    }

    /// @notice Unambiguous non-overloaded entry point for mixed V2/V3 execution (recommended for ethers.js / web3.py).
    function executeArbitrageV3(
        ArbitrageParamsV3 calldata params
    ) external onlyOwner whenNotPaused nonReentrant returns (uint256 netProfit) {
        netProfit = _executeArbitrageV3Internal(params);
    }

    function _executeArbitrageV3Internal(
        ArbitrageParamsV3 calldata params
    ) internal returns (uint256 netProfit) {
        if (block.timestamp > params.deadline) revert ExpiredDeadline();
        if (params.routerBuy == address(0) || params.routerSell == address(0)) revert ZeroAddress();
        if (
            params.routerBuy == params.routerSell
                && params.buyRouterType == params.sellRouterType
                && params.buyFee == params.sellFee
        ) {
            revert IdenticalRouters();
        }
        if (params.tokenIn == address(0) || params.tokenOut == address(0)) revert ZeroAddress();
        if (params.tokenIn == params.tokenOut) revert IdenticalTokens();
        if (params.amountIn == 0) revert InsufficientAmountIn();
        if (params.minAmountOutLeg1 == 0) revert InsufficientAmountOutLeg1();
        if (
            (params.buyRouterType == RouterType.UNISWAP_V3 || params.buyRouterType == RouterType.PANCAKESWAP_V3)
                && params.buyFee == 0
        ) {
            revert InvalidFeeTier();
        }
        if (
            (params.sellRouterType == RouterType.UNISWAP_V3 || params.sellRouterType == RouterType.PANCAKESWAP_V3)
                && params.sellFee == 0
        ) {
            revert InvalidFeeTier();
        }

        netProfit = _executeDualSwap(params);
    }

    function _executeDualSwap(ArbitrageParamsV3 memory p) internal returns (uint256 netProfit) {
        uint256 balanceBefore = _fundContract(p.tokenIn, p.amountIn);

        // Leg 1: tokenIn -> tokenOut on routerBuy with strict slippage guard
        uint256 received = _swapLeg(
            p.buyRouterType,
            p.routerBuy,
            p.tokenIn,
            p.tokenOut,
            p.amountIn,
            p.minAmountOutLeg1,
            p.buyFee,
            p.deadline
        );

        // Leg 2: tokenOut -> tokenIn on routerSell
        uint256 minRequired = balanceBefore + p.minProfit;
        {
            uint256 balanceCurrent = IERC20(p.tokenIn).balanceOf(address(this));
            uint256 minLeg2Out = minRequired > balanceCurrent ? minRequired - balanceCurrent : 0;
            _swapLeg(
                p.sellRouterType,
                p.routerSell,
                p.tokenOut,
                p.tokenIn,
                received,
                minLeg2Out,
                p.sellFee,
                p.deadline
            );
        }

        uint256 balanceAfter = IERC20(p.tokenIn).balanceOf(address(this));

        // Strict atomic safety guard: revert everything if output < initial balance or required net profit
        if (balanceAfter < balanceBefore || balanceAfter < minRequired) {
            revert UnprofitableArbitrage(balanceAfter, minRequired);
        }

        netProfit = balanceAfter - balanceBefore;

        emit ArbitrageExecuted(
            msg.sender,
            p.routerBuy,
            p.routerSell,
            p.tokenIn,
            p.tokenOut,
            p.amountIn,
            balanceAfter,
            netProfit,
            block.timestamp
        );
    }

    /// @dev Ensure the contract holds `amountIn` of `token`, pulling the shortfall from the owner.
    function _fundContract(address token, uint256 amountIn) internal returns (uint256 balanceBefore) {
        balanceBefore = IERC20(token).balanceOf(address(this));
        if (balanceBefore < amountIn) {
            bool success = IERC20(token).transferFrom(msg.sender, address(this), amountIn - balanceBefore);
            if (!success) revert TransferFailed();
            balanceBefore = IERC20(token).balanceOf(address(this));
        }
    }

    /// @dev Dispatch a single swap leg across V2, Uniswap V3 SwapRouter02, PancakeSwap V3, or Camelot V3 Algebra.
    function _swapLeg(
        RouterType rtype,
        address router,
        address tokenFrom,
        address tokenTo,
        uint256 amountIn,
        uint256 amountOutMin,
        uint24 fee,
        uint256 deadline
    ) internal returns (uint256 amountOut) {
        _safeApprove(IERC20(tokenFrom), router, amountIn);

        if (rtype == RouterType.V2) {
            address[] memory path = new address[](2);
            path[0] = tokenFrom;
            path[1] = tokenTo;
            uint256[] memory amounts = IUniswapV2Router(router).swapExactTokensForTokens(
                amountIn,
                amountOutMin,
                path,
                address(this),
                deadline
            );
            amountOut = amounts[1];
        } else if (rtype == RouterType.UNISWAP_V3) {
            amountOut = IUniswapV3SwapRouter02(router).exactInputSingle(
                IUniswapV3SwapRouter02.ExactInputSingleParams({
                    tokenIn: tokenFrom,
                    tokenOut: tokenTo,
                    fee: fee,
                    recipient: address(this),
                    amountIn: amountIn,
                    amountOutMinimum: amountOutMin,
                    sqrtPriceLimitX96: 0
                })
            );
        } else if (rtype == RouterType.PANCAKESWAP_V3) {
            // Try SwapRouter02 (0x04e45aaf) or PancakeSwap V3 SmartRouter with deadline (0x414bf389)
            (bool ok02, bytes memory ret02) = router.call(
                abi.encodeCall(
                    IUniswapV3SwapRouter02.exactInputSingle,
                    (
                        IUniswapV3SwapRouter02.ExactInputSingleParams({
                            tokenIn: tokenFrom,
                            tokenOut: tokenTo,
                            fee: fee,
                            recipient: address(this),
                            amountIn: amountIn,
                            amountOutMinimum: amountOutMin,
                            sqrtPriceLimitX96: 0
                        })
                    )
                )
            );
            if (ok02 && ret02.length >= 32) {
                amountOut = abi.decode(ret02, (uint256));
            } else {
                amountOut = IPancakeV3SwapRouter(router).exactInputSingle(
                    IPancakeV3SwapRouter.ExactInputSingleParams({
                        tokenIn: tokenFrom,
                        tokenOut: tokenTo,
                        fee: fee,
                        recipient: address(this),
                        deadline: deadline,
                        amountIn: amountIn,
                        amountOutMinimum: amountOutMin,
                        sqrtPriceLimitX96: 0
                    })
                );
            }
        } else {
            amountOut = ICamelotV3SwapRouter(router).exactInputSingle(
                ICamelotV3SwapRouter.ExactInputSingleParams({
                    tokenIn: tokenFrom,
                    tokenOut: tokenTo,
                    recipient: address(this),
                    deadline: deadline,
                    amountIn: amountIn,
                    amountOutMinimum: amountOutMin,
                    limitSqrtPrice: 0
                })
            );
        }
    }

    /**
     * @notice Simulate a legacy 2-hop V2 arbitrage trade off-chain without spending gas.
     * @dev Uses V2 router getAmountsOut views.
     */
    function simulateArbitrage(
        ArbitrageParams calldata params
    ) external view returns (
        bool profitable,
        uint256 expectedProfit,
        uint256 leg1Output,
        uint256 leg2Output
    ) {
        if (params.routerBuy == address(0) || params.routerSell == address(0)) revert ZeroAddress();
        if (params.routerBuy == params.routerSell) revert IdenticalRouters();
        if (params.tokenIn == address(0) || params.tokenOut == address(0)) revert ZeroAddress();
        if (params.tokenIn == params.tokenOut) revert IdenticalTokens();
        if (params.amountIn == 0) revert InsufficientAmountIn();

        address[] memory pathBuy = new address[](2);
        pathBuy[0] = params.tokenIn;
        pathBuy[1] = params.tokenOut;

        uint256[] memory outBuy = IUniswapV2Router(params.routerBuy).getAmountsOut(params.amountIn, pathBuy);
        leg1Output = outBuy[1];

        if (params.minAmountOutLeg1 > 0 && leg1Output < params.minAmountOutLeg1) {
            return (false, 0, leg1Output, 0);
        }

        address[] memory pathSell = new address[](2);
        pathSell[0] = params.tokenOut;
        pathSell[1] = params.tokenIn;

        uint256[] memory outSell = IUniswapV2Router(params.routerSell).getAmountsOut(leg1Output, pathSell);
        leg2Output = outSell[1];

        if (leg2Output > params.amountIn + params.minProfit) {
            profitable = true;
            expectedProfit = leg2Output - params.amountIn;
        } else {
            profitable = false;
            expectedProfit = 0;
        }

        return (profitable, expectedProfit, leg1Output, leg2Output);
    }

    /**
     * @notice Simulate mixed V2/V3 2-leg arbitrage (V3->V3, V3->V2, V2->V3) using V2 getAmountsOut and V3 QuoterV2 staticcalls.
     */
    function simulateArbitrage(
        ArbitrageParamsV3 calldata params
    ) external view returns (
        bool profitable,
        uint256 expectedProfit,
        uint256 leg1Output,
        uint256 leg2Output
    ) {
        return _simulateArbitrageV3Internal(params);
    }

    /// @notice Unambiguous non-overloaded V3/V2 simulation view method.
    function simulateArbitrageV3(
        ArbitrageParamsV3 calldata params
    ) external view returns (
        bool profitable,
        uint256 expectedProfit,
        uint256 leg1Output,
        uint256 leg2Output
    ) {
        return _simulateArbitrageV3Internal(params);
    }

    function _simulateArbitrageV3Internal(
        ArbitrageParamsV3 calldata params
    ) internal view returns (
        bool profitable,
        uint256 expectedProfit,
        uint256 leg1Output,
        uint256 leg2Output
    ) {
        if (params.routerBuy == address(0) || params.routerSell == address(0)) revert ZeroAddress();
        if (
            params.routerBuy == params.routerSell
                && params.buyRouterType == params.sellRouterType
                && params.buyFee == params.sellFee
        ) {
            revert IdenticalRouters();
        }
        if (params.tokenIn == address(0) || params.tokenOut == address(0)) revert ZeroAddress();
        if (params.tokenIn == params.tokenOut) revert IdenticalTokens();
        if (params.amountIn == 0) revert InsufficientAmountIn();

        bool ok1;
        (ok1, leg1Output) = _quoteLegView(
            params.buyRouterType,
            params.routerBuy,
            params.quoterBuy,
            params.tokenIn,
            params.tokenOut,
            params.amountIn,
            params.buyFee
        );
        if (!ok1 || leg1Output == 0) {
            return (false, 0, leg1Output, 0);
        }
        if (params.minAmountOutLeg1 > 0 && leg1Output < params.minAmountOutLeg1) {
            return (false, 0, leg1Output, 0);
        }

        bool ok2;
        (ok2, leg2Output) = _quoteLegView(
            params.sellRouterType,
            params.routerSell,
            params.quoterSell,
            params.tokenOut,
            params.tokenIn,
            leg1Output,
            params.sellFee
        );
        if (!ok2 || leg2Output == 0) {
            return (false, 0, leg1Output, 0);
        }

        if (leg2Output > params.amountIn + params.minProfit) {
            profitable = true;
            expectedProfit = leg2Output - params.amountIn;
        } else {
            profitable = false;
            expectedProfit = 0;
        }
    }

    function _quoteLegView(
        RouterType rtype,
        address router,
        address quoter,
        address tokenFrom,
        address tokenTo,
        uint256 amountIn,
        uint24 fee
    ) internal view returns (bool ok, uint256 amountOut) {
        if (rtype == RouterType.V2) {
            address[] memory path = new address[](2);
            path[0] = tokenFrom;
            path[1] = tokenTo;
            uint256[] memory amounts = IUniswapV2Router(router).getAmountsOut(amountIn, path);
            return (true, amounts[1]);
        }
        if (quoter == address(0)) {
            return (false, 0);
        }
        bytes memory callData = (rtype == RouterType.CAMELOT_V3)
            ? abi.encodeWithSelector(_SELECTOR_ALGEBRA_QUOTER_SINGLE, tokenFrom, tokenTo, amountIn, uint160(0))
            : abi.encodeCall(
                IQuoterV2.quoteExactInputSingle,
                (
                    IQuoterV2.QuoteExactInputSingleParams({
                        tokenIn: tokenFrom,
                        tokenOut: tokenTo,
                        amountIn: amountIn,
                        fee: fee,
                        sqrtPriceLimitX96: 0
                    })
                )
            );
        (bool success, bytes memory ret) = quoter.staticcall(callData);
        if (!success || ret.length < 32) {
            return (false, 0);
        }
        if (rtype != RouterType.CAMELOT_V3 && ret.length >= 128) {
            (amountOut, , , ) = abi.decode(ret, (uint256, uint160, uint32, uint256));
        } else {
            amountOut = abi.decode(ret, (uint256));
        }
        return (true, amountOut);
    }

    function togglePause() external onlyOwner {
        paused = !paused;
        emit PauseToggled(paused);
    }

    function withdrawToken(address token, uint256 amount) external onlyOwner nonReentrant {
        IERC20 tokenContract = IERC20(token);
        uint256 balance = tokenContract.balanceOf(address(this));
        uint256 withdrawAmount = amount > balance ? balance : amount;
        bool success = tokenContract.transfer(owner, withdrawAmount);
        if (!success) revert TransferFailed();
        emit EmergencyWithdraw(token, withdrawAmount, owner);
    }

    function withdrawETH() external onlyOwner nonReentrant {
        uint256 balance = address(this).balance;
        (bool success, ) = owner.call{value: balance}("");
        if (!success) revert TransferFailed();
        emit EmergencyWithdraw(address(0), balance, owner);
    }

    function _safeApprove(IERC20 token, address spender, uint256 amount) internal {
        uint256 currentAllowance = token.allowance(address(this), spender);
        if (currentAllowance < amount) {
            if (currentAllowance > 0) {
                token.approve(spender, 0);
            }
            token.approve(spender, type(uint256).max);
        }
    }
}
