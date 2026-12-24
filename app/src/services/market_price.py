from decimal import Decimal, InvalidOperation

import httpx

TICKER_URL = "https://api.kraken.com/0/public/Ticker"
# A wider market is too thin, or too disturbed, to say what a token is worth.
MAX_SPREAD = Decimal("0.02")


class NoMarketPrice(Exception):
    pass


class MarketPrice:
    """USD prices from Kraken's public ticker: a source outside the chain, so nothing that moves the oracle
    or a pool moves it too."""

    def __init__(self, pairs: dict[str, str], transport: httpx.AsyncBaseTransport | None = None):
        self.pairs = pairs
        self.transport = transport

    async def usd(self, token: str) -> tuple[Decimal, Decimal]:
        """(bid, ask) for one whole token. Raises NoMarketPrice rather than guess."""
        pair = self.pairs.get(token)
        if pair is None:
            raise NoMarketPrice(f"no price pair set for {token}")
        try:
            async with httpx.AsyncClient(timeout=10, transport=self.transport) as client:
                response = await client.get(TICKER_URL, params={"pair": pair})
                response.raise_for_status()
                body = response.json()
            if body["error"]:
                raise NoMarketPrice(f"{pair}: {body['error']}")
            (ticker,) = body["result"].values()
            bid, ask = Decimal(ticker["b"][0]), Decimal(ticker["a"][0])
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, AttributeError,
                InvalidOperation) as e:
            raise NoMarketPrice(f"{pair}: {e!r}") from e
        if not (bid.is_finite() and ask.is_finite() and 0 < bid <= ask <= bid * (1 + MAX_SPREAD)):
            raise NoMarketPrice(f"{pair}: bid {bid} and ask {ask} are not usable")
        return bid, ask
