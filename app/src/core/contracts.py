from __future__ import annotations
from dataclasses import dataclass

from loguru import logger
from web3 import AsyncWeb3, Web3
from web3.contract import AsyncContract
from web3.exceptions import BadFunctionCallOutput, ContractLogicError

from core.utils.w3 import ADDRESS_ZERO

# The only factory function the bot needs: Dex223Factory.getPool(tokenA, tokenB, fee).
FACTORY_GET_POOL_ABI = [
    {
        "type": "function",
        "name": "getPool",
        "stateMutability": "view",
        "inputs": [
            {"name": "tokenA", "type": "address"},
            {"name": "tokenB", "type": "address"},
            {"name": "fee", "type": "uint24"},
        ],
        "outputs": [{"name": "pool", "type": "address"}],
    }
]

ERC20_ABI = [
    {"type": "function", "name": name, "stateMutability": mutability,
     "inputs": [{"name": f"a{i}", "type": t} for i, t in enumerate(inputs)],
     "outputs": [{"name": "", "type": output}]}
    for name, mutability, inputs, output in (
        ("decimals", "view", [], "uint8"),
        ("balanceOf", "view", ["address"], "uint256"),
        ("allowance", "view", ["address", "address"], "uint256"),
        ("approve", "nonpayable", ["address", "uint256"], "bool"),
    )
]

# AnchoredOracle.status(buy, sell), whether the price sources agree, and the answers that leave the feed
# itself in doubt. PoolDown and PoolDisagrees are not among them: that is when buying is needed.
ORACLE_STATUS_ABI = [
    {"type": "function", "name": "status", "stateMutability": "view",
     "inputs": [{"name": "buy", "type": "address"}, {"name": "sell", "type": "address"}],
     "outputs": [{"name": "", "type": "uint8"}]}
]
FEED_IN_DOUBT = {1: "NoFeed", 2: "FeedDown", 3: "SecondDown", 4: "SecondDisagrees"}

# Dex223MarginModule.LIQUIDATION_BUY_BPS (private there): liquidateBuy() charges this share of the
# liquidation price.
LIQUIDATION_BUY_BPS = 9700


@dataclass
class BuyQuote:
    """What liquidateBuy() would charge for everything a position holds besides the base asset."""
    base_asset: str
    assets: list[str]
    cost: int
    # The holdings are worth less than the debt, or would be after a purchase at this price. Only the
    # lender or its keeper may do that during the lender-only window.
    leaves_loss: bool


@dataclass
class SubjectToLiquidationDTO:
    status: bool
    liquidator: str | None
    frozen_ts: int | None
    predict_timestamp: int | None
    liquidated: bool
    # The module could not value the position, usually because the oracle has no price right now.
    # The other fields then say nothing.
    price_unavailable: bool = False


