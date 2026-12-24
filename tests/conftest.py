"""Shared pytest fixtures preventing test runs from polluting repo data/logs."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from polymer_kb.api.middleware import _AUDIT_HANDLER_TAG, AUDIT_LOGGER_NAME
from polymer_kb.config import get_settings


def _close_managed_audit_handlers() -> None:
    logger = logging.getLogger(AUDIT_LOGGER_NAME)
    for handler in list(logger.handlers):
        if getattr(handler, _AUDIT_HANDLER_TAG, False):
            logger.removeHandler(handler)
            handler.close()


@pytest.fixture(autouse=True)
def _isolate_gateway_audit_log(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Redirect GATEWAY_AUDIT_LOG_FILE to a temp path and detach managed handlers."""

    audit_path: Path = tmp_path_factory.mktemp("audit_logs") / "audit.jsonl"
    monkeypatch.setenv("GATEWAY_AUDIT_LOG_FILE", str(audit_path))
    get_settings.cache_clear()
    try:
        yield
    finally:
        _close_managed_audit_handlers()
        get_settings.cache_clear()
