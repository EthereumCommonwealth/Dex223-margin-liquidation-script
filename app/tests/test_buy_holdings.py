"""
When the Dex223 pool cannot take a liquidation's sale, the service may buy the holdings itself
(liquidateBuy), within the operator's limits. It spends the operator's money, so what it must not do
matters as much as what it does.
"""
import os

os.environ.setdefault("HTTP_RPC_URL", "http://localhost:8545")
os.environ.setdefault(
    "PRIVATE_KEY", "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"
)
os.environ.setdefault("MARGIN_MODULE_ADDRESS", "0x5D63230470AB553195dfaf794de3e94C69d150f9")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")

import asyncio  # noqa: E402
import time  # noqa: E402
from decimal import Decimal  # noqa: E402

import pytest  # noqa: E402
from hexbytes import HexBytes  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from web3 import AsyncWeb3  # noqa: E402
from web3.exceptions import ContractLogicError, Web3RPCError  # noqa: E402

from config import Settings, settings  # noqa: E402
from core.contracts import BuyQuote, MarginModuleClient, PriceFeed  # noqa: E402
from core.utils.w3 import load_abi  # noqa: E402
from services import liquidator as liq_mod  # noqa: E402
from services.market_price import NoMarketPrice  # noqa: E402
from services.liquidator import (  # noqa: E402
    LENDER_WINDOW, MAX_UINT256, LiquidatorService, SubjectToLiquidation,
)

US = "0x0000000000000000000000000000000000000009"
RECEIVER = "0x0000000000000000000000000000000000000077"
BASE = "0xFC86A38E97F63852B49b61d44Eee4f937251ae1A"
WETH = "0xb16F35c0Ae2912430DAc15764477E179D9B9EbEa"
BLOCK = {"number": 51, "timestamp": 100}
FROZEN = SubjectToLiquidation(status=True, liquidator=US, frozen_ts=1, predict_timestamp=None)


class Hash(bytes):
    def to_0x_hex(self):
        return "0x" + self.hex()


class View:
    def __init__(self, value):
        self.value = value

    async def call(self):
        return self.value


class Token:
    address = BASE

    def __init__(self, balance, allowance):
        self.balance, self.allowed = balance, allowance
        self.functions = self

    def decimals(self):
        return View(6)

    def balanceOf(self, _):
        return View(self.balance)

    def allowance(self, *_):
        return View(self.allowed)

    def approve(self, spender, amount):
        return "approve", amount


class Repo:
    liquidated: list = []

    def __init__(self, session_factory=None):
        pass

    async def set_liquidated(self, pid):
        Repo.liquidated.append(pid)

    async def set_predict_timestamp(self, position_id, ts=None):
        raise AssertionError("the stored prediction must not be touched")


class Purchases:
    rows: dict = {}

    def __init__(self, session_factory=None):
        pass

    async def spent(self, base, since, *, excluding):
        return sum(a for p, (b, a, at) in Purchases.rows.items() if b == base and at > since and p != excluding)

    async def reserve(self, pid, base, amount, at):
        first = pid not in Purchases.rows
        Purchases.rows[pid] = (base, amount, at)
        return first

    async def release(self, pid):
        del Purchases.rows[pid]


class Market:
    def __init__(self, prices):
        self.prices = prices
        self.pairs = {token: "XUSD" for token in prices}

    async def usd(self, token):
        if token not in self.prices:
            raise NoMarketPrice(token)
        price = self.prices[token]
        price = price.pop(0) if len(price) > 1 else price[0]
        return price, price


