"""Tracebacks go to the log file and to the container's output. They must not show the private key."""
import logging
import os
import sys

os.environ.setdefault("HTTP_RPC_URL", "http://localhost:8545")
os.environ.setdefault("PRIVATE_KEY", "0x" + "11" * 32)
os.environ.setdefault("MARGIN_MODULE_ADDRESS", "0x5D63230470AB553195dfaf794de3e94C69d150f9")
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/db")

import pytest  # noqa: E402
from loguru import logger  # noqa: E402

from config import settings  # noqa: E402
from core.logger import setup_logger  # noqa: E402


@pytest.fixture
def restore_logging():
    names = {n: (list(logging.getLogger(n).handlers), logging.getLogger(n).propagate)
             for n in list(logging.root.manager.loggerDict)}
    root = list(logging.root.handlers)
    yield
    logger.remove()
    logger.add(sys.stderr)
    logging.root.handlers = root
    for name, (handlers, propagate) in names.items():
        logging.getLogger(name).handlers = handlers
        logging.getLogger(name).propagate = propagate


def sign(value):
    raise RuntimeError(f"cannot sign {len(value)} characters")


def test_tracebacks_do_not_show_values(tmp_path, monkeypatch, capsys, restore_logging):
    secret = "not-a-real-" + "key"
    monkeypatch.setattr(settings, "LOG_PATH", tmp_path)
    setup_logger(tmp_path / "test.log")
    try:
        sign(secret)
    except RuntimeError:
        logger.exception("signing failed")
    logger.complete()
    for text in ((tmp_path / "test.log").read_text(), capsys.readouterr().err):
        assert "signing failed" in text and "cannot sign" in text and "Traceback" in text
        assert secret not in text
