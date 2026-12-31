import asyncio
import json

import pytest

from openspline import Openspline
from openspline.errors import ConnectionError


class Publisher:
    def __init__(self):
        self.messages = asyncio.Queue()

    def __aiter__(self):
        return self

    async def __anext__(self):
        event = await self.messages.get()
        if isinstance(event, Exception):
            raise event
        if event is None:
            raise StopAsyncIteration
        return json.dumps(event)

    async def close(self):
        pass


async def test_viewer_ready_timeout_disconnect_and_cancel():
    avatar = Openspline(viewer_timeout=10).avatar("unused.png")
    avatar.ws = Publisher()
    avatar.reader = asyncio.create_task(avatar._receive())
    try:
        with pytest.raises(asyncio.TimeoutError):
            await avatar.wait_for_viewer(timeout=0.01)
        waiting = [asyncio.create_task(avatar.wait_for_viewer()) for _ in range(3)]
        await asyncio.sleep(0)
        waiting[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting[0]
        avatar.ws.messages.put_nowait({"type": "viewer_ready"})
        await asyncio.wait_for(asyncio.gather(*waiting[1:]), 1)
        await avatar.wait_for_viewer(timeout=0.1)
        disconnected = asyncio.Event()
        avatar.on(lambda e: disconnected.set() if e["type"] == "viewer_disconnected" else None)
        avatar.ws.messages.put_nowait({"type": "viewer_disconnected"})
        await asyncio.wait_for(disconnected.wait(), 1)
        with pytest.raises(asyncio.TimeoutError):
            await avatar.wait_for_viewer(timeout=0.01)
    finally:
        await avatar.close()


@pytest.mark.parametrize("terminal", [None, OSError("publisher failed"), "close"])
async def test_terminal_session_releases_all_viewer_waiters(terminal):
    avatar = Openspline(viewer_timeout=10).avatar("unused.png")
    avatar.ws = Publisher()
    avatar.reader = asyncio.create_task(avatar._receive())
    waiting = [asyncio.create_task(avatar.wait_for_viewer()) for _ in range(2)]
    await asyncio.sleep(0)
    try:
        if terminal == "close":
            # The user should not have to wait for media/HTTP cleanup.
            await avatar.close()
        else:
            avatar.ws.messages.put_nowait(terminal)
            await asyncio.wait_for(avatar.reader, 1)
        for waiter in waiting:
            with pytest.raises(ConnectionError, match="closed|failed"):
                await asyncio.wait_for(waiter, 1)
        # Even a stale ready flag must not override a terminal session.
        avatar.viewer_ready.set()
        with pytest.raises(ConnectionError):
            await asyncio.wait_for(avatar.wait_for_viewer(), 1)
    finally:
        for waiter in waiting:
            waiter.cancel()
        await asyncio.gather(*waiting, return_exceptions=True)
        await avatar.close()


async def test_close_releases_viewer_waiters_before_media_cleanup_finishes():
    avatar = Openspline(viewer_timeout=10).avatar("unused.png")
    started, finish = asyncio.Event(), asyncio.Event()

    class Media:
        async def close(self):
            started.set()
            await finish.wait()

    avatar._media = Media()
    waiter = asyncio.create_task(avatar.wait_for_viewer())
    await asyncio.sleep(0)
    closing = asyncio.create_task(avatar.close())
    try:
        await asyncio.wait_for(started.wait(), 1)
        with pytest.raises(ConnectionError, match="closed"):
            await asyncio.wait_for(waiter, 1)
        assert not closing.done()
    finally:
        finish.set()
        await asyncio.wait_for(closing, 1)
