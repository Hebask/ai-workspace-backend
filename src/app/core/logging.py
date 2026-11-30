import json
import logging


def setup_logging(debug: bool) -> None:
    logging.basicConfig(level=logging.DEBUG if debug else logging.INFO, format="%(message)s")


def log_event(logger: logging.Logger, level: int, event: str, **fields: bool | int | str) -> None:
    logger.log(level, "%s", json.dumps({"event": event, **fields}))
