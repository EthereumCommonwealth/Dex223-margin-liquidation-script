"""
AnchoredOracle only switches to a second source after reports (poke) at most 15 minutes apart, and drops
back to no price when they stop. The service has to send them for as long as a feed is down.
"""
import pytest

from web3.exceptions import BadFunctionCallOutput, ContractLogicError, TransactionNotFound

from core.contracts import MarginModuleClient, PriceFeed
from services import feed_outages
from services.feed_outages import REPORT_EVERY, FeedOutageReporter


class Hash(bytes):
    def to_0x_hex(self):
        return "0x" + self.hex()


class World:
    """Chain, database and clock."""

    def __init__(self):
        self.now = 1_000_000.0
        self.open = {1: ["BASE", "WETH223"], 2: ["BASE", "WETH", "ODD"]}
        self.down: set[str] = set()
        self.last = {"BASE": 0, "WETH": 0}
        self.sent: list[str] = []
        self.fails = False
        self.mined, self.dropped, self.old_oracle, self.unreadable = True, False, False, None
        world = self

        class Eth:
            async def get_block(self, _):
                return {"number": 5, "timestamp": int(world.now)}

            async def get_transaction(self, tx_hash):
                if world.dropped:
                    raise TransactionNotFound("gone")
                return {"blockNumber": 1 if world.mined else None}

        self.w3 = type("W3", (), {"eth": Eth()})()

    async def open_positions(self):
        return list(self.open)

    async def assets_of(self, pid):
        return self.open[pid]

    async def oracle_has_feeds(self):
        return not self.old_oracle

    async def price_feed(self, token):
        if token == self.unreadable:
            raise RuntimeError("provider error")
        token = {"WETH223": "WETH"}.get(token, token)
        return PriceFeed(token, "feed " + token, 3600, 8, self.last[token]) if token in self.last else None

    async def feed_is_down(self, feed, block):
        return feed.token in self.down

    async def poke(self, token):
        return token

    async def send(self, token):
        if self.fails:
            raise RuntimeError("no gas")
        self.sent.append(token)
        if self.mined:
            self.last[token] = int(self.now)
        return Hash(b"\x01" * 32)


@pytest.fixture
def world():
    return World()


def reporter(world):
    return FeedOutageReporter(world, world, world.send)


async def test_working_feeds_cost_nothing(world):
    await reporter(world).check()
    assert world.sent == []


async def test_reports_for_the_whole_outage_and_then_stops(world):
    world.down = {"WETH"}
    r = reporter(world)
    times = []
    for _ in range(60):  # one hour of checks
        before = len(world.sent)
        await r.check()
        if len(world.sent) > before:
            times.append(world.now)
        world.now += 60
    assert set(world.sent) == {"WETH"}, "both versions of the token share one report"
    assert len(times) == 12
    assert max(b - a for a, b in zip(times, times[1:])) < 15 * 60
    world.down = set()
    world.now += REPORT_EVERY
    await r.check()
    assert len(world.sent) == 12


async def test_a_recent_report_by_someone_else_or_before_a_restart_counts(world):
    world.down = {"WETH"}
    world.last["WETH"] = int(world.now) - REPORT_EVERY + 1
    await reporter(world).check()
    assert world.sent == []
    world.now += 1
    await reporter(world).check()
    assert world.sent == ["WETH"]


async def test_a_report_that_is_not_mined_yet_is_not_repeated_at_once(world):
    world.down, world.mined = {"WETH"}, False
    r = reporter(world)
    await r.check()
    world.now += 60
    await r.check()
    world.now += REPORT_EVERY
    await r.check()
    assert world.sent == ["WETH"], "a second one would only queue behind it, and liquidations behind both"
    world.dropped = True
    await r.check()
    assert world.sent == ["WETH", "WETH"]


async def test_a_token_that_cannot_be_read_does_not_stop_the_others(world):
    world.down, world.unreadable = {"WETH"}, "BASE"
    await reporter(world).check()
    assert world.sent == ["WETH"]


async def test_an_oracle_without_feeds_is_left_alone(world):
    world.down, world.old_oracle = {"WETH"}, True
    await reporter(world).check()
    assert world.sent == []


NOW = 1_000_000


@pytest.mark.parametrize("answer, updated_at, down", [
    (2000 * 10 ** 8, NOW, False),
    (2000 * 10 ** 8, NOW - 3600, False),
    (2000 * 10 ** 8, NOW - 3601, True),
    (2000 * 10 ** 8, NOW + 1, True),      # the oracle refuses a time in the future
    (2000 * 10 ** 8, 0, True),
    (0, NOW, True),
    (-1, NOW, True),
    (10 ** 26, NOW, False),
    (10 ** 26 + 1, NOW, True),            # above the oracle's largest price
    (BadFunctionCallOutput("no code"), 0, True),
    (ContractLogicError("execution reverted", data="0x"), 0, True),
])
async def test_down_means_what_the_oracle_means(answer, updated_at, down):
    class Call:
        async def call(self, block_identifier):
            assert block_identifier == 5
            if isinstance(answer, Exception):
                raise answer
            return 1, answer, 0, updated_at, 1

    class Eth:
        def contract(self, address, abi):
            return type("C", (), {"functions": type("F", (), {"latestRoundData": lambda self: Call()})()})()

    mm = MarginModuleClient.__new__(MarginModuleClient)
    mm.w3 = type("W3", (), {"eth": Eth()})()
    assert await mm.feed_is_down(PriceFeed("t", "f", 3600, 8, 0), {"number": 5, "timestamp": NOW}) is down


async def test_a_failed_report_is_retried_at_the_next_check(world):
    world.down, world.fails = {"WETH", "BASE"}, True
    r = reporter(world)
    await r.check()
    world.fails = False
    await r.check()
    assert sorted(world.sent) == ["BASE", "WETH"]


async def test_one_failed_check_does_not_end_the_watch(world, monkeypatch):
    calls = 0

    async def check():
        nonlocal calls
        calls += 1
        raise RuntimeError("rpc down")

    async def sleep(_):
        if calls == 3:
            raise KeyboardInterrupt

    r = reporter(world)
    r.check = check
    monkeypatch.setattr(feed_outages.asyncio, "sleep", sleep)
    with pytest.raises(KeyboardInterrupt):
        await r.run()
    assert calls == 3
