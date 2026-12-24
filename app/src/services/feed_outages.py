from __future__ import annotations
import asyncio

from loguru import logger
from web3.exceptions import TransactionNotFound
from web3.types import BlockData, HexBytes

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
        self._reported: dict[str, tuple[int, HexBytes]] = {}  # token -> chain time and tx of our last report

    async def run(self) -> None:
        while True:
            try:
                await self.check()
            except Exception as e:
                logger.warning(f"Price feed check failed, continuing: {e!r}")
            await asyncio.sleep(CHECK_EVERY)

    async def check(self) -> None:
        if not await self.mm.oracle_has_feeds():
            return
        tokens: set[str] = set()
        for pid in await self.pools.open_positions():
            try:
                tokens.update(await self.mm.assets_of(pid))
            except Exception as e:
                logger.warning(f"Could not read what position {pid} holds: {e!r}")
        block = await self.mm.w3.eth.get_block("latest")
        done: set[str] = set()  # both versions of a token share a feed
        for token in sorted(tokens):
            # One token that cannot be read must not stop the reports for the others.
            try:
                feed = await self.mm.price_feed(token)
                if feed is not None and feed.token not in done:
                    done.add(feed.token)
                    await self._check_feed(feed, block)
            except Exception as e:
                logger.warning(f"Could not check or report the price feed of {token}: {e!r}")

    async def _check_feed(self, feed: PriceFeed, block: BlockData) -> None:
        token, now = feed.token, block["timestamp"]
        if not await self.mm.feed_is_down(feed, block):
            if self._reported.pop(token, None) is not None:
                logger.info(f"The price feed of {token} works again")
            return
        # Someone else's report counts as well, and so does ours that is not mined yet.
        sent_at, sent = self._reported.get(token, (0, None))
        if now - max(feed.last_report, sent_at) < REPORT_EVERY:
            return
        if sent is not None and await self._is_pending(sent):
            # Another one would only queue behind it, and liquidations behind both.
            logger.error(f"The report that the price feed of {token} is down is still not mined: "
                         f"tx {sent.to_0x_hex()}")
            return
        tx_hash = await self.send(await self.mm.poke(token))
        self._reported[token] = now, tx_hash
        logger.warning(f"The price feed of {token} is down; reported to the oracle: tx {tx_hash.to_0x_hex()}")

    async def _is_pending(self, tx_hash: HexBytes) -> bool:
        try:
            return (await self.mm.w3.eth.get_transaction(tx_hash)).get("blockNumber") is None
        except TransactionNotFound:
            return False  # dropped
