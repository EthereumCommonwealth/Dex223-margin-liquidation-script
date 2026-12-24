"""The provider's URL holds an API key and the database's a password. Neither may be printed."""
import os
import subprocess
import sys
from pathlib import Path

import pytest
from aiohttp import RequestInfo
from aiohttp.client_exceptions import ClientResponseError, InvalidURL
from loguru import logger
from multidict import CIMultiDict, CIMultiDictProxy
from web3.providers.rpc import AsyncHTTPProvider
from yarl import URL

from core import retrying_provider
from core.retrying_provider import RetryingHTTPProvider

APP = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("url", [
    "https://rpc.example/v2/KEY", "https://user:pa'KEY@rpc.example/x", "rpc.example/v2/KEY", "https://[bad/KEY",
])
async def test_a_failed_request_does_not_log_the_key(monkeypatch, url):
    limited = URL("https://rpc.example/v2/KEY")
    answers = [
        ClientResponseError(RequestInfo(limited, "POST", CIMultiDictProxy(CIMultiDict()), limited), (),
                            status=429, message="Too Many Requests"),
        InvalidURL(url),
        {"result": "0x1"},
    ]
    assert all("KEY" in str(answer) for answer in answers[:2])

    async def make_request(self, method, params):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def no_wait(_):
        pass

    monkeypatch.setattr(AsyncHTTPProvider, "make_request", make_request)
    monkeypatch.setattr(retrying_provider.asyncio, "sleep", no_wait)
    lines = []
    sink = logger.add(lines.append, format="{message}")
    try:
        assert await RetryingHTTPProvider(url).make_request("eth_chainId", []) == {"result": "0x1"}
    finally:
        logger.remove(sink)
    text = "".join(lines)
    assert "eth_chainId" in text and "ClientResponseError (HTTP 429)" in text
    assert "InvalidURL" in text and "KEY" not in text


def test_a_percent_sign_in_the_password_does_not_stop_the_migration():
    env = {
        **os.environ, "PYTHONPATH": "src", "HTTP_RPC_URL": "http://rpc.example", "PRIVATE_KEY": "0x" + "11" * 32,
        "MARGIN_MODULE_ADDRESS": "0x5D63230470AB553195dfaf794de3e94C69d150f9",
        "DATABASE_URL": "postgresql+asyncpg://u:" + "a%40b@db.example/x",
    }
    run = subprocess.run(
        [sys.executable, "-m", "alembic", "-c", "migrations/alembic.ini", "upgrade", "head", "--sql"],
        cwd=APP, env=env, capture_output=True, text=True, timeout=120)
    assert run.returncode == 0 and "CREATE TABLE" in run.stdout, run.stderr[-500:]
    assert "a%40b" not in run.stdout + run.stderr
