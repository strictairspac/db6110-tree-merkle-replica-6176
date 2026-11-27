import logging
import time

from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from src.config.resources import cache, engine
from src.config.settings import SWEEP_INTERVAL_SECONDS
from src.services.execution import JobFailure, fail, service_one
from src.services.snapshots import sweep

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("worker")


def check():
    with engine.connect() as connection:
        connection.execute(text("SELECT 1"))
    heartbeat = cache.get("workbench:heartbeat")
    return heartbeat is not None and time.time() - float(heartbeat) < 90


def work():
    last_sweep = 0.0
    while True:
        try:
            cache.set("workbench:heartbeat", time.time(), ex=90)
            try:
                if service_one():
                    continue
            except JobFailure as exc:
                logger.exception("Execution %s failed", exc.run_id)
                fail(exc)
                continue
            now = time.time()
            if now - last_sweep >= SWEEP_INTERVAL_SECONDS:
                # Sweeping is resumable: each pass commits its own steps, so a
                # crashed or restarted worker simply continues on the next pass.
                last_sweep = now
                try:
                    sweep()
                except SQLAlchemyError:
                    logger.exception("Sweep failed")
            cache.blpop("workbench:wake", timeout=1)
        except (RedisError, SQLAlchemyError):
            logger.exception("Worker connection unavailable")
            time.sleep(2)


if __name__ == "__main__":
    work()
