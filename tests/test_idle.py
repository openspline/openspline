import asyncio
from types import SimpleNamespace

import numpy as np
import pytest
from openspline_server.config import Settings
from openspline_server.media import AudioTrack, Segment, Timeline, VideoTrack
from openspline_server.provider_errors import avatar_operation
from openspline_server.session import IDLE_NOISE_AMPLITUDE, Session
from openspline_server.socket_playback import SocketPlayback
from PIL import Image


async def until(predicate):
    async def wait():
        while not predicate():
            await asyncio.sleep(0.005)

    await asyncio.wait_for(wait(), 3)


class MotionWorker:
    info = {"fps": 25, "chunk_samples": 1280, "cache_samples": 6400}

    def __init__(self):
        self.calls = []
        self.hold = None

    async def call(self, op, *args):
        self.calls.append((op, args))
        if op == "infer":
            marker = len(self.calls)
            if self.hold:
                await self.hold.wait()
            return np.full((2, 8, 8, 3), marker, dtype=np.uint8), 0.01


async def make_session(tmp_path):
    path = tmp_path / "portrait.png"
    Image.new("RGB", (8, 8), "red").save(path)
    worker = MotionWorker()
    session = Session("s", worker, path, Settings(backend="test"))
    await session.start()
    return session, worker


async def test_idle_generates_bounded_motion_without_changing_speech_playback(tmp_path):
    s, worker = await make_session(tmp_path)
    try:
        await asyncio.sleep(0.1)
        assert [op for op, _ in worker.calls] == ["prepare"]
        s.viewer_ready.set()
        await until(lambda: s.timeline.idle_next is not None)
        await asyncio.sleep(0.12)
        assert len(worker.calls) == 2  # No viewer consumption: stop generating ahead.
        conditioning = worker.calls[-1][1][0]
        assert conditioning.dtype == np.float32
        assert np.all(conditioning[: -worker.info["chunk_samples"]] == 0)
        assert 0 < np.max(np.abs(conditioning)) <= IDLE_NOISE_AMPLITUDE
        assert np.min(conditioning) < 0 < np.max(conditioning)
        audio, video = AudioTrack(s.timeline), VideoTrack(s.timeline)
        await audio.recv()
        picture = await video.recv()
        assert np.all(picture.to_ndarray(format="rgb24") == 2)
        await until(lambda: s.metrics["idle_blocks"] == 2)
        assert s.timeline.submitted == s.timeline.sent == s.timeline.played == 0

        await s.push(np.ones(480, dtype="<i2").tobytes(), {"sample_rate": 48000})
        target, epoch = await s.end_turn()
        assert target == 480
        assert np.all(s.timeline.audio(480) == 1)
        s.playback(target, epoch)
        await asyncio.wait_for(s.drain(target, epoch), 0.1)
        await until(lambda: s.timeline.idle_next is not None)
        assert not np.any(s.timeline.audio(1920))
        assert s.timeline.submitted == s.timeline.sent == s.timeline.played == 480
        assert [op for op, _ in worker.calls].count("prepare") == 1
    finally:
        await s.close()
    calls = len(worker.calls)
    await asyncio.sleep(0.1)
    assert len(worker.calls) == calls


async def test_interrupt_discards_inflight_idle_and_keeps_motion_conditioning(tmp_path):
    s, worker = await make_session(tmp_path)
    try:
        worker.hold = asyncio.Event()
        s.viewer_ready.set()
        await until(lambda: len(worker.calls) == 2)
        before = s.timeline.frame.copy()
        await s.interrupt()
        assert np.array_equal(s.timeline.frame, before)
        worker.hold.set()
        await until(lambda: s.timeline.idle_next is not None)
        assert np.all(s.timeline.idle_next[0] == 3)  # The old epoch's result was discarded.
        assert [op for op, _ in worker.calls].count("prepare") == 1
        assert s.epoch == 1
    finally:
        await s.close()


async def test_viewer_disconnect_can_discard_a_demo_turn_without_ending_the_session(tmp_path):
    session, worker = await make_session(tmp_path)
    worker.hold = asyncio.Event()
    turn = None
    try:
        session.viewer_ready.set()
        pcm = np.full(240, 1000, dtype="<i2").tobytes()
        await session.push(pcm, {"sample_rate": 24000})
        turn = asyncio.create_task(avatar_operation(session.end_turn()))
        await until(lambda: len(worker.calls) == 2)

        await session.viewer_disconnected()
        worker.hold.set()
        assert await asyncio.wait_for(turn, 1) is None
        assert not session.closed
        assert session.timeline.submitted == 0

        session.viewer_ready.set()
        await session.push(pcm, {"sample_rate": 24000})
        assert await asyncio.wait_for(session.end_turn(), 1) == (480, 1)
    finally:
        worker.hold.set()
        if turn is not None:
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)
        await session.close()


async def test_speech_is_next_after_an_inflight_idle_block(tmp_path):
    s, worker = await make_session(tmp_path)
    try:
        worker.hold = asyncio.Event()
        s.viewer_ready.set()
        await until(lambda: len(worker.calls) == 2)
        await s.push(np.full(240, 1000, dtype="<i2").tobytes(), {"sample_rate": 24000})
        end = asyncio.create_task(s.end_turn())
        await asyncio.sleep(0)
        worker.hold.set()
        target, _ = await end
        assert target == 480
        assert np.max(worker.calls[2][1][0]) > 0.01  # The next inference contains speech.
        assert np.all(s.timeline.queue[0].video == 3)
    finally:
        await s.close()