def build(monkeypatch, *, sale_error="execution reverted: MM21", limit="5000", cost=1_000_000_000,
          balance=10_000_000_000, allowance=0, leaves_loss=False, since=0, buy_error=None,
          lender=False, doubt=None, deposit=0, sale_data="0x08c379a0", under_water=False,
          daily="100000", bought=(), prices=None, lost_receipt=False, broadcast_error=None, erc20=None,
          later_costs=(), logs=(),
          subject=FROZEN, assets=(WETH,), status=1):
    monkeypatch.setattr(liq_mod, "PositionRepository", Repo)
    monkeypatch.setattr(liq_mod, "PurchaseRepository", Purchases)
    Repo.liquidated = []
    Purchases.rows = dict(bought)
    svc = LiquidatorService.__new__(LiquidatorService)
    svc.sf = None
    svc.from_address, svc.liquidate_address = US, RECEIVER
    svc._freeze_txs, svc._liquidate_attempts, svc._loss_window_until, svc._sale_retry_at = {}, {}, {}, {}
    svc._busy, svc._buy_lock, svc._window_not_started = set(), asyncio.Lock(), set()
    svc._check_lock = asyncio.Lock()
    svc._buys_begun = svc._buys_over = 0
    svc.frozen_positions, svc._refused_until = {7: 50}, {}
    svc.buy_limits = {BASE: Decimal(limit)} if limit else {}
    svc.daily_limits = {BASE: Decimal(daily)}
    # Each holding is 1,031 tokens, and a purchase costs 1,000 dollars unless the test says otherwise.
    svc.market = Market({BASE: [Decimal(1)], **{a: [Decimal(1)] for a in assets}, **(prices or {})})

    mm = MarginModuleClient(
        AsyncWeb3(), settings.MARGIN_MODULE_ADDRESS, load_abi(settings.ABI_PATH / "margin_module.json")
    )

    async def read(pid):
        return subject

    costs = [cost, *later_costs]

    async def quote(pid):
        now_costs = costs.pop(0) if len(costs) > 1 else costs[0]
        return BuyQuote(BASE, list(assets), [1_031_000_000] * len(assets), now_costs, leaves_loss)

    async def underwater(pid):
        return since

    def answer(value):
        async def reply(*_):
            return value
        return reply

    mm.subject_to_liquidation, mm.buy_quote, mm.underwater_since = read, quote, underwater
    mm.is_loss_liquidator, mm.feed_doubt = answer(lender), answer(doubt)
    mm.price_feed = answer(PriceFeed(erc20, "", 0, 8, 0) if erc20 else None)
    mm.erc223_deposit, mm.under_water = answer(deposit), answer(under_water)
    token = Token(balance, allowance)
    mm.erc20 = lambda address: token
    svc.mm = mm

    sent = []

    async def send(call, before_broadcast=None):
        if isinstance(call, tuple):
            sent.append(call)
        elif call.fn_name == "liquidate":
            if sale_error:
                raise ContractLogicError(sale_error, data=sale_data)
            sent.append(("liquidate", call.args))
        else:
            if buy_error:
                raise ContractLogicError(buy_error)
            await before_broadcast()
            if broadcast_error:
                raise broadcast_error
            sent.append((call.fn_name, [mm.contract.decode_function_input(c) for c in call.args[0]]))
        return Hash(b"\x11" * 32)

    class Eth:
        now = BLOCK["timestamp"]

        async def get_block(self, _):
            return {"timestamp": self.now}

        async def wait_for_transaction_receipt(self, tx_hash, timeout):
            if lost_receipt and sent[-1][0] == "multicall":
                raise TimeoutError("no receipt")
            return {"status": status, "blockNumber": 52, "logs": logs}

    svc.send = send
    svc.w3 = type("W3", (), {"eth": Eth()})()
    return svc, sent


async def test_a_working_pool_is_used_even_when_buying_is_on(monkeypatch):
    svc, sent = build(monkeypatch, sale_error=None)
    await svc.liquidate(7, BLOCK)
    assert sent == [("liquidate", (7, RECEIVER))]
    assert Repo.liquidated == [7]


async def test_buys_everything_and_closes_in_one_transaction(monkeypatch):
    svc, sent = build(monkeypatch, assets=(WETH, RECEIVER))
    await svc.liquidate(7, BLOCK)

    assert sent[0] == ("approve", 1_020_000_000)  # the quote plus 2%
    name, calls = sent[1]
    assert (name, len(sent)) == ("multicall", 2)
    assert [(f.fn_name, args) for f, args in calls] == [
        ("liquidateBuy", {"positionId": 7, "asset": WETH, "amount": MAX_UINT256}),
        ("liquidateBuy", {"positionId": 7, "asset": RECEIVER, "amount": MAX_UINT256}),
        ("liquidate", {"positionId": 7, "receiver": RECEIVER}),
    ]
    assert Repo.liquidated == [7]
    assert 7 not in svc.frozen_positions


@pytest.mark.parametrize("case", [
    {"limit": None},                               # not switched on
    {"limit": "999.999999"},                       # above the limit
    {"balance": 999_999_999},                      # wallet too small
    {"assets": ()},                                # nothing to buy
    {"sale_error": "execution reverted: MM23"},    # recovered: not a sale problem
    {"leaves_loss": True},                         # lender-only window, not started
    {"leaves_loss": True, "since": BLOCK["timestamp"] - LENDER_WINDOW + 1},  # still running
    {"doubt": "SecondDisagrees"},                  # the feed may be the one that is wrong
    {"daily": "999.999999"},                       # above the daily limit
    {"daily": "5000", "bought": {3: (BASE, 4_000_000_001, 2 ** 40)}},  # too little of it left
    {"prices": {WETH: [Decimal("0.96")]}},         # 989.76 of holdings for 1,000
    {"deposit": 10},                               # the module would take the price from it
    {"sale_error": "request rate exceeded", "sale_data": {"see": "docs"}},  # provider, not contract
    {"sale_error": "request rate exceeded", "sale_data": None},
])
async def test_spends_nothing_when_it_may_not_buy(monkeypatch, case):
    svc, sent = build(monkeypatch, **case)
    await svc.liquidate(7, BLOCK)
    assert sent == []
    assert Repo.liquidated == []


