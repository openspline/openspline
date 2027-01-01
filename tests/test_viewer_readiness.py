import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openspline import ConnectionError, Openspline


class Publisher:
    def __init__(self):
        self.messages = asyncio.Queue()

    async def __aiter__(self):
        while (message := await self.messages.get()) is not None:
            if isinstance(message, Exception):
                raise message
            yield json.dumps(message)

    async def close(self):
        self.messages.put_nowait(None)


def connected_avatar():
    avatar = Openspline(viewer_timeout=60).avatar(b"portrait")
    avatar.ws = Publisher()
    avatar.reader = asyncio.create_task(avatar._receive())
    return avatar


async def test_viewer_disconnect_waits_for_readiness_again():
    avatar = connected_avatar()
    received = asyncio.Queue()
    avatar.on(received.put_nowait)
    try:
        first = asyncio.create_task(avatar.wait_for_viewer())
        avatar.ws.messages.put_nowait({"type": "ready", "viewer_ready": True})
        await asyncio.wait_for(first, 1)
        await received.get()

        avatar.ws.messages.put_nowait({"type": "viewer_disconnected"})
        await asyncio.wait_for(received.get(), 1)
        with pytest.raises(asyncio.TimeoutError):
            await avatar.wait_for_viewer(timeout=0.001)
        assert not avatar.viewer_ready._waiters
        assert not avatar._publisher_ended._waiters

        pending = [asyncio.create_task(avatar.wait_for_viewer()) for _ in range(2)]
        avatar.ws.messages.put_nowait({"type": "error", "code": "inference", "id": "other-request"})
        await asyncio.wait_for(received.get(), 1)
        assert not any(wait.done() for wait in pending)
        avatar.ws.messages.put_nowait({"type": "viewer_ready"})
        await asyncio.wait_for(asyncio.gather(*pending), 1)

        await avatar.close()
        with pytest.raises(ConnectionError, match="Session closed"):
            await avatar.wait_for_viewer()
    finally:
        await avatar.close()


async def test_close_releases_stream_and_file_waits_before_http_cleanup():
    avatar = connected_avatar()
    deleting, finish_delete = asyncio.Event(), asyncio.Event()

    async def delete(*args, **kwargs):
        deleting.set()
        await finish_delete.wait()

    async def source():
        pytest.fail("The audio source was read before playback was ready")
        yield b""

    avatar.id, avatar.token = "avatar", "publisher"
    avatar.http = SimpleNamespace(delete=delete, aclose=AsyncMock())
    pending = [
        asyncio.create_task(avatar.stream(source())),
        asyncio.create_task(avatar.play_file("unread.wav")),
    ]
    await asyncio.sleep(0)
    closing = asyncio.create_task(avatar.close())
    try:
        await asyncio.wait_for(deleting.wait(), 1)
        results = await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 1)
        assert all(isinstance(error, ConnectionError) and error.code == "connection" for error in results)
        assert not closing.done()
        with pytest.raises(ConnectionError, match="Session closed"):
            await avatar.wait_for_viewer()
        assert not avatar.viewer_ready._waiters
        assert not avatar._publisher_ended._waiters
    finally:
        finish_delete.set()
        await closing


@pytest.mark.parametrize(
    "message, expected",
    [
        (None, "Session connection closed"),
        (OSError("Publisher lost"), "Publisher lost"),
        ({"type": "error", "code": "inference", "message": "Inference stopped"}, "Inference stopped"),
    ],
)
async def test_publisher_failure_rejects_pending_and_future_waits(message, expected):
    avatar = connected_avatar()
    try:
        pending = [asyncio.create_task(avatar.wait_for_viewer()) for _ in range(2)]
        await asyncio.sleep(0)
        avatar.ws.messages.put_nowait(message)
        results = await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), 1)
        assert all(isinstance(error, ConnectionError) and str(error) == expected for error in results)
        with pytest.raises(ConnectionError, match=expected):
            await avatar.wait_for_viewer()
    finally:
        await avatar.close()


async def test_cancelling_one_waiter_leaves_other_waiters_active():
    avatar = connected_avatar()
    try:
        cancelled = asyncio.create_task(avatar.wait_for_viewer())
        remaining = asyncio.create_task(avatar.wait_for_viewer())
        await asyncio.sleep(0)
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        assert not remaining.done()
        avatar.ws.messages.put_nowait({"type": "viewer_ready"})
        await asyncio.wait_for(remaining, 1)
        assert not avatar.viewer_ready._waiters
        assert not avatar._publisher_ended._waiters
    finally:
        await avatar.close()