async def test_socket_idle_is_paced_acknowledged_and_independent_of_audio():
    timeline = Timeline(np.zeros((8, 8, 3), dtype=np.uint8))
    timeline.put_idle(np.full((40, 8, 8, 3), 7, dtype=np.uint8), 25, 0)
    ready = asyncio.Event()
    ready.set()
    session = SimpleNamespace(
        timeline=timeline, viewer_ready=ready, epoch=0, closed=False, frame_content=(0, 0, 512, 512)
    )
    packets = []

    class Socket:
        async def send_json(self, event):
            packets.append(event)

        async def close(self, **kwargs):
            pass

    sink = SocketPlayback(session, Socket())
    task = asyncio.create_task(sink.send())
    try:
        await until(lambda: sink.idle_sent == 25)
        await asyncio.sleep(0.12)
        assert sink.idle_sent == 25
        assert timeline.sent == timeline.submitted == 0
        assert not any("audio" in packet for packet in packets)
        sink.acknowledge_idle(100000, -1)
        assert sink.idle_played == 0
        sink.acknowledge_idle(25, 0)
        await until(lambda: sink.idle_sent > 25)
        session.epoch = 1
        timeline.clear(1)
        sink.emit({"type": "interrupted", "epoch": 1})
        timeline.put_idle(np.full((2, 8, 8, 3), 8, dtype=np.uint8), 25, 1)
        await until(lambda: packets[-1].get("type") == "idle" and packets[-1]["epoch"] == 1)
        assert packets[-1]["sequence"] == 1
        await timeline.put(Segment(np.ones(120, np.int16), np.zeros((1, 8, 8, 3), np.uint8), 25, 1))
        await until(lambda: packets[-1].get("type") == "media")
        assert packets[-1]["samples"] == 120
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


async def test_idle_plays_generated_frames_in_order_without_image_transforms():
    timeline = Timeline(np.zeros((8, 8, 3), dtype=np.uint8))
    frames = np.arange(6 * 8 * 8 * 3, dtype=np.uint8).reshape(6, 8, 8, 3)
    timeline.put_idle(frames[:2], 25, 0)
    assert timeline.advance_idle(1920)
    np.testing.assert_array_equal(timeline.frame, frames[0])
    timeline.put_idle(frames[2:], 25, 0)
    for frame in frames[1:]:
        assert timeline.advance_idle(1920)
        np.testing.assert_array_equal(timeline.frame, frame)

    # A slow GPU holds the last generated pose without replaying the clip,
    # animating a still image, or jumping back to the portrait.
    for _ in range(75):
        assert not timeline.advance_idle(1920)
        np.testing.assert_array_equal(timeline.frame, frames[-1])
    timeline.clear(1)
    np.testing.assert_array_equal(timeline.frame, frames[-1])
    timeline.put_idle(frames[:2], 25, 0)  # Stale generation cannot resume playback.
    assert not timeline.advance_idle(1920)
    timeline.put_idle(frames[:2], 25, 1)
    assert timeline.advance_idle(1920)
    np.testing.assert_array_equal(timeline.frame, frames[0])
    assert timeline.submitted == timeline.sent == timeline.played == 0


async def test_idle_continues_generating_fresh_video_and_preserves_audio_history(tmp_path):
    session, worker = await make_session(tmp_path)
    try:
        session.viewer_ready.set()
        previous = session.history.copy()
        chunk = worker.info["chunk_samples"]
        for batch in range(12):
            await until(lambda: session.timeline.idle_next is not None)
            assert session.metrics["idle_blocks"] == batch + 1
            conditioning = worker.calls[-1][1][0]
            np.testing.assert_array_equal(conditioning[:-chunk], previous[chunk:])
            assert 0 < np.max(np.abs(conditioning[-chunk:])) <= IDLE_NOISE_AMPLITUDE
            assert not np.array_equal(conditioning[-chunk:], previous[-chunk:])
            previous = conditioning.copy()
            for _ in range(2):
                assert not np.any(session.timeline.audio(1920))
                assert np.all(session.timeline.frame == batch + 2)
        assert session.timeline.submitted == session.timeline.sent == session.timeline.played == 0

        # Pausing consumption bounds generation even after prolonged silence.
        await until(lambda: session.timeline.idle_next is not None)
        calls = len(worker.calls)
        await asyncio.sleep(0.12)
        assert len(worker.calls) == calls

        # Speech uses the same model and history; the next silent block resumes
        # immediately after it without resetting to the reference portrait.
        await session.push(np.ones(480, dtype="<i2").tobytes(), {"sample_rate": 48000})
        await session.end_turn()
        assert session.timeline.idle_next is None
        assert np.all(session.timeline.audio(480) == 1)
        speech_history = worker.calls[-1][1][0].copy()
        await until(lambda: session.timeline.idle_next is not None)
        np.testing.assert_array_equal(worker.calls[-1][1][0][:-chunk], speech_history[chunk:])
        assert not np.any(session.timeline.audio(1920))
        assert np.all(session.timeline.frame == len(worker.calls))
        assert [op for op, _ in worker.calls].count("prepare") == 1
    finally:
        await session.close()


async def test_idle_does_not_insert_silence_into_partial_speech(tmp_path):
    session, worker = await make_session(tmp_path)
    try:
        await session.push(np.full(480, 1000, dtype="<i2").tobytes(), {"sample_rate": 48000})
        await until(lambda: len(session.pending) == 480)
        session.viewer_ready.set()
        await asyncio.sleep(0.12)
        assert [op for op, _ in worker.calls] == ["prepare"]
        target, _ = await session.end_turn()
        assert target == 480
        assert np.max(worker.calls[1][1][0]) > 0.01
        await until(lambda: session.metrics["idle_blocks"] == 1)
        assert len(worker.calls) == 3
    finally:
        await session.close()
