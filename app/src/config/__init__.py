from decimal import Decimal, InvalidOperation
from typing import Annotated, Optional
from web3 import Web3
from pathlib import Path
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

ROOT_PATH = Path(__file__).resolve().parent.parent.parent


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

    @field_validator('LIQUIDATION_BUY_LIMITS', mode='before')
    @classmethod
    def parse_buy_limits(cls, value):
        if not isinstance(value, str):
            return value
        limits: dict[str, Decimal] = {}
        for entry in filter(None, (e.strip() for e in value.split(','))):
            address, _, amount = entry.partition('=')
            try:
                token, limit = Web3.to_checksum_address(address.strip()), Decimal(amount.strip())
            except (ValueError, InvalidOperation):
                raise ValueError('expected "<base asset address>=<whole tokens>", comma separated')
            if not limit.is_finite() or limit <= 0:
                raise ValueError('a buy limit must be above zero')
            if token in limits:
                raise ValueError('a base asset is listed twice')
            limits[token] = limit
        return limits

    @model_validator(mode='before')
    @classmethod
    def validate_addresses(cls, values):
        if 'MARGIN_MODULE_ADDRESS' in values:
            values['MARGIN_MODULE_ADDRESS'] = Web3.to_checksum_address(values['MARGIN_MODULE_ADDRESS'])
        if 'LIQUIDATE_ADDRESS' in values and values['LIQUIDATE_ADDRESS']:
            values['LIQUIDATE_ADDRESS'] = Web3.to_checksum_address(values['LIQUIDATE_ADDRESS'])
        return values


settings = Settings()
