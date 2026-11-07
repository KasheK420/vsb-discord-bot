import asyncio
import gc
import logging

import pytest

from bot.utils import background


@pytest.mark.asyncio
async def test_spawn_keeps_task_alive_until_done():
    done = asyncio.Event()

    async def work():
        await asyncio.sleep(0.01)
        done.set()

    background.spawn(work(), name="t-alive")
    gc.collect()
    assert background.pending_count() >= 1
    await asyncio.wait_for(done.wait(), 1)
    await asyncio.sleep(0)
    assert background.pending_count() == 0


@pytest.mark.asyncio
async def test_spawn_logs_failure(caplog):
    async def boom():
        raise ValueError("nope")

    with caplog.at_level(logging.ERROR, logger="bot.utils.background"):
        task = background.spawn(boom(), name="t-boom")
        await asyncio.gather(task, return_exceptions=True)
        await asyncio.sleep(0)
    assert any("t-boom" in r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_drain_waits_then_cancels_stragglers():
    finished = []

    async def quick():
        await asyncio.sleep(0.01)
        finished.append("quick")

    async def stuck():
        await asyncio.sleep(60)

    background.spawn(quick())
    slow = background.spawn(stuck())
    await background.drain(timeout=0.1)
    assert finished == ["quick"]
    assert slow.cancelled()


def test_spawn_without_loop_closes_coroutine():
    async def work():
        pass

    coro = work()
    with pytest.raises(RuntimeError):
        background.spawn(coro)
    assert coro.cr_frame is None
