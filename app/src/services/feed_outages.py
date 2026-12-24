from __future__ import annotations
import asyncio

from loguru import logger
from web3.exceptions import BadFunctionCallOutput, ContractLogicError

from core.contracts import MarginModuleClient, PriceFeed
from services.pools import PoolService

CHECK_EVERY = 60  # seconds
# The oracle treats reports more than 15 minutes apart as separate outages and starts its wait again.
REPORT_EVERY = 300


class FeedOutageReporter:
    """Tells the oracle while a price feed is down (AnchoredOracle.poke).

    Without these reports the oracle never switches to a token's second source, and its owner has to wait two
    days to replace a dead feed. They must go on after the switch: when they stop, liquidations have no price
    again. So this follows the feeds of every open position, not only positions that have no price.
    """

    def __init__(self, mm: MarginModuleClient, pools: PoolService, send):
        self.mm = mm
        self.pools = pools
        self.send = send  # LiquidatorService.send
        self._reported: dict[str, int] = {}  # token -> chain time of the last report we sent

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except (BadFunctionCallOutput, ContractLogicError) as e:
                # Modules before AnchoredOracle have an oracle without feeds.
                logger.debug(f"Price feeds could not be read from the oracle: {e!r}")
            except Exception as e:
                logger.warning(f"Price feed check failed, continuing: {e!r}")
            await asyncio.sleep(CHECK_EVERY)

    async def check(self) -> None:
        tokens: set[str] = set()
        for pid in await self.pools.open_positions():
            tokens.update(await self.mm.assets_of(pid))
        if not tokens:
            return
        feeds: dict[str, PriceFeed] = {}  # both versions of a token share one
        for token in sorted(tokens):
            feed = await self.mm.price_feed(token)
            if feed is not None:
                feeds[feed.token] = feed

        now = (await self.mm.w3.eth.get_block("latest"))["timestamp"]
        for token, feed in feeds.items():
            if not await self.mm.feed_is_down(feed, now):
                if self._reported.pop(token, None) is not None:
                    logger.info(f"The price feed of {token} works again")
                continue
            # Someone else's report counts as well, and so does ours that is not mined yet.
            if now - max(feed.last_report, self._reported.get(token, 0)) < REPORT_EVERY:
                continue
            try:
                tx_hash = await self.send(await self.mm.poke(token))
            except Exception as e:
                logger.error(f"Could not report that the price feed of {token} is down: {e!r}")
                continue
            self._reported[token] = now
            logger.warning(f"The price feed of {token} is down; reported to the oracle: tx {tx_hash.to_0x_hex()}")
