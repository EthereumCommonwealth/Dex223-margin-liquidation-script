import copy
import time
import asyncio
from decimal import Decimal
from loguru import logger
from typing import Iterable
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from web3 import AsyncWeb3
from web3.exceptions import ContractLogicError, Web3RPCError
from eth_account import Account
from web3.types import BlockData, HexBytes, TxReceipt

from core.contracts import BuyQuote, MarginModuleClient, is_revert
from repositories import PositionRepository, PurchaseRepository
from services.market_price import MarketPrice, NoMarketPrice
from config import settings


@dataclass
class SubjectToLiquidation:
    status: bool
    liquidator: str | None
    frozen_ts: int | None
    predict_timestamp: int | None
    liquidated: bool = False
    price_unavailable: bool = False


# Dex223MarginModule.MAX_FREEZE_DURATION. While a freeze is live the next liquidate() call completes
# the liquidation; once it has lapsed, liquidate() from anyone places a new freeze instead.
MAX_FREEZE_DURATION = 3600
# How close to lapsing a freeze is treated as unsafe to act on: the transaction lands a block or more
# after the block we decided on, so it may meet the other branch of the contract.
FREEZE_LAPSE_MARGIN = 60
# Dex223MarginModule.LENDER_WINDOW. While a position is under water, only the order owner or the
# order's keeper may complete a loss liquidation for this long (revert MM38).
LENDER_WINDOW = 24 * 3600
# Completion reverts that buying the holdings cannot help with: position closed, no longer
# liquidatable, frozen in this same block.
NOT_A_SALE_PROBLEM = ("MM22", "MM23", "MM24")
MAX_UINT256 = 2 ** 256 - 1

DAY = 24 * 3600


# The most a purchase may cost, as a share of what the market pays for the holdings.
MARKET_SHARE_BPS = 9950
# How long to leave a position alone after a purchase was refused, or for lack of ETH.
REFUSED_RETRY = 60


class TxReverted(RuntimeError):
    pass


class PurchaseRefused(Exception):
    """The pool cannot take the sale and we may not buy right now: a limit, or a price we cannot confirm."""


class LenderWindow(PurchaseRefused):
    pass


class RefusedAfterApproval(PurchaseRefused):
    """Refused after we paid for an approval, so it counts as a failed attempt."""


class NotEnoughEth(RuntimeError):
    pass


def freeze_age(subject: SubjectToLiquidation, now: int) -> int | None:
    return now - subject.frozen_ts if subject.frozen_ts else None


def freeze_lapsed(subject: SubjectToLiquidation, now: int) -> bool:
    age = freeze_age(subject, now)
    return age is not None and age > MAX_FREEZE_DURATION


def claimable(subject: SubjectToLiquidation, now: int) -> bool:
    """Liquidatable, and free for us to freeze.

    A position someone froze and then abandoned used to be skipped forever, because any non-zero
    liquidator counted as taken. The contract only gives the freezer MAX_FREEZE_DURATION.
    """
    if subject.status is not True or subject.liquidated:
        return False
    return subject.liquidator is None or freeze_lapsed(subject, now)