@pytest.mark.parametrize("case", [
    {"lender": True},                                                    # the window does not bind it
    {"since": BLOCK["timestamp"] - LENDER_WINDOW},                       # over
])
async def test_may_buy_at_a_loss_to_the_lender(monkeypatch, case):
    svc, sent = build(monkeypatch, leaves_loss=True, **case)
    await svc.liquidate(7, BLOCK)
    assert sent[-1][0] == "multicall" and Repo.liquidated == [7]


async def test_a_revert_without_a_reason_is_still_a_revert(monkeypatch):
    svc, sent = build(monkeypatch, sale_error="execution reverted", sale_data=None)
    await svc.liquidate(7, BLOCK)
    assert sent[-1][0] == "multicall"


async def test_does_not_buy_in_an_unlisted_base_asset(monkeypatch):
    svc, sent = build(monkeypatch)
    svc.buy_limits = {WETH: Decimal(5)}
    await svc.liquidate(7, BLOCK)
    assert sent == []


async def test_the_approval_never_exceeds_the_limit(monkeypatch):
    svc, sent = build(monkeypatch, limit="1005")
    await svc.liquidate(7, BLOCK)
    assert sent[0] == ("approve", 1_005_000_000)


@pytest.mark.parametrize("allowance, approvals", [
    (1_000_000_000, []),                                                    # enough
    (5, [("approve", 0), ("approve", 1_020_000_000)]),                      # USDT needs the reset
    (4_000_000_000, [("approve", 0), ("approve", 1_020_000_000)]),          # left by a larger purchase
    (MAX_UINT256, [("approve", 0), ("approve", 1_020_000_000)]),            # would not cap the price
])
async def test_standing_allowances(monkeypatch, allowance, approvals):
    svc, sent = build(monkeypatch, allowance=allowance)
    await svc.liquidate(7, BLOCK)
    assert sent[:-1] == approvals
    assert sent[-1][0] == "multicall"


async def test_a_failed_purchase_is_retried_and_not_recorded(monkeypatch):
    svc, _ = build(monkeypatch, buy_error="execution reverted: MM34")
    await svc.liquidate(7, BLOCK)
    assert Repo.liquidated == []
    assert 7 in svc.frozen_positions
    assert svc._liquidate_attempts[7] == 1


async def test_a_reverted_transaction_is_not_recorded(monkeypatch):
    svc, _ = build(monkeypatch, allowance=1_000_000_000, status=0)
    await svc.liquidate(7, BLOCK)
    assert Repo.liquidated == []
    assert 7 in svc.frozen_positions


async def test_purchases_run_one_at_a_time(monkeypatch):
    svc, _ = build(monkeypatch)
    svc.frozen_positions = {7: 50, 8: 50}
    running, most = 0, 0
    quote = svc.mm.buy_quote

    async def slow_quote(pid):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0.01)
        running -= 1
        return await quote(pid)

    svc.mm.buy_quote = slow_quote
    await asyncio.gather(svc.liquidate(7, BLOCK), svc.liquidate(8, BLOCK))
    assert most == 1
    assert sorted(Repo.liquidated) == [7, 8]


async def test_no_price_keeps_the_freeze_queued(monkeypatch):
    svc, sent = build(monkeypatch, subject=SubjectToLiquidation(
        status=False, liquidator=None, frozen_ts=None, predict_timestamp=None, price_unavailable=True))
    await svc.liquidate(7, BLOCK)
    assert sent == [] and 7 in svc.frozen_positions and not svc._liquidate_attempts
    svc.frozen_positions = {}
    await svc.frozen(7, BLOCK)  # Repo raises if the stored prediction is overwritten
    assert sent == []


async def test_lender_window_ends_when_the_module_says(monkeypatch):
    now = int(time.time())
    subject = SubjectToLiquidation(
        status=True, liquidator=US, frozen_ts=now - 100, predict_timestamp=None)
    block = {"number": 51, "timestamp": now}
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38", limit=None,
                   since=now - 7200, subject=subject)
    await svc.liquidate(7, block)
    assert svc._loss_window_until[7] == now - 7200 + LENDER_WINDOW


