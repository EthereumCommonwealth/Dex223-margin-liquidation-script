"""The market price guards purchases: any answer that is not clearly a price must stop them."""
from decimal import Decimal

import httpx
import pytest

from services.market_price import MarketPrice, NoMarketPrice


def market(answer, status=200):
    seen = []

    def handler(request):
        seen.append(request.url)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            return httpx.Response(status, text=answer)
        return httpx.Response(status, json=answer)

    return MarketPrice({"0xWETH": "ETHUSD"}, transport=httpx.MockTransport(handler)), seen


def ticker(bid, ask):
    return {"error": [], "result": {"XETHZUSD": {"a": [ask, "1", "1"], "b": [bid, "1", "1"]}}}


async def test_reads_bid_and_ask():
    prices, seen = market(ticker("1568.37", "1568.44"))
    assert await prices.usd("0xWETH") == (Decimal("1568.37"), Decimal("1568.44"))
    assert seen[0].params["pair"] == "ETHUSD"


@pytest.mark.parametrize("answer, status", [
    ({"error": ["EQuery:Unknown asset pair"]}, 200),
    ({"error": [], "result": {}}, 200),
    ({"error": [], "result": {"A": {}, "B": {}}}, 200),
    ({"error": []}, 200),
    ([], 200),
    ("<html>maintenance</html>", 200),
    (ticker("1", "1"), 503),
    (ticker("0", "0"), 200),
    (ticker("nan", "nan"), 200),
    (ticker("2", "1"), 200),          # crossed
    (ticker("100", "102.01"), 200),   # too wide to mean anything
    (httpx.ConnectTimeout("slow"), 200),
])
async def test_anything_else_is_no_price(answer, status):
    prices, _ = market(answer, status)
    with pytest.raises(NoMarketPrice):
        await prices.usd("0xWETH")


async def test_a_token_without_a_pair_has_no_price():
    prices, seen = market(ticker("1", "1"))
    with pytest.raises(NoMarketPrice):
        await prices.usd("0xOTHER")
    assert seen == []
