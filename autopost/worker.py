import asyncio
import logging

from .menu import notify

log = logging.getLogger(__name__)


async def run_worker(desk):
    while True:
        try:
            pair = await desk.work()
            if pair:
                await notify(desk, *pair)
            else:
                await asyncio.sleep(3)
        except Exception as exc:  # noqa: BLE001 - one job must not terminate the queue
            log.warning("Worker cycle failed (%s)", type(exc).__name__)
            await asyncio.sleep(5)


if __name__ == "__main__":
    from .bot import serve

    asyncio.run(serve("worker"))
