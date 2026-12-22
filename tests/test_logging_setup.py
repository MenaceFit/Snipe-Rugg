from __future__ import annotations

import logging
from pathlib import Path

import httpx
import pytest

from snipe_rugg.logging_setup import configure_logging


@pytest.mark.parametrize("fmt", ["json", "console"])
async def test_addresses_holding_a_secret_are_never_logged(fmt: str, capsys: pytest.CaptureFixture[str]) -> None:
    """An API key or a webhook's token is part of the URL, and httpx logs every URL it calls."""
    handlers = logging.getLogger().handlers[:]
    configure_logging(level="INFO", fmt=fmt)
    try:
        transport = httpx.MockTransport(lambda request: httpx.Response(200))
        async with httpx.AsyncClient(transport=transport) as client:
            await client.post("https://rpc.test/?api-key=SECRET")
        logging.getLogger("snipe_rugg.test").info("hello")
    finally:
        logging.getLogger().handlers[:] = handlers
    printed = capsys.readouterr().out
    assert "hello" in printed
    assert "SECRET" not in printed


def test_a_terminal_program_keeps_its_logs_out_of_the_way(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    handlers = logging.getLogger().handlers[:]
    log = tmp_path / "logs.txt"
    configure_logging(level="WARNING", fmt="console", file=log)
    try:
        assert not log.exists()  # nothing went wrong yet
        logging.getLogger("snipe_rugg.test").warning("chain_unreadable", extra={"fields": {"chain": "柴犬"}})
    finally:
        for handler in logging.getLogger().handlers:
            handler.close()
        logging.getLogger().handlers[:] = handlers
    assert "chain=柴犬" in log.read_text(encoding="utf-8")
    assert capsys.readouterr().out == ""
