import re
from decimal import Decimal, InvalidOperation
from typing import Annotated, Optional
from web3 import Web3
from pathlib import Path
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ROOT_PATH = Path(__file__).resolve().parent.parent.parent


def _by_token(value: str) -> dict[str, str]:
    """"<token address>=<value>", comma separated."""
    entries: dict[str, str] = {}
    for entry in filter(None, (e.strip() for e in value.split(','))):
        address, _, item = entry.partition('=')
        try:
            token = Web3.to_checksum_address(address.strip())
        except ValueError:
            raise ValueError('expected "<token address>=<value>", comma separated')
        if token in entries:
            raise ValueError('a token is listed twice')
        entries[token] = item.strip()
    return entries


class Settings(BaseSettings):
    DEBUG: bool = True
    LOG_PATH: Path = ROOT_PATH / "logs"
    LOG_LEVEL: str = "INFO"
    HTTP_RPC_URL: str
    PRIVATE_KEY: str
    FEE_TIERS: list[int] = [500, 3000, 10000]
    MARGIN_MODULE_ADDRESS: str
    LIQUIDATE_ADDRESS: Optional[str] = None
    # Every this many blocks, check every open position (0 disables). A pool event checks its own
    # positions, but the oracle's price also moves with no pool event at all: Chainlink feeds update on
    # their own, and a TWAP keeps moving for its whole window after the last swap.
    SWEEP_EVERY_BLOCKS: int = 5
    # Opt-in: the most this wallet may pay to buy ONE position's holdings itself (liquidateBuy) when the
    # Dex223 pool cannot. "<base asset address>=<whole tokens>", comma separated, for example
    # "0xFC86...=5000". Empty: never buy. The bought tokens stay in the wallet.
    LIQUIDATION_BUY_LIMITS: Annotated[dict[str, Decimal], NoDecode] = {}
    # The most it may pay in any 24 hours, over all positions. Same format; required for every base asset
    # above.
    LIQUIDATION_BUY_DAILY_LIMITS: Annotated[dict[str, Decimal], NoDecode] = {}
    # "<token address>=<Kraken pair against USD>". A purchase needs the market price of the base asset and of
    # everything bought, and is refused when it would cost more than that. Required for every base asset
    # above; a position holding a token that is not listed is not bought.
    LIQUIDATION_PRICE_PAIRS: Annotated[dict[str, str], NoDecode] = {}
    DATABASE_URL: str
    ABI_PATH: Path = ROOT_PATH / "src" / 'abi'
    model_config = SettingsConfigDict(
        env_file=ROOT_PATH / ".env",
        env_file_encoding="utf-8",
        env_nested_delimiter="__",
        nested_model_default_partial_update=True,
        # A validation error would otherwise print the values, PRIVATE_KEY and DATABASE_URL included.
        hide_input_in_errors=True,
    )

    @field_validator('LIQUIDATION_BUY_LIMITS', 'LIQUIDATION_BUY_DAILY_LIMITS', mode='before')
    @classmethod
    def parse_limits(cls, value):
        if not isinstance(value, str):
            return value
        limits = {}
        for token, amount in _by_token(value).items():
            try:
                limit = Decimal(amount)
            except InvalidOperation:
                raise ValueError('a buy limit must be a number of whole tokens')
            if not limit.is_finite() or limit <= 0:
                raise ValueError('a buy limit must be above zero')
            limits[token] = limit
        return limits

    @field_validator('LIQUIDATION_PRICE_PAIRS', mode='before')
    @classmethod
    def parse_pairs(cls, value):
        if not isinstance(value, str):
            return value
        pairs = _by_token(value)
        if not all(re.fullmatch(r'[A-Za-z0-9.]{5,20}', pair) for pair in pairs.values()):
            raise ValueError('a price pair must be a Kraken pair against USD, such as ETHUSD')
        return pairs

    @model_validator(mode='after')
    def buying_needs_its_safeguards(self):
        for token in self.LIQUIDATION_BUY_LIMITS:
            if token not in self.LIQUIDATION_BUY_DAILY_LIMITS:
                raise ValueError(f'LIQUIDATION_BUY_DAILY_LIMITS has no entry for {token}')
            if token not in self.LIQUIDATION_PRICE_PAIRS:
                raise ValueError(f'LIQUIDATION_PRICE_PAIRS has no entry for {token}')
        return self

    @model_validator(mode='before')
    @classmethod
    def validate_addresses(cls, values):
        if 'MARGIN_MODULE_ADDRESS' in values:
            values['MARGIN_MODULE_ADDRESS'] = Web3.to_checksum_address(values['MARGIN_MODULE_ADDRESS'])
        if 'LIQUIDATE_ADDRESS' in values and values['LIQUIDATE_ADDRESS']:
            values['LIQUIDATE_ADDRESS'] = Web3.to_checksum_address(values['LIQUIDATE_ADDRESS'])
        return values


settings = Settings()
