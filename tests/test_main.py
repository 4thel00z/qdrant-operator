"""Unit tests for operator entrypoint and logging setup."""

import importlib
import logging

from loguru import logger

import qdrant_operator.main as main


def test_importing_main_does_not_replace_root_logging_handlers() -> None:
    sentinel = logging.NullHandler()
    root = logging.getLogger()
    previous = list(root.handlers)
    try:
        root.handlers = [sentinel]
        importlib.reload(main)
        assert root.handlers == [sentinel]
    finally:
        root.handlers = previous


def test_intercept_handler_forwards_stdlib_records_to_loguru() -> None:
    captured: list[str] = []
    sink_id = logger.add(lambda message: captured.append(str(message)), format="{message}")
    std_logger = logging.getLogger("qdrant_operator.test_intercept")
    handler = main.InterceptHandler()
    std_logger.addHandler(handler)
    std_logger.setLevel(logging.INFO)
    std_logger.propagate = False
    try:
        std_logger.info("hello from stdlib")
    finally:
        std_logger.removeHandler(handler)
        logger.remove(sink_id)

    assert any("hello from stdlib" in entry for entry in captured)
