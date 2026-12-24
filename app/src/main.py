import asyncio
from web3 import AsyncWeb3
from web3.middleware import ExtraDataToPOAMiddleware
from loguru import logger

from config import settings
from core.logger import setup_logger
from core.retrying_provider import RetryingHTTPProvider
from core.utils.w3 import load_abi
from core.contracts import MarginModuleClient
from core.topics import TopicsRegistry
from core.db import SessionFactory

from services.block_poller import BlockPoller
from services.positions import PositionService
from services.pools import PoolService
from services.event_orchestrator import EventOrchestrator
from services.liquidator import LiquidatorService
from services.feed_outages import FeedOutageReporter
from services.startup_initializer import StartupInitializer

HANDLE_BLOCK_ATTEMPTS = 5

ASSET_EVENTS = ["NewAsset", "AssetRemoved"]
POOL_EVENTS = ["Initialize", "Swap", "Mint", "Burn", "Collect"]

setup_logger()


async def main():
    provider = RetryingHTTPProvider(settings.HTTP_RPC_URL)
    w3 = AsyncWeb3(provider)
    w3.middleware_onion.inject(ExtraDataToPOAMiddleware, layer=0)

    mm_abi = load_abi(settings.ABI_PATH / "margin_module.json")
    pool_abi = load_abi(settings.ABI_PATH / "pool.json")
    mm = MarginModuleClient(w3, settings.MARGIN_MODULE_ADDRESS, mm_abi)

    topics = TopicsRegistry(mm_abi=mm_abi, pool_abi=pool_abi, asset_events=ASSET_EVENTS, pool_events=POOL_EVENTS)

    queue: asyncio.Queue = asyncio.Queue()
    poller = BlockPoller(w3, queue)

    # services receive a session factory and open a session for each call
    pos_service = PositionService(SessionFactory, mm)
    pool_service = PoolService(SessionFactory)

    orchestrator = EventOrchestrator(
        w3=w3, topics=topics, mm=mm, positions=pos_service, pools=pool_service
    )
    liquidator = LiquidatorService(w3=w3, mm=mm, session_factory=SessionFactory)

    feed_outages = FeedOutageReporter(mm=mm, pools=pool_service, send=liquidator.send)

    # Initialization of all positions
    initializer = StartupInitializer(
        mm=mm,
        session_factory=SessionFactory,
        pos_service=pos_service,
        liquidator=liquidator,
        concurrency=8
    )
    await initializer.run()

    background: set[asyncio.Task] = set()

    def spawn(coro) -> None:
        task = asyncio.create_task(coro)
        background.add(task)
        task.add_done_callback(background.discard)

    async def act(ids, block):
        # parallel: each call has its own session/connection
        fr = await asyncio.gather(*(liquidator.frozen(pid, block) for pid in ids), return_exceptions=True)
        for r in fr:
            if isinstance(r, Exception):
                logger.warning(f"freeze task error: {r!r}")

        liq = await asyncio.gather(
            *(liquidator.liquidate(pid, block) for pid in liquidator.to_liquidate(block)),
            return_exceptions=True
        )
        for r in liq:
            if isinstance(r, Exception):
                logger.warning(f"liquidate task error: {r!r}")

    async def worker():
        while True:
            block = await queue.get()
            try:
                # on-chain part with retracements.
                # NOTE: this retry used to be unbounded (`while True`). A deterministic failure - an
                # undecodable log, a persistent DB error - wedged the worker on a single block forever
                # while the poller kept filling the queue, so no position was ever liquidated again and
                # memory grew without limit. Skipping a block is recoverable: PoolRepository.
                # find_positions() also unions an "overdue" query on predict_check_timestamp, so
                # positions are still picked up on a later block even if this one's events are lost.
                ids = []
                for attempt in range(1, HANDLE_BLOCK_ATTEMPTS + 1):
                    try:
                        ids = [pid async for pid in orchestrator.handle_block(block)]
                        break
                    except Exception as e:
                        logger.exception(
                            f"handle_block failed on {block['number']} "
                            f"(attempt {attempt}/{HANDLE_BLOCK_ATTEMPTS}): {e}"
                        )
                        if attempt == HANDLE_BLOCK_ATTEMPTS:
                            logger.error(
                                f"Giving up on block {block['number']} after "
                                f"{HANDLE_BLOCK_ATTEMPTS} attempts; continuing so the queue drains. "
                                f"Positions remain reachable via the overdue check."
                            )
                        else:
                            await asyncio.sleep(1.0)

                # Freezes and liquidations wait up to 600 s for their receipts. Awaiting them here
                # stalled the worker for every slow or dropped transaction while the poller kept
                # queueing blocks (Sepolia, 2026-11-18: 10,000 blocks behind, and the RPC no longer
                # served logs for blocks that old). They run in the background instead; the
                # liquidator's in-flight guard keeps a later block from starting a second one.
                spawn(act(ids, block))
            finally:
                queue.task_done()

    await asyncio.gather(poller.run(), worker(), feed_outages.run())


if __name__ == "__main__":
    asyncio.run(main())