async def test_window_not_started_is_frozen_again_only_once_under_water(monkeypatch):
    """The module starts the lender-only window at a freeze that finds the position under water. Freezing
    before that changes nothing and costs gas; not freezing then would delay the window."""
    now = int(time.time())
    ours = SubjectToLiquidation(status=True, liquidator=US, frozen_ts=now - 100, predict_timestamp=None)
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38", limit=None, since=0, subject=ours)
    await svc.liquidate(7, {"number": 51, "timestamp": now})
    assert svc._loss_window_until[7] >= now + LENDER_WINDOW

    frozen = []

    async def freeze(pid, block):
        frozen.append(pid)

    svc._freeze = freeze
    await svc.frozen(7, {"number": 400, "timestamp": now + 4000})
    assert frozen == []

    async def yes(_):
        return True

    svc.mm.under_water = yes
    await svc.frozen(7, {"number": 401, "timestamp": now + 4012})
    assert frozen == [7]


@pytest.mark.parametrize("debt, loss", [(1_200, True), (1_072, True), (1_071, False)])
async def test_quote_matches_the_modules_price(debt, loss):
    """97% of the holdings' value, plus one unit per purchase; the base asset itself is not bought.
    100 + 971 does not cover a debt of 1072 even though the holdings (1100) do."""
    mm = MarginModuleClient(
        AsyncWeb3(), settings.MARGIN_MODULE_ADDRESS, load_abi(settings.ABI_PATH / "margin_module.json"))
    functions = type("F", (), {
        "getPositionAssets": lambda self, _: View([BASE, WETH, RECEIVER]),
        "getPositionBalances": lambda self, _: View([100, 5, 0]),
        "getPositionStatus": lambda self, _: View([debt, 1_100]),
    })()
    mm.contract = type("C", (), {"functions": functions})()
    assert await mm.buy_quote(1) == BuyQuote(BASE, [WETH], [5], 971, loss)


async def test_a_missing_market_price_stops_the_purchase(monkeypatch):
    for missing in (BASE, WETH):
        svc, sent = build(monkeypatch)
        del svc.market.prices[missing]
        await svc.liquidate(7, BLOCK)
        assert sent == []
        # Not a failed attempt: a short outage must not cost the hour until our freeze lapses.
        assert 7 in svc.frozen_positions and svc._liquidate_attempts == {}


async def test_a_refused_purchase_is_tried_again_after_a_minute(monkeypatch):
    svc, sent = build(monkeypatch)
    price = svc.market.prices.pop(WETH)
    for _ in range(5):
        await svc.liquidate(7, BLOCK)
    svc.market.prices[WETH] = price
    await svc.liquidate(7, BLOCK)
    assert sent == []  # too soon
    svc._refused_until[7] -= liq_mod.REFUSED_RETRY
    await svc.liquidate(7, BLOCK)
    assert Repo.liquidated == [7]


async def test_dust_of_an_unlisted_token_does_not_block_the_purchase(monkeypatch):
    svc, sent = build(monkeypatch, assets=(WETH, RECEIVER))
    del svc.market.pairs[RECEIVER], svc.market.prices[RECEIVER]
    await svc.liquidate(7, BLOCK)
    assert Repo.liquidated == [7]
    assert [f.fn_name for f, _ in sent[-1][1]] == ["liquidateBuy", "liquidateBuy", "liquidate"]


@pytest.mark.parametrize("erc20, bought", [(WETH, [7]), (None, [])])
async def test_an_erc223_holding_uses_the_pair_of_its_erc20_version(monkeypatch, erc20, bought):
    svc, _ = build(monkeypatch, assets=(RECEIVER,), erc20=erc20)
    svc.market = Market({BASE: [Decimal(1)], WETH: [Decimal(1)]})
    await svc.liquidate(7, BLOCK)
    assert Repo.liquidated == bought


async def test_the_approval_never_exceeds_the_market_value(monkeypatch):
    svc, sent = build(monkeypatch, prices={WETH: [Decimal("0.98")]})
    await svc.liquidate(7, BLOCK)
    assert sent[0] == ("approve", 1_005_328_100)  # 99.5% of 1,031 * 0.98, below the quote plus 2%


async def test_a_small_market_dip_after_the_approvals_does_not_waste_them(monkeypatch):
    svc, sent = build(monkeypatch, prices={WETH: [Decimal("0.98"), Decimal("0.979")]})
    await svc.liquidate(7, BLOCK)
    assert [name for name, _ in sent] == ["approve", "multicall"]


