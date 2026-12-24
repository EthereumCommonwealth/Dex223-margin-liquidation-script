from __future__ import annotations
from dataclasses import dataclass

from loguru import logger
from web3 import AsyncWeb3, Web3
from web3.contract import AsyncContract
from web3.exceptions import BadFunctionCallOutput, ContractLogicError
from web3.logs import DISCARD
from web3.types import BlockData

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

ORACLE_FEED_ABI = [
    {"type": "function", "name": "tokens", "stateMutability": "view",
     "inputs": [{"name": "", "type": "address"}],
     "outputs": [{"name": n, "type": t} for n, t in (
         ("token", "address"), ("feed", "address"), ("feedMaxAge", "uint32"), ("feedDecimals", "uint8"),
         ("tokenDecimals", "uint8"), ("second", "address"), ("secondMaxAge", "uint32"),
         ("maxDeviationBps", "uint16"))]},
    {"type": "function", "name": "incidents", "stateMutability": "view",
     "inputs": [{"name": "", "type": "address"}],
     "outputs": [{"name": n, "type": "uint64"} for n in ("since", "lastSeen", "blindSince")]},
    {"type": "function", "name": "converter", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": "", "type": "address"}]},
    {"type": "function", "name": "poke", "stateMutability": "nonpayable",
     "inputs": [{"name": "token", "type": "address"}], "outputs": []},
]
CONVERTER_ABI = [
    {"type": "function", "name": name, "stateMutability": "view",
     "inputs": [{"name": "token", "type": "address"}], "outputs": [{"name": "", "type": "address"}]}
    for name in ("getERC20OriginFor", "getERC20WrapperFor")
]
# AnchoredOracle.MAX_PRICE_E18, in whole dollars.
MAX_PRICE = 10 ** 18
FEED_ABI = [
    {"type": "function", "name": "latestRoundData", "stateMutability": "view", "inputs": [],
     "outputs": [{"name": n, "type": t} for n, t in (
         ("roundId", "uint80"), ("answer", "int256"), ("startedAt", "uint256"), ("updatedAt", "uint256"),
         ("answeredInRound", "uint80"))]}
]


def is_revert(error: ContractLogicError) -> bool:
    """The contract refused. web3 raises the same type for some provider errors (rate limits, for
    example), which must not be mistaken for an answer from the contract."""
    return (isinstance(error.data, str) and error.data.startswith("0x")
            or error.message == "execution reverted")


@dataclass
class PriceFeed:
    """The feed AnchoredOracle uses for a token, and the last report that it is down."""
    token: str  # the ERC-20 address it is stored under
    feed: str
    max_age: int
    decimals: int
    last_report: int


# Dex223MarginModule.LIQUIDATION_BUY_BPS (private there): liquidateBuy() charges this share of the
# liquidation price.
LIQUIDATION_BUY_BPS = 9700


@dataclass
class BuyQuote:
    """What liquidateBuy() would charge for everything a position holds besides the base asset."""
    base_asset: str
    assets: list[str]
    amounts: list[int]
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

    def only_froze(self, position_id: int, receipt) -> bool:
        """A liquidate() that met a lapsed freeze: it succeeds, but places a new freeze and closes nothing."""
        logs = self.contract.events.PositionFrozen().process_receipt(receipt, errors=DISCARD)
        return any(log["address"] == self.contract.address and log["args"]["positionId"] == position_id
                   for log in logs)

    async def buy_quote(self, position_id: int) -> BuyQuote:
        functions = self.contract.functions
        assets = await functions.getPositionAssets(position_id).call()
        balances = await functions.getPositionBalances(position_id).call()
        debt, value = await functions.getPositionStatus(position_id).call()
        bought = [(a, b) for a, b in zip(assets[1:], balances[1:]) if b > 0]  # [0] is the base asset
        held, amounts = [a for a, _ in bought], [b for _, b in bought]
        # The module rounds each purchase up by one unit.
        cost = (value - balances[0]) * LIQUIDATION_BUY_BPS // 10_000 + len(held)
        return BuyQuote(assets[0], held, amounts, cost, value < debt or balances[0] + cost < debt)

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
        oracle = await self._oracle(ORACLE_STATUS_ABI)
        for asset in assets:
            status = await oracle.functions.status(base_asset, asset).call()
            if status in FEED_IN_DOUBT:
                return f"{FEED_IN_DOUBT[status]} for {asset}"
        return None

    async def _oracle(self, abi: list[dict]) -> AsyncContract:
        # Read every time: the module's owner may be able to change it.
        return self.w3.eth.contract(address=await self.contract.functions.priceOracle().call(), abi=abi)

    async def assets_of(self, position_id: int) -> list[str]:
        return await self.contract.functions.getPositionAssets(position_id).call()

    async def oracle_has_feeds(self) -> bool:
        """False for the oracle of a module from before AnchoredOracle."""
        try:
            await (await self._oracle(ORACLE_FEED_ABI)).functions.tokens(ADDRESS_ZERO).call()
            return True
        except BadFunctionCallOutput:
            return False
        except ContractLogicError as e:
            if not is_revert(e):
                raise
            return False

    async def price_feed(self, token: str) -> PriceFeed | None:
        """The feed for either version of a token. None when the oracle has none for it."""
        oracle = await self._oracle(ORACLE_FEED_ABI)
        config = await oracle.functions.tokens(token).call()
        if config[1] == ADDRESS_ZERO:  # stored under the ERC-20 address only
            converter = self.w3.eth.contract(
                address=await oracle.functions.converter().call(), abi=CONVERTER_ABI)
            erc20 = await converter.functions.getERC20OriginFor(token).call()
            if erc20 == ADDRESS_ZERO:
                erc20 = await converter.functions.getERC20WrapperFor(token).call()
            if erc20 == ADDRESS_ZERO:
                return None
            token, config = erc20, await oracle.functions.tokens(erc20).call()
            if config[1] == ADDRESS_ZERO:
                return None
        incident = await oracle.functions.incidents(token).call()
        return PriceFeed(token, config[1], config[2], config[3], incident[1])

    async def feed_is_down(self, feed: PriceFeed, block: BlockData) -> bool:
        """As AnchoredOracle sees it (_feedPrice): no answer, or one that is not a usable price or not
        fresh. A wrong yes costs only gas, because poke() checks again."""
        contract = self.w3.eth.contract(address=feed.feed, abi=FEED_ABI)
        try:
            _, answer, _, updated_at, _ = await contract.functions.latestRoundData().call(
                block_identifier=block["number"])  # a newer answer would look dated in the future
        except BadFunctionCallOutput:
            return True
        except ContractLogicError as e:
            if not is_revert(e) and not any(m in str(e) for m in ("invalid opcode", "out of gas")):
                raise
            return True
        now = block["timestamp"]
        return (not 0 < answer <= MAX_PRICE * 10 ** feed.decimals
                or not 0 < updated_at <= now or now - updated_at > feed.max_age)

    async def poke(self, token: str):
        return (await self._oracle(ORACLE_FEED_ABI)).functions.poke(token)

    async def erc223_deposit(self, who: str, asset: str) -> int:
        return await self.contract.functions.erc223deposit(who, asset).call()

    def erc20(self, address: str) -> AsyncContract:
        return self.w3.eth.contract(address=Web3.to_checksum_address(address), abi=ERC20_ABI)

    async def position_index(self) -> int:
        return await self.contract.functions.positionIndex().call()