class MarginModuleClient:
    """Encapsulates interaction with MarginModule (ABI/decoding/calls)."""

    def __init__(
            self,
            w3: AsyncWeb3,
            address: str,
            abi: list[dict]
    ):
        self.w3 = w3
        self.address = address
        self.abi = abi
        self.contract: AsyncContract = w3.eth.contract(address=Web3.to_checksum_address(address), abi=abi)

    async def get_position_pools(self, position_id: int, fee_tiers: list[int]) -> list[str]:
        """Every factory pool between one of the position's non-base assets and the order's base
        asset, one per fee tier; zero addresses where no pool exists (the repository drops them).

        The module used to offer getPositionActualPools() for this. It was removed from the contract
        to fit EIP-170, and it was wrong anyway: it wrote pool (asset i, tier j) to slot i + j, so with
        more than one asset the slots overlapped and most pools were lost.
        """
        position = await self.contract.functions.positions(position_id).call()
        order = await self.contract.functions.orders(position[0]).call()  # [0] orderId
        base_asset = order[6]  # owner, id, whitelist, interestRate, duration, minLoan, baseAsset, ...
        assets = await self.contract.functions.getPositionAssets(position_id).call()
        factory = self.w3.eth.contract(
            address=await self.contract.functions.factory().call(), abi=FACTORY_GET_POOL_ABI
        )
        pools: list[str] = []
        for asset in assets:
            if asset.lower() == base_asset.lower():
                continue
            for fee in fee_tiers:
                pools.append(await factory.functions.getPool(asset, base_asset, fee).call())
        return pools

    async def subject_to_liquidation(self, position_id: int) -> SubjectToLiquidationDTO:
        try:
            status, liquidator, frozen_ts, liquidated, predict_timestamp = \
                await self.contract.functions.subjectToLiquidationExtended(
                    position_id
                ).call()
            logger.debug(
                f'subjectToLiquidationExtended status: {status},'
                f'liquidator: {liquidator}, '
                f'frozen_ts: {frozen_ts}, '
                f'liquidated: {liquidated}, '
                f'position_id: {position_id}, '
                f"predict_timestamp: {predict_timestamp}"
            )
        except ContractLogicError as e:
            logger.error(f"subjectToLiquidationExtended reverted for {position_id}: {e}")
            return SubjectToLiquidationDTO(False, None, None, None, False, price_unavailable=True)
        return SubjectToLiquidationDTO(
            status=status,
            frozen_ts=frozen_ts,
            liquidator=None if liquidator == ADDRESS_ZERO else liquidator,
            liquidated=liquidated,
            predict_timestamp=predict_timestamp if predict_timestamp != 0 else None,
        )

    async def underwater_since(self, position_id: int) -> int | None:
        """When the module first recorded the position worth less than its debt (0: not recorded).
        None when the module has no such getter."""
        try:
            return await self.contract.functions.positionUnderwaterSince(position_id).call()
        except (BadFunctionCallOutput, ContractLogicError):
            return None

    async def buy_quote(self, position_id: int) -> BuyQuote:
        functions = self.contract.functions
        assets = await functions.getPositionAssets(position_id).call()
        balances = await functions.getPositionBalances(position_id).call()
        debt, value = await functions.getPositionStatus(position_id).call()
        held = [a for a, b in zip(assets[1:], balances[1:]) if b > 0]  # [0] is the base asset
        # The module rounds each purchase up by one unit.
        cost = (value - balances[0]) * LIQUIDATION_BUY_BPS // 10_000 + len(held)
        return BuyQuote(assets[0], held, cost, value < debt or balances[0] + cost < debt)

    async def under_water(self, position_id: int) -> bool:
        debt, value = await self.contract.functions.getPositionStatus(position_id).call()
        return value < debt

    async def is_loss_liquidator(self, position_id: int, who: str) -> bool:
        """The lender or its keeper, whom the lender-only window does not bind."""
        order_id = (await self.contract.functions.positions(position_id).call())[0]
        owner = (await self.contract.functions.orders(order_id).call())[0]
        return who in (owner, await self.contract.functions.orderLiquidationKeeper(order_id).call())

    async def feed_doubt(self, base_asset: str, assets: list[str]) -> str | None:
        """Why the oracle's own checks do not back its feeds for these assets, or None."""
        oracle = self.w3.eth.contract(
            address=await self.contract.functions.priceOracle().call(), abi=ORACLE_STATUS_ABI
        )
        for asset in assets:
            status = await oracle.functions.status(base_asset, asset).call()
            if status in FEED_IN_DOUBT:
                return f"{FEED_IN_DOUBT[status]} for {asset}"
        return None

    async def erc223_deposit(self, who: str, asset: str) -> int:
        return await self.contract.functions.erc223deposit(who, asset).call()

    def erc20(self, address: str) -> AsyncContract:
        return self.w3.eth.contract(address=Web3.to_checksum_address(address), abi=ERC20_ABI)

    async def position_index(self) -> int:
        return await self.contract.functions.positionIndex().call()