@pytest.mark.parametrize("case", [
    {"prices": {WETH: [Decimal(1), Decimal("0.989")]}},  # 1,019.66 of holdings, 1,020 approved
    {"later_costs": (1_020_000_001,)},                   # the oracle's price rose past the approval
])
async def test_never_sends_a_purchase_that_could_cost_more_than_the_market(monkeypatch, case):
    svc, sent = build(monkeypatch, **case)
    await svc.liquidate(7, BLOCK)
    assert [name for name, _ in sent] == ["approve"]
    assert svc._liquidate_attempts == {7: 1}, "approvals cost gas, so this must not repeat without end"
    assert 7 in svc._refused_until


async def test_repeated_approvals_end(monkeypatch):
    svc, sent = build(monkeypatch, prices={WETH: [Decimal(1), Decimal("0.98")] * 10})
    for _ in range(10):
        svc._refused_until.clear()
        for position_id in list(svc.to_liquidate(BLOCK)):
            await svc.liquidate(position_id, BLOCK)
    assert len(sent) == svc.MAX_LIQUIDATE_ATTEMPTS and 7 not in svc.frozen_positions


@pytest.mark.parametrize("case", [
    {"limit": "999"}, {"daily": "999"}, {"balance": 5}, {"deposit": 5}, {"doubt": "FeedDown"},
    {"prices": {WETH: [Decimal("0.9")]}},
])
async def test_no_new_freeze_for_a_position_we_would_not_buy(monkeypatch, case):
    """A freeze costs gas every hour. Everything else about a refused position is free to check."""
    svc, sent = build(monkeypatch, sale_error="execution reverted: MM38", **case)
    froze = []

    async def freeze(pid, block):
        froze.append(pid)

    svc._freeze = freeze
    await svc.liquidate(7, BLOCK)
    lapsed = {"number": 400, "timestamp": 4000}
    for _ in range(3):
        svc._refused_until.clear()
        await svc.liquidate(7, lapsed)
    assert froze == [] and sent == [] and svc.frozen_positions == {7: 50}
    assert svc._liquidate_attempts == {}

    good, _ = build(monkeypatch)  # whatever was in the way is gone
    svc.buy_limits, svc.daily_limits, svc.market = good.buy_limits, good.daily_limits, good.market
    svc.mm.feed_doubt, svc.mm.erc223_deposit, svc.mm.erc20 = (
        good.mm.feed_doubt, good.mm.erc223_deposit, good.mm.erc20)
    svc._refused_until.clear()
    await svc.liquidate(7, lapsed)
    assert froze == [7] and svc._sale_retry_at == {}


async def test_an_old_sale_failure_is_forgotten_once_the_sale_works(monkeypatch):
    """Otherwise a transaction that is not mined would leave the position alone although the pool is fine."""
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38", limit="999")
    await svc.liquidate(7, BLOCK)
    assert 7 in svc._sale_retry_at
    svc._refused_until.clear()

    async def send(call, before_broadcast=None):
        raise liq_mod.NotEnoughEth("low")

    svc.send = send
    await svc.liquidate(7, BLOCK)
    assert svc._sale_retry_at == {} and 7 in svc.frozen_positions


@pytest.mark.parametrize("fails", ["sale", "quote"])
async def test_a_provider_error_does_not_lose_the_sale_failure(monkeypatch, fails):
    """Otherwise the next lapse pays for a freeze although nothing changed."""
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38", limit="999")
    if fails == "sale":
        await svc.liquidate(7, BLOCK)
        svc._refused_until.clear()

    async def broken(*_, **__):
        raise Web3RPCError("rate limited")

    if fails == "sale":
        svc.send = broken
    else:
        svc.mm.buy_quote = broken
    await svc.liquidate(7, BLOCK)
    assert svc._sale_retry_at[7] > time.time() and svc._liquidate_attempts == {7: 1}


async def test_a_failed_window_read_does_not_stop_the_purchase(monkeypatch):
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38")
    svc._sale_retry_at = {7: time.time() - 5}
    seen, buy = [], svc._buy

    async def broken(_):
        raise Web3RPCError("rate limited")

    async def buying(*args):
        seen.append(svc._sale_retry_at[7] > time.time() + 3600)
        return await buy(*args)

    svc.mm.underwater_since, svc._buy = broken, buying
    await svc.liquidate(7, BLOCK)
    assert Repo.liquidated == [7] and svc._buys_begun == svc._buys_over == 1
    assert seen == [True], "an expired entry must not stand in for the new failure"