class LiquidatorService:
    MAX_LIQUIDATE_ATTEMPTS = 3
    MAX_TX_GAS = 16_000_000

    def __init__(
            self,
            w3: AsyncWeb3,
            mm: MarginModuleClient,
            session_factory: async_sessionmaker[AsyncSession],
    ):
        self.w3 = w3
        self.mm = mm
        self.sf = session_factory

        self.account = Account.from_key(settings.PRIVATE_KEY)
        self.from_address = self.account.address
        self.liquidate_address = settings.LIQUIDATE_ADDRESS or self.from_address
        self._nonce_lock = asyncio.Lock()
        self._chain_id = None

        # positionId -> tx_hash of freeze
        self._freeze_txs: dict[int, HexBytes] = {}
        self.frozen_positions: dict[int, int] = {}  # positionId -> block_number
        self._liquidate_attempts: dict[int, int] = {}  # positionId -> failed attempts
        # positions with a freeze or liquidation in flight. The worker runs these as background
        # tasks, so the next block must not start a second one for the same position.
        self._busy: set[int] = set()
        # positionId -> unix time: completion reverted MM38 (lender-only window), so freezing it again
        # before then only burns gas.
        self._loss_window_until: dict[int, int] = {}
        # Of those, the ones whose lender-only window the module has not started: it starts with the
        # first freeze that finds the position under water.
        self._window_not_started: set[int] = set()
        # base asset -> most this wallet pays for one position's holdings, in whole tokens
        self.buy_limits = settings.LIQUIDATION_BUY_LIMITS
        self.daily_limits = settings.LIQUIDATION_BUY_DAILY_LIMITS  # the same, over any 24 hours
        self.market = MarketPrice(settings.LIQUIDATION_PRICE_PAIRS)
        # positionId -> unix time: the pool sale reverted MM38 and we refused to buy. Until then a lapsed
        # freeze is renewed only for a purchase that would go through.
        self._sale_retry_at: dict[int, float] = {}
        self._refused_until: dict[int, float] = {}  # positionId -> when to look at a refused purchase again
        # One purchase at a time: they share the wallet's balance and its allowance to the module.
        self._buy_lock = asyncio.Lock()
        self._buys_begun = self._buys_over = 0  # only those that passed the checks and spend money
        # Positions we only look at take turns too, or many would flood the price source. Not with the lock
        # above: a purchase must not wait for them.
        self._check_lock = asyncio.Lock()
        if self.buy_limits:
            logger.info(f"Buying holdings is on for base assets {', '.join(self.buy_limits)}")

    def _in_loss_window(self, position_id: int) -> bool:
        until = self._loss_window_until.get(position_id)
        if until is None:
            return False
        if time.time() < until:
            return True
        self._loss_window_until.pop(position_id, None)
        return False

    async def frozen(self, position_id: int, block: BlockData) -> None:
        # already processed / awaiting receipt
        if (position_id in self._busy or position_id in self._freeze_txs
                or position_id in self.frozen_positions):
            return
        if self._in_loss_window(position_id) and not (
                position_id in self._window_not_started and await self.mm.under_water(position_id)):
            logger.debug(f"Position {position_id} is in the lender-only window; not freezing")
            return
        self._busy.add(position_id)
        try:
            await self._freeze(position_id, block)
        finally:
            self._busy.discard(position_id)

    async def _freeze(self, position_id: int, block: BlockData) -> None:

        subject = await self.mm.subject_to_liquidation(position_id)
        if subject.price_unavailable:
            return  # keep the stored predicted insolvency time; the next check decides
        if subject.liquidated is True:
            logger.info(f"Position {position_id} already liquidated at block {block['number']}")
            await PositionRepository(session_factory=self.sf).set_liquidated(position_id)
            return

        if not claimable(subject, block["timestamp"]):
            logger.info(f"Position {position_id} not eligible at block {block['number']}")
            await PositionRepository(session_factory=self.sf).set_predict_timestamp(
                position_id=position_id, ts=subject.predict_timestamp
            )
            return
        if subject.liquidator is not None:
            logger.warning(
                f"Freeze on position {position_id} by {subject.liquidator} has lapsed; taking it over"
            )

        # send freeze (first call freezes on your address)
        tx_hash = await self._send_liquidate_tx(position_id)
        self._freeze_txs[position_id] = tx_hash
        logger.info(f"Sent freeze tx {tx_hash.to_0x_hex()} for position {position_id}")

        # NOTE: the receipt wait must be guarded. If it raises (600s timeout, RPC error) the entry in
        # _freeze_txs used to be left behind, and the guard at the top of this method then skipped the
        # position forever - it was frozen on chain but never liquidated.
        try:
            receipt = await self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=600)
        finally:
            self._freeze_txs.pop(position_id, None)

        block_number = receipt['blockNumber']
        if receipt['status'] != 1:
            logger.error(f"Freeze tx {tx_hash.to_0x_hex()} failed for position {position_id}")
            return

        logger.info(f"Freeze tx mined in block {block_number} for position {position_id}")

        # move from queue -> frozen
        self.frozen_positions[position_id] = block_number

    async def freeze_now(self, position_id: int) -> None:
        """Start freeze without block context (used at startup)."""
        if position_id in self._freeze_txs or position_id in self.frozen_positions:
            return

        subject = await self.mm.subject_to_liquidation(position_id)
        if subject.price_unavailable:
            return
        if subject.liquidated is True:
            await PositionRepository(session_factory=self.sf).set_liquidated(position_id)
            return
        if not claimable(subject, int(time.time())):
            await PositionRepository(session_factory=self.sf).set_predict_timestamp(
                position_id, subject.predict_timestamp
            )
            return

        tx_hash = await self._send_liquidate_tx(position_id)
        self._freeze_txs[position_id] = tx_hash
        logger.info(f"[startup] Sent freeze tx {tx_hash.to_0x_hex()} for position {position_id}")

        try:
            receipt = await self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=600)
        finally:
            self._freeze_txs.pop(position_id, None)

        if receipt['status'] != 1:
            logger.error(f"[startup] Freeze tx {tx_hash.to_0x_hex()} failed for position {position_id}")
            return

        self.frozen_positions[position_id] = receipt['blockNumber']

    def to_liquidate(self, block: BlockData) -> Iterable[int]:
        to_process = copy.copy(self.frozen_positions)
        if not to_process:
            logger.debug(f"No frozen positions to liquidate block {block['number']}")
            return

        for position_id, frozen_block in to_process.items():
            if block["number"] <= frozen_block:
                continue
            yield position_id

    async def liquidate(self, position_id, block: BlockData) -> None:
        if position_id in self._busy:
            return
        self._busy.add(position_id)
        try:
            await self._liquidate(position_id, block)
        finally:
            self._busy.discard(position_id)

    async def _liquidate(self, position_id, block: BlockData) -> None:
        # NOTE: this used to `del self.frozen_positions[position_id]` first, so any failure below
        # dropped the position permanently - already frozen on chain (gas paid, liquidator rights held)
        # but never liquidated. It also called set_liquidated() straight after send_raw_transaction,
        # recording a liquidation in the DB even when the transaction reverted or was dropped.
        frozen_block = self.frozen_positions.get(position_id)
        if time.time() < self._refused_until.get(position_id, 0):
            return
        self._refused_until.pop(position_id, None)
        try:
            subject = await self.mm.subject_to_liquidation(position_id)

            if subject.price_unavailable:
                # Nothing can be sold without a price. Our freeze still stands, so stay queued.
                return

            # we check that we are the liquidator (the module records the sender, not the receiver)
            if not (subject.status is True
                    and subject.liquidator == self.from_address
                    and subject.liquidated is False):
                logger.info(f"Position {position_id} no longer liquidatable at block {block['number']}")
                self.frozen_positions.pop(position_id, None)
                self._liquidate_attempts.pop(position_id, None)
                self._sale_retry_at.pop(position_id, None)
                return

            # Once our freeze has lapsed, liquidate() only renews it. Sending it here used to be
            # recorded as a liquidation, and the open position was never looked at again.
            # The block may be minutes old: the worker waits for the receipts of its freezes first.
            now = max(block["timestamp"], await self._chain_time())
            age = freeze_age(subject, now)
            if age is not None and age > MAX_FREEZE_DURATION - FREEZE_LAPSE_MARGIN:
                if age > MAX_FREEZE_DURATION:
                    if not await self._worth_a_freeze(position_id, now):
                        return  # still queued, so the next block decides
                    logger.warning(f"Our freeze on position {position_id} has lapsed; renewing it")
                    self.frozen_positions.pop(position_id, None)
                    self._liquidate_attempts.pop(position_id, None)
                    await self._freeze(position_id, {**block, "timestamp": now})
                # else: too close to call; still queued, so the next block decides
                return

            receipt = await self._complete(position_id)
            if self.mm.only_froze(position_id, receipt):
                logger.warning(f"Position {position_id} was only frozen again; completing it next")
                self.frozen_positions[position_id] = receipt["blockNumber"]
                self._liquidate_attempts.pop(position_id, None)
                return

            # only now is the position genuinely liquidated
            await PositionRepository(session_factory=self.sf).set_liquidated(position_id)
            self.frozen_positions.pop(position_id, None)
            self._liquidate_attempts.pop(position_id, None)
            self._sale_retry_at.pop(position_id, None)
            logger.info(f"Liquidated position {position_id} in block {receipt['blockNumber']}")
        except Exception as e:
            if isinstance(e, (PurchaseRefused, NotEnoughEth)):
                self._refused_until[position_id] = time.time() + REFUSED_RETRY
                if not isinstance(e, RefusedAfterApproval):
                    # Nothing was sent, so this is no failed attempt. The position stays queued: giving it up
                    # would leave it alone until our freeze lapses, an hour for what may be a moment's outage.
                    if frozen_block is not None:  # renewing the freeze took it out
                        self.frozen_positions[position_id] = frozen_block
                    logger.warning(f"Position {position_id} has to wait: {e}")
                    return
            if "MM38" in str(e):
                # The sale would leave the lender short, and for LENDER_WINDOW after the module first
                # recorded that, only the lender or its keeper may do it. Retrying, or re-freezing
                # every hour, cannot succeed before then.
                until = await self._loss_window_end(position_id)
                self._loss_window_until[position_id] = until
                self.frozen_positions.pop(position_id, None)
                self._liquidate_attempts.pop(position_id, None)
                self._sale_retry_at.pop(position_id, None)
                logger.warning(
                    f"Position {position_id} would leave the lender short: lender-only window (MM38). "
                    f"Not retrying before {time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(until))} UTC"
                )
                return
            attempts = self._liquidate_attempts.get(position_id, 0) + 1
            self._liquidate_attempts[position_id] = attempts
            if attempts >= self.MAX_LIQUIDATE_ATTEMPTS:
                logger.error(
                    f"Giving up on position {position_id} after {attempts} attempts: {e}"
                )
                self.frozen_positions.pop(position_id, None)
                self._liquidate_attempts.pop(position_id, None)
            else:
                # keep it queued so the next block retries, capped so a permanently reverting
                # position cannot burn gas forever
                if frozen_block is not None:
                    self.frozen_positions[position_id] = frozen_block
                logger.error(
                    f"Error liquidating position {position_id} "
                    f"(attempt {attempts}/{self.MAX_LIQUIDATE_ATTEMPTS}): {e}"
                )

    async def _worth_a_freeze(self, position_id: int, now: int) -> bool:
        """False while a purchase is under way, PurchaseRefused while a new freeze would only burn gas
        because neither way to close the position is open."""
        if time.time() < self._sale_retry_at.get(position_id, 0):
            # A freeze that finds the position under water starts the lender-only window.
            starts_window = (await self.mm.underwater_since(position_id) == 0
                             and await self.mm.under_water(position_id))
            if not starts_window:
                async with self._check_lock:
                    # What is left to spend is only known once a purchase is over, and until then it should
                    # not have to share the price source.
                    begun = self._buys_begun
                    if begun != self._buys_over:
                        return False
                    if await self._offer(position_id, now) is None:
                        raise PurchaseRefused("nothing we buy")
                    if begun != self._buys_begun:
                        return False
        self._sale_retry_at.pop(position_id, None)
        return True

    async def _loss_window_end(self, position_id: int) -> int:
        now = int(time.time())
        since = await self.mm.underwater_since(position_id)
        if since is None:
            return now + LENDER_WINDOW
        if since > 0:
            end = since + LENDER_WINDOW
        else:
            # Not recorded: the position was above its debt when we froze it, and the reverted
            # completion recorded nothing. frozen() goes ahead early if it goes under water.
            self._window_not_started.add(position_id)
            return now + LENDER_WINDOW
        self._window_not_started.discard(position_id)
        return max(end, now + FREEZE_LAPSE_MARGIN)

    async def _complete(self, position_id: int) -> TxReceipt:
        """Close a position we froze: sell its holdings into the Dex223 pool or, when that cannot be
        done and the operator allows it, buy them from the position ourselves."""
        # _sale_retry_at changes only when the sale gave an answer: a provider error is none.
        async def sale_works() -> None:
            self._sale_retry_at.pop(position_id, None)

        try:
            tx_hash = await self._send_liquidate_tx(position_id, sale_works)
        except NotEnoughEth:
            self._sale_retry_at.pop(position_id, None)  # raised after an estimate that went through
            raise
        except ContractLogicError as sale_error:
            short = "MM38" in str(sale_error)
            if is_revert(sale_error) and not short:
                self._sale_retry_at.pop(position_id, None)
            if (not self.buy_limits or not is_revert(sale_error)
                    or any(code in str(sale_error) for code in NOT_A_SALE_PROBLEM)):
                raise
            logger.warning(f"Position {position_id} cannot be sold into the pool ({sale_error})")
            if short:
                # Before buying, so that no failure there can lose it.
                if self._sale_retry_at.get(position_id, 0) <= time.time():
                    self._sale_retry_at[position_id] = time.time() + DAY
                try:
                    self._sale_retry_at[position_id] = await self._loss_window_end(position_id)
                except Exception as e:  # only refines the time, so no reason not to buy
                    logger.warning(f"Could not read the lender-only window of position {position_id}: {e!r}")
            try:
                receipt = await self._buy_and_liquidate(position_id)
            except LenderWindow:
                if short:
                    raise sale_error  # that has its own, longer wait
                raise
            if receipt is None:
                raise
            return receipt
        return await self._mined(tx_hash, f"liquidation of position {position_id}")

    async def _buy_and_liquidate(self, position_id: int) -> TxReceipt | None:
        """Buy all of the position's holdings and close it, in one transaction, so nobody can take the
        reward in between. None when there is nothing we ever buy, PurchaseRefused when not now."""
        approvals: list[HexBytes] = []
        async with self._buy_lock:
            try:
                now = await self._require_live_freeze(position_id)
                return await self._buy(position_id, now, approvals)
            except (PurchaseRefused, NotEnoughEth) as e:
                if approvals:
                    raise RefusedAfterApproval(f"after an approval: {e}") from e
                raise
            finally:
                self._buys_over = self._buys_begun

    async def _chain_time(self) -> int:
        return (await self.w3.eth.get_block("latest"))["timestamp"]

    async def _require_live_freeze(self, position_id: int) -> int:
        """The current block's time. Waiting for another purchase can outlast our freeze, and without one
        the approvals would be paid for nothing."""
        now = await self._chain_time()
        subject = await self.mm.subject_to_liquidation(position_id)
        age = freeze_age(subject, now)
        if (subject.status is not True or subject.liquidated or subject.liquidator != self.from_address
                or age is None or age > MAX_FREEZE_DURATION - FREEZE_LAPSE_MARGIN):
            raise PurchaseRefused("our freeze does not stand any more")
        return now

    async def _offer(self, position_id: int, now: int) -> tuple[BuyQuote, int, int] | None:
        """The holdings and the most we would pay for them now, with the base asset's unit. Only reads.
        None when there is nothing we ever buy, PurchaseRefused when not now."""
        quote = await self.mm.buy_quote(position_id)
        base = quote.base_asset
        if not quote.assets or base not in self.buy_limits:
            return None
        await self._require_may_buy(position_id, quote, now)

        token = self.mm.erc20(base)
        unit = 10 ** await token.functions.decimals().call()
        spent = await PurchaseRepository(session_factory=self.sf).spent(
            base, int(time.time()) - DAY, excluding=position_id)
        most = {
            "the limit for one position": int(self.buy_limits[base] * unit),
            "what is left of the daily limit": int(self.daily_limits[base] * unit) - spent,
            "what the wallet holds": await token.functions.balanceOf(self.from_address).call(),
            # A little below the market, so that a small dip while the approvals are mined does not waste them.
            "what the market backs": await self._market_worth(quote, unit) * MARKET_SHARE_BPS // 10_000,
        }
        for what, amount in most.items():
            if quote.cost > amount:
                raise PurchaseRefused(f"it costs {quote.cost} of {base}, more than {what} ({amount})")
        # 2% above the quote for price moves until the transaction is mined, never above any of those.
        return quote, min(quote.cost * 102 // 100, *most.values()), unit

    async def _buy(self, position_id: int, now: int, approvals: list[HexBytes]) -> TxReceipt | None:
        offer = await self._offer(position_id, now)
        if offer is None:
            return None
        self._buys_begun += 1
        quote, cap, unit = offer
        base = quote.base_asset
        token = self.mm.erc20(base)
        purchases = PurchaseRepository(session_factory=self.sf)

        # liquidateBuy takes no maximum price, so the allowance is the maximum.
        allowance = await token.functions.allowance(self.from_address, self.mm.contract.address).call()
        if not quote.cost <= allowance <= cap:
            if allowance > 0:  # USDT refuses to change a standing allowance
                await self._approve(token, 0, approvals)
            await self._approve(token, cap, approvals)
            # Mining the approvals can take minutes. The module charges its price of that moment, up to
            # the allowance, so the allowance is what the market has to back. The holdings and the state of
            # their feeds may have changed too.
            quote = await self.mm.buy_quote(position_id)
            if not quote.assets:
                raise PurchaseRefused("its holdings are gone")
            await self._require_may_buy(position_id, quote, now)
            worth = await self._market_worth(quote, unit)
            if not quote.cost <= cap <= worth:
                raise PurchaseRefused(f"prices moved: it now costs {quote.cost} of {base}, {cap} is approved "
                                      f"and the market pays {worth}")

        # An amount above the holding buys all of it, so a deposit made meanwhile leaves no rest.
        encode = self.mm.contract.encode_abi
        calls = [encode("liquidateBuy", args=[position_id, a, MAX_UINT256]) for a in quote.assets]
        calls.append(encode("liquidate", args=[position_id, self.liquidate_address]))

        # Recorded just before it is broadcast, so a crash or a lost receipt cannot hide a purchase from
        # the daily limit. Taken back only when this attempt certainly spent nothing, and no earlier one
        # may have.
        first = False

        async def record() -> None:
            nonlocal first
            first = await purchases.reserve(position_id, base, cap, int(time.time()))

        try:
            tx_hash = await self.send(self.mm.contract.functions.multicall(calls), record)
            logger.info(f"Buying the holdings of position {position_id} for about {quote.cost} of {base}")
            return await self._mined(tx_hash, f"purchase and liquidation of position {position_id}")
        except (TxReverted, Web3RPCError) as e:
            if first and (isinstance(e, TxReverted) or "insufficient funds" in str(e)):
                await purchases.release(position_id)
            raise

    async def _require_may_buy(self, position_id: int, quote: BuyQuote, now: int) -> None:
        base = quote.base_asset
        if quote.leaves_loss and not await self._may_realize_loss(position_id, now):
            raise LenderWindow("lender-only window")
        doubt = await self.mm.feed_doubt(base, quote.assets)
        if doubt:
            # We would pay the feed's price, and the pool refusing it may be the pool being right.
            raise PurchaseRefused(f"the oracle reports {doubt}")
        if await self.mm.erc223_deposit(self.from_address, base):
            # The module takes the price from there, and does not fall back to the allowance.
            raise PurchaseRefused(
                f"withdraw this wallet's ERC-223 deposit of {base} from the module first (withdraw223)")

    async def _market_worth(self, quote: BuyQuote, unit: int) -> int:
        """What the holdings would sell for on the market, in units of the base asset."""
        try:
            _, base_ask = await self.market.usd(quote.base_asset)
            usd = Decimal(0)
            for asset, amount in zip(quote.assets, quote.amounts):
                listed = await self._listed_version(asset)
                if listed is None:
                    # Worth nothing to us, but no reason to refuse: a borrower could add a speck of any
                    # allowed token to keep us from buying the rest.
                    continue
                bid, _ = await self.market.usd(listed)
                usd += Decimal(amount) / 10 ** await self.mm.erc20(asset).functions.decimals().call() * bid
        except NoMarketPrice as e:
            raise PurchaseRefused(f"no market price ({e})") from e
        return int(usd / base_ask * unit)

    async def _listed_version(self, asset: str) -> str | None:
        """The address with a price pair: the asset itself, or the ERC-20 version of an ERC-223 token."""
        if asset in self.market.pairs:
            return asset
        feed = await self.mm.price_feed(asset)
        return feed.token if feed is not None and feed.token in self.market.pairs else None

    async def _may_realize_loss(self, position_id: int, now: int) -> bool:
        since = await self.mm.underwater_since(position_id)
        if since and now >= since + LENDER_WINDOW:
            return True
        return await self.mm.is_loss_liquidator(position_id, self.from_address)

    async def _approve(self, token, amount: int, sent: list[HexBytes]) -> None:
        tx_hash = await self.send(token.functions.approve(self.mm.contract.address, amount))
        sent.append(tx_hash)
        await self._mined(tx_hash, f"approval of {amount} of {token.address}")

    async def _mined(self, tx_hash: HexBytes, what: str) -> TxReceipt:
        logger.info(f"Sent {what}: tx {tx_hash.to_0x_hex()}")
        receipt = await self.w3.eth.wait_for_transaction_receipt(tx_hash, timeout=600)
        if receipt['status'] != 1:
            raise TxReverted(f"{what} reverted: tx {tx_hash.to_0x_hex()}")
        return receipt

    async def _send_liquidate_tx(self, position_id: int, before_broadcast=None) -> HexBytes:
        return await self.send(
            self.mm.contract.functions.liquidate(position_id, self.liquidate_address), before_broadcast
        )

    async def send(self, call, before_broadcast=None) -> HexBytes:
        """before_broadcast runs once the transaction is signed, when only sending it is left."""
        if self._chain_id is None:
            self._chain_id = await self.w3.eth.chain_id

        # The nonce comes from the node every time, and estimating, signing and sending all happen
        # under the lock. A local counter was reserved before estimate_gas: when the estimate reverted
        # (MM23, MM38, ...) the counter still advanced, every later transaction carried a nonce above
        # the chain's next one, and none was ever mined (Sepolia, 2026-11-18: positions 50 and 51
        # re-sent every ~13 min while pending stayed at 60).
        async with self._nonce_lock:
            nonce = await self.w3.eth.get_transaction_count(self.from_address, "pending")

            max_priority_fee, hist = await asyncio.gather(
                self.w3.eth.max_priority_fee,
                self.w3.eth.fee_history(1, "latest", [10]),
            )

            priority_fee = max_priority_fee + 2_000_000_000  # +2 gwei
            base_fee = hist["baseFeePerGas"][-1]

            # A fixed 50M limit exceeds the per-transaction cap (EIP-7825, 2**24) and makes the node
            # demand 50M * maxFeePerGas up front, so every freeze and liquidation was rejected.
            estimate = await call.estimate_gas({"from": self.from_address})
            gas = min(estimate * 13 // 10, self.MAX_TX_GAS)

            # Room for the base fee to double. Only the actual base fee is charged, but the node wants the
            # maximum in the wallet, so a wallet that has less gets less room. Not less than a quarter: one
            # transaction stuck below the base fee would hold up every later one of this wallet.
            balance = await self.w3.eth.get_balance(self.from_address)
            max_fee = min(2 * base_fee + priority_fee, balance // gas)
            least = base_fee * 5 // 4 + priority_fee
            if max_fee < least:
                logger.error(f"Low balance: {self.from_address} holds {balance} wei and needs {gas * least} for "
                             f"this transaction. Nothing is sent until it is topped up or gas gets cheaper")
                raise NotEnoughEth("the wallet has too little ETH for gas")

            tx = await call.build_transaction({
                "from": self.from_address,
                "nonce": nonce,
                "maxPriorityFeePerGas": priority_fee,
                "maxFeePerGas": max_fee,
                "gas": gas,
                "chainId": self._chain_id,
            })

            signed = self.w3.eth.account.sign_transaction(tx, private_key=settings.PRIVATE_KEY)
            if before_broadcast is not None:
                await before_broadcast()
            return await self.w3.eth.send_raw_transaction(signed.raw_transaction)
