"""Regression tests for the project's logging-compatible facade."""

from utils.logger import get_logger


def test_logger_accepts_standard_percent_args():
    logger = get_logger("contract")
    logger.debug("state=%s", "speaking")
    logger.info("count=%d", 2)
    logger.warning("warning=%s", "ok")


def test_logger_accepts_exc_info_and_exception():
    logger = get_logger("contract")
    try:
        raise RuntimeError("boom")
    except RuntimeError:
        logger.error("failed: %s", "boom", exc_info=True)
        logger.exception("failed again")