async def test_an_old_block_does_not_hide_that_the_freeze_lapsed(monkeypatch):
    svc, sent = build(monkeypatch, sale_error=None)
    svc.w3.eth.now = 3602
    await svc.liquidate(7, {"number": 51, "timestamp": 3590})
    assert [name for name, _ in sent] == ["liquidate"] and Repo.liquidated == []
    assert svc.frozen_positions == {7: 52}, "frozen again, by the real _freeze"


@pytest.mark.parametrize("frozen_id, emitter, closed", [
    (7, settings.MARGIN_MODULE_ADDRESS, False), (8, settings.MARGIN_MODULE_ADDRESS, True), (7, WETH, True)])
async def test_a_freeze_is_not_recorded_as_a_liquidation(monkeypatch, frozen_id, emitter, closed):
    log = {
        "address": emitter, "blockNumber": 52, "logIndex": 0, "transactionIndex": 0,
        "blockHash": b"\0" * 32, "transactionHash": b"\0" * 32, "data": HexBytes((100).to_bytes(32, "big")),
        "topics": [AsyncWeb3.keccak(text="PositionFrozen(uint256,address,uint256)"),
                   HexBytes(frozen_id.to_bytes(32, "big")), HexBytes(int(US, 16).to_bytes(32, "big"))],
    }
    svc, _ = build(monkeypatch, sale_error=None, logs=[log])
    svc._liquidate_attempts = {7: 2}
    await svc.liquidate(7, BLOCK)
    assert Repo.liquidated == ([7] if closed else [])
    assert svc.frozen_positions == ({} if closed else {7: 52}) and svc._liquidate_attempts == {}


async def test_a_purchase_does_not_wait_for_the_checks(monkeypatch):
    svc, sent = build(monkeypatch)
    await svc._check_lock.acquire()
    await asyncio.wait_for(svc.liquidate(7, BLOCK), 1)
    assert Repo.liquidated == [7]


@pytest.mark.parametrize("starts", ["before the check", "during the check", "and ends during it"])
async def test_no_freeze_while_a_purchase_is_under_way(monkeypatch, starts):
    """Its money still shows in the wallet, so a freeze that relies on it could be paid for nothing."""
    svc, _ = build(monkeypatch)
    svc._sale_retry_at = {7: time.time() + 9999}
    froze, usd = [], svc.market.usd

    async def freeze(pid, block):
        froze.append(pid)

    async def purchase_starts(token):
        if svc._buys_begun == 0:
            svc._buys_begun = 1
            svc._buys_over = int(starts == "and ends during it")
        return await usd(token)

    svc._freeze = freeze
    if starts == "before the check":
        svc._buys_begun = 1
    else:
        svc.market.usd = purchase_starts
    lapsed = {"number": 400, "timestamp": 4000}
    await asyncio.wait_for(svc.liquidate(7, lapsed), 1)
    assert froze == [] and svc.frozen_positions == {7: 50} and 7 in svc._sale_retry_at
    assert svc._refused_until == {}, "the next block looks again"

    svc._buys_over = svc._buys_begun
    svc.market.usd = usd
    await svc.liquidate(7, lapsed)
    assert froze == [7]


async def test_a_refused_purchase_does_not_hold_up_the_checks(monkeypatch):
    """With many refused positions one of them is nearly always being tried."""
    svc, sent = build(monkeypatch, limit="999")
    await svc.liquidate(7, BLOCK)
    assert 7 in svc._refused_until and svc._buys_begun == svc._buys_over == 0

    svc, sent = build(monkeypatch, status=0)  # one that spends money, and fails
    await svc.liquidate(7, BLOCK)
    assert sent and svc._buys_begun == svc._buys_over == 1


async def test_a_failed_broadcast_still_shows_that_the_sale_works(monkeypatch):
    svc, _ = build(monkeypatch)
    svc._sale_retry_at = {7: time.time() + 9999}

    async def send(call, before_broadcast=None):
        await before_broadcast()
        raise Web3RPCError("nonce too low")

    svc.send = send
    await svc.liquidate(7, BLOCK)
    assert svc._sale_retry_at == {} and 7 in svc.frozen_positions


async def test_no_approval_once_the_freeze_lapsed_while_waiting(monkeypatch):
    svc, sent = build(monkeypatch)
    await svc._buy_lock.acquire()
    task = asyncio.create_task(svc.liquidate(7, BLOCK))
    await asyncio.sleep(0.01)
    svc.w3.eth.now = 4000
    svc._buy_lock.release()
    await task
    assert sent == [] and 7 in svc.frozen_positions and svc._liquidate_attempts == {}


async def test_waiting_positions_ask_for_prices_one_at_a_time(monkeypatch):
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38", limit="999")
    svc.frozen_positions = {pid: 50 for pid in range(5)}
    svc._sale_retry_at = {pid: time.time() + 9999 for pid in range(5)}
    usd, running, most = svc.market.usd, 0, 0

    async def slow(token):
        nonlocal running, most
        running += 1
        most = max(most, running)
        await asyncio.sleep(0)
        running -= 1
        return await usd(token)

    svc.market.usd = slow
    await asyncio.gather(*(svc.liquidate(pid, {"number": 400, "timestamp": 4000}) for pid in range(5)))
    assert most == 1 and len(svc._refused_until) == 5


async def test_the_pool_is_tried_again_when_the_lender_only_window_ends(monkeypatch):
    since = int(time.time()) - LENDER_WINDOW + 600
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38", limit="999", since=since)
    await svc.liquidate(7, BLOCK)
    assert svc._sale_retry_at == {7: since + LENDER_WINDOW}


@pytest.mark.parametrize("case", ["a day later", "under water", "another sale error"])
async def test_a_refused_position_is_frozen_again_when_that_can_help(monkeypatch, case):
    error = "MM21" if case == "another sale error" else "MM38"
    svc, _ = build(monkeypatch, sale_error=f"execution reverted: {error}", limit="999",
                   under_water=case == "under water")
    froze = []

    async def freeze(pid, block):
        froze.append(pid)

    svc._freeze = freeze
    await svc.liquidate(7, BLOCK)
    svc._refused_until.clear()
    if case == "a day later":
        svc._sale_retry_at[7] -= liq_mod.DAY
    await svc.liquidate(7, {"number": 400, "timestamp": 4000})
    assert froze == [7]


@pytest.mark.parametrize("what", ["eth", "kraken", "feed", "asset"])
async def test_any_refusal_after_an_approval_counts(monkeypatch, what):
    """Approvals cost gas. Uncounted, they could repeat every minute until the wallet is empty."""
    svc, sent = build(monkeypatch)
    send, usd, doubt, quote = svc.send, svc.market.usd, svc.mm.feed_doubt, svc.mm.buy_quote

    async def no_eth(call, before_broadcast=None):
        if sent and not isinstance(call, tuple) and call.fn_name == "multicall":
            raise liq_mod.NotEnoughEth("low")
        return await send(call, before_broadcast)

    async def no_price(token):
        if sent:
            raise NoMarketPrice(token)
        return await usd(token)

    async def doubtful(*args):
        return "SecondDisagrees" if sent else await doubt(*args)

    async def emptied(pid):
        q = await quote(pid)
        return BuyQuote(q.base_asset, [], [], 0, False) if sent else q

    if what == "eth":
        svc.send = no_eth
    elif what == "kraken":
        svc.market.usd = no_price
    elif what == "feed":
        svc.mm.feed_doubt = doubtful
    else:
        svc.mm.buy_quote = emptied
    await svc.liquidate(7, BLOCK)
    assert [name for name, _ in sent] == ["approve"], "nothing may be bought"
    assert svc._liquidate_attempts == {7: 1} and Purchases.rows == {}


async def test_a_freeze_that_cannot_be_renewed_for_lack_of_eth_stays_queued(monkeypatch):
    svc, _ = build(monkeypatch)

    async def freeze(pid, block):
        raise liq_mod.NotEnoughEth("low")

    svc._freeze = freeze
    await svc.liquidate(7, {"number": 400, "timestamp": 4000})
    assert svc.frozen_positions == {7: 50} and 7 in svc._refused_until


async def test_too_little_eth_is_no_failed_attempt(monkeypatch):
    svc, _ = build(monkeypatch)

    async def send(call, before_broadcast=None):
        raise liq_mod.NotEnoughEth("low")

    svc.send = send
    for _ in range(5):
        svc._refused_until.clear()
        await svc.liquidate(7, BLOCK)
    assert 7 in svc.frozen_positions and svc._liquidate_attempts == {}


async def test_a_price_outage_is_not_taken_for_the_lender_window(monkeypatch):
    """The pool sale would leave the lender short (MM38), buying would not."""
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38")
    del svc.market.prices[WETH]
    await svc.liquidate(7, BLOCK)
    assert 7 in svc.frozen_positions and svc._loss_window_until == {}


async def test_a_refusal_inside_the_lender_window_waits_for_the_window(monkeypatch):
    svc, _ = build(monkeypatch, sale_error="execution reverted: MM38", leaves_loss=True)
    await svc.liquidate(7, BLOCK)
    assert 7 in svc._loss_window_until and 7 not in svc.frozen_positions


async def test_the_market_is_asked_again_after_the_approvals(monkeypatch):
    svc, sent = build(monkeypatch, prices={WETH: [Decimal(1), Decimal("0.5")]})
    await svc.liquidate(7, BLOCK)
    assert [name for name, _ in sent] == ["approve"]
    assert Purchases.rows == {} and Repo.liquidated == []


async def test_a_purchase_counts_against_the_daily_limit(monkeypatch):
    svc, sent = build(monkeypatch, daily="2000")
    svc.frozen_positions = {7: 50, 8: 50}
    await svc.liquidate(7, BLOCK)
    assert Purchases.rows[7][:2] == (BASE, 1_020_000_000)
    await svc.liquidate(8, BLOCK)  # 980 left, 1,000 needed
    assert Repo.liquidated == [7]

    bought_at = Purchases.rows[7][2]
    Purchases.rows[7] = (BASE, 1_020_000_000, bought_at - liq_mod.DAY - 1)  # a day later
    svc._refused_until.clear()
    await svc.liquidate(8, BLOCK)
    assert Repo.liquidated == [7, 8]


async def test_the_approval_never_exceeds_what_is_left_for_the_day(monkeypatch):
    svc, sent = build(monkeypatch, daily="1010")
    await svc.liquidate(7, BLOCK)
    assert sent[0] == ("approve", 1_010_000_000)


@pytest.mark.parametrize("case, kept", [
    ({"buy_error": "execution reverted: MM34"}, False),  # refused before it was signed
    ({"broadcast_error": Web3RPCError("insufficient funds for gas")}, False),
    ({"broadcast_error": Web3RPCError("already known")}, True),
    ({"broadcast_error": TimeoutError()}, True),          # the node may have it
    ({"status": 0}, False),                               # mined and reverted: nothing was spent
    ({"lost_receipt": True}, True),                       # may still be mined
])
async def test_only_a_purchase_that_certainly_failed_is_forgotten(monkeypatch, case, kept):
    svc, _ = build(monkeypatch, allowance=1_000_000_000, **case)
    await svc.liquidate(7, BLOCK)
    assert (7 in Purchases.rows) is kept


async def test_a_later_failure_does_not_erase_an_earlier_unknown(monkeypatch):
    """The first transaction may have been mined, which is exactly why the second one reverts."""
    earlier = {7: (BASE, 1_020_000_000, 2 ** 40)}
    svc, _ = build(monkeypatch, allowance=1_000_000_000, status=0, bought=earlier)
    await svc.liquidate(7, BLOCK)
    assert 7 in Purchases.rows


def _settings(value, **other):
    tokens = [e.split("=")[0].strip() for e in value.split(",")]
    values = {
        "LIQUIDATION_BUY_DAILY_LIMITS": ",".join(f"{t}=1" for t in dict.fromkeys(tokens) if t),
        "LIQUIDATION_PRICE_PAIRS": ",".join(f"{t}=ETHUSD" for t in dict.fromkeys(tokens) if t),
        **other,
    }
    return Settings(_env_file=None, LIQUIDATION_BUY_LIMITS=value, **values)


def test_limits_are_read_from_the_environment():
    assert _settings("").LIQUIDATION_BUY_LIMITS == {}
    parsed = _settings(f"{BASE.lower()}=5000, {WETH}=1.5")
    assert parsed.LIQUIDATION_BUY_LIMITS == {BASE: Decimal(5000), WETH: Decimal("1.5")}
    assert parsed.LIQUIDATION_PRICE_PAIRS == {BASE: "ETHUSD", WETH: "ETHUSD"}


@pytest.mark.parametrize("missing", [
    {"LIQUIDATION_BUY_DAILY_LIMITS": ""},
    {"LIQUIDATION_PRICE_PAIRS": f"{WETH}=ETHUSD"},
    {"LIQUIDATION_PRICE_PAIRS": f"{BASE}=ETH&x=1USD"},
    {"LIQUIDATION_PRICE_PAIRS": f"{BASE}=USDCEUR"},
])
def test_buying_does_not_start_without_its_safeguards(missing):
    with pytest.raises(ValidationError):
        _settings(f"{BASE}=5000", **missing)


@pytest.mark.parametrize("value", [
    BASE, f"{BASE}=", f"{BASE}=0", f"{BASE}=-1", f"{BASE}=nan", f"{BASE}=inf", "0x12=5", f"{BASE}=1,{BASE}=2",
])
def test_a_bad_limit_stops_the_service_without_printing_settings(value):
    with pytest.raises(ValidationError) as error:
        _settings(value)
    assert settings.PRIVATE_KEY not in str(error.value)
    assert "input_value" not in str(error.value)
